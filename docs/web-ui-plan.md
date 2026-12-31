# Web UI to control the lights

**Status: first version built. On 2026-12-31 it worked with the real lights, from a browser on a Mac. Not tried on a phone
yet.** How to set it up and how it behaves is in the [README](../README.md#web-ui), and what was tested in its
[Test status](../README.md#test-status).

## The idea

1. A person at a workplace scans a code there, and the UI opens on their phone.
2. They sign in with the username and password of that workplace.
3. They can then control only the lights of that workplace.

## Decided

- One login per workplace, not per person.
- The first workplace controls all three lights, in this order: Living, Kitchen Island, Kitchen.
- Each light has an on/off button and a brightness slider.
- Which lights belong to which workplace is a setting in `config.yaml`.
- The UI runs on the Pi, inside the bridge for the Home app: only one program can use the lights port.
- Passwords are set on the machine itself and kept only as a hash.

## Still open

1. The certificate. One made on the Pi works without anything else, but phones show a warning. One without a warning
   needs a domain name, or a certificate authority installed on the phones.
2. The address in the code at the workplace. It must stay the same, and the phones must be able to reach the Pi.
3. How long a sign-in lasts (12 hours now), and whether it should end when someone leaves the workplace. It does not now.
4. Who chooses and changes the passwords.
5. The blinds. The plan is one UI for both, and [blinds-bridge](https://github.com/BioNanomics/blinds-bridge) is a
   separate program. Where the shared UI runs, and which repository holds it, is not decided.
