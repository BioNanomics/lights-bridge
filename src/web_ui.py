"""The web UI: a page on a phone that controls the lights of one workplace.

It runs inside the bridge, because only one program can use the lights port. It is off
unless config.yaml has:

    WebPort: 8443
    WebCert: /opt/lights-bridge/web.crt       # both for HTTPS. Without them the UI can
    WebKey: /opt/lights-bridge/web.key        # only be opened on this computer
    WebSignInHours: 12                        # optional
    Workplace.desk-1: Living, Kitchen         # the lights of a workplace, in this order

The page of a workplace is /w/<workplace>. Each workplace has one login, set with
--set-login and kept as a scrypt hash. Every request for the lights is checked here:
is it signed in, and is the light one of this workplace.

    GET  /w/<workplace>                 the page; says nothing about the lights
    POST /w/<workplace>/login           {"username": ..., "password": ...}
    POST /w/<workplace>/logout          {}
    GET  /w/<workplace>/lights          the levels; ?ask=1 asks the LMDI-100 if it was silent
    POST /w/<workplace>/lights/<load>   {"on": true} or {"level": 40}
"""
import asyncio
import concurrent.futures
import getpass
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import secrets
import ssl
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

log = logging.getLogger('web_ui')

WORKPLACE = re.compile(r'[a-z0-9-]{1,40}')
COOKIE = 'lights'
MIN_PASSWORD = 10

# Wrong sign-ins allowed in WINDOW_S: from one device, and for one workplace from all.
WINDOW_S = 15 * 60
DEVICE_TRIES = 5
WORKPLACE_TRIES = 30

MAX_BODY = 4096
MAX_CONNECTIONS = 32
MAX_SESSIONS = 200          # per workplace; the oldest is signed out first
SOCKET_S = 10
CHANGE_S = 12               # the longest that a change or a read may take

SCRYPT = {'n': 2 ** 14, 'r': 8, 'p': 5}

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web')
PAGE = ('index.html', 'text/html; charset=utf-8')
FILES = {
    '/ui.js': ('ui.js', 'text/javascript; charset=utf-8'),
    '/ui.css': ('ui.css', 'text/css; charset=utf-8'),
}
HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, maxmem=64 * 1024 * 1024, **SCRYPT)


class Logins:
    """The username and password hash of each workplace, in a file only the service can read.

    It is read again at every use, so a new login counts at once.
    """

    def __init__(self, path):
        self.path = path
        self.hashing = threading.Lock()   # one at a time: each takes 16 MB and much of a core

    def all(self):
        try:
            with open(self.path) as f:
                logins = json.load(f)
            return logins if isinstance(logins, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.error('nobody can sign in, could not read %s: %s', self.path, e)
            return {}

    def get(self, workplace):
        return self.all().get(workplace)

    def set(self, workplace, username, password):
        logins = {}
        if os.path.exists(self.path):
            with open(self.path) as f:   # a damaged file is an error here: do not drop the others
                logins = json.load(f)
        salt = secrets.token_bytes(16)
        logins[workplace] = {'username': username, 'salt': salt.hex(),
                             'hash': hash_password(password, salt).hex()}
        tmp = self.path + '.tmp'
        try:
            os.unlink(tmp)   # so that it is made again, with the right mode
        except FileNotFoundError:
            pass
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            json.dump(logins, f)
        os.replace(tmp, self.path)

    def right(self, login, username, password):
        """Whether these fit. Takes as long for a wrong username as for a wrong password."""
        with self.hashing:
            found = hash_password(password, bytes.fromhex(login['salt']))
        same_password = hmac.compare_digest(found, bytes.fromhex(login['hash']))
        same_username = hmac.compare_digest(username.encode(), login['username'].encode())
        return same_password and same_username


class Tries:
    """Counts the wrong sign-ins of the last WINDOW_S.

    A try counts as wrong from its start, so that many at the same time do not get past
    the limit; right() takes it back.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.wrong = []   # (when, device, workplace); a refused try is not added, so it stays short

    def start(self, device, workplace):
        """(the try, 0), or (None, seconds to wait) when there were too many."""
        with self.lock:
            now = self.clock()
            self.wrong = [t for t in self.wrong if now - t[0] < WINDOW_S]
            for tries, limit in (([t for t in self.wrong if t[1] == device], DEVICE_TRIES),
                                 ([t for t in self.wrong if t[2] == workplace], WORKPLACE_TRIES)):
                if len(tries) >= limit:
                    return None, int(tries[-limit][0] + WINDOW_S - now) + 1
            this = (now, device, workplace, object())
            self.wrong.append(this)
            return this, 0

    def right(self, this):
        with self.lock:
            if this in self.wrong:
                self.wrong.remove(this)


class Sessions:
    """Who is signed in. Only in memory: a restart of the bridge signs everybody out."""

    def __init__(self, logins, hours, clock=time.monotonic):
        self.logins = logins
        self.seconds = hours * 3600
        self.clock = clock
        self.lock = threading.Lock()
        self.open = {}   # hash of the cookie -> (workplace, end, the login it was made with)

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def start(self, workplace, login):
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            self.open = {k: s for k, s in self.open.items() if s[1] > now}
            same = [k for k, s in self.open.items() if s[0] == workplace]
            for k in same[:max(0, len(same) + 1 - MAX_SESSIONS)]:
                del self.open[k]
            self.open[self.key(token)] = (workplace, now + self.seconds, login)
        return token

    def valid(self, workplace, token):
        with self.lock:
            session = self.open.get(self.key(token))
        return (session is not None and session[0] == workplace and self.clock() < session[1]
                and session[2] == self.logins.get(workplace))   # a new login ends the old sessions

    def end(self, token):
        with self.lock:
            self.open.pop(self.key(token), None)


class Refused(Exception):
    """An answer other than 200: (status, text for the person, more headers)."""

    def __init__(self, status, text, headers=None):
        super().__init__(status, text)
        self.status, self.text, self.headers = status, text, headers or {}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'lights'
    sys_version = ''

    def log_message(self, format, *args):
        log.debug('%s ' + format, self.client_address[0], *args)

    def do_GET(self):
        self.answer(self.get)

    def do_POST(self):
        self.answer(self.post)

    def answer(self, handle):
        try:
            handle()
        except Refused as e:
            self.reply(e.status, {'error': e.text}, e.headers)
        except concurrent.futures.TimeoutError:   # before OSError: it is one since Python 3.11
            self.reply(504, {'error': 'The lights took too long to answer.'})
        except OSError:
            raise   # the phone is gone
        except Exception:
            log.exception('error in the web UI')
            self.reply(500, {'error': 'Something went wrong in the lights program.'})

    def reply(self, status, body, headers=None, kind='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {**HEADERS, 'Content-Type': kind, 'Content-Length': len(data), **(headers or {})}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(data)

    def file(self, name, kind):
        self.reply(200, self.server.files[name], kind=kind)

    def place(self):
        """The workplace in the address, and the rest of the path."""
        self.url = urlsplit(self.path)
        parts = self.url.path.split('/')
        if parts[:2] != ['', 'w'] or len(parts) < 3 or parts[2] not in self.server.workplaces:
            raise Refused(404, 'There is no such page.')
        return parts[2], [] if parts[3:] == [''] else parts[3:]

    def get(self):
        path = urlsplit(self.path).path
        if path in FILES:
            return self.file(*FILES[path])
        workplace, rest = self.place()
        if not rest:
            return self.file(*PAGE)
        if rest != ['lights']:
            raise Refused(404, 'There is no such page.')
        self.must_be_signed_in(workplace)
        self.reply(200, self.state(workplace, ask=self.url.query == 'ask=1'))

    def post(self):
        workplace, rest = self.place()
        if rest == ['login']:
            return self.login(workplace, self.body())
        if rest == ['logout']:
            self.body()
            self.server.sessions.end(self.token())
            return self.reply(200, {}, self.cookie(workplace, '', 0))
        if len(rest) != 2 or rest[0] != 'lights':
            raise Refused(404, 'There is no such page.')
        self.must_be_signed_in(workplace)
        names = {str(load): (name, load) for name, load in self.server.workplaces[workplace]}
        if rest[1] not in names:
            raise Refused(403, 'This light does not belong to this workplace.')
        self.change(workplace, *names[rest[1]], self.body())

    def body(self):
        """The JSON of a request that came from our own page."""
        origin = self.headers.get('Origin')
        if origin is not None and urlsplit(origin).netloc != self.headers.get('Host'):
            raise Refused(403, 'This request came from another page.')
        if self.headers.get_content_type() != 'application/json':
            raise Refused(415, 'JSON expected.')
        length = self.headers.get('Content-Length', '')
        if not re.fullmatch(r'[0-9]{1,9}', length):
            raise Refused(411, 'The length is missing.')
        if int(length) > MAX_BODY:
            raise Refused(413, 'This is too long.')
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise Refused(400, 'JSON expected.')
        return body

    def token(self):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', '')).get(COOKIE)
        except CookieError:
            return ''
        return cookie.value if cookie else ''

    def cookie(self, workplace, token, seconds):
        secure = '; Secure' if self.server.tls else ''
        return {'Set-Cookie': f'{COOKIE}={token}; Path=/w/{workplace}; Max-Age={seconds}; '
                              f'HttpOnly; SameSite=Strict{secure}'}

    def must_be_signed_in(self, workplace):
        if not self.server.sessions.valid(workplace, self.token()):
            raise Refused(401, 'Please sign in.')

    def login(self, workplace, body):
        server, device = self.server, self.client_address[0]
        username, password = body.get('username'), body.get('password')
        if not isinstance(username, str) or not isinstance(password, str):
            raise Refused(400, 'Username and password expected.')
        try:
            username.encode(), password.encode()
        except UnicodeEncodeError:   # half a character, as "\ud800" in JSON
            raise Refused(400, 'Username and password expected.') from None
        login = server.logins.get(workplace)
        if login is None:
            raise Refused(503, 'This workplace has no login yet.')
        this, wait = server.tries.start(device, workplace)
        if this is None:
            log.warning('sign-in to %s from %s: refused, too many wrong ones', workplace, device)
            raise Refused(429, f'Too many wrong tries. Try again in {(wait + 59) // 60} min.', {'Retry-After': wait})
        if not server.logins.right(login, username.strip(), password):
            log.warning('sign-in to %s from %s: wrong username or password', workplace, device)
            raise Refused(401, 'Wrong username or password.')
        server.tries.right(this)
        server.sessions.end(self.token())
        log.info('sign-in to %s from %s', workplace, device)
        self.reply(200, {}, self.cookie(workplace, server.sessions.start(workplace, login), server.sessions.seconds))

    def on_loop(self, coro):
        """Run it on the HomeKit event loop, where the lights are, and wait for it."""
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self.server.loop)
        except RuntimeError:
            coro.close()
            raise Refused(503, 'The lights program is stopping.') from None
        try:
            return future.result(CHANGE_S)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise
        except concurrent.futures.CancelledError:
            raise Refused(503, 'The lights program is stopping.') from None

    def state(self, workplace, ask=False):
        levels = self.on_loop(self.server.lights.levels(ask))
        return {'answering': levels is not None,
                'lights': [{'load': load, 'name': name, 'level': levels[load] if levels else None}
                           for name, load in self.server.workplaces[workplace]]}

    def change(self, workplace, name, load, body):
        if len(body) == 1 and isinstance(body.get('on'), bool):
            values = {'On': body['on']}
        elif len(body) == 1 and type(body.get('level')) is int and 0 <= body['level'] <= 100:
            values = {'Brightness': body['level']}
        else:
            raise Refused(400, '{"on": true or false} or {"level": 0 to 100} expected.')
        wrong = self.on_loop(self.server.lights.change(
            load, values, f'web UI, {workplace}, {self.client_address[0]}'))
        answer = self.state(workplace)
        if wrong:
            answer['error'] = {
                'lost': f'{name}: the lights do not answer, so the change probably did not arrive.',
                'replaced': f'{name}: a newer change came first.',
                'not done': f'{name} did not change.'}[wrong]
        self.reply({None: 200, 'replaced': 409}.get(wrong, 502), answer)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, settings, lights, loop, tls):
        self.lights, self.loop, self.tls = lights, loop, tls
        self.workplaces = settings['workplaces']
        self.logins = Logins(settings['logins_file'])
        self.tries = Tries()
        self.sessions = Sessions(self.logins, settings['hours'])
        self.files = {}
        for name, _ in (PAGE, *FILES.values()):
            with open(os.path.join(WEB, name), 'rb') as f:
                self.files[name] = f.read()
        self.places = threading.BoundedSemaphore(MAX_CONNECTIONS)
        # Without encryption the password could be read on the WiFi: stay on this computer.
        super().__init__(('0.0.0.0' if tls else '127.0.0.1', settings['port']), Handler)

    def server_bind(self):
        # HTTPServer looks up the name of the address here, which can take seconds.
        http.server.socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self.places.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.places.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.places.release()

    def finish_request(self, request, client_address):
        request.settimeout(SOCKET_S)
        if self.tls:   # here, in the thread of this connection: a slow phone holds up nobody
            with self.tls.wrap_socket(request, server_side=True) as encrypted:
                super().finish_request(encrypted, client_address)
        else:
            super().finish_request(request, client_address)

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        log.log(logging.DEBUG if isinstance(error, OSError) else logging.ERROR,
                'connection from %s: %r', client_address[0], error)


def start(settings, lights, loop):
    """Start the web UI in its own threads. None when it is off or cannot start: the Home
    app bridge goes on without it."""
    if settings is None:
        return None
    try:
        tls = None
        if settings['cert']:
            tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            tls.load_cert_chain(settings['cert'], settings['key'])
        server = Server(settings, lights, loop, tls)
    except (OSError, ValueError) as e:
        log.error('the web UI is NOT running, the Home app bridge is: port %d, WebCert %s, WebKey %s: %s',
                  settings['port'], settings['cert'], settings['key'], e)
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info('web UI on port %d, %s', settings['port'],
             'encrypted (HTTPS)' if tls else 'only on this computer, because WebCert and WebKey are not set')
    known = server.logins.all()
    for workplace in settings['workplaces']:
        if workplace not in known:
            log.warning('workplace %s has no login yet, so nobody can use it: see --set-login', workplace)
    return server


def set_login(settings, workplace):
    """Ask for a workplace's username and password. Only a hash of the password is kept."""
    if settings is None or workplace not in settings['workplaces']:
        print(f'config.yaml has no workplace {workplace!r}: it needs WebPort: and a line  '
              f'Workplace.{workplace}: <lights>', file=sys.stderr)
        return 2
    try:
        username = input(f'Username for {workplace}: ').strip()
        password = getpass.getpass(f'Password (at least {MIN_PASSWORD} characters): ')
        again = getpass.getpass('The same password again: ')
    except (EOFError, KeyboardInterrupt):
        print('\nnothing changed', file=sys.stderr)
        return 1
    wrong = ('the username is empty' if not username else
             f'the password is shorter than {MIN_PASSWORD} characters' if len(password) < MIN_PASSWORD else
             'the passwords are not the same' if password != again else None)
    if wrong:
        print(f'nothing changed: {wrong}', file=sys.stderr)
        return 1
    try:
        Logins(settings['logins_file']).set(workplace, username, password)
    except (OSError, ValueError) as e:
        print(f'nothing changed, could not write {settings["logins_file"]}: {e}', file=sys.stderr)
        return 1
    print(f'The login for {workplace} is set. Whoever was signed in there has to sign in again.')
    return 0
