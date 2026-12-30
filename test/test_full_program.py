"""Runs the whole program, main() with its threads and its HomeKit server,
against the stand-in LMDI-100 of fake_lmdi.py on a virtual serial port."""
import asyncio
import os
import select
import socket
import sys
import tempfile
import threading
import time
import tty
import unittest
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
            if select.select([self.fd], [], [], 0.02)[0]:
                self.feed(os.read(self.fd, 1024))

    def command(self, line):
        self.commands.append(line)
        super().command(line)

    def raw(self, data):
        os.write(self.fd, data)


@unittest.skipUnless(HAVE_PYHAP, 'HAP-python not installed')
class FullProgram(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(fake_lmdi, 'print', lambda *a, **k: None, create=True),
                      mock.patch.object(lb.signal, 'signal'),   # main() is not in the main thread here
                      mock.patch.object(lb, 'REPLY_S', 0.5, create=True),
                      mock.patch.object(lb, 'RETRY_S', 0.3, create=True)):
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

    def start(self, poll=0):
        with socket.socket() as s:
            s.bind(('', 0))
            port = s.getsockname()[1]
        config = os.path.join(self.dir, 'config.yaml')
        with open(config, 'w') as f:
            f.write(f'Port: {self.room.link}\nStateFile: {self.dir}/hap.state\nHomeKitPort: {port}\n'
                    f'PollSeconds: {poll}\nLight.Kitchen: 1\nLight.Kitchen Island: 2\nLight.Living: 3\n')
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

        async def read():
            return self.driver.get_characteristics(
                [f'{light.aid}.{light.iid_manager.get_iid(light.on)}'], ('127.0.0.1', 1))
        return self.on_loop(read())['characteristics'][0]['status']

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
        self.assertIsNone(self.write(1, On=True))
        self.assertEqual(self.room.levels[1], 40)


if __name__ == '__main__':
    unittest.main()
