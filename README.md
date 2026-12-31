# lights-bridge

Control Wattstopper DLM lights from the Apple Home app on an iPhone. This program runs on
a Raspberry Pi and appears in the Home app as **Lights**, with one tile per light.
A change made at the wall shows in the Home app too. It can also serve a [web page](#web-ui)
that controls the lights of one workplace.

This repository is only the lights program. Carrying its commands over WiFi to the
lights controller is the job of `remote-serial-pico-v2`, which you install first.

```
iPhone ──WiFi──> lights-bridge ──> serial port ──> remote-serial-pico-v2 ──WiFi──> Pico W ──> LMDI-100 ──DLM──> lights
                 └──────────── on the Raspberry Pi ───────────┘
```

## The repositories

| Repository | What it does |
| --- | --- |
| [remote-serial-pico-v2](https://github.com/BioNanomics/remote-serial-pico-v2) | Connects the Pi to the LMDI-100 over WiFi. **Set it up first** |
| **lights-bridge** (this one) | Shows the lights in the Home app |
| [blinds-bridge](https://github.com/BioNanomics/blinds-bridge) | The same for MechoNet blinds. Optional; it can run on the same Pi |

<details>
<summary>Words used here</summary>

- **Raspberry Pi (the Pi):** the small computer this program runs on.
- **Pico W:** a small WiFi board wired to the LMDI-100.
- **Load:** one light, or group of lights, that DLM switches together. Each has an id from 1 to 64.
- **LMDI-100:** the Wattstopper box that lets a computer control the DLM lights over RS-232.
- **Serial port:** where this program sends its commands. `remote-serial-pico-v2`
  makes one on the Pi for each Pico.

</details>

## Before you start

- A Raspberry Pi with [remote-serial-pico-v2 installed](https://github.com/BioNanomics/remote-serial-pico-v2#part-1--set-up-the-raspberry-pi).
- A Pico W [set up from that Pi](https://github.com/BioNanomics/remote-serial-pico-v2#part-2--load-the-software-onto-the-pico) and wired to the
  LMDI-100 through an RS-232 to TTL converter.
  See [Wiring](#wiring).
- The Pico's port [named](https://github.com/BioNanomics/remote-serial-pico-v2#naming-your-serial-ports) `Lights_pico`. Check that it
  is connected with `remote-serial-pico status`.
- An iPhone on the same WiFi network as the Pi.

No LMDI-100 yet? You can [try it without one](#try-it-without-an-lmdi-100).

## Wiring

Between the Pico W and the RS-232 to TTL converter:

| Pico W | Converter |
| --- | --- |
| GP4 (sends) | RXD |
| GP5 (receives) | TXD |
| GND | GND |
| 3.3 V | VCC |

Sending goes to receiving, so the two data wires cross. This is the wiring that works
with the real LMDI-100 (2026-12-29). The older diagram in `remote-serial-pico-v2`
(`img/2.jpg`) shows TX to TX and RX to RX; do not follow it. The converter's
serial plug goes to the LMDI-100. Never wire RS-232 straight to the Pico: its
pins are 3.3 V.

## Install

Did this Pi already run the lights from `remote-serial-pico-v2`? Then follow
[Move from the old version](#move-from-the-bridge-inside-remote-serial-pico-v2) instead.

1. On the Pi, download it and run the installer. The first run creates the
   settings file and does not start anything yet:
   ```bash
   git clone https://github.com/BioNanomics/lights-bridge.git
   cd lights-bridge
   sudo ./install.sh
   ```
2. Open the settings file:
   ```bash
   sudo nano /opt/lights-bridge/config.yaml
   ```
   Set the port, and add one line per light: the name to show, and the load's DLM id.
   ```yaml
   Port: /opt/remote-serial-pico/ports/Lights_pico
   Light.Kitchen: 1
   ```
   Not sure of the ids? See [Find the load numbers](#find-the-load-numbers).
3. Run the installer again to start it, then check it:
   ```bash
   sudo ./install.sh
   sudo ./install.sh doctor
   ```
   A good result looks like this:
   ```
   OK    HAP-python 6.0.1
   OK    config /opt/lights-bridge/config.yaml
   OK    port /opt/remote-serial-pico/ports/Lights_pico
   OK    service running
   OK    pairing file private
   ```
4. [Pair it with the Home app](#pair-it-with-the-home-app).

`Port:` is the only link to `remote-serial-pico-v2`; any serial port wired to the
LMDI-100 works. The other settings are explained in
[config.example.yaml](config.example.yaml). Nothing else may use the port at the
same time, so stop an older Node-RED flow first.

**Update:** `git pull`, then `sudo ./install.sh`. **Remove:** `sudo ./install.sh
uninstall`, which keeps the settings and the pairing.

## Find the load numbers

Each light has an id from 1 to 64, set when the DLM room was installed. To see which
ids exist, ask the LMDI-100. This only asks; it switches nothing:

```bash
printf 'GETLOAD 1&2&3&4&5&6&7&8\r' | sudo tee /opt/remote-serial-pico/ports/Lights_pico >/dev/null
sleep 2
sudo grep GETLOAD /opt/remote-serial-pico/data/ptyserver.log | tail -2
```

Only loads that exist answer, for example `R:GETLOAD 1 100` (load 1 is at 100 %).
Repeat with 9 to 16 and so on if the room has more. To learn which light an id is,
add it to `config.yaml` with any name, switch it in the Home app, and see
which light changes. Then correct the name.

## Move from the bridge inside remote-serial-pico-v2

New installations can skip this section.

An earlier version ran from `/opt/remote-serial-pico`, with the same service name,
`lights-bridge`. These steps keep its pairing, rooms and names. Nothing restarts
except the lights.

1. Save the way back, and check that both files are there:
   ```bash
   mkdir -m 700 ~/lights-backup
   sudo cp -p /etc/systemd/system/lights-bridge.service /opt/remote-serial-pico/data/lights-bridge.state ~/lights-backup/
   sudo ls -l ~/lights-backup
   ```
2. Install without starting. The old service keeps running:
   ```bash
   git clone https://github.com/BioNanomics/lights-bridge.git
   cd lights-bridge
   sudo ./install.sh
   ```
3. Copy the `Light.` lines from `/opt/remote-serial-pico/config.yaml` into
   `/opt/lights-bridge/config.yaml`. `LightsBoard: X` becomes
   `Port: /opt/remote-serial-pico/ports/X`, and the optional settings lose their
   prefix: `LightsBridgePort` is now `HomeKitPort`, `LightsPollSeconds` is `PollSeconds`.
4. Switch over. The pairing file has to be in place before the new version starts:
   ```bash
   sudo systemctl stop lights-bridge.service
   sudo install -o lights-bridge -g lights-bridge -m 600 /opt/remote-serial-pico/data/lights-bridge.state /var/lib/lights-bridge/
   sudo ./install.sh && sudo ./install.sh doctor
   ```

**The way back:**

```bash
sudo systemctl stop lights-bridge.service
sudo cp -p ~/lights-backup/lights-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start lights-bridge.service
```

The old program, settings and pairing file are still in `/opt/remote-serial-pico`. Do not
run that version's `remote-serial-pico install` after moving: it puts its own
lights service back. A version from `main` does not have the lights bridge.

## Pair it with the Home app

Pair it straight after installing. Until then, anyone on the network who has
the setup code can add it.

1. Find the setup code:
   ```bash
   sudo journalctl -u lights-bridge.service | grep "setup code"
   ```
2. On an iPhone on the same WiFi: **Home** → **+** → **Add Accessory** →
   **More options…** → **Lights** → **Add Anyway** → enter the setup code.

**No setup code in the log?** The code is printed only when the bridge starts, and
the Pi drops old log lines. While the bridge is not paired yet, restart it and
it prints a new code; the old one stops working:

```bash
sudo systemctl restart lights-bridge.service
```

A bridge that is already paired prints no code and needs none.

The Home app knows each light by its **load id**, so reordering or renaming
lines keeps its room and settings; changing a load id makes it a new light.
After editing the `Light.` lines: `sudo systemctl restart lights-bridge.service`.

## Web UI

A page on a phone that controls the lights of one workplace, without the Home app. Each light has an on/off
button and a brightness slider. It is off until you set it up. It works with the real lights from a browser on a Mac;
a phone has not been tried yet, see [Test status](#test-status). You can [try it with simulated
lights](#try-the-web-ui) on your own computer.

Each workplace has one username and password, shared by whoever works there, and its own list of lights.

1. Make a certificate, so that the password is encrypted on the WiFi. Replace `NAME` with the name of the Pi:
   ```bash
   sudo openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=NAME.local" \
     -addext "subjectAltName=DNS:NAME.local" \
     -keyout /opt/lights-bridge/web.key -out /opt/lights-bridge/web.crt
   sudo chown root:lights-bridge /opt/lights-bridge/web.key
   sudo chmod 640 /opt/lights-bridge/web.key
   ```
   Phones warn about a certificate made like this, because nobody they know has signed it. One from a
   certificate authority that the phones trust gives no warning.
2. Add to `/opt/lights-bridge/config.yaml`:
   ```yaml
   WebPort: 8443
   WebCert: /opt/lights-bridge/web.crt
   WebKey: /opt/lights-bridge/web.key
   Workplace.desk-1: Living, Kitchen Island, Kitchen
   ```
   The names are those of the `Light.` lines, in the order to show them. One line per workplace.
3. Start it, then choose the username and password. Setting them again later replaces them, at
   once, and signs everybody out at that workplace:
   ```bash
   sudo ./install.sh
   sudo ./install.sh login desk-1
   sudo ./install.sh doctor
   ```
4. Make a QR code of the address `https://NAME.local:8443/w/desk-1`, for example with
   `qrencode -o desk-1.png "https://NAME.local:8443/w/desk-1"` (`sudo apt install qrencode` if the Pi does not have
   it), and put it at the workplace. The code holds only the address, no password.

How it behaves:

- It is part of the bridge, because only one program can use the lights port. The Home app and the web UI
  change a light in the same way and take turns; the newest change wins. Each shows what the other did.
- It shows the level that the LMDI-100 reports. If a change was not confirmed it shows an error, and when the
  lights do not answer, **No Response**.
- Every request is checked on the Pi: is it signed in, and is the light one of that workplace.
- A sign-in lasts 12 hours (`WebSignInHours`), also after the person has left the workplace, as long as the phone can
  still reach the Pi. A restart of the bridge signs everybody out.
- After 5 wrong tries from one device, or 30 at one workplace, signing in is refused until 15 minutes after the
  first of them. That includes the right password. Whoever is signed in already is not affected.
- If it cannot start, for example because of the certificate, the Home app bridge runs without it and the log says why.

## What the bridge sends and reads

| | Line | When |
|---|---|---|
| sends | `LOAD <load> <level>\r` | a light switched or dimmed in the Home app or the web UI (0 = off). On goes back to the light's last brightness, 100 the first time |
| sends | `STATUS LOAD\r` | every time the port opens, after `S:ONLINE`, and when the LMDI-100 answers again after a break: subscribe to level changes |
| sends | `GETLOAD 1&2&3\r` | the same times, every `PollSeconds`, and when the Home app reads the lights after 10 seconds without a word from the LMDI-100 |
| reads | `R:GETLOAD <load> <level>` | the answer to GETLOAD, one line per load |
| reads | `S:LOAD <load> <level>` | a level changed, from anywhere (wall switch, scene, the Home app) |
| reads | `S:ONLINE` | the LMDI-100 powered up and forgot the subscription |

`R:LOAD …` is only an acknowledgement (the manual says so), so it is not taken
as a level; the Home app shows what `GETLOAD` and `S:LOAD` report. It does show
that the command arrived: while a Pico is offline its port stays open and what is
written to it is lost. So when a change or a read from the Home app gets no answer within
3 seconds, the bridge sends the app an error. The bridge also asks by itself every
`PollSeconds` (30), and calls the Pico lost after three missed answers in a row: about 50
seconds at most, while a break of a few seconds in the WiFi is not an outage. Until the LMDI-100 answers again, it refuses
every change at once and does not write it to the port. It asks again every 10
seconds, and reads all levels as soon as there is an answer. A level of
255 means the LMDI-100 cannot read that load: the bridge logs it and leaves the
light as it was.

An open Home app shows **No Response**, and stops showing it, only after it has read the
lights itself: HomeKit cannot push an error, and pushing the levels does not clear one.
So when the Pico is lost, and when it is back, the bridge closes the Home apps'
connections. They connect again by themselves and read the lights. When the Pico is back the
bridge also leaves the network for 2 seconds and announces itself again, as a restart does,
because an iPhone that was only disconnected stayed away for minutes. If an app has not read
the levels 20 seconds later, it does so again, at most four times in all. The pairing and
HomeKit's config number do not change. The log says who read the lights and what they got:
`sudo journalctl -u lights-bridge.service | grep "read the lights"`.

The app is told that a change is done only when the LMDI-100 reports the new level. An acknowledgement is not enough:
a `LOAD` sent while the LMDI-100 was still reporting its levels after a `GETLOAD` was acknowledged and had no
effect. So a change waits for the end of that report. If the new level is not reported within 1.5 seconds, the bridge asks for it
with `GETLOAD`, and sends the change once more if the light has not moved. It does not send it again when a newer change
has come or the light was changed at the wall. A change that did not happen, or that the bridge does not understand, is an error.
The log has every change to a light, what was
asked for and what became of it: `sudo journalctl -u lights-bridge.service | grep " set "`.

The bridge holds the port open to read these, and opens it again when PtyServer
restarts (the port then points to a new pty) or the board comes back. Nothing
else should read the lights port while the bridge runs: two readers would each
see only part of what the LMDI-100 sends.

The commands come from Raj's Node-RED flow (`LOAD n 100` / `LOAD n 0`, and
`GETLOAD 1&2&3` for status) and from the Wattstopper manual, *LMDI-100 Interface
Host Commands* (No. 25355, rev. 1): 19200 bps 8N1, commands end in CR, answers
in CR LF.

## Troubleshooting

| What you see | What it means |
|---|---|
| **Lights** does not appear under More options | The iPhone is not on the Pi's network, or the bridge is not running: `systemctl status lights-bridge.service` |
| A light shows **No Response**, or keeps loading after a change | The LMDI-100 did not answer: the Pico is not connected, or the wiring between it and the LMDI-100 is loose. The lights should come back by themselves, within about 15 seconds of the connection. `remote-serial-pico status`, then `sudo journalctl -u lights-bridge.service -n 30`. After a power loss, `remote-serial-pico status` can still say "connected" for a while: on 2026-12-29 it took more than 15 minutes |
| Lights work from the Home app but never show wall-switch changes | `STATUS LOAD` is not getting through or the LMDI-100 is not answering: with `remote-serial-pico-v2`, `grep -i "load" /opt/remote-serial-pico/data/ptyserver.log` shows what went each way. The poll still corrects the Home app every `PollSeconds` |
| "the LMDI-100 cannot read its level" in the journal | The LMDI-100 answered 255 for that load: a DLM wiring or load-id problem, not the bridge |
| No setup code in the log | See [Pair it with the Home app](#pair-it-with-the-home-app) |
| Need to pair again | Remove **Lights** from the Home app, then `sudo systemctl stop lights-bridge.service`, delete `lights-bridge.state` in `/var/lib/lights-bridge`, start it again and pair with the new setup code |

## Try it without an LMDI-100

`test/fake_lmdi.py` answers the way the manual says an LMDI-100 does. With
`--pty` it needs no hardware: it makes a virtual serial port, and the bridge
opens that as its port. Everything runs on one computer (macOS or
Linux) on the same WiFi as the iPhone. It tests the Home app and the bridge,
not PtyServer, the Pico, the wiring or the DLM network.

```bash
mkdir -p /tmp/lights-sim
python3 -m venv /tmp/lights-sim/venv
/tmp/lights-sim/venv/bin/pip install HAP-python==6.0.1
cat > /tmp/lights-sim/config.yaml <<'EOF'
Port: /tmp/lights-sim/ports/Lights_sim
StateFile: /tmp/lights-sim/lights-bridge.state
Light.Kitchen: 1
Light.Kitchen Island: 2
Light.Living: 3
EOF
```

Then, from the repo, in two terminals:

```bash
python3 test/fake_lmdi.py --pty /tmp/lights-sim/ports/Lights_sim
```

```bash
/tmp/lights-sim/venv/bin/python src/lights_bridge.py --config /tmp/lights-sim/config.yaml
```

Pair with the setup code the bridge prints. The first terminal shows every
command that arrives. Type `switch 1 70` there to play someone using a wall
switch, `online` for an LMDI-100 that restarted, or `unplug` and `plug` for a
Pico that goes offline and comes back. Remove **Lights** from the
Home app when done. If macOS asks whether Python may accept incoming
connections, allow it, or the iPhone cannot reach the bridge.

### Try the web UI

This needs no iPhone and no pairing. One command sets it up, asks you to choose a login, starts the simulated
lights and the bridge, and opens the page:

```bash
bash test/try-web-ui.sh
```

It tells you what to type to play the room: a wall switch, or the Pico unplugged and plugged in again.
Control-C stops everything. Without a certificate the page cannot be opened from another device.

## Check it on the real lights

After an install or an update:

1. `sudo ./install.sh doctor` shows only `OK`.
2. The tiles show the right names, and the levels the lights really have.
3. Tap each tile off and on in the Home app, and dim it with the slider. The real light follows, and
   on goes back to the last brightness.
4. Change each light at the wall. Its tile follows within a few seconds.
5. Switch one light off, then `sudo systemctl restart lights-bridge.service`. The tiles come back with
   the same levels, without pairing again. Tap the light on: it goes back to its last brightness.
6. Unplug the lights Pico, close the Home app and wait 15 seconds. Open it again: the tiles
   should show **No Response** within about 5 seconds. Drag a slider: the real light does
   nothing, and the app should not keep showing the new level. Change a light at the wall
   meanwhile.
7. Plug the Pico in again and wait a minute. The tiles come back and show the wall change.
8. The same with the Home app left open and untouched: within about a minute after unplugging the tiles
   should show **No Response**, and within about a minute after plugging in again the levels.

Make sure which Pico you unplug: follow the serial cable, the lights Pico is the one
connected to the LMDI-100.

## Test status

The newest program is `f21ea97`, which has the web UI and the fix of `0f7f8c6`. The tables name the version that each
test on the real lights was made with, so a **Failed** for an older one shows why the next was needed.

**Real LMDI-100** (firmware 1.20, loads 1, 2 and 3), from an iPhone, on 2026-12-29:

| Tested | Result |
| --- | --- |
| Move from the old version | Pairing, names and levels kept |
| Dimming from the Home app, down to off, all three lights | Works. The log of that day has slider changes only; tapping a tile was found not to work on 2026-12-30, see below |
| Change at the wall, **Living (load 3) only** | Shows in the Home app |
| Restart of the service | Same levels, no new pairing |
| Lights Pico unplugged, about 18:05, no change made in the app | All three tiles showed **No Response**, after the 5-minute poll had noticed |
| Lights Pico unplugged, about 19:13, lights changed in the app | **Failed.** The tiles first showed the old levels without a warning. After a slider drag, Living stayed at 100 % and kept loading, without **No Response** |
| Lights Pico plugged in again, about 18:30 | All three tiles come back, with a change made at the wall meanwhile (Living) |
| Retest with the fix (`d48c796`), about 19:28: lights Pico unplugged, no change made in the app | The Home app showed **No Response** |

On 2026-12-30:

| Tested | Result |
| --- | --- |
| `a2609f4`: lights Pico unplugged, about 14:50 | All three tiles showed **No Response**, without a slider to drag |
| `a2609f4`: plugged in again, about 14:53 | **Failed.** The bridge had all levels at 14:53:00, but the tiles still showed **No Response** at 14:55, after the Home app was closed and opened again |
| `73cbbdc`: unplugged at about 15:20, Home app left open | **Failed.** The bridge noticed at 15:23:57, but at 15:25:40 the tiles still showed the old levels. 16 changes made in the app got an error, which it did not show |
| `73cbbdc`: Home app closed and opened again, still unplugged | All three tiles showed **No Response** |
| `73cbbdc`: plugged in again at about 15:30:50, Home app left open | **Failed.** The bridge sent the levels at 15:30:54 and the iPhone received them, but at 15:32 the tiles still showed **No Response** |
| `a075c8d`: unplugged at about 16:40 and again at 16:54, Home app left open | All tiles changed to **No Response** by themselves. The iPhone was back 16 seconds and 0.14 seconds after it was disconnected |
| `a075c8d`: plugged in again, bridge ready at 16:44:56 and 16:57:33, Home app left open | **Failed**, twice. The iPhone was disconnected but came back only after 4 and 6 minutes, so the tiles still showed **No Response** |
| `34b94c1`: unplugged at about 17:35, Home app left open | All three tiles changed to **No Response** by themselves. The iPhone was not connected when the Pico was lost. It connected by itself 21 seconds after the bridge had noticed, and got the error at once |
| `34b94c1`: plugged in again at about 17:37, Home app left open | **Works.** The tiles came back by themselves. The iPhone was back about 3 seconds after the bridge had the Pico again, and read all three lights without an error |
| `34b94c1`: unplugged at about 17:58, iPhone connected at that moment | **Works.** The bridge disconnected the iPhone at 17:58:31. It was back 13 seconds later and showed **No Response** |
| `34b94c1`: plugged in again, bridge ready at 17:59:49 | **Works.** The iPhone read all three lights without an error 3 seconds later |
| `34b94c1`: unplugged at about 18:01, iPhone connected, Kitchen slider moved | **Works.** The slider went back to 100 % by itself, the real level. All 43 changes got an error and none reached the light. The bridge disconnected the iPhone at 18:01:32. It was back 29 seconds later and showed **No Response** |
| `34b94c1`: plugged in again, bridge ready at 18:02:34 | **Works.** The iPhone read all three lights without an error 3 seconds later, and the slider worked again |
| `34b94c1`: change at the wall, about 18:05, **Living (load 3) only** | Shows in the Home app |
| `34b94c1`: service restarted at 18:18:33 with Kitchen off, Kitchen tapped on at about 18:20 | **Failed.** The app showed 51 %, the light stayed off. The saved brightness was right, the tap was not passed on |
| `34b94c1`: Living tapped off, about 18:24 | **Failed.** The app showed off, the light stayed on, and the tile went back to on |
| `51783cb`: service restarted at 18:35:34 with Kitchen off, Kitchen tapped on at 18:38:39 | **Works.** The light came on at 51 %, its last brightness |
| `51783cb`: all three tiles tapped off and on, 18:39 to 18:40 | **Works.** Each light went off, and came back at its last brightness: 51, 96 and 58 % |
| `51783cb`: unplugged at about 18:44, iPhone connected, Living tapped off and its slider dragged to 0 % | **Works.** The slider went back to 58 %, the real level, and all tiles showed **No Response**. All 9 changes got an error and the lights stayed on. The bridge disconnected the iPhone at 18:44:20, and it was back within a second |
| `51783cb`: plugged in again, bridge ready at 18:45:09 | **Works.** The iPhone read all three lights without an error 3 seconds later: 51, 96 and 58 % |
| `51783cb`: all three tiles tapped off and on after that, 18:46 | **Works, but Living needed a second tap to go off**. That is what `0f7f8c6` fixes, see below |

On 2026-12-31, with `f21ea97` on the office Pi:

| Tested | Result |
| --- | --- |
| Update from `51783cb`, with a certificate made on the Pi and a login | Works. The Home app pairing was kept |
| Web page in a browser on a Mac: all three lights switched on and off, and dimmed with the slider | **Works.** The LMDI-100 reported the new level after each of the 30 changes. On went back to the last brightness |
| Home app after changes on the web page | Shows them |
| Web page open, lights changed by something other than the bridge | Reported as working by the tester. In the log, Kitchen and Kitchen Island came on at 16:52:48 without a command from the bridge while the page was in use, and the page then switched them off. A motion sensor reported at the same moment, so that change may have come from the sensor and not from a switch |
| Lights Pico switched off at about 17:57, iPhone connected | From the log only: the bridge disconnected the iPhone at 17:57:37, and it was back within the same second and got **No Response**. What the tiles showed was not noted |

`73cbbdc` sent the levels to the open app when the Pico was back, which did not help. `a075c8d` made the
app connect and read again: that works when the Pico is lost, not when it is back. `34b94c1` also
announces the bridge again when the Pico is back, and in all four tests since the open app came back
by itself. One announcement was enough each time, so the repeats were never needed.

The failed taps came from a bug that was there since the first version: for a tap the iPhone sends on and
off as `1` and `0`, and the bridge only knew `true` and `false`. It told the app that the change was done, sent nothing
and logged nothing. Sliders send a brightness, and `false` at 0 %, so they worked. `51783cb` fixes that. The failed taps are not in the log; that
they were sent as `1` and `0` too is concluded from the taps logged since.

In the failed test of 2026-12-29 the bridge logged an error for each of the 17 changes, but one after another,
3 seconds each. In a replay on a computer the seventh error of a drag came after 21 seconds, and
the app's next look at the tile had to wait for it too. Now all of them come after 3 seconds, and
opening the app checks the connection. Opening the app was retested at 19:28; the bridge noticed the
outage from the app's own reading, not from the 5-minute poll.

**A tap right after opening the app could be lost: fixed in `0f7f8c6`. That tap itself has been tested with simulated lights only.** On 2026-12-30 at
18:46:03 the iPhone connected, the bridge asked for all levels, and Living was tapped off in the same second. The LMDI-100
acknowledged `LOAD 3 0`, but reported Living at 58 after that, and the app was told that the change was done. A second tap
3 seconds later worked. It was the only one of 180 acknowledged commands in the log without effect, and the only one sent while the
LMDI-100 was still reporting levels. So that is the likely cause; why the LMDI-100 does it is not known. The
simulated LMDI-100 now does the same, and with it the old program loses the tap and the new one does not.

**Still open on the real lights:**

- A tap in the Home app right after opening it, or while it reconnects, which is what `0f7f8c6` fixed.
- Taps and sliders in the Home app, and the whole unplug test, once more with `f21ea97`, because every change now waits for
  the reported level. From the web page such changes work. The log of 2026-12-31 has no change to a light from the Home app.
- The web page on a phone: every sign-in in the log of 2026-12-31 came from the Mac.
- The web page while the Pico is unplugged.
- Changes at the wall compared with the tiles for Kitchen and Kitchen Island (loads 1 and 2).
- Scenes that switch several lights.
- The LMDI-100 losing its power.

The automatic tests cover the bridge's side of these with the simulated LMDI-100, not what the iPhone shows.

### Open question: lights came on by themselves

In the 19:28 retest the Kitchen light (load 1) came on when the Pico was switched off. Nobody had
switched it. What the log shows:

| Time | Log |
| --- | --- |
| 19:05:09 | The room is reported vacant. Loads 1 and 2 go from 100 to 0 within 2 seconds, without a command |
| 19:28:18 | Loads 1, 2 and 3 are all at 0 |
| 19:28:21 | The Home app sets load 2 (Kitchen Island) to 1, then 26. The last `LOAD` command before the outage |
| 19:28:26 | Both motion sensors report occupied, and the room goes from vacant to occupied |
| 19:28:42 | First command without an answer, so the Pico lost power between 19:28:26 and here |
| 19:30:39 | The Pico is back. Load 1 is at 100, load 2 at 26, load 3 at 0 |

- **Known:** the bridge sent no command for load 1, and no wall button press was logged. The moment load 1
  came on is not in the log.
- **Most likely, not proven:** the DLM room switches the Kitchen light on when the room becomes
  occupied, just as it switched the lights off when it became vacant. The same was seen twice on
  2026-12-30, see below. The room's DLM settings were not checked.
- **Unlikely:** a stray signal from the Pico or its converter losing power. It would have to form a whole
  `LOAD 1 100` command with its line end. In the outage before, with the room vacant, all three
  loads were still at 0 afterwards. The serial line itself was not measured.
- **Seen again on 2026-12-30, with the Pico connected:** at 14:49:42 a motion sensor reported the room
  occupied, and in the same second loads 1 and 2 began to rise, to 100 and 26. The bridge had sent no `LOAD`
  command that day. The Pico was unplugged only after that. This supports the motion sensor as the cause.
- **And again that day, just before the 17:35 unplug test:** at 17:34:45 a motion sensor reported the room
  occupied, after it had been vacant since 16:00, and in the same second load 1 began to rise, to 100. The Pico
  still answered at 17:34:51. No `LOAD` command and no wall button press was logged at that time, and after the
  Pico was back the bridge only asked for levels. Load 2 stayed off.
- **Kitchen Island too, at 18:15:13 that day:** load 2 began to rise, to 96, in the same second as a motion sensor
  report. The bridge had sent it no command since switching it off at 17:25:37, and no wall button press was logged. The room had
  been occupied all along. So an earlier guess here, that the room switches on again only what it switched off
  itself, does not hold. What decides which light comes on is not known. A wall button that the LMDI-100 does not report
  is possible as well: the log has presses of one button only.
- **Losing the Pico alone did not switch a light on:** in the outages at 16:40 and 16:54 that day, with the
  room vacant, all three loads were at 0 before and after.

To settle it, with the Pico plugged in and left alone: switch all lights off, leave the room until
it is reported vacant, then walk in without touching a switch or the app. If the Kitchen light comes
on, it is the motion sensor. Then switch the lights off and unplug the Pico while the room is still
occupied: if a light comes on only then, suspect a stray signal.

## Security

- The pairing file (`/var/lib/lights-bridge/lights-bridge.state`) holds the bridge's
  private key. It is written 0600; `doctor` checks.
- The service runs as its own user, `lights-bridge`, with a read-only file system
  except `/var/lib/lights-bridge`. It joins the group that owns the serial port.
- It listens on TCP 51827 for the Home app; HomeKit encrypts and authenticates
  that traffic itself.
- The web UI, if it is set up, listens on `WebPort`: encrypted with HTTPS, or without a certificate only on the
  computer itself. Passwords are kept only as salted scrypt hashes, in `/var/lib/lights-bridge/web-logins.json`
  (0600; `doctor` checks). Anyone who has a workplace's password can use it from anywhere on the network.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s test
bash test/install/run.sh      # the installer, in a container; needs Docker
```

## Background

This code started in `remote-serial-pico-v2`. Its earlier history is in the branch
[backup/lights-bridge](https://github.com/BioNanomics/remote-serial-pico-v2/commits/backup/lights-bridge) there. It replaces the lights part of
[node-red-bridge](https://github.com/BioNanomics/node-red-bridge), Raj's Node-RED
flow, whose repository also has the [LMDI-100 manual](https://github.com/BioNanomics/node-red-bridge/blob/main/docs/LMDI_Serial_Protocol.pdf).
