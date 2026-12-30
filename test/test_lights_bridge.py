"""Tests for lights_bridge.py. The HomeKit part runs only where HAP-python is
installed; everything that decides what goes on the serial line, and how the
LMDI-100's answers are read, runs anywhere."""
import asyncio
import contextlib
import io
import os
import select
import sys
import threading
import tempfile
import time
import tty
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))
import bridge_config  # noqa: E402
import lights_bridge as lb  # noqa: E402

try:
    import pyhap  # noqa: F401
    HAVE_PYHAP = True
except ImportError:
    HAVE_PYHAP = False


def read_all(fd, timeout=1.0):
    out = b''
    end = time.time() + timeout
    while time.time() < end:
        if select.select([fd], [], [], 0.05)[0]:
            out += os.read(fd, 4096)
        elif out:
            break
    return out


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Commands(unittest.TestCase):
    def test_the_commands_are_the_ones_the_flow_and_the_manual_use(self):
        self.assertEqual(lb.set_command(1, 100), b'LOAD 1 100\r')
        self.assertEqual(lb.set_command('3', 0), b'LOAD 3 0\r')
        self.assertEqual(lb.set_command(64, 45), b'LOAD 64 45\r')
        self.assertEqual(lb.get_command([1, 2, 3]), b'GETLOAD 1&2&3\r')
        self.assertEqual(lb.SUBSCRIBE, b'STATUS LOAD\r')

    def test_only_real_loads_and_levels(self):
        for bad in ('0', '65', 'x', '1&2', '-1', '', '3;'):
            with self.assertRaises(ValueError):
                lb.set_command(bad, 50)
        for bad in (-1, 101, 255):
            with self.assertRaises(ValueError):
                lb.set_command(1, bad)

    def test_what_a_change_in_the_home_app_asks_for(self):
        for values, level in (({'On': True}, 40), ({'On': 1}, 40), ({'On': 1.0}, 40),
                              ({'On': False}, 0), ({'On': 0}, 0), ({'On': 0.0}, 0),
                              ({'Brightness': 70}, 70), ({'Brightness': 70.6}, 70), ({'Brightness': 0}, 0),
                              ({'On': 1, 'Brightness': 70}, 70), ({'On': True, 'Brightness': 70}, 70),
                              ({'On': 0, 'Brightness': 70}, 0), ({'On': False, 'Brightness': 70}, 0)):
            self.assertEqual(lb.wanted_level(values, 40), level, values)
        for values in ({}, {'On': None}, {'On': 2}, {'On': -1}, {'On': '1'}, {'On': 'true'}, {'On': []},
                       {'Brightness': None}, {'Brightness': '40'}, {'Brightness': True}, {'Brightness': 101},
                       {'Brightness': -1}, {'On': 1, 'Brightness': None}, {'On': None, 'Brightness': 40}):
            with self.assertRaises(ValueError, msg=values):
                lb.wanted_level(values, 40)

    def test_what_the_lmdi_says_is_read(self):
        self.assertEqual(lb.parse_line('R:GETLOAD 3 100'), ('level', 3, 100))
        self.assertEqual(lb.parse_line('R: GETLOAD 1 45 '), ('level', 1, 45))
        self.assertEqual(lb.parse_line('S:LOAD 8 20'), ('level', 8, 20))
        self.assertEqual(lb.parse_line('r:getload 2 255'), ('level', 2, 255))
        self.assertEqual(lb.parse_line('S:ONLINE'), ('online',))
        # Acknowledgements and other chatter are not levels.
        for other in ('R:LOAD 4 100', 'R:LOAD 1&3&8 55', 'R:STATUS LOAD', 'R:ECHO hello',
                      'S:SCENE 4', 'S:BUTTON 12 3 PRESS', 'GETLOAD 1', ''):
            self.assertIsNone(lb.parse_line(other), other)


class Settings(unittest.TestCase):
    CFG = ("Port: /opt/rsp/ports/Lights_pico\n"
           "Light.Kitchen: 1\nLight.Kitchen Island: '2'\nLight.Living: 3\n")

    def test_lights_and_paths_come_from_config_yaml(self):
        s = lb.bridge_settings(bridge_config.parse_flat_yaml(self.CFG))
        self.assertEqual(s['port'], '/opt/rsp/ports/Lights_pico')
        self.assertEqual(s['lights'], [('Kitchen', 1), ('Kitchen Island', 2), ('Living', 3)])
        self.assertEqual(s['state_file'], '/var/lib/lights-bridge/lights-bridge.state')
        self.assertEqual((s['hap_port'], s['poll_s']), (51827, 30))

    def test_optional_settings(self):
        s = lb.bridge_settings(bridge_config.parse_flat_yaml(
            self.CFG + "HomeKitPort: 51900\nStateFile: /srv/l.state\nPollSeconds: 0\n"))
        self.assertEqual((s['hap_port'], s['state_file'], s['poll_s']), (51900, '/srv/l.state', 0))

    def test_mistakes_in_config_yaml_are_explained(self):
        cases = {
            "Light.Kitchen: 1\n": 'no Port',
            "Port: /p/b\n": 'no lights',
            "Port: /p/b\nLight.A: 1\nLight.B: '1'\n": 'twice',
            "Port: /p/b\nLight.A: 65\n": '1-64',
            "Port: /p/b\nLight.A: x\n": 'Light.A',
            "Port: /p/b\nLight.: 1\n": 'needs a name',
            "Port: /p/b\nLight.A: 1\nHomeKitPort: abc\n": 'HomeKitPort',
            "Port: /p/b\nLight.A: 1\nHomeKitPort: 70000\n": 'HomeKitPort',
            "Port: /p/b\nLight.A: 1\nPollSeconds: 5 minutes\n": 'PollSeconds',
            "Port: /p/b\nLight.A: 1\nPollSeconds: -1\n": 'PollSeconds',
            "Port: /p/b\nLight.A: 1\nPollSeconds: true\n": 'PollSeconds',
        }
        for text, words in cases.items():
            with self.assertRaises(ValueError) as e:
                lb.bridge_settings(bridge_config.parse_flat_yaml(text))
            self.assertIn(words, str(e.exception), text)


    def test_check_prints_the_port_or_what_is_wrong(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'config.yaml')

            def check(text):
                if text is not None:
                    with open(path, 'w') as f:
                        f.write(text)
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertLogs('lights_bridge') as logs:
                    lb.log.info('-')   # assertLogs wants at least one line
                    code = lb.main(['--config', path, '--check'])
                return code, out.getvalue().strip(), logs.output[-1]

            code, _, said = check(None)
            self.assertEqual(code, 2)
            self.assertIn('config.yaml', said, 'a missing file is named')
            code, _, said = check(self.CFG + 'HomeKitPort: abc\n')
            self.assertEqual(code, 2)
            self.assertIn('HomeKitPort', said)
            self.assertEqual(check(self.CFG)[:2], (0, '/opt/rsp/ports/Lights_pico'))


class SavedBrightness(unittest.TestCase):
    def test_it_survives_a_restart_and_junk_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'b.json')
            self.assertEqual(lb.Brightness(path).get(1), 100)
            lb.Brightness(path).set(1, 40)
            self.assertEqual((lb.Brightness(path).get(1), lb.Brightness(path).get(2)), (40, 100))
            for junk in ('{"1": 0, "2": "x", "3": 900, "4": true}', '[]', 'not json', ''):
                with open(path, 'w') as f:
                    f.write(junk)
                self.assertEqual([lb.Brightness(path).get(n) for n in (1, 2, 3, 4)], [100] * 4, junk)

    def test_a_full_disk_does_not_stop_the_lights(self):
        with self.assertLogs('lights_bridge', 'WARNING'):
            b = lb.Brightness('/nonexistent/b.json')
            b.set(1, 40)
        self.assertEqual(b.get(1), 40)


class FakeLight:
    def __init__(self, name, load):
        self.display_name, self.load, self.shown = name, load, []

    def show(self, level):
        self.shown.append(level)


class Line(unittest.TestCase):
    """The port as the bridge uses it, with a pty standing in for PtyServer."""

    def setUp(self):
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)   # as PtyServer leaves the port (runtime.js makePtyRaw)
        self.path = os.ttyname(self.slave)
        self.stop = threading.Event()

    def tearDown(self):
        self.stop.set()
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def start(self, line):
        t = threading.Thread(target=line.run, args=(self.stop,), kwargs={'poll_s': 0.05}, daemon=True)
        t.start()
        return t

    def test_a_command_reaches_the_other_end_of_the_port(self):
        line = lb.LmdiLine(self.path, gap_s=0)
        line.send(lb.set_command(1, 100))
        self.assertEqual(read_all(self.master), b'LOAD 1 100\r')
        line.close()

    def test_commands_are_spaced_out(self):
        line = lb.LmdiLine(self.path, gap_s=0.1)
        t0 = time.monotonic()
        for n in (1, 2, 3):
            line.send(lb.set_command(n, 0))
        self.assertGreaterEqual(time.monotonic() - t0, 0.19)
        self.assertEqual(read_all(self.master).count(b'\r'), 3)
        line.close()

    def test_a_missing_board_is_an_error_not_a_silent_success(self):
        with self.assertRaises(OSError):
            lb.LmdiLine('/nonexistent/ports/board', gap_s=0).send(lb.set_command(1, 100))

    def test_only_the_matching_answer_counts(self):
        line = lb.LmdiLine(self.path, gap_s=0)
        self.start(line)
        for answer, counts in ((b'R:LOAD 1 30\r\n', True), (b'R: LOAD 1 30\r\n', True), (b'', False),
                               (b'LOAD 1 30\r\n', False),       # an echo: the wires are looped
                               (b'R:LOAD 1 3\r\n', False), (b'R:LOAD 11 30\r\n', False),
                               (b'S:LOAD 1 30\r\n', False), (b'R:ERROR LOAD 1 30\r\n', False)):
            with self.subTest(answer=answer), mock.patch.object(lb, 'REPLY_S', 0.2):
                sender = threading.Timer(0.05, os.write, (self.master, answer))
                sender.start()
                if counts:
                    line.request(lb.set_command(1, 30), 'R: LOAD 1 30')
                else:
                    with self.assertRaises(lb.NoAnswer):
                        line.request(lb.set_command(1, 30), 'R: LOAD 1 30')
                sender.join()
                self.assertEqual(line.waiting, [])
        line.close()

    def test_on_connect_it_subscribes_and_asks_for_every_level_then_reads_the_answers(self):
        settings = {'lights': [('Kitchen', 1), ('Island', 2), ('Living', 3)]}
        lights = [FakeLight(n, l) for n, l in settings['lights']]
        line = lb.LmdiLine(self.path, gap_s=0, reopen_s=0.05)
        fb = lb.Feedback(settings, line, lights)
        line.on_line, line.on_connect = fb.on_line, fb.wake.set
        self.start(line)
        threading.Thread(target=fb.ask_loop, args=(0, self.stop), daemon=True).start()
        self.addCleanup(fb.wake.set)
        self.assertEqual(read_all(self.master), b'STATUS LOAD\r')
        os.write(self.master, b'R:STATUS LOAD\r\n')
        self.assertEqual(read_all(self.master), b'GETLOAD 1&2&3\r')
        # The LMDI-100 answers with CR LF; one answer split across two reads.
        os.write(self.master, b'R:GETLOAD 1 100\r\nR:GETL')
        time.sleep(0.1)
        os.write(self.master, b'OAD 2 0\r\nR:GETLOAD 3 255\r\nR:GETLOAD 9 50\r\n')
        self.assertTrue(wait_for(lambda: lights[1].shown == [0]))
        self.assertEqual(lights[0].shown, [100])
        self.assertEqual(lights[2].shown, [], 'level 255 (cannot be read) is not shown')
        # A wall switch changes a light: the status message reaches the Home app.
        os.write(self.master, b'S:LOAD 3 40\r\n')
        self.assertTrue(wait_for(lambda: lights[2].shown == [40]))
        # The LMDI-100 restarted: it is asked again.
        os.write(self.master, b'S:ONLINE\r\n')
        self.assertEqual(read_all(self.master), b'STATUS LOAD\r')
        os.write(self.master, b'R:STATUS LOAD\r\n')
        self.assertEqual(read_all(self.master), b'GETLOAD 1&2&3\r')
        os.write(self.master, b'R:GETLOAD 1 100\r\n')
        line.close()

    def test_the_port_is_opened_again_when_the_symlink_moves_to_a_new_pty(self):
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, 'Lights_pico')
            os.symlink(self.path, link)
            connects = []
            line = lb.LmdiLine(link, gap_s=0, reopen_s=0.05)
            line.on_connect = lambda: connects.append(os.path.realpath(link))
            self.start(line)
            self.assertTrue(wait_for(lambda: len(connects) == 1))
            m2, s2 = os.openpty()
            try:
                os.unlink(link)
                os.symlink(os.ttyname(s2), link)        # what a PtyServer restart does
                self.assertTrue(wait_for(lambda: len(connects) == 2))
                line.send(lb.set_command(2, 30))
                self.assertEqual(read_all(m2), b'LOAD 2 30\r')
            finally:
                line.close()
                os.close(m2)
                os.close(s2)

    def test_a_change_waits_for_the_end_of_a_level_report(self):
        master, slave = os.openpty()
        tty.setraw(slave)
        line = lb.LmdiLine(os.ttyname(slave), gap_s=0)
        self.addCleanup(lambda: (line.close(), os.close(master), os.close(slave)))
        line.send(lb.get_command([1, 3]))
        line._heard('S:LOAD 3 58')       # late, about an earlier LOAD: not part of the report
        for text in ('R:GETLOAD 1 51', 'R:GETLOAD 3 58', 'S:LOAD 1 51'):
            line._heard(text)
        os.read(master, 100)
        change = threading.Thread(target=line.send, args=(lb.set_command(3, 0),), daemon=True)
        change.start()
        self.assertFalse(select.select([master], [], [], 0.2)[0], 'load 3 is still to be reported')
        line._heard('S:LOAD 3 58')
        change.join(1)
        self.assertEqual(os.read(master, 100), b'LOAD 3 0\r')

    def test_a_change_does_not_wait_for_ever_for_a_report(self):
        master, slave = os.openpty()
        tty.setraw(slave)
        line = lb.LmdiLine(os.ttyname(slave), gap_s=0)
        self.addCleanup(lambda: (line.close(), os.close(master), os.close(slave)))
        with mock.patch.object(lb, 'REPORT_S', 0.2):
            line.send(lb.get_command([1]))
            started = time.monotonic()
            line.send(lb.set_command(1, 0))
        self.assertLess(time.monotonic() - started, 1)

    def test_a_board_that_is_not_there_yet_is_waited_for(self):
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, 'Lights_pico')
            connects = []
            line = lb.LmdiLine(link, gap_s=0, reopen_s=0.05)
            line.on_connect = lambda: connects.append(1)
            self.start(line)
            time.sleep(0.2)
            self.assertEqual(connects, [])
            os.symlink(self.path, link)
            self.assertTrue(wait_for(lambda: connects == [1]))
            line.close()


@unittest.skipUnless(HAVE_PYHAP, 'HAP-python not installed')
class HomeKit(unittest.TestCase):
    def answer(self):
        """The LMDI-100: does every LOAD and reports it, and keeps them in self.got."""
        levels = {}
        while not self.stop.is_set():
            if select.select([self.master], [], [], 0.02)[0]:
                data = os.read(self.master, 4096)
                for c in data.split(b'\r')[:-1]:
                    verb, load, *level = c.split()
                    if verb == b'LOAD':
                        self.got += c + b'\r'
                        levels[load] = level[0]
                        os.write(self.master, b'R:%s\r\nS:%s\r\n' % (c, c))
                    else:
                        os.write(self.master, b'R:GETLOAD %s %s\r\n' % (load, levels[load]))

    def sent(self):
        out, self.got = self.got, b''
        return out

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.master, self.slave = os.openpty()
        self.settings = {
            'port': os.ttyname(self.slave), 'lights': [('Kitchen', 1), ('Living', 3)], 'hap_port': 0,
            'state_file': os.path.join(self.dir.name, 'hap.state'), 'poll_s': 0}
        tty.setraw(self.slave)
        self.line = lb.LmdiLine(self.settings['port'], gap_s=0)
        self.driver, self.lights = lb.build_driver(self.settings, self.line)
        self.got = b''
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=self.answer, daemon=True),
                        threading.Thread(target=self.line.run, args=(self.stop, 0.02), daemon=True)]
        for t in self.threads:
            t.start()

    def tearDown(self):
        self.stop.set()
        for t in self.threads:
            t.join()
        self.line.close()
        os.close(self.master)
        os.close(self.slave)
        self.driver.loop.close()
        self.dir.cleanup()

    def write(self, light, **values):
        """What the Home app does: one request with every value it changes."""
        chars = {'On': light.on, 'Brightness': light.brightness}
        query = {'characteristics': [{'aid': light.aid, 'iid': light.iid_manager.get_iid(chars[k]), 'value': v}
                                     for k, v in values.items()]}
        loop = self.driver.loop
        result = loop.run_until_complete(self.driver.async_set_characteristics(query, ('127.0.0.1', 1)))
        loop.run_until_complete(asyncio.sleep(0.01))   # let the light settle
        return result

    def state(self, light):
        return light.on.get_value(), light.brightness.get_value()

    def test_one_dimmable_light_per_load_starting_off(self):
        self.assertEqual([x.display_name for x in self.lights], ['Kitchen', 'Living'])
        self.assertEqual([self.state(x) for x in self.lights], [(False, 100), (False, 100)])

    def test_each_light_keeps_its_homekit_id_whatever_the_order(self):
        self.assertEqual([x.aid for x in self.lights], [101, 103])
        other, again = lb.build_driver(dict(self.settings, lights=[('Living', 3), ('Hall', 7), ('Kitchen', 1)]),
                                       self.line)
        other.loop.close()
        self.assertEqual({x.display_name: x.aid for x in again}, {'Living': 103, 'Hall': 107, 'Kitchen': 101})

    def test_switching_and_dimming_send_load_commands(self):
        kitchen = self.lights[0]
        self.write(kitchen, On=True)
        self.assertEqual(self.sent(), b'LOAD 1 100\r')
        self.write(kitchen, Brightness=40)
        self.assertEqual(self.sent(), b'LOAD 1 40\r')
        self.assertEqual(self.state(kitchen), (True, 40))
        self.write(kitchen, On=False)
        self.assertEqual(self.sent(), b'LOAD 1 0\r')
        self.assertEqual(self.state(kitchen), (False, 40), 'off keeps the brightness')
        self.write(kitchen, On=True)
        self.assertEqual(self.sent(), b'LOAD 1 40\r', 'on comes back at the last brightness')

    def test_on_and_brightness_in_one_request_send_one_command(self):
        living = self.lights[1]
        self.write(living, On=True, Brightness=70)
        self.assertEqual(self.sent(), b'LOAD 3 70\r')
        self.write(living, On=False, Brightness=70)
        self.assertEqual(self.sent(), b'LOAD 3 0\r')

    def test_every_change_is_sent_even_the_same_level_again(self):
        # The light may have been changed at the wall in between.
        kitchen = self.lights[0]
        for value in (30, 30, 55):
            self.assertIsNone(self.write(kitchen, Brightness=value))
        self.assertEqual(self.sent(), b'LOAD 1 30\rLOAD 1 30\rLOAD 1 55\r')

    def test_the_level_the_lmdi_reports_is_what_the_home_app_shows(self):
        fb = lb.Feedback(self.settings, self.line, self.lights)
        kitchen, living = self.lights
        fb.on_line('R:GETLOAD 1 60')
        fb.on_line('S:LOAD 3 100')
        self.assertEqual((self.state(kitchen), self.state(living)), ((True, 60), (True, 100)))
        fb.on_line('S:LOAD 1 0')
        self.assertEqual(self.state(kitchen), (False, 60))
        fb.on_line('R:GETLOAD 3 255')
        self.assertEqual(self.state(living), (True, 100), 'an unreadable load keeps what it showed')

    def test_an_unreachable_board_is_reported_not_hidden(self):
        line = lb.LmdiLine('/nonexistent/ports/board', gap_s=0)
        driver, lights = lb.build_driver(dict(self.settings, port=line.path), line)
        self.driver.loop.close()
        self.driver = driver
        result = self.write(lights[0], On=True)
        self.assertIn('-70402', str(result), result)
        self.assertEqual(self.state(lights[0]), (False, 100), 'the write is undone')


if __name__ == '__main__':
    unittest.main()
