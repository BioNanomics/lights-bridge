"""Runs the whole program, main() with its threads and its HomeKit server,
against the stand-in LMDI-100 of fake_lmdi.py on a virtual serial port."""
import asyncio
import json
import os
import re
import select
import socket
import sys
import tempfile
import threading
import time
import tty
import unittest
import uuid
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', 'src')]
import fake_lmdi  # noqa: E402
import lights_bridge as lb  # noqa: E402

try:
    import pyhap  # noqa: F401
    HAVE_PYHAP = True
except ImportError:
    HAVE_PYHAP = False

NO_RESPONSE = -70402   # what makes the Home app show "No Response"


def wait_for(cond, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Room(fake_lmdi.FakeLmdi):
    """The LMDI-100 with loads 1-3, behind the port a PtyServer would make."""

    def __init__(self, link):
        super().__init__(None, [1, 2, 3])
        self.link = link
        self.commands = []
        self.deaf = 0        # how many LOADs to acknowledge without doing them
        self.open()

    def open(self):
        self.stopping = False
        self.fd, self.other_end = fake_lmdi.open_pty(self.link)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        """PtyServer stops: the port goes away."""
        self.stopping = True
        self.thread.join()
        os.close(self.other_end)
        os.close(self.fd)

    def serve(self):
        while not self.stopping:
            self.tick()
            if select.select([self.fd], [], [], 0.01)[0]:
                self.feed(os.read(self.fd, 1024))

    def command(self, line):
        self.commands.append(line)
        if self.deaf and line.startswith('LOAD '):
            self.deaf -= 1
            self.say(f'R:{line}')
            return
        super().command(line)

    def raw(self, data):
        os.write(self.fd, data)


class Network:
    """Stands in for the announcer (zeroconf) of the driver, and notes what it is told."""

    def __init__(self, driver):
        self.told = []   # ('withdraw' or 'announce', when)
        self.driver = driver
        driver.advertiser, driver.mdns_service_info, driver.advertise = self, object(), True

    def note(self, what):
        self.told.append((what, time.monotonic()))
        return asyncio.sleep(0)

    async def async_unregister_service(self, info):
        return self.note('withdraw')

    async def async_update_service(self, info):
        return self.note('announce')

    async def async_close(self):
        pass

    def words(self):
        return [what for what, _ in self.told]


class Phone:
    """An iPhone's connection to the bridge: real network, real encryption.

    Only the pairing is skipped: both ends are simply given the same key.
    """

    def __init__(self, driver):
        from pyhap.hap_crypto import HAPCrypto
        self.answers = []   # (seconds since the first request, body), in the order they came
        self.closed = threading.Event()   # set: the bridge ended the connection
        self.first = None
        self.sock = socket.create_connection((driver.state.address, driver.state.port), 5)
        self.sock.settimeout(None)   # keep listening, however long the bridge is silent
        port = self.sock.getsockname()[1]
        ends = []

        def connected():
            ends[:] = [c for c in list(driver.http_server.connections.values()) if c.peername[1] == port]
            return ends
        assert wait_for(connected)
        key = os.urandom(32)
        ends[0].handler.is_encrypted = True
        ends[0].handler.client_uuid = uuid.uuid4()
        ends[0].hap_crypto = HAPCrypto(key)
        self.crypto = HAPCrypto(key, client_side=True)
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass   # the bridge closed it first
        self.thread.join(5)
        self.sock.close()

    def send(self, method, path, body=None):
        self.first = self.first or time.monotonic()
        body = json.dumps(body).encode() if body else b''
        head = f'{method} {path} HTTP/1.1\r\nHost: lights\r\nContent-Length: {len(body)}\r\n\r\n'
        self.sock.sendall(b''.join(self.crypto.encrypt(head.encode() + body)))

    def read(self):
        buf = b''
        while True:
            try:
                data = self.sock.recv(4096)
            except OSError:
                return
            if not data:
                self.closed.set()
                return
            self.crypto.receive_data(data)
            buf += self.crypto.decrypt()
            while b'\r\n\r\n' in buf:
                head, rest = buf.split(b'\r\n\r\n', 1)
                size = re.search(rb'content-length: (\d+)', head, re.IGNORECASE)
                size = int(size.group(1)) if size else 0
                if len(rest) < size:
                    break
                body, buf = rest[:size], rest[size:]
                if not head.startswith(b'EVENT'):
                    self.answers.append((time.monotonic() - self.first, json.loads(body) if body else None))


@unittest.skipUnless(HAVE_PYHAP, 'HAP-python not installed')
class FullProgram(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(fake_lmdi, 'print', lambda *a, **k: None, create=True),
                      mock.patch.object(lb.signal, 'signal'),   # main() is not in the main thread here
                      mock.patch.object(lb, 'REPLY_S', 0.5, create=True),
                      mock.patch.object(lb, 'REPORT_S', 0.5, create=True),
                      mock.patch.object(lb, 'CONFIRM_S', 0.4, create=True),
                      mock.patch.object(lb, 'SAME_S', 0.05, create=True),
                      mock.patch.object(lb, 'RETRY_S', 0.3, create=True),
                      mock.patch.object(lb, 'MISS_RETRY_S', 0.1, create=True),
                      mock.patch.object(lb, 'AWAY_S', 0.3, create=True),
                      mock.patch.object(lb, 'RETURN_S', 0.6, create=True),
                      mock.patch.object(lb, 'FRESH_S', 0.2, create=True)):
            patch.start()
            self.addCleanup(patch.stop)
        lb.logging.disable(lb.logging.CRITICAL)
        self.addCleanup(lb.logging.disable, lb.logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.room = Room(os.path.join(self.dir, 'ports', 'Lights_pico'))
        self.addCleanup(self.room.close)
        self.driver = None
        self.config = []   # more lines for config.yaml

    def start(self, poll=0):
        with socket.socket() as s:
            s.bind(('', 0))
            port = s.getsockname()[1]
        config = os.path.join(self.dir, 'config.yaml')
        with open(config, 'w') as f:
            f.write(f'Port: {self.room.link}\nStateFile: {self.dir}/hap.state\nHomeKitPort: {port}\n'
                    f'PollSeconds: {poll}\nLight.Kitchen: 1\nLight.Kitchen Island: 2\nLight.Living: 3\n'
                    + ''.join(f'{line}\n' for line in self.config))
        built = []
        real = lb.build_driver

        def build(*args):
            driver, lights = real(*args)
            driver.advertise = False   # no stand-in "Lights" in the Home app of whoever runs this
            built.append((driver, lights))
            return built[0]

        with mock.patch.object(lb, 'build_driver', build):
            self.thread = threading.Thread(target=lb.main, args=(['--config', config],), daemon=True)
            self.thread.start()
            self.assertTrue(wait_for(lambda: built))
        self.driver, lights = built[0]
        self.lights = {light.load: light for light in lights}
        self.addCleanup(self.stop)
        self.assertTrue(wait_for(lambda: 'GETLOAD 1&2&3' in self.room.commands))
        self.assertTrue(wait_for(self.driver.loop.is_running))

    def stop(self):
        if self.driver:
            self.driver.signal_handler(15, None)
            self.thread.join(10)
            self.assertFalse(self.thread.is_alive(), 'the program did not stop')
            self.driver = None

    def on_loop(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.driver.loop).result(9)

    def write(self, load, **values):
        """A change in the Home app. Returns the error status, None when it was done."""
        light = self.lights[load]
        chars = {'On': light.on, 'Brightness': light.brightness}
        query = {'characteristics': [{'aid': light.aid, 'iid': light.iid_manager.get_iid(chars[k]), 'value': v}
                                     for k, v in values.items()]}
        answer = self.on_loop(self.driver.async_set_characteristics(query, ('127.0.0.1', 1)))
        return answer['characteristics'][0]['status'] if answer else None

    def read_status(self, load):
        """What the Home app gets when it reads the tile: 0, or an error status."""
        light = self.lights[load]
        return self.on_loop(self.driver.async_get_characteristics(
            [f'{light.aid}.{light.iid_manager.get_iid(light.on)}'], ('127.0.0.1', 1)))['characteristics'][0]['status']

    def phone(self):
        self.assertTrue(wait_for(lambda: self.driver.http_server.server))
        phone = Phone(self.driver)
        self.addCleanup(phone.close)
        return phone

    def ids(self, *loads):
        return ','.join(f'{light.aid}.{light.iid_manager.get_iid(char)}'
                        for light in map(self.lights.get, loads) for char in (light.on, light.brightness))

    def drag(self, phone, load, levels):
        light = self.lights[load]
        for level in levels:
            phone.send('PUT', '/characteristics', {'characteristics': [
                {'aid': light.aid, 'iid': light.iid_manager.get_iid(light.brightness), 'value': level}]})

    def tell(self, phone, *changes):
        """One encrypted request from an iPhone, as (load, name, value) each.
        Returns the statuses in order, None when the bridge said that all is done."""
        query = []
        for load, name, value in changes:
            light = self.lights[load]
            char = {'On': light.on, 'Brightness': light.brightness}[name]
            query.append({'aid': light.aid, 'iid': light.iid_manager.get_iid(char), 'value': value})
        return self.put(phone, query)

    def put(self, phone, query):
        before = len(phone.answers)
        phone.send('PUT', '/characteristics', {'characteristics': query})
        self.assertTrue(wait_for(lambda: len(phone.answers) > before), 'no answer')
        body = phone.answers[-1][1]
        if body is None:
            return None
        status = {(c['aid'], c['iid']): c['status'] for c in body['characteristics']}
        return [status.get((c['aid'], c['iid'])) for c in query]

    def loads_sent(self):
        """The LOAD commands since the last call."""
        sent = [c for c in self.room.commands if c.startswith('LOAD ')]
        self.room.commands.clear()
        return sent

    def shows(self, load, on, brightness=None):
        light = self.lights[load]
        return wait_for(lambda: light.on.get_value() == on
                        and brightness in (None, light.brightness.get_value()))

    def test_a_change_in_the_home_app_reaches_the_light(self):
        self.start()
        self.assertIsNone(self.write(1, On=True, Brightness=30))
        self.assertEqual(self.room.levels, {1: 30, 2: 0, 3: 0})
        self.assertTrue(self.shows(1, True, 30))
        self.assertEqual(self.read_status(1), 0)

    def test_a_tap_reaches_every_light_whichever_way_on_and_off_are_written(self):
        # 2026-12-30: tapping a tile did nothing, and the app was told it was done.
        self.start()
        phone = self.phone()
        for load in (1, 2, 3):
            for on, off in ((True, False), (1, 0)):
                with self.subTest(load=load, on=on):
                    self.assertIsNone(self.tell(phone, (load, 'Brightness', 40)))
                    self.loads_sent()
                    self.assertIsNone(self.tell(phone, (load, 'On', off)))
                    self.assertEqual(self.loads_sent(), [f'LOAD {load} 0'])
                    self.assertEqual(self.room.levels[load], 0)
                    self.assertTrue(self.shows(load, False, 40))
                    self.assertIsNone(self.tell(phone, (load, 'On', on)))
                    self.assertEqual(self.loads_sent(), [f'LOAD {load} 40'], 'back at the last brightness')
                    self.assertEqual(self.room.levels[load], 40)
                    self.assertTrue(self.shows(load, True, 40))

    def test_a_tap_while_the_levels_are_being_reported_is_not_lost(self):
        # 2026-12-30, 18:46:03: the iPhone connected, the bridge asked for all levels, and a
        # tap came before they were all reported. It was acknowledged and had no effect.
        self.start()
        phone = self.phone()
        for load in (1, 2, 3):
            for off in (0, False):
                with self.subTest(load=load, off=off):
                    self.assertIsNone(self.tell(phone, (load, 'Brightness', 58)))
                    time.sleep(lb.FRESH_S + 0.1)        # silent for so long that a read asks
                    self.room.commands.clear()
                    phone.send('GET', f'/characteristics?id={self.ids(1, 2, 3)}')
                    self.assertTrue(wait_for(lambda: self.room.reports, 2), 'the report has begun')
                    before = len(phone.answers)
                    self.tell(phone, (load, 'On', off))
                    self.assertTrue(wait_for(lambda: len(phone.answers) > before))
                    self.assertTrue(wait_for(lambda: not self.room.reports))
                    self.assertEqual(self.room.levels[load], 0, 'the light is off')
                    self.assertEqual(self.loads_sent(), [f'LOAD {load} 0'], 'sent once, after the report')
                    self.assertTrue(self.shows(load, False, 58))

    def test_an_acknowledged_change_without_effect_is_sent_once_more(self):
        self.start()
        phone = self.phone()
        self.tell(phone, (3, 'Brightness', 58))
        self.loads_sent()
        self.room.deaf = 1
        self.assertIsNone(self.tell(phone, (3, 'On', 0)))
        self.assertEqual(self.room.levels[3], 0)
        self.assertEqual(self.loads_sent(), ['LOAD 3 0', 'LOAD 3 0'])

    def test_a_change_that_does_not_happen_is_an_error_not_done(self):
        self.start()
        phone = self.phone()
        self.tell(phone, (3, 'Brightness', 58))
        self.loads_sent()
        self.room.deaf = 9
        self.assertEqual(self.tell(phone, (3, 'On', 0)), [NO_RESPONSE])
        self.assertEqual(self.loads_sent(), ['LOAD 3 0', 'LOAD 3 0'], 'twice, not for ever')
        self.assertTrue(self.shows(3, True, 58), 'the tile shows what the light does')
        self.room.deaf = 0
        self.assertIsNone(self.tell(phone, (3, 'On', 0)), 'the lights are not taken for lost')

    def test_a_newer_change_is_not_undone_by_sending_an_older_one_again(self):
        self.start()
        phone, other = self.phone(), self.phone()
        self.tell(phone, (3, 'Brightness', 58))
        self.loads_sent()
        self.room.deaf = 1
        light = self.lights[3]
        before = len(phone.answers)
        phone.send('PUT', '/characteristics', {'characteristics': [
            {'aid': light.aid, 'iid': light.iid_manager.get_iid(light.on), 'value': 0}]})
        self.assertTrue(wait_for(lambda: self.room.deaf == 0))
        self.assertIsNone(self.tell(other, (3, 'Brightness', 30)))   # from a second phone
        self.assertTrue(wait_for(lambda: len(phone.answers) > before))
        self.assertNotIn(phone.answers[-1][1], (None,), 'the lost one is not called done')
        time.sleep(0.5)
        self.assertEqual(self.loads_sent(), ['LOAD 3 0', 'LOAD 3 30'])
        self.assertEqual(self.room.levels[3], 30)
        self.assertTrue(self.shows(3, True, 30))

    def test_a_change_at_the_wall_is_not_undone_by_sending_again(self):
        self.start()
        phone = self.phone()
        self.tell(phone, (3, 'Brightness', 58))
        self.loads_sent()
        self.room.deaf = 1
        light = self.lights[3]
        before = len(phone.answers)
        phone.send('PUT', '/characteristics', {'characteristics': [
            {'aid': light.aid, 'iid': light.iid_manager.get_iid(light.on), 'value': 0}]})
        self.assertTrue(wait_for(lambda: self.room.deaf == 0))
        self.room.keyboard('switch 3 80')
        self.assertTrue(wait_for(lambda: len(phone.answers) > before))
        self.assertIsNotNone(phone.answers[-1][1], 'not called done')
        time.sleep(0.5)
        self.assertEqual(self.loads_sent(), ['LOAD 3 0'])
        self.assertEqual(self.room.levels[3], 80)
        self.assertTrue(self.shows(3, True, 80))

    def test_a_change_that_took_too_long_is_not_sent_later(self):
        # The library gives up after RESPONSE_TIMEOUT and tells the app that it failed.
        from pyhap import hap_handler
        self.start()
        phone = self.phone()
        self.tell(phone, (3, 'Brightness', 58))
        self.loads_sent()
        self.room.deaf = 9
        with mock.patch.object(hap_handler, 'RESPONSE_TIMEOUT', 0.2):
            self.assertNotIn(self.tell(phone, (3, 'On', 0)), (None, [0]))
        self.room.deaf = 0
        self.assertIsNone(self.tell(phone, (3, 'Brightness', 30)))
        time.sleep(0.5)
        self.assertEqual(self.loads_sent(), ['LOAD 3 0', 'LOAD 3 30'])
        self.assertEqual(self.room.levels[3], 30)

    def test_a_change_to_the_level_a_light_already_has(self):
        self.start()
        phone = self.phone()
        self.assertIsNone(self.tell(phone, (1, 'On', 0)))
        with mock.patch.object(self.room, 'changed', lambda n, level: None):   # says nothing: nothing changed
            self.assertIsNone(self.tell(phone, (1, 'On', 0)))
        self.assertEqual(self.loads_sent(), ['LOAD 1 0', 'LOAD 1 0'])

    def test_on_and_brightness_together(self):
        self.start()
        phone = self.phone()
        for on, off in ((True, False), (1, 0)):
            with self.subTest(on=on):
                self.assertIsNone(self.tell(phone, (1, 'On', on), (1, 'Brightness', 70)))
                self.assertEqual(self.loads_sent(), ['LOAD 1 70'])
                self.assertIsNone(self.tell(phone, (1, 'On', off), (1, 'Brightness', 30)))
                self.assertEqual(self.loads_sent(), ['LOAD 1 0'], 'off wins')

    def test_a_scene_with_several_lights(self):
        self.start()
        phone = self.phone()
        for on, off in ((True, False), (1, 0)):
            with self.subTest(on=on):
                for load in (1, 2, 3):
                    self.tell(phone, (load, 'Brightness', 20 + load))
                self.tell(phone, (1, 'On', off))
                self.loads_sent()
                self.assertIsNone(self.tell(phone, (1, 'On', on), (2, 'On', off),
                                            (3, 'On', on), (3, 'Brightness', 60)))
                self.assertEqual(sorted(self.loads_sent()), ['LOAD 1 21', 'LOAD 2 0', 'LOAD 3 60'])

    def test_a_slider_drag_arrives_complete_and_in_order(self):
        self.start()
        phone = self.phone()
        levels = [3, 24, 28, 28, 35, 53, 52]
        self.drag(phone, 1, levels)
        self.assertTrue(wait_for(lambda: len(phone.answers) == len(levels)))
        self.assertEqual(self.loads_sent(), [f'LOAD 1 {level}' for level in levels])
        self.drag(phone, 1, [30])   # and a tap right behind it, before the answer
        self.assertIsNone(self.tell(phone, (1, 'On', 1)))
        self.assertTrue(wait_for(lambda: len(phone.answers) == len(levels) + 2))
        self.assertEqual(self.loads_sent(), ['LOAD 1 30', 'LOAD 1 30'])

    def test_a_change_the_bridge_does_not_understand_is_an_error(self):
        self.start()
        phone = self.phone()
        self.tell(phone, (1, 'Brightness', 40))
        self.loads_sent()
        for name, value in (('On', 2), ('On', '1'), ('On', 'true'), ('On', None), ('Brightness', '50'),
                            ('Brightness', True), ('Brightness', 150), ('Brightness', None)):
            with self.subTest(name=name, value=value):
                self.assertNotIn(self.tell(phone, (1, name, value)), (None, [0]))
                self.assertTrue(self.shows(1, True, 40), 'the tile is as before')
        self.assertEqual(self.loads_sent(), [])

    def test_a_change_to_a_light_that_does_not_exist_is_an_error(self):
        # An app can still show a light that was taken out of config.yaml.
        self.start()
        phone = self.phone()
        light = self.lights[1]
        iid = light.iid_manager.get_iid(light.on)
        gone, here = {'aid': 150, 'iid': iid, 'value': 1}, {'aid': light.aid, 'iid': iid, 'value': 1}
        self.assertEqual(self.put(phone, [gone]), [-70409])
        self.assertEqual(self.put(phone, [{'aid': light.aid, 'iid': 99, 'value': 1}]), [-70409])
        self.assertEqual(self.loads_sent(), [])
        self.assertEqual(self.put(phone, [gone, here]), [-70409, 0])
        self.assertEqual(self.loads_sent(), ['LOAD 1 100'], 'the other light is still switched')

    def test_a_tap_while_the_pico_is_offline_is_an_error(self):
        self.start()
        phone = self.phone()
        self.tell(phone, (1, 'Brightness', 40))
        self.room.keyboard('unplug')
        self.assertEqual(self.tell(phone, (1, 'On', 0)), [NO_RESPONSE])
        self.assertEqual(self.tell(phone, (1, 'On', 1), (2, 'On', 1)), [NO_RESPONSE] * 2)
        self.assertEqual(self.room.levels[1], 40)

    def test_the_log_has_every_change_and_what_became_of_it(self):
        self.start()
        phone = self.phone()
        lb.logging.disable(lb.logging.NOTSET)
        with self.assertLogs('lights_bridge') as log:
            self.tell(phone, (1, 'On', 1), (1, 'Brightness', 40))
            self.tell(phone, (1, 'On', 0))
            self.tell(phone, (2, 'On', 2))
            self.put(phone, [{'aid': 150, 'iid': 9, 'value': 1}])
            self.room.keyboard('unplug')
            self.tell(phone, (3, 'On', True))
            self.tell(phone, (3, 'On', True))
        lb.logging.disable(lb.logging.CRITICAL)
        host = phone.sock.getsockname()[0]
        said = [r.getMessage() for r in log.records if ' set ' in r.getMessage()]
        for line, start in zip(said, (
                'Kitchen (load 1) to On=1, Brightness=40: sent level 40, done',
                'Kitchen (load 1) to On=0: sent level 0, done',
                'Kitchen Island (load 2) to On=2: refused, not sent: ',
                '150.9 to 1: refused, not sent: ',
                'Living (load 3) to On=True: error, could not reach ',
                'Living (load 3) to On=True: error, could not reach '), strict=True):
            self.assertTrue(line.startswith(f'{host} set {start}'), line)
        self.assertIn("no answer to 'LOAD 3 100'", said[4])
        self.assertIn('not sent, no answer to the last command', said[5])

    def test_a_change_at_the_wall_shows_in_the_home_app(self):
        self.start()
        self.room.keyboard('switch 3 45')
        self.assertTrue(self.shows(3, True, 45))
        self.room.keyboard('switch 3 0')
        self.assertTrue(self.shows(3, False, 45))

    def test_a_change_while_the_pico_is_offline_is_an_error(self):
        self.start()
        self.room.keyboard('unplug')
        self.assertEqual(self.write(1, On=True), NO_RESPONSE)
        self.assertEqual(self.room.levels[1], 0)
        self.assertFalse(self.lights[1].on.get_value(), 'the Home app must not show the light on')

    def test_the_tiles_show_no_response_until_the_pico_is_back(self):
        self.start()
        self.room.keyboard('unplug')
        self.write(1, On=True)
        self.assertEqual([self.read_status(n) for n in (1, 2, 3)], [NO_RESPONSE] * 3)
        self.room.keyboard('plug')
        self.assertTrue(wait_for(lambda: self.read_status(1) == 0))
        self.assertIsNone(self.write(1, On=True))
        self.assertEqual(self.room.levels[1], 100)

    def test_a_slider_drag_while_the_pico_is_offline(self):
        # 2026-12-29, 19:13:57: seven changes to Living. Each waited its own turn for
        # an answer that could not come, so the last error, and the app's next look
        # at the tile, came after seven times REPLY_S (21 s).
        self.start()
        phone = self.phone()
        self.room.keyboard('unplug')
        self.drag(phone, 3, [97, 57, 35, 25, 28, 54, 56])
        phone.send('GET', f'/characteristics?id={self.ids(3)}')
        self.assertTrue(wait_for(lambda: len(phone.answers) == 8))
        for _, body in phone.answers:
            self.assertEqual({c['status'] for c in body['characteristics']}, {NO_RESPONSE})
        self.assertLess(phone.answers[-1][0], 2 * lb.REPLY_S, 'only the first change waits for an answer')
        self.assertFalse(self.lights[3].on.get_value())

    def test_changes_refused_while_offline_do_not_arrive_later(self):
        self.start()
        self.room.keyboard('unplug')
        self.write(1, On=True)
        sent = []
        real = lb.LmdiLine.send
        with mock.patch.object(lb.LmdiLine, 'send', lambda line, data: (sent.append(data), real(line, data))):
            self.assertEqual(self.write(1, Brightness=60), NO_RESPONSE)
        self.assertFalse([data for data in sent if data.startswith(b'LOAD')])

    def test_opening_the_home_app_notices_an_offline_pico(self):
        # 2026-12-29, 19:12: the tiles showed the old levels, because the next
        # poll was minutes away and nothing had been changed yet.
        self.start()
        self.assertTrue(wait_for(lambda: self.read_status(1) == 0))
        phone = self.phone()
        self.room.keyboard('unplug')
        time.sleep(2 * lb.FRESH_S)
        phone.send('GET', f'/characteristics?id={self.ids(1, 2, 3)}')
        self.assertTrue(wait_for(lambda: phone.answers))
        seconds, body = phone.answers[0]
        self.assertEqual([c.get('status') for c in body['characteristics']], [NO_RESPONSE] * 6)
        self.assertLess(seconds, 2 * lb.REPLY_S, 'all six values wait for one question')

    def test_an_iphone_that_reconnects_while_offline_gets_its_answer_at_once(self):
        # 2026-12-29, 19:30:02: a new connection reads the whole list of lights, and the
        # library asks for those values even while the lights are known to be offline.
        self.start()
        phone = self.phone()
        self.room.keyboard('unplug')
        self.write(1, On=True)
        time.sleep(2 * lb.FRESH_S)
        sent = []
        real = lb.LmdiLine.send
        with mock.patch.object(lb.LmdiLine, 'send', lambda line, data: (sent.append(data), real(line, data))):
            phone.send('GET', '/accessories')
            self.assertTrue(wait_for(lambda: phone.answers))
        seconds, body = phone.answers[0]
        self.assertEqual(len(body['accessories']), 4, 'the bridge and its three lights')
        self.assertLess(seconds, lb.REPLY_S / 2)
        self.assertNotIn(b'GETLOAD 1&2&3\r', sent)

    def test_opening_the_home_app_asks_once_and_shows_the_levels(self):
        self.start()
        self.write(2, On=True, Brightness=30)
        phone = self.phone()
        time.sleep(2 * lb.FRESH_S)
        self.room.commands.clear()
        for _ in range(3):
            phone.send('GET', f'/characteristics?id={self.ids(1, 2, 3)}')
        self.assertTrue(wait_for(lambda: len(phone.answers) == 3))
        for _, body in phone.answers:
            self.assertEqual([c.get('value') for c in body['characteristics']], [False, 100, True, 30, False, 100])
        self.assertEqual(self.room.commands, ['GETLOAD 1&2&3'])

    def test_the_levels_are_asked_for_again_when_the_pico_is_back(self):
        self.start()
        self.room.keyboard('unplug')
        self.write(1, On=True)
        self.room.levels[2] = 64          # changed at the wall meanwhile; nobody heard it
        self.room.subscribed = False      # and the LMDI-100 lost its power too
        self.room.commands.clear()
        self.room.keyboard('plug')
        self.assertTrue(self.shows(2, True, 64))
        self.assertEqual(self.room.commands[:2], ['STATUS LOAD', 'GETLOAD 1&2&3'])
        self.room.keyboard('switch 3 20')
        self.assertTrue(self.shows(3, True, 20), 'subscribed again')

    def read_lights(self, phone):
        phone.answers.clear()
        phone.send('GET', f'/characteristics?id={self.ids(1, 2, 3)}')
        self.assertTrue(wait_for(lambda: phone.answers))
        return [c.get('status') or c['value'] for c in phone.answers[0][1]['characteristics']]

    def test_an_open_home_app_is_made_to_read_again_when_the_pico_is_lost_and_when_it_is_back(self):
        # 2026-12-30: an open Home app kept its old tiles for minutes after the Pico was
        # unplugged, and "No Response" after it was back, although it was sent the levels.
        self.start(poll=1)
        self.room.keyboard('switch 1 100')
        self.room.keyboard('switch 2 26')
        self.assertTrue(self.shows(1, True, 100) and self.shows(2, True, 26))
        levels = [True, 100, True, 26, False, 100]
        phone = self.phone()
        self.assertEqual(self.read_lights(phone), levels)
        pairing = socket.create_connection((self.driver.state.address, self.driver.state.port), 5)
        self.addCleanup(pairing.close)
        self.room.keyboard('unplug')      # and nobody touches the app
        self.assertTrue(phone.closed.wait(5), 'not disconnected when the Pico was lost')
        phone = self.phone()
        self.assertEqual(self.read_lights(phone), [NO_RESPONSE] * 6)
        self.assertFalse(phone.closed.wait(2), 'once per outage is enough')
        self.room.keyboard('plug')        # with the same levels as before
        self.assertTrue(phone.closed.wait(5), 'not disconnected when the Pico was back')
        phone = self.phone()
        self.assertEqual(self.read_lights(phone), levels)
        self.assertFalse(phone.closed.wait(2), 'once is enough')
        self.assertFalse(select.select([pairing], [], [], 0)[0], 'an iPhone that is still pairing is left alone')

    def outage(self):
        """An outage with the Home app open. Returns the network, at the moment the app is
        disconnected because the Pico is back."""
        self.start(poll=1)
        network = Network(self.driver)
        phone = self.phone()
        self.assertEqual(self.read_lights(phone), [False, 100] * 3)
        self.room.keyboard('unplug')
        self.assertTrue(phone.closed.wait(5))
        phone = self.phone()
        self.assertEqual(self.read_lights(phone), [NO_RESPONSE] * 6)
        self.assertEqual(network.told, [], 'losing the Pico needs no announcement')
        self.room.keyboard('plug')
        self.assertTrue(phone.closed.wait(5))
        return network

    def test_the_bridge_leaves_the_network_and_comes_back_when_the_pico_is_back(self):
        # 2026-12-30, 16:57:33: only disconnected, the iPhone stayed away for 6 minutes.
        network = self.outage()
        self.assertEqual(network.words(), ['withdraw'], 'withdrawn first, as at a restart')
        version = self.driver.state.config_version
        self.assertTrue(wait_for(lambda: network.words() == ['withdraw', 'announce'], 2))
        self.assertGreaterEqual(network.told[1][1] - network.told[0][1], lb.AWAY_S)
        self.assertEqual(self.read_lights(self.phone()), [False, 100] * 3)
        time.sleep(3 * (lb.RETURN_S + lb.AWAY_S))
        self.assertEqual(network.words(), ['withdraw', 'announce'], 'the app is back: once is enough')
        self.assertEqual(self.driver.state.config_version, version)

    def test_it_is_announced_again_a_few_times_while_the_home_app_stays_away(self):
        network = self.outage()
        light = self.lights[1]            # another device reads: that is not the iPhone
        self.on_loop(self.driver.async_get_characteristics(
            [f'{light.aid}.{light.iid_manager.get_iid(light.on)}'], ('10.0.0.9', 1)))
        self.assertTrue(wait_for(lambda: len(network.told) == 2 * lb.ANNOUNCES))
        time.sleep(2 * (lb.RETURN_S + lb.AWAY_S))
        self.assertEqual(network.words(), ['withdraw', 'announce'] * lb.ANNOUNCES)

    def test_a_bridge_that_stops_while_withdrawn_is_not_announced(self):
        network = self.outage()
        self.stop()
        self.assertNotIn('announce', network.words())

    def test_the_log_says_who_read_the_lights_and_what_they_got(self):
        self.start()
        self.room.keyboard('switch 2 26')
        self.assertTrue(self.shows(2, True, 26))
        phone = self.phone()
        lb.logging.disable(lb.logging.NOTSET)
        with self.assertLogs('lights_bridge') as log:
            self.read_lights(phone)
            time.sleep(0.3)
            self.room.keyboard('unplug')
            time.sleep(lb.FRESH_S)
            self.read_lights(phone)
            time.sleep(0.3)
        lb.logging.disable(lb.logging.CRITICAL)
        host = phone.sock.getsockname()[0]
        reads = [r.getMessage() for r in log.records if ' read ' in r.getMessage()]
        self.assertEqual(reads, [f'{host} read the lights: Kitchen 0, Kitchen Island 26, Living 0',
                                 f'{host} read the lights: error, No Response (Kitchen, Kitchen Island, Living)'])

    def test_a_short_break_is_not_an_outage(self):
        answered = []
        real = lb.Feedback.ask

        def ask(feedback, *args, **kwargs):
            answered.append(real(feedback, *args, **kwargs))
            return answered[-1]
        with mock.patch.object(lb.Feedback, 'ask', ask):
            self.start(poll=1)
            phone = self.phone()
            self.assertTrue(wait_for(lambda: answered))
            self.room.keyboard('unplug')
            self.assertTrue(wait_for(lambda: answered[-1] is False))
            self.assertTrue(self.lights[1].available, 'one missed answer')
            self.room.keyboard('plug')
            self.assertTrue(wait_for(lambda: answered[-1] is True))
            self.assertEqual(self.read_lights(phone), [False, 100] * 3)
            self.assertFalse(phone.closed.wait(1), 'the Home app was disconnected for nothing')

    def test_a_home_app_that_got_an_error_in_a_short_break_reads_again(self):
        self.start()
        phone = self.phone()
        time.sleep(2 * lb.FRESH_S)
        self.room.keyboard('unplug')
        self.assertEqual(self.read_lights(phone), [NO_RESPONSE] * 6)
        self.room.keyboard('plug')
        self.assertTrue(phone.closed.wait(5))
        self.assertEqual(self.read_lights(self.phone()), [False, 100] * 3)

    def test_the_poll_finds_a_change_whose_message_was_lost(self):
        self.start(poll=1)
        self.room.levels[2] = 64          # no S:LOAD for it
        self.assertTrue(self.shows(2, True, 64))
        self.assertEqual(self.room.commands.count('STATUS LOAD'), 1, 'the poll only asks for levels')

    def test_the_poll_notices_an_offline_pico_by_itself(self):
        self.start(poll=1)
        self.room.keyboard('unplug')
        self.assertTrue(wait_for(lambda: self.read_status(3) == NO_RESPONSE))

    def test_the_port_failing_during_use(self):
        self.start()
        self.room.keyboard('switch 1 80')
        self.assertTrue(self.shows(1, True, 80))
        self.room.close()                 # PtyServer stops
        self.assertEqual(self.write(1, On=False), NO_RESPONSE)
        self.assertTrue(self.lights[1].on.get_value())
        self.room.levels[3] = 10
        self.room.commands.clear()
        self.room.open()                  # and starts again, with a new port
        self.assertTrue(self.shows(3, True, 10), 'levels asked for on the new port')
        self.assertIsNone(self.write(1, On=False))
        self.assertEqual(self.room.levels[1], 0)

    def test_an_lmdi_that_restarts_is_subscribed_again(self):
        self.start()
        self.room.commands.clear()
        self.room.keyboard('online')
        self.assertTrue(wait_for(lambda: self.room.subscribed))
        self.assertTrue(wait_for(lambda: self.room.commands == ['STATUS LOAD', 'GETLOAD 1&2&3']))

    def test_messages_of_the_real_lmdi(self):
        # As ptyserver.log recorded them on 2026-12-29, several in one read.
        self.start()
        self.assertTrue(wait_for(lambda: self.room.subscribed and self.room.commands and not self.room.reports))
        self.room.raw(b'S:OCCUPANCY OCCUPIED 0173392951\r\nS:ROOM OCCUPIED 002\r\nS:LOAD 2 64\r\n')
        self.assertTrue(self.shows(2, True, 64))
        self.room.raw(b'S:BUTTON 0076444416 0 PRESS 240\r\nS:LOAD 3 1\r\nS:LOAD 3 45\r\n')
        self.assertTrue(self.shows(3, True, 45))
        self.room.raw(b'S:LOAD 3 101\r\nS:LOAD 3 255\r\nS:LOAD 9 50\r\nS:LOAD 1 7\r\n')
        self.assertTrue(self.shows(1, True, 7))
        self.assertTrue(self.shows(3, True, 45), 'impossible levels are ignored')

    def test_a_light_that_is_off_comes_back_at_its_brightness_after_a_restart(self):
        self.start()
        self.write(1, Brightness=40)
        self.write(1, On=False)
        self.assertTrue(self.shows(1, False, 40))
        self.room.keyboard('switch 2 70')
        self.stop()
        self.room.commands.clear()
        self.start()
        self.assertTrue(self.shows(2, True, 70), 'a light that is on shows its level')
        self.assertIsNone(self.tell(self.phone(), (1, 'On', 1)))
        self.assertEqual(self.room.levels[1], 40)


if __name__ == '__main__':
    unittest.main()
