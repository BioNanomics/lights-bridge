# lights-bridge

Control Wattstopper DLM lights from the Apple Home app on an iPhone. This program runs on
a Raspberry Pi and appears in the Home app as **Lights**, with one tile per light.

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
- The Pico's port [named](https://github.com/BioNanomics/remote-serial-pico-v2#naming-your-serial-ports) `Lights_pico`. Check that it
  is connected with `remote-serial-pico status`.
- An iPhone on the same WiFi network as the Pi.

No LMDI-100 yet? You can [try it without one](#try-it-without-an-lmdi-100).

## Install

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
3. Run the installer again to start it, then check it:
   ```bash
   sudo ./install.sh
   sudo ./install.sh doctor
   ```
4. [Pair it with the Home app](#pair-it-with-the-home-app).

`Port:` is the only link to `remote-serial-pico-v2`; any serial port wired to the
LMDI-100 works. The other settings are explained in
[config.example.yaml](config.example.yaml). Nothing else may use the port at the
same time, so stop an older Node-RED flow first.

**Update:** `git pull`, then `sudo ./install.sh`. **Remove:** `sudo ./install.sh
uninstall`, which keeps the settings and the pairing.

## Pair it with the Home app

Pair it straight after installing. Until then, anyone on the network who has
the setup code can add it.

1. Find the setup code:
   ```bash
   sudo journalctl -u lights-bridge.service | grep "setup code"
   ```
2. On an iPhone on the same WiFi: **Home** → **+** → **Add Accessory** →
   **More options…** → **Lights** → **Add Anyway** → enter the setup code.

The Home app knows each light by its **load id**, so reordering or renaming
lines keeps its room and settings; changing a load id makes it a new light.
After editing the `Light.` lines: `sudo systemctl restart lights-bridge.service`.

## What the bridge sends and reads

| | Line | When |
|---|---|---|
| sends | `LOAD <load> <level>\r` | a light switched or dimmed in the Home app (0 = off). On goes back to the light's last brightness, 100 the first time |
| sends | `STATUS LOAD\r` | every time the port opens, and after `S:ONLINE`: subscribe to level changes |
| sends | `GETLOAD 1&2&3\r` | the same times, and every `PollSeconds` |
| reads | `R:GETLOAD <load> <level>` | the answer to GETLOAD, one line per load |
| reads | `S:LOAD <load> <level>` | a level changed, from anywhere (wall switch, scene, the Home app) |
| reads | `S:ONLINE` | the LMDI-100 powered up and forgot the subscription |

`R:LOAD …` is only an acknowledgement (the manual says so), so it is not taken
as a level; the Home app shows what `GETLOAD` and `S:LOAD` report. A level of
255 means the LMDI-100 cannot read that load: the bridge logs it and leaves the
light as it was.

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
| A light shows **No Response** after a change | The bridge could not write to the board's port: the Pico is not connected. `remote-serial-pico status`, then `sudo journalctl -u lights-bridge.service -n 30` |
| Lights work from the Home app but never show wall-switch changes | `STATUS LOAD` is not getting through or the LMDI-100 is not answering: with `remote-serial-pico-v2`, `grep -i "load" /opt/remote-serial-pico/data/ptyserver.log` shows what went each way. The poll still corrects the Home app every `PollSeconds` |
| "the LMDI-100 cannot read its level" in the journal | The LMDI-100 answered 255 for that load: a DLM wiring or load-id problem, not the bridge |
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
switch, or `online` for an LMDI-100 that restarted. Remove **Lights** from the
Home app when done. If macOS asks whether Python may accept incoming
connections, allow it, or the iPhone cannot reach the bridge.

## Test status

**Home app: tested and working** on an iPhone, with the simulated LMDI-100
(above): pairing, on and off, dimming, and wall-switch changes.

**Real LMDI-100: not tested yet.** Still to check: the reply format (the manual shows both `R:GETLOAD` and
`R: GETLOAD`; the bridge accepts either), that `STATUS LOAD` reports wall-switch
changes, and the load ids of the office room.

## Security

- The pairing file (`/var/lib/lights-bridge/lights-bridge.state`) holds the bridge's
  private key. It is written 0600; `doctor` checks.
- The service runs as its own user, `lights-bridge`, with a read-only file system
  except `/var/lib/lights-bridge`. It joins the group that owns the serial port.
- It listens on TCP 51827 for the Home app; HomeKit encrypts and authenticates
  that traffic itself.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s test
bash test/install/run.sh      # the installer, in a container; needs Docker
```

## Background

This code started in [remote-serial-pico-v2 PR #4](https://github.com/BioNanomics/remote-serial-pico-v2/pull/4) and has its
earlier history there. It replaces the lights part of
[node-red-bridge](https://github.com/BioNanomics/node-red-bridge), Raj's Node-RED
flow, whose repository also has the [LMDI-100 manual](https://github.com/BioNanomics/node-red-bridge/blob/main/docs/LMDI_Serial_Protocol.pdf).
