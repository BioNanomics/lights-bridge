"""HomeKit bridge for the Wattstopper LMDI-100 lights, so the Apple Home app
drives them without Node-RED.

One process on the Pi presents itself to the Home app as a bridge with one
dimmable light per DLM load. Switching or dimming a light in the Home app
writes an LMDI-100 command into a serial port. With remote-serial-pico-v2 that is
the virtual port of the lights Pico, which carries it to the LMDI-100 over RS-232.

Unlike the blinds' MNI card, the LMDI-100 talks back (Wattstopper "LMDI-100
Interface Host Commands", No. 25355 rev. 1):

    LOAD <load> <level>\r     set a load, level 0-100 (0 = off); Raj's flow
                              sent exactly this, with 100 for on
    GETLOAD 1&2&3\r           ask for levels; one  R:GETLOAD <load> <level>
                              per load, 255 when the load cannot be read
    STATUS LOAD\r             subscribe: from then on  S:LOAD <load> <level>
                              whenever a level changes, a wall switch too
    S:ONLINE                  sent by the LMDI-100 when it powers up

So the bridge keeps the port open and reads it: it subscribes to load status,
asks for every level when it connects (and every PollSeconds, to notice a
lost Pico and in case a status message is lost), and shows in the Home app the
level the LMDI-100 reports, not just the one last sent. "R:LOAD" is only an acknowledgement
(the manual says so), so it is not taken as the level.

It is not proof either: a LOAD sent while the LMDI-100 is still reporting its levels
after a GETLOAD was acknowledged and had no effect. So the bridge waits for the end of
that report, and calls a change done only when the LMDI-100 reports the new level.

The acknowledgement does show that a command arrived. While the Pico is offline
its port stays open and swallows what is written, so a command without an
answer counts as lost: the Home app gets an error, and the bridge keeps asking
until the LMDI-100 answers again. Until then it refuses changes at once.

An open Home app shows "No Response", and stops showing it, only after it has read
the lights itself. So when the Pico is lost, and when it is back, the bridge closes
the Home apps' connections: they connect again and read. When it is back, the bridge
also leaves the network for a moment and announces itself again, as at a restart.

Configuration lives in config.yaml (flat `key: value`, read by bridge_config):

    Port: /opt/remote-serial-pico/ports/Lights_pico   # the serial port
    Light.Kitchen: 1                    # one line per light: Home app name: DLM load (1-64)
    HomeKitPort: 51827                  # optional
    StateFile: /var/lib/lights-bridge/lights-bridge.state   # optional
    PollSeconds: 30                     # optional, 0: only ask when connecting
    WebPort: 8443                       # optional: the web UI, see web_ui.py

Run:  python lights_bridge.py --config config.yaml
The first start prints the setup code to type into the Home app.
"""
import argparse
import asyncio
import json
import logging
import os
import re
import select
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge_config  # noqa: E402
import web_ui  # noqa: E402

log = logging.getLogger('lights_bridge')

# Gap between two commands on the serial line.
COMMAND_GAP_S = 0.1

# How long to wait before opening the port again after it went away.
REOPEN_S = 2.0

# How long the LMDI-100 gets to answer a command (it takes well under a second;
# the Home app itself gives up after about 10), and how often to ask again
# while it does not answer.
REPLY_S = 3.0
RETRY_S = 10.0

# After GETLOAD the LMDI-100 also reports each load with an S:LOAD line, within about a
# second. A LOAD waits for the end of that, REPORT_S at most. The new level is reported
# within about a second too: without it after CONFIRM_S (or SAME_S if the light had that
# level already, when there may be nothing to report) the bridge asks for the level.
REPORT_S = 1.5
CONFIRM_S = 1.5
SAME_S = 0.3

# The poll calls the Pico lost after this many missed answers in a row, asking again
# MISS_RETRY_S after each, so that a short break in the WiFi is not an outage. With a
# poll every 30 s an open Home app hears of it after 50 s at most.
MISSES = 3
MISS_RETRY_S = 5.0

# When the Pico is back, the bridge leaves the network for AWAY_S. Apple devices notice
# only a break of more than a second (measured on a Mac: 0.5 s is not seen, 1.5 s is).
# If an app has not read the lights RETURN_S later, again, ANNOUNCES times in all.
AWAY_S = 2.0
RETURN_S = 20.0
ANNOUNCES = 4

# When the Home app reads a light and the LMDI-100 has been silent for this long,
# ask it before answering, so that an offline Pico is not hidden until the next poll.
FRESH_S = 10.0

# HomeKit accessory id of load N is AID_BASE + N (ids 1 and 7 are reserved).
AID_BASE = 100

DEFAULT_STATE_FILE = '/var/lib/lights-bridge/lights-bridge.state'

# The level the LMDI-100 reports for a load it cannot read.
UNKNOWN_LEVEL = 255

# R:GETLOAD 3 100  /  S:LOAD 3 100  (the manual shows "R: " with a space too)
LEVEL_LINE = re.compile(r'^(?:R:\s*GETLOAD|S:\s*LOAD)\s+(\d+)\s+(\d+)\s*$', re.IGNORECASE)
ONLINE_LINE = re.compile(r'^S:\s*ONLINE\s*$', re.IGNORECASE)


def load_number(value):
    """Normalize a DLM load id (1-64)."""
    text = str(value).strip()
    if not text.isdigit() or not 1 <= int(text) <= 64:
        raise ValueError(f'load must be 1-64, got {value!r}')
    return int(text)


def level_value(value):
    level = int(value)
    if not 0 <= level <= 100:
        raise ValueError(f'level must be 0-100, got {value!r}')
    return level


def wanted_level(values, last):
    """The level that one change from the Home app asks for.

    values has 'On', 'Brightness' or both; last is the level that On alone goes back to.
    HomeKit allows 1 and 0 for true and false. Anything else is a ValueError: a change
    that is not understood must not look done.
    """
    on = level = None
    if 'On' in values:
        on = values['On']
        if not isinstance(on, (bool, int, float)) or on not in (0, 1):
            raise ValueError(f'On must be true or false, got {on!r}')
    if 'Brightness' in values:
        level = values['Brightness']
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            raise ValueError(f'Brightness must be a number, got {level!r}')
        level = level_value(level)
    if on is None and level is None:
        raise ValueError('neither On nor Brightness')
    if on is not None and not on:
        return 0
    return last if level is None else level


def set_command(load, level):
    """The LMDI-100 command that sets one load to a level (0 = off)."""
    return f'LOAD {load_number(load)} {level_value(level)}\r'.encode('ascii')


def get_command(loads):
    """The LMDI-100 command that asks for the level of every load listed."""
    return f'GETLOAD {"&".join(str(load_number(n)) for n in loads)}\r'.encode('ascii')


SUBSCRIBE = b'STATUS LOAD\r'


def parse_line(line):
    """What one line from the LMDI-100 says.

    ('level', load, level) for a GETLOAD answer or a load status message,
    ('online',) when the LMDI-100 has just powered up, None for anything else.
    """
    text = line.strip()
    m = LEVEL_LINE.match(text)
    if m:
        return ('level', int(m.group(1)), int(m.group(2)))
    if ONLINE_LINE.match(text):
        return ('online',)
    return None


def whole_number(cfg, key, default, low, high):
    value = cfg.get(key, default)
    if isinstance(value, bool) or not str(value).isdigit() or not low <= int(value) <= high:
        raise ValueError(f'{key}: must be a whole number from {low} to {high}, got {value!r}')
    return int(value)


def bridge_settings(cfg):
    """Pull the bridge's settings out of a parsed config.yaml.

    Raises ValueError with a message meant for the person editing the file.
    """
    port = cfg.get('Port')
    if not port:
        raise ValueError('config.yaml has no Port: (the serial port the lights hang off)')
    lights = []
    seen = set()
    for key, value in cfg.items():
        if not key.startswith('Light.'):
            continue
        name = key[len('Light.'):].strip()
        if not name:
            raise ValueError(f'{key}: needs a name after "Light."')
        try:
            load = load_number(value)
        except ValueError as e:
            raise ValueError(f'{key}: {e}') from None
        if load in seen:
            raise ValueError(f'{key}: load {load} is listed twice')
        seen.add(load)
        lights.append((name, load))
    if not lights:
        raise ValueError('config.yaml lists no lights: add lines like  Light.Kitchen: 1')
    state_file = str(cfg.get('StateFile') or DEFAULT_STATE_FILE)
    return {
        'port': str(port),
        'lights': lights,
        'hap_port': whole_number(cfg, 'HomeKitPort', 51827, 1, 65535),
        'state_file': state_file,
        'poll_s': whole_number(cfg, 'PollSeconds', 30, 0, 86400),
        'web': web_settings(cfg, lights, os.path.dirname(state_file)),
    }


def web_settings(cfg, lights, state_dir):
    """The settings of the web UI, or None without WebPort."""
    workplaces = {}
    by_name = dict(lights)
    for key, value in cfg.items():
        if not key.startswith('Workplace.'):
            continue
        workplace = key[len('Workplace.'):].strip()
        if not web_ui.WORKPLACE.fullmatch(workplace):
            raise ValueError(f'{key}: a workplace name has only a-z, 0-9 and "-", 40 at most')
        names = [name.strip() for name in str(value).split(',')]
        for name in names:
            if name not in by_name:
                raise ValueError(f'{key}: there is no light {name!r}; the lights are {", ".join(by_name)}')
        if len(set(names)) < len(names):
            raise ValueError(f'{key}: a light is listed twice')
        workplaces[workplace] = [(name, by_name[name]) for name in names]
    if 'WebPort' not in cfg:
        return None
    port = whole_number(cfg, 'WebPort', None, 1024, 65535)
    if port == whole_number(cfg, 'HomeKitPort', 51827, 1, 65535):
        raise ValueError('WebPort: is the same as HomeKitPort')
    if not workplaces:
        raise ValueError('WebPort: needs a workplace: add a line like  Workplace.desk-1: Kitchen')
    cert, key = cfg.get('WebCert'), cfg.get('WebKey')
    if bool(cert) != bool(key):
        raise ValueError('WebCert and WebKey: set both, or neither')
    return {
        'port': port,
        'cert': str(cert) if cert else None,
        'key': str(key) if key else None,
        'hours': whole_number(cfg, 'WebSignInHours', 12, 1, 720),
        'workplaces': workplaces,
        'logins_file': os.path.join(state_dir, 'web-logins.json'),
    }


class NoAnswer(OSError):
    """A command was written, but the LMDI-100 did not answer it."""


class NotDone(Exception):
    """The LMDI-100 answers, but the light did not do what was asked."""


class Replaced(NotDone):
    """The change was given up for a newer one."""


class LmdiLine:
    """The board's port, held open both ways.

    send() writes one command, spaced from the last. run() reads what the
    LMDI-100 sends and hands each line to on_line; it opens the port again
    whenever it goes away or the symlink moves to a new pty (PtyServer
    restarted), and calls on_connect after every open.

    request() is send() that also waits for the answer. `answering` says whether
    the LMDI-100 can be reached, as far as the last command showed; on_change is
    called when it was lost, and when it is heard again.
    """

    def __init__(self, path, on_line=lambda line: None, on_connect=lambda: None,
                 gap_s=COMMAND_GAP_S, reopen_s=REOPEN_S, opener=None):
        self.path = path
        self.on_line = on_line
        self.on_connect = on_connect
        self.gap_s = gap_s
        self.reopen_s = reopen_s
        self.opener = opener or (lambda p: os.open(p, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
        self.lock = threading.RLock()
        self.fd = None
        self.target = None
        self.last = 0.0
        self.answering = True
        self.losses = 0              # how often the LMDI-100 stopped answering
        self.heard_at = float('-inf')
        self.on_change = lambda: None
        self.waiting = []            # (start of the answer, Event) per request
        self.waiting_lock = threading.Lock()
        self.changing = threading.Lock()        # one change at a time, until it is confirmed
        self.levels = {}             # load -> the level the LMDI-100 reported last
        self.reporting = set()       # loads whose S:LOAD after a GETLOAD is still to come
        self.report_end = 0.0        # not waited for after this
        self.told = threading.Condition(self.lock)   # a level was reported

    def _open(self):
        with self.lock:
            if self.fd is None:
                self.target = os.path.realpath(self.path)
                self.fd = self.opener(self.path)   # OSError when the board is not connected
                self.reporting.clear()
            return self.fd

    def close(self):
        with self.lock:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None

    def send(self, data, still_wanted=None):
        """Write one command. A LOAD waits for the end of a level report first.

        still_wanted is called just before writing, and may raise to give up.
        """
        with self.lock:
            if data.startswith(b'LOAD'):
                self.told.wait_for(lambda: not self.reporting, self.report_end - time.monotonic())
            wait = self.last + self.gap_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            fd = self._open()
            if still_wanted:
                still_wanted()
            if data.startswith(b'GETLOAD'):
                self.reporting = {int(n) for n in re.findall(rb'\d+', data)}
                self.report_end = time.monotonic() + REPORT_S
            try:
                os.write(fd, data)
            except OSError:
                self.close()
                raise
            self.last = time.monotonic()

    def request(self, data, answer, one_miss_is_lost=True, still_wanted=None):
        """Send a command and wait for the line that starts with `answer`.

        Raises OSError when the port cannot be written, or NoAnswer. Either means that
        the LMDI-100 is lost, unless one_miss_is_lost is False: then NoAnswer does not.
        """
        waiter = (answer.upper().split(), threading.Event())
        with self.waiting_lock:
            self.waiting.append(waiter)
        try:
            self.send(data, still_wanted)
            if not waiter[1].wait(REPLY_S):
                raise NoAnswer(f'no answer to {data.decode("ascii").strip()!r}; is the Pico connected?')
        except OSError as e:
            if one_miss_is_lost or not isinstance(e, NoAnswer):
                self.lost()
            raise
        finally:
            with self.waiting_lock:
                if waiter in self.waiting:
                    self.waiting.remove(waiter)

    def change(self, load, level, cancelled=lambda: False, replaced=lambda: False):
        """Set a load to a level, and return when the LMDI-100 reports that level.

        A change that was acknowledged but had no effect is sent once more, unless it was
        cancelled, replaced by a newer one, or the light was changed by someone else.
        Raises NotDone if the light does not follow, OSError if the LMDI-100 is lost.
        """
        with self.changing:
            if not self.answering:
                # Waiting for each change in turn would hold up the Home app: it gets
                # its answers one after another, and a dragged slider sends many.
                raise NoAnswer('not sent, no answer to the last command; is the Pico connected?')
            before = self.levels.get(load)

            def first():
                if cancelled():
                    raise Replaced('not sent, it was given up')

            def again():
                if cancelled() or replaced():
                    raise Replaced('acknowledged without effect, and a newer change came')
                now = self.levels.get(load)
                if now != before and before is not None:
                    raise NotDone(f'the light went to {now} instead')

            for still_wanted in (first, again):
                self.request(set_command(load, level), f'R: LOAD {load} {level}', still_wanted=still_wanted)
                with self.lock:
                    if before != level and self.told.wait_for(lambda: self.levels.get(load) == level, CONFIRM_S):
                        return
                if before == level:
                    time.sleep(SAME_S)
                if replaced() or cancelled():
                    again()
                self.request(get_command([load]), f'R: GETLOAD {load}')
                if self.levels.get(load) == level:
                    return
                again()
                log.info('load %d was set to %d and acknowledged, but is at %s', load, level, self.levels.get(load))
            raise NotDone(f'acknowledged twice, but the light is still at {self.levels.get(load)}')

    def lost(self):
        if self.answering:
            self.answering = False
            self.losses += 1
            self.on_change()

    def _heard(self, text):
        self.heard_at = time.monotonic()
        said = parse_line(text)
        if said and said[0] == 'level':
            with self.lock:
                self.levels[said[1]] = said[2]
                if text.upper().startswith('R') and said[2] != UNKNOWN_LEVEL:
                    # Its S:LOAD comes after this. One before was about an earlier LOAD.
                    self.reporting.add(said[1])
                else:
                    self.reporting.discard(said[1])
                self.told.notify_all()
        words = re.sub(r'^\s*R:\s*', 'R: ', text.upper()).split()
        if words[:1] == ['R:']:
            with self.waiting_lock:
                for waiter in self.waiting:
                    if words[:len(waiter[0])] == waiter[0]:
                        self.waiting.remove(waiter)
                        waiter[1].set()
                        break
        if not self.answering:
            if words[:1] == ['R:']:
                self.answering = True
            if words[:2] not in (['R:', 'GETLOAD'], ['R:', 'STATUS']):
                self.on_change()   # heard before it was asked: ask now

    def _moved(self):
        return os.path.realpath(self.path) != self.target

    def run(self, stop, poll_s=1.0):
        buf = b''
        while not stop.is_set():
            if self.fd is None:
                try:
                    self._open()
                    buf = b''
                    self.on_connect()
                except OSError as e:
                    log.debug('port %s not ready: %s', self.path, e)
                    self.close()
                    self.lost()
                    stop.wait(self.reopen_s)
                    continue
            fd = self.fd
            try:
                ready = select.select([fd], [], [], poll_s)[0]
                data = os.read(fd, 4096) if ready else None
            except (OSError, ValueError, TypeError) as e:
                # EIO once PtyServer closes the other end; ValueError/TypeError
                # if send() closed the fd under us.
                log.info('port %s went away (%s); opening it again', self.path, e)
                self.close()
                stop.wait(self.reopen_s)
                continue
            if data is None:
                if self._moved():
                    log.info('port %s now points to a new pty; opening it again', self.path)
                    self.close()
                continue
            if data == b'':
                self.close()
                stop.wait(self.reopen_s)
                continue
            buf += data
            *lines, buf = re.split(rb'[\r\n\x00]', buf)
            for raw in lines:
                if raw.strip():
                    text = raw.decode('ascii', 'replace')
                    self._heard(text)
                    self.on_line(text)
            if len(buf) > 4096:   # no line end in sight: not the LMDI-100 talking
                buf = b''


class Brightness:
    """The brightness each light had when it went off, kept across restarts.

    The LMDI-100 reports 0 for a light that is off, so it cannot tell.
    """

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.levels = {k: v for k, v in json.load(f).items()
                               if type(v) is int and 1 <= v <= 100}
        except (OSError, ValueError, AttributeError):
            self.levels = {}

    def get(self, load):
        return self.levels.get(str(load), 100)

    def set(self, load, level):
        if self.levels.get(str(load)) == level:
            return
        self.levels[str(load)] = level
        tmp = self.path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(self.levels, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning('could not save the brightness of the lights to %s: %s', self.path, e)


def build_driver(settings, line, apps=None):
    """Make the HAP-python driver with one bridge and a light per load."""
    from pyhap.accessory import Accessory, Bridge
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.const import CATEGORY_LIGHTBULB, HAP_SERVER_STATUS
    from pyhap.delegates import CharacteristicDelegate, ServiceDelegate
    from pyhap.errors import HapStatusError

    apps = apps or HomeApps()
    saved = Brightness(os.path.join(os.path.dirname(settings['state_file']), 'lights-brightness.json'))

    class Reads(CharacteristicDelegate):
        """The Home app's reads."""

        def __init__(self):
            self.asking = None

        async def on_get(self, context):
            await self.refresh()
            apps.read(context.client_addr, context.characteristic.broker, line.answering)
            if not line.answering:
                raise HapStatusError(HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE)
            return context.characteristic.get_value()

        async def refresh(self):
            """Ask for the levels if the LMDI-100 has been silent for a while."""
            if line.answering and (self.asking or time.monotonic() - line.heard_at > FRESH_S):
                # One question for all the values of all the lights that are being read.
                if not self.asking:
                    self.asking = asyncio.ensure_future(self.ask())
                await asyncio.shield(self.asking)

        async def ask(self):
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, line.request, get_command(load for _, load in settings['lights']), 'R: GETLOAD')
            except OSError:
                pass   # line.answering is False now, and Feedback logs it
            finally:
                self.asking = None

    reads = Reads()

    class Writes(ServiceDelegate):
        """The Home app's On and Brightness writes for one light, together."""

        def __init__(self, light):
            self.light = light

        async def on_set(self, values, context):
            by_name = {char.display_name: value for char, value in values.items()}
            try:
                await self.light.change(by_name, host_of(context.client_addr))
            except ValueError as e:
                raise HapStatusError(HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST) from e
            except (OSError, NotDone) as e:
                # The write is undone, and the Home app shows the light as not responding.
                raise HapStatusError(HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE) from e

    class Light(Accessory):
        category = CATEGORY_LIGHTBULB

        def __init__(self, driver, name, load):
            # The accessory id follows the load, so the Home app keeps each
            # light's room and settings when the list in config.yaml changes.
            super().__init__(driver, name, aid=AID_BASE + load)
            self.load = load
            self.dim = saved.get(load)   # the level On goes back to
            self.turn = asyncio.Lock()
            self.newest = 0              # the number of the change that came last
            self.set_info_service(manufacturer='Wattstopper (DLM)', model='LMDI-100 load',
                                  serial_number=f'load-{load}')
            svc = self.add_preload_service('Lightbulb', chars=['Brightness'])
            self.on = svc.configure_char('On')
            self.brightness = svc.configure_char('Brightness')
            self.on.set_value(False, should_notify=False)
            self.brightness.set_value(self.dim, should_notify=False)
            svc.delegate = Writes(self)
            self.on.delegate = self.brightness.delegate = reads

        @property
        def available(self):
            """False makes the Home app show "No Response" when it reads the light."""
            return line.answering

        async def change(self, values, who):
            """Set the light, for the Home app and the web UI alike, and return when it is done.

            values has 'On', 'Brightness' or both. Raises ValueError for a change that is not
            understood, OSError if the LMDI-100 is lost, NotDone if the light did not follow.
            """
            change = '%s set %s (load %d) to %s' % (
                who, self.display_name, self.load,
                ', '.join(f'{name}={value!r}' for name, value in values.items()))
            self.newest += 1
            number, cancelled = self.newest, threading.Event()
            try:
                # One at a time, in the order they came: On goes back to the brightness
                # that the change before it set.
                async with self.turn:
                    level = wanted_level(values, self.dim)
                    await asyncio.get_running_loop().run_in_executor(
                        None, line.change, self.load, level, cancelled.is_set, lambda: self.newest != number)
                    if level > 0:
                        self.dim = level
            except ValueError as e:
                log.error('%s: refused, not sent: %s', change, e)
                raise
            except OSError as e:
                log.error('%s: error, could not reach the LMDI-100 at %s: %s', change, line.path, e)
                raise
            except NotDone as e:
                log.error('%s: error, not done: %s', change, e)
                if not isinstance(e, Replaced) and 0 <= line.levels.get(self.load, UNKNOWN_LEVEL) <= 100:
                    asyncio.get_running_loop().call_soon(self.show, line.levels[self.load])
                raise
            except asyncio.CancelledError:
                cancelled.set()   # the thread may still be at it: do not let it send later
                log.error('%s: error, it took too long or the app hung up', change)
                raise
            log.info('%s: sent level %d, done', change, level)
            asyncio.get_running_loop().call_soon(self.show, level)

        def show(self, level):
            """Show a level in the Home app: off keeps the brightness to come back to."""
            if level > 0:
                self.dim = level
                if self.brightness.get_value() != level:
                    self.brightness.set_value(level)
            else:
                saved.set(self.load, self.dim)
            if self.on.get_value() != (level > 0):
                self.on.set_value(level > 0)

    class Driver(AccessoryDriver):
        def _set_characteristics_for_controller(self, chars_query, client_addr, *args, **kwargs):
            """HAP-python leaves out a change to a light that does not exist, so an app that
            still shows a removed light was told it was done. Answer that with an error.
            """
            changes = [c for c in chars_query['characteristics'] if 'value' in c]
            unknown = [c for c in changes if not self.has(c['aid'], c['iid'])]
            answer = super()._set_characteristics_for_controller(chars_query, client_addr, *args, **kwargs)
            if not unknown:
                return answer
            for c in unknown:
                log.error('%s set %s.%s to %r: refused, not sent: there is no such light',
                          host_of(client_addr), c['aid'], c['iid'], c['value'])
            return self.with_unknown(answer, changes, unknown)

        def has(self, aid, iid):
            accessory = self.accessory if aid == self.accessory.aid else self.accessory.accessories.get(aid)
            return accessory is not None and accessory.get_characteristic(aid, iid) is not None

        async def with_unknown(self, answer, changes, unknown):
            answer = await answer   # None: all the others were done
            others = answer['characteristics'] if answer else [
                {'aid': c['aid'], 'iid': c['iid'], 'status': HAP_SERVER_STATUS.SUCCESS}
                for c in changes if c not in unknown]
            return {'characteristics': others + [
                {'aid': c['aid'], 'iid': c['iid'], 'status': HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST}
                for c in unknown]}

    driver = Driver(port=settings['hap_port'], persist_file=settings['state_file'])
    driver.refresh = reads.refresh   # for the web UI
    apps.driver = driver
    bridge = Bridge(driver, 'Lights')
    bridge.set_info_service(manufacturer='BioNanomics', model='Lights bridge')
    lights = []
    for name, load in settings['lights']:
        light = Light(driver, name, load)
        bridge.add_accessory(light)
        lights.append(light)
    driver.add_accessory(bridge)
    return driver, lights


class WebLights:
    """What the web UI can do with the lights. Runs on the HomeKit event loop, and changes
    a light the same way as the Home app does, so the two take turns."""

    def __init__(self, line, lights, refresh):
        self.line = line
        self.by_load = {light.load: light for light in lights}
        self.refresh = refresh

    async def levels(self, ask=False):
        """{load: the level that the LMDI-100 reported last, None if not known}, or None
        while it does not answer. ask: ask it first if it has been silent for a while."""
        if ask:
            await self.refresh()
        if not self.line.answering:
            return None
        known = {load: self.line.levels.get(load, UNKNOWN_LEVEL) for load in self.by_load}
        return {load: level if level <= 100 else None for load, level in known.items()}

    async def change(self, load, values, who):
        """None when it is done, else what went wrong: 'lost', 'replaced' or 'not done'."""
        try:
            await self.by_load[load].change(values, who)
        except OSError:
            return 'lost'
        except Replaced:
            return 'replaced'
        except NotDone:
            return 'not done'
        return None


def host_of(client_addr):
    return client_addr[0] if client_addr else 'unknown'


class HomeApps:
    """The Home apps: logs their reads, and makes them read again when it matters.

    HomeKit cannot push "No Response", and pushing a level does not clear it: on
    2026-12-30 an open app received the levels and still showed it. Reading does both, and
    an app that is disconnected connects again and reads.

    When the Pico was lost that was enough. When it was back, the iPhone stayed away for
    minutes. At a restart it always found the bridge again, so the bridge does then what a
    restart does: it leaves the network and announces itself again. The config number stays
    the same, as at a restart: raising it would rewrite the pairing file for every outage.

    Everything here runs on the HomeKit event loop.
    """

    def __init__(self):
        self.driver = None    # build_driver sets it
        self.reads = {}       # (host, got levels) -> {light name: level}, not logged yet
        self.missing = set()  # hosts that were disconnected or got an error, and no levels since
        self.round = 0
        self.lock = asyncio.Lock()
        self.task = None      # keeps the running bring_back alive

    def read(self, client_addr, light, ok):
        """An app read a value of a light, and got it (ok) or an error."""
        host = host_of(client_addr)
        (self.missing.discard if ok else self.missing.add)(host)
        if (host, ok) not in self.reads:   # one line for all the values of all the lights
            self.reads[host, ok] = {}
            asyncio.get_running_loop().call_later(0.1, self.log_reads, host, ok)
        self.reads[host, ok][light.display_name] = light.brightness.get_value() if light.on.get_value() else 0

    def log_reads(self, host, ok):
        lights = self.reads.pop((host, ok))
        if ok:
            log.info('%s read the lights: %s', host, ', '.join(f'{name} {level}' for name, level in lights.items()))
        else:
            log.info('%s read the lights: error, No Response (%s)', host, ', '.join(lights))

    def disconnect(self, hosts=None):
        """Close the connections of these hosts (None: of all).

        One without encryption yet is left alone: it may be an iPhone pairing.
        """
        apps = [c for c in list(self.driver.http_server.connections.values())
                if c.hap_crypto and (hosts is None or c.peername[0] in hosts)]
        for connection in apps:
            self.missing.add(connection.peername[0])
            connection.close()
        log.info('closed %d Home app connection(s), so that they read the lights again: %s',
                 len(apps), ', '.join(sorted({c.peername[0] for c in apps})) or 'nobody was connected')

    def pico_lost(self):
        self.round += 1   # ends bring_back
        self.disconnect()

    def pico_back(self):
        self.round += 1
        self.task = asyncio.ensure_future(self.bring_back(self.round))

    async def bring_back(self, this_round):
        for n in range(1, ANNOUNCES + 1):
            await self.announce_again(None if n == 1 else set(self.missing))
            log.info('announced the bridge on the network again (%d of at most %d)', n, ANNOUNCES)
            await asyncio.sleep(RETURN_S)
            if self.round != this_round or self.driver.stop_event.is_set():
                return
            if not self.missing:
                return
        log.warning('did not come back to read the lights: %s', ', '.join(sorted(self.missing)))
        self.missing.clear()

    async def announce_again(self, hosts):
        driver = self.driver
        async with self.lock:
            if not driver.advertise or driver.advertiser is None:
                self.disconnect(hosts)
                return
            try:
                await (await driver.advertiser.async_unregister_service(driver.mdns_service_info))
                self.disconnect(hosts)
                await asyncio.sleep(AWAY_S)
            finally:
                # Whatever happened, do not stay invisible, unless the program is stopping.
                if not driver.stop_event.is_set():
                    await (await driver.advertiser.async_update_service(driver.mdns_service_info))


class Feedback:
    """Turns what the LMDI-100 says into what the Home app shows."""

    def __init__(self, settings, line, lights, call=lambda fn, *a: fn(*a), apps=None):
        self.loads = [load for _, load in settings['lights']]
        self.line = line
        self.by_load = {light.load: light for light in lights}
        self.call = call   # runs fn(*args) on the HomeKit event loop
        self.wake = threading.Event()   # set: ask_loop asks now
        self.apps = apps                # told when the Pico is lost and when it is back
        self.lost = False
        self.misses = 0                 # asks without an answer, in a row
        self.losses_seen = line.losses

    def ask(self, subscribe=True):
        """Ask for every level, and subscribe to load status. True: answered."""
        try:
            if subscribe:
                self.line.request(SUBSCRIBE, 'R: STATUS', one_miss_is_lost=False)
            self.line.request(get_command(self.loads), 'R: GETLOAD', one_miss_is_lost=False)
        except OSError as e:
            self.misses += 1
            if self.misses == MISSES:
                self.line.lost()   # before they read again
                if self.apps:
                    self.call(self.apps.pico_lost)
            if self.line.answering:
                log.info('missed answer %d of %d: %s', self.misses, MISSES, e)
            elif not self.lost:   # said once, not at every try
                log.warning('the lights cannot be reached, trying every %g s: %s', RETRY_S, e)
                self.lost = True
            return False
        self.misses = 0
        if self.lost:
            log.info('the lights can be reached again')
        self.lost = False
        if self.losses_seen != self.line.losses:
            # Some app was told "No Response", perhaps after one missed answer only.
            self.losses_seen = self.line.losses
            if self.apps:
                self.call(self.apps.pico_back)
        return True

    def ask_loop(self, poll_s, stop):
        """Ask when woken (the port opened, the LMDI-100 restarted, was lost or
        is back), every poll_s seconds (0: never), and while there is no answer
        every MISS_RETRY_S, then every RETRY_S. Runs in its own thread: the reader
        must stay free to read.
        """
        answered = False
        while True:
            woken = self.wake.wait((poll_s or None) if answered else
                                   MISS_RETRY_S if self.misses < MISSES else RETRY_S)
            if stop.is_set():
                return
            self.wake.clear()
            answered = self.ask(subscribe=woken or not answered)

    def on_line(self, text):
        said = parse_line(text)
        if said is None:
            log.debug('from the LMDI-100: %r', text)
            return
        if said[0] == 'online':
            log.info('the LMDI-100 has restarted; subscribing again')
            self.wake.set()
            return
        _, load, level = said
        light = self.by_load.get(load)
        if light is None:
            return
        if level == UNKNOWN_LEVEL:
            log.warning('light %s (load %d): the LMDI-100 cannot read its level', light.display_name, load)
            return
        if level > 100:
            log.warning('light %s (load %d): level %d out of range, ignored', light.display_name, load, level)
            return
        self.call(light.show, level)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    ap = argparse.ArgumentParser(description='HomeKit bridge for the lights')
    ap.add_argument('--config', default='/opt/lights-bridge/config.yaml')
    ap.add_argument('--check', action='store_true',
                    help='check the config, print the serial port it names, and exit')
    ap.add_argument('--set-login', metavar='WORKPLACE',
                    help='ask for the username and password of a workplace in the web UI, and exit')
    args = ap.parse_args(argv)
    try:
        settings = bridge_settings(bridge_config.load(args.config))
    except (OSError, ValueError) as e:
        log.error('%s', e)
        return 2
    if args.check:
        print(settings['port'])
        return 0
    if args.set_login:
        return web_ui.set_login(settings['web'], args.set_login)
    line = LmdiLine(settings['port'])
    apps = HomeApps()
    driver, lights = build_driver(settings, line, apps)
    feedback = Feedback(settings, line, lights,
                        call=lambda fn, *a: driver.loop.call_soon_threadsafe(fn, *a),
                        apps=apps)
    line.on_line = feedback.on_line
    line.on_connect = line.on_change = feedback.wake.set
    log.info('bridge for %d light(s) on %s, HomeKit port %d', len(settings['lights']),
             settings['port'], settings['hap_port'])
    if not driver.state.paired:
        log.info('not paired yet: in the Home app, Add Accessory -> More options -> Lights, '
                 'setup code %s', driver.state.pincode.decode())
    stop = threading.Event()
    threading.Thread(target=line.run, args=(stop,), daemon=True).start()
    threading.Thread(target=feedback.ask_loop, args=(settings['poll_s'], stop), daemon=True).start()
    web = web_ui.start(settings['web'], WebLights(line, lights, driver.refresh), driver.loop)
    signal.signal(signal.SIGTERM, driver.signal_handler)
    driver.start()
    stop.set()
    feedback.wake.set()
    line.close()
    if web:
        web.shutdown()
        web.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
