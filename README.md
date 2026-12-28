# lights-bridge

Shows Wattstopper DLM lights in the Apple Home app, with no Node-RED in between.
It appears there as a bridge named **Lights** with one dimmable light per DLM
load, and talks to the LMDI-100 through a serial port:

```
iPhone Home app ──WiFi──> lights-bridge (Pi) ──> serial port ──> LMDI-100 ──DLM──> loads
```

The serial port is normally a virtual one from `remote-serial-pico-v2`, which
carries it over WiFi to a Pico wired to the LMDI-100. The LMDI-100 answers, so
the Home app shows the level each light is really at, including after someone
uses a wall switch.

## Install

On the Pi, with [remote-serial-pico-v2](https://github.com/BioNanomics/remote-serial-pico-v2) already running:

```bash
git clone https://github.com/BioNanomics/lights-bridge.git
cd lights-bridge
sudo ./install.sh                                  # first run: creates the config
sudo nano /opt/lights-bridge/config.yaml
sudo ./install.sh                                  # starts the service
sudo ./install.sh doctor                           # checks it
```

`Port:` in the config is the only link to `remote-serial-pico-v2`: any serial
port wired to the LMDI-100 works. All settings are explained in
[config.example.yaml](config.example.yaml). To update, `git pull` and run
`sudo ./install.sh` again. `sudo ./install.sh uninstall` removes the service and
keeps the config and the pairing.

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

## Not yet tested on hardware

The bridge is tested against a simulated LMDI-100 (above). Still to check with
the real one: the reply format (the manual shows both `R:GETLOAD` and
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

This code started in `remote-serial-pico-v2` (PR #4) and has its history there.
