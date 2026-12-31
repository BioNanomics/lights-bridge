"""The web UI: its sign-in, and the whole program with a browser's requests, HomeKit and
the stand-in LMDI-100 together."""
import http.client
import io
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', 'src')]
import lights_bridge as lb  # noqa: E402
import test_full_program as full  # noqa: E402
import web_ui  # noqa: E402
from test_full_program import wait_for  # noqa: E402

USER = 'someone'
PASSWORD = 'only for this test'
QUICK = {'n': 2, 'r': 8, 'p': 1}     # the real one takes long on purpose
LIGHTS = {'Port': '/dev/x', 'Light.Kitchen': 1, 'Light.Kitchen Island': 2, 'Light.Living': 3}


class Settings(unittest.TestCase):
    def web(self, **more):
        cfg = {**LIGHTS, 'WebPort': 8443, 'Workplace.desk-1': 'Living, Kitchen Island, Kitchen'}
        cfg.update({k.replace('__', '.').replace('_', '-'): v for k, v in more.items()})
        return lb.bridge_settings({k: v for k, v in cfg.items() if v is not None})['web']

    def test_off_without_a_port(self):
        self.assertIsNone(self.web(WebPort=None))

    def test_a_workplace_has_its_lights_in_the_order_of_its_line(self):
        self.assertEqual(self.web(Workplace__desk_2='Kitchen')['workplaces'], {
            'desk-1': [('Living', 3), ('Kitchen Island', 2), ('Kitchen', 1)],
            'desk-2': [('Kitchen', 1)]})

    def test_mistakes_are_named(self):
        for wrong, text in (({'Workplace__desk_1': 'Living, Garden'}, 'no light .Garden'),
                            ({'Workplace__desk_1': 'Living, Living'}, 'twice'),
                            ({'Workplace__desk_1': ''}, 'no light'),
                            ({'Workplace__Desk 1': 'Living'}, 'a-z'),
                            ({'Workplace__desk_1': None}, 'needs a workplace'),
                            ({'WebPort': 51827}, 'HomeKitPort'),
                            ({'WebPort': 80}, 'WebPort'),
                            ({'WebSignInHours': 0}, 'WebSignInHours'),
                            ({'WebCert': '/x'}, 'both')):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, text):
                self.web(**wrong)


class SignIn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, 'web-logins.json')
        self.now = 1000.0
        self.logins = web_ui.Logins(self.path)

    def test_only_a_hash_is_kept_and_only_the_service_can_read_it(self):
        self.logins.set('desk-1', USER, PASSWORD)     # with the real scrypt settings
        self.logins.set('desk-2', USER, PASSWORD)
        with open(self.path) as f:
            text = f.read()
        self.assertNotIn(PASSWORD, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        one, two = self.logins.get('desk-1'), self.logins.get('desk-2')
        self.assertNotEqual(one['hash'], two['hash'], 'each has its own salt')
        self.assertTrue(self.logins.right(one, USER, PASSWORD))
        self.assertFalse(self.logins.right(one, USER, PASSWORD + ' '))
        self.assertFalse(self.logins.right(one, 'other', PASSWORD))

    def test_too_many_wrong_tries_from_one_device(self):
        tries = web_ui.Tries(lambda: self.now)
        for _ in range(web_ui.DEVICE_TRIES):
            self.assertIsNotNone(tries.start('phone', 'desk-1')[0])
            self.now += 1
        self.assertEqual(tries.start('phone', 'desk-1'), (None, web_ui.WINDOW_S - web_ui.DEVICE_TRIES + 1))
        self.assertIsNone(tries.start('phone', 'desk-2')[0], 'whichever workplace')
        self.assertIsNotNone(tries.start('other', 'desk-1')[0])
        self.now += web_ui.WINDOW_S
        self.assertIsNotNone(tries.start('phone', 'desk-1')[0])

    def test_too_many_wrong_tries_from_many_devices(self):
        tries = web_ui.Tries(lambda: self.now)
        for n in range(web_ui.WORKPLACE_TRIES):
            self.assertIsNotNone(tries.start(f'phone {n}', 'desk-1')[0])
        self.assertIsNone(tries.start('one more', 'desk-1')[0])
        self.assertIsNotNone(tries.start('one more', 'desk-2')[0])
        self.assertEqual(len(tries.wrong), web_ui.WORKPLACE_TRIES + 1, 'refused tries take no memory')

    def test_a_right_one_does_not_count(self):
        tries = web_ui.Tries(lambda: self.now)
        for _ in range(web_ui.DEVICE_TRIES * 2):
            tries.right(tries.start('phone', 'desk-1')[0])
        self.assertEqual(tries.wrong, [])

    def test_a_sign_in_ends(self):
        with mock.patch.object(web_ui, 'SCRYPT', QUICK):
            self.logins.set('desk-1', USER, PASSWORD)
            sessions = web_ui.Sessions(self.logins, 12, lambda: self.now)
            start = lambda: sessions.start('desk-1', self.logins.get('desk-1'))  # noqa: E731
            token = start()
            self.assertTrue(sessions.valid('desk-1', token))
            self.assertFalse(sessions.valid('desk-2', token), 'of another workplace')
            self.assertFalse(sessions.valid('desk-1', ''))
            self.assertNotIn(token, repr(sessions.open))
            self.now += 12 * 3600
            self.assertFalse(sessions.valid('desk-1', token), 'after 12 hours')
            token = start()
            self.assertEqual(len(sessions.open), 1, 'the old one is forgotten')
            sessions.end(token)
            self.assertFalse(sessions.valid('desk-1', token), 'signed out')
            token = start()
            self.logins.set('desk-1', USER, PASSWORD)
            self.assertFalse(sessions.valid('desk-1', token), 'the login was set again')
            first = start()
            for _ in range(web_ui.MAX_SESSIONS):
                last = start()
            self.assertFalse(sessions.valid('desk-1', first))
            self.assertTrue(sessions.valid('desk-1', last))

    def test_set_login_asks_for_a_good_password(self):
        settings = {'workplaces': {'desk-1': []}, 'logins_file': self.path}

        def run(workplace, *passwords):
            with mock.patch('builtins.input', return_value=f' {USER} '), \
                 mock.patch.object(web_ui.getpass, 'getpass', side_effect=passwords), \
                 mock.patch('sys.stdout', io.StringIO()), mock.patch('sys.stderr', io.StringIO()):
                return web_ui.set_login(settings, workplace)

        self.assertEqual(run('desk-9'), 2)
        self.assertEqual(run('desk-1', 'short', 'short'), 1)
        self.assertEqual(run('desk-1', PASSWORD, PASSWORD + 'x'), 1)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(run('desk-1', PASSWORD, PASSWORD), 0)
        self.assertTrue(self.logins.right(self.logins.get('desk-1'), USER, PASSWORD))
        with open(self.path, 'w') as f:
            f.write('damaged')
        self.assertEqual(run('desk-1', PASSWORD, PASSWORD), 1, 'the other logins are not thrown away')


class Browser:
    """A browser at the page of one workplace: keeps the cookie, one connection per request."""

    def __init__(self, port, workplace='desk-1', tls=None):
        self.port, self.workplace, self.tls, self.cookie, self.headers = port, workplace, tls, '', None

    def ask(self, path, body=None, method=None, workplace=None, **headers):
        connection = (http.client.HTTPSConnection('127.0.0.1', self.port, timeout=15, context=self.tls) if self.tls
                      else http.client.HTTPConnection('127.0.0.1', self.port, timeout=15))
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        sent = {'Content-Type': 'application/json', 'Cookie': self.cookie,
                **{k.replace('_', '-'): v for k, v in headers.items()}}
        connection.request(method or ('GET' if body is None else 'POST'),
                           f'/w/{workplace or self.workplace}{path}', data, sent)
        answer = connection.getresponse()
        text = answer.read()
        connection.close()
        self.headers = answer.headers
        if 'Set-Cookie' in answer.headers:
            self.cookie = answer.headers['Set-Cookie'].split(';')[0]
        return answer.status, json.loads(text) if answer.headers.get_content_type() == 'application/json' else text

    def sign_in(self, username=USER, password=PASSWORD):
        return self.ask('/login', {'username': username, 'password': password})[0]


@unittest.skipUnless(full.HAVE_PYHAP, 'HAP-python not installed')
class WebUi(full.FullProgram):
    """The whole program with the web UI. Uses the helpers of FullProgram, not its tests."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(web_ui, 'SCRYPT', QUICK)
        patch.start()
        self.addCleanup(patch.stop)

    def open_web(self, *more, poll=0):
        """Start the program, and give a signed-in browser at desk-1."""
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.web_port = s.getsockname()[1]
        self.config = [f'WebPort: {self.web_port}', 'Workplace.desk-1: Living, Kitchen Island, Kitchen',
                       'Workplace.desk-2: Kitchen', *more]
        self.logins = web_ui.Logins(os.path.join(self.dir, 'web-logins.json'))
        self.logins.set('desk-1', USER, PASSWORD)
        self.logins.set('desk-2', USER, PASSWORD + ' 2')
        self.start(poll)
        self.assertTrue(wait_for(lambda: self.lights and self.room.reports == []))
        browser = Browser(self.web_port)
        if not more:
            self.assertEqual(browser.sign_in(), 200)
        return browser

    def levels(self, browser):
        status, state = browser.ask('/lights')
        self.assertEqual(status, 200, state)
        return [light['level'] for light in state['lights']]

    def test_shows_the_lights_of_the_workplace_in_order_with_their_real_level(self):
        web = self.open_web()
        status, state = web.ask('/lights')
        self.assertEqual((status, state), (200, {'answering': True, 'lights': [
            {'load': 3, 'name': 'Living', 'level': 0}, {'load': 2, 'name': 'Kitchen Island', 'level': 0},
            {'load': 1, 'name': 'Kitchen', 'level': 0}]}))
        self.room.changed(3, 58)        # at the wall
        self.assertTrue(wait_for(lambda: self.levels(web) == [58, 0, 0]))

    def test_nothing_without_signing_in(self):
        self.open_web()
        self.loads_sent()
        stranger = Browser(self.web_port)
        for cookie in ('', 'lights=', 'lights=made-up', 'lights="', 'other=1'):
            stranger.cookie = cookie
            for path, body in (('/lights', None), ('/lights?ask=1', None), ('/lights/3', {'on': True}),
                               ('/lights/3', {'level': 5}), ('/lights/9', {'on': True})):
                with self.subTest(cookie=cookie, path=path):
                    self.assertEqual(stranger.ask(path, body), (401, {'error': 'Please sign in.'}))
        self.assertEqual(self.room.commands, [])
        for path in ('', '/'):
            status, page = stranger.ask(path)
            self.assertEqual(status, 200)
            for name in (b'Living', b'Kitchen'):
                self.assertNotIn(name, page)
        for path in ('/lights/', '/lights/3/x', '/../ui.js', '/config.yaml', '//lights'):
            self.assertIn(stranger.ask(path)[0], (401, 404), path)
        self.assertEqual(stranger.ask('/lights', workplace='desk-9')[0], 404)
        self.assertEqual(stranger.ask('/lights', b'', 'DELETE')[0], 501)

    def test_only_the_lights_of_the_own_workplace(self):
        one = self.open_web()
        two = Browser(self.web_port, 'desk-2')
        self.assertEqual(two.sign_in(), 401, 'the password of desk-1')
        self.assertEqual(two.sign_in(password=PASSWORD + ' 2'), 200)
        self.assertEqual([light['name'] for light in two.ask('/lights')[1]['lights']], ['Kitchen'])
        self.loads_sent()
        self.assertEqual(two.ask('/lights/3', {'on': True})[0], 403)
        self.assertEqual(two.ask('/lights/3', {'on': True}, workplace='desk-1')[0], 401, 'with the other address')
        self.assertEqual(one.ask('/lights', workplace='desk-2')[0], 401)
        self.assertEqual(self.loads_sent(), [])
        self.assertEqual(two.ask('/lights/1', {'level': 20})[0], 200)
        self.assertEqual(self.room.levels, {1: 20, 2: 0, 3: 0})

    def test_wrong_sign_ins_are_limited(self):
        signed_in = self.open_web()
        web = Browser(self.web_port)
        for body in ({}, {'username': USER}, {'username': USER, 'password': 1}, {'username': '\ud800', 'password': 'x'}):
            self.assertEqual(web.ask('/login', body)[0], 400)
        answers = [web.ask('/login', {'username': u, 'password': p})
                   for u, p in ((USER, 'wrong'), ('wrong', PASSWORD), ('wrong', 'wrong'))]
        self.assertEqual(answers, [(401, {'error': 'Wrong username or password.'})] * 3)
        self.assertEqual(web.sign_in(), 200)
        # Many at once do not get past the limit.
        statuses = []
        threads = [threading.Thread(target=lambda: statuses.append(Browser(self.web_port).sign_in(password='wrong')))
                   for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(statuses), [401] * 2 + [429] * 10)
        self.assertEqual(web.sign_in(), 429, 'the right one has to wait too')
        self.assertGreater(int(web.headers['Retry-After']), 800)
        self.assertEqual(signed_in.ask('/lights')[0], 200, 'who is signed in goes on')

    def test_signing_out_and_a_new_login(self):
        web = self.open_web()
        cookie = web.cookie
        self.assertEqual(web.ask('/logout', {})[0], 200)
        web.cookie = cookie
        self.assertEqual(web.ask('/lights')[0], 401, 'the old cookie is worth nothing')
        self.assertEqual(web.sign_in(), 200)
        self.logins.set('desk-1', USER, PASSWORD + ' new')
        self.assertEqual(web.ask('/lights')[0], 401)
        self.assertEqual(web.sign_in(), 401)
        self.assertEqual(web.sign_in(password=PASSWORD + ' new'), 200)
        os.unlink(self.logins.path)
        self.assertEqual(web.ask('/lights')[0], 401)
        self.assertEqual(web.sign_in(), 503)

    def test_on_off_and_brightness_reach_the_light(self):
        web = self.open_web()
        for load in (3, 2, 1):
            with self.subTest(load=load):
                self.loads_sent()
                status, state = web.ask(f'/lights/{load}', {'level': 40})
                self.assertEqual((status, {x['load']: x['level'] for x in state['lights']}[load]), (200, 40))
                self.assertEqual(web.ask(f'/lights/{load}', {'on': False})[0], 200)
                self.assertEqual(self.room.levels[load], 0)
                self.assertEqual(web.ask(f'/lights/{load}', {'on': True})[0], 200)
                self.assertEqual(self.loads_sent(), [f'LOAD {load} 40', f'LOAD {load} 0', f'LOAD {load} 40'])
                self.assertTrue(self.shows(load, True, 40), 'the Home app shows it too')

    def test_a_change_that_is_not_understood_is_not_sent(self):
        web = self.open_web()
        self.loads_sent()
        for body in ({}, {'on': 1}, {'on': 'true'}, {'level': 101}, {'level': -1}, {'level': 5.5}, {'level': True},
                     {'level': '5'}, {'on': True, 'level': 5}, [], b'{', b'[' * 4000, b'\xff'):
            with self.subTest(body):
                self.assertEqual(web.ask('/lights/3', body)[0], 400)
        self.assertEqual(web.ask('/lights/3', b' ' * (web_ui.MAX_BODY + 1))[0], 413)
        self.assertEqual(web.ask('/lights/3', {'on': True}, Content_Type='text/plain')[0], 415)
        self.assertEqual(web.ask('/lights/3', {'on': True}, Origin='https://elsewhere.example')[0], 403)
        self.assertEqual(self.loads_sent(), [])
        self.assertEqual(web.ask('/lights/3', {'on': True}, Origin=f'http://127.0.0.1:{self.web_port}')[0], 200)

    def test_an_error_when_the_pico_is_offline(self):
        web = self.open_web()
        self.assertEqual(web.ask('/lights/3', {'level': 58})[0], 200)
        self.room.plugged = False
        status, state = web.ask('/lights/3', {'on': False})
        self.assertEqual(status, 502)
        self.assertRegex(state['error'], 'Living: the lights do not answer')
        self.assertEqual([state['answering'], state['lights'][0]['level']], [False, None], 'not the old level')
        self.assertEqual(web.ask('/lights')[1]['answering'], False)
        self.assertEqual(self.room.levels[3], 58)
        self.room.plugged = True
        self.assertTrue(wait_for(lambda: web.ask('/lights')[1]['answering']))
        self.assertTrue(wait_for(lambda: self.levels(web) == [58, 0, 0]))

    def test_opening_the_page_notices_that_the_pico_is_offline(self):
        web = self.open_web()
        self.room.plugged = False
        time.sleep(full.lb.FRESH_S + 0.1)
        self.assertTrue(web.ask('/lights')[1]['answering'], 'the regular look asks nothing')
        self.assertFalse(web.ask('/lights?ask=1')[1]['answering'])

    def test_an_error_when_the_light_does_not_follow(self):
        web = self.open_web()
        self.room.deaf = 1
        self.assertEqual(web.ask('/lights/3', {'level': 30})[0], 200, 'sent once more')
        self.room.deaf = 2
        status, state = web.ask('/lights/3', {'level': 70})
        self.assertEqual((status, state['error']), (502, 'Living did not change.'))
        self.assertEqual(state['lights'][0]['level'], 30, 'the real level')

    def test_home_app_and_web_ui_together(self):
        web = self.open_web()
        phone = self.phone()
        self.loads_sent()
        wrong = []

        def from_web():
            for level in range(10, 60, 5):
                for load in (3, 1):
                    status, answer = web.ask(f'/lights/{load}', {'level': level})
                    if status != 200:
                        wrong.append((status, answer))

        thread = threading.Thread(target=from_web)
        thread.start()
        for level in range(11, 61, 5):
            for load in (2, 1):
                if self.tell(phone, (load, 'Brightness', level)) is not None:
                    wrong.append(level)
        thread.join()
        self.assertEqual(wrong, [])
        self.assertEqual(len(self.loads_sent()), 40, 'every change was sent, once')
        self.assertEqual([self.room.levels[3], self.room.levels[2]], [55, 56])
        self.assertIn(self.room.levels[1], (55, 56))
        self.assertTrue(wait_for(lambda: self.levels(web) == [self.room.levels[n] for n in (3, 2, 1)]))
        for load in (1, 2, 3):
            self.assertTrue(self.shows(load, True, self.room.levels[load]))
        self.assertFalse(phone.closed.is_set(), 'the Home app stayed connected')

    def test_a_change_that_takes_too_long_is_answered(self):
        web = self.open_web()
        with mock.patch.object(web_ui, 'CHANGE_S', 0.1):
            self.room.plugged = False
            self.assertEqual(web.ask('/lights/3', {'on': True})[0], 504)

    def test_only_this_computer_without_a_certificate(self):
        with self.assertLogs('web_ui', 'INFO') as logged:
            lb.logging.disable(lb.logging.NOTSET)
            web = self.open_web()
        self.assertIn('only on this computer', '\n'.join(logged.output))
        self.assertNotIn(PASSWORD, '\n'.join(logged.output))
        self.assertNotIn('Secure', web.headers['Set-Cookie'])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 9))      # sends nothing: only finds our own address
            own = s.getsockname()[0]
        if own.startswith('127.'):
            self.skipTest('no network')
        with self.assertRaises(OSError):
            socket.create_connection((own, self.web_port), 2)

    def test_a_damaged_certificate_stops_only_the_web_ui(self):
        path = os.path.join(self.dir, 'bad.pem')
        with open(path, 'w') as f:
            f.write('nothing')
        self.open_web(f'WebCert: {path}', f'WebKey: {path}')
        with self.assertRaises(ConnectionRefusedError):
            Browser(self.web_port).ask('')
        self.assertIsNone(self.write(1, Brightness=30))

    @unittest.skipUnless(shutil.which('openssl'), 'openssl not installed')
    def test_encrypted_with_a_certificate(self):
        cert, key = (os.path.join(self.dir, name) for name in ('web.crt', 'web.key'))
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=test',
                        '-addext', 'subjectAltName=IP:127.0.0.1', '-keyout', key, '-out', cert],
                       check=True, capture_output=True)
        web = self.open_web(f'WebCert: {cert}', f'WebKey: {key}')
        web.tls = ssl.create_default_context(cafile=cert)
        silent = socket.create_connection(('127.0.0.1', self.web_port), 2)   # holds up nobody
        self.addCleanup(silent.close)
        self.assertEqual(web.sign_in(), 200)
        for word in ('Secure', 'HttpOnly', 'SameSite=Strict', 'Path=/w/desk-1'):
            self.assertIn(word, web.headers['Set-Cookie'])
        self.assertEqual(web.ask('/lights/3', {'level': 30})[0], 200)
        plain = Browser(self.web_port)
        with self.assertRaises((OSError, http.client.HTTPException)):
            plain.sign_in()

    def test_the_page_cannot_be_framed_cached_or_given_other_scripts(self):
        web = self.open_web()
        web.ask('')
        self.assertIn("default-src 'none'", web.headers['Content-Security-Policy'])
        self.assertIn("frame-ancestors 'none'", web.headers['Content-Security-Policy'])
        self.assertEqual(web.headers['Cache-Control'], 'no-store')


# Only the tests above: those of FullProgram run in their own file.
for _name in dir(full.FullProgram):
    if _name.startswith('test_'):
        setattr(WebUi, _name, None)
del _name


def load_tests(loader, tests, pattern):
    """FullProgram is a helper here."""
    return unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in (Settings, SignIn, WebUi))


if __name__ == '__main__':
    unittest.main()
