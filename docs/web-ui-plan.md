# Plan: a web UI to control the lights

**Status: plan only.** Nothing is built yet. The sign-in details are still to be decided.

## The idea

1. A person at a workplace scans a code there, and the UI opens.
2. They sign in with a username and password. Only someone who is signed in can use the UI.
3. They can then control only the lights in front of them: up and down.

## Two parts, one UI

The plan is one UI for both the lights and the blinds. This repository covers the lights part. The blinds part is in [blinds-bridge](https://github.com/BioNanomics/blinds-bridge).

It builds on [PR 1](https://github.com/BioNanomics/lights-bridge/pull/1), which is not merged yet.

## Open questions

To be decided before the work starts:

1. Sign-in: does each person get their own username and password, or does each workplace have one? Who creates them, and where are they kept?
2. Which lights belong to which workplace, and who sets that up?
3. How long does someone stay signed in, and can they still control the lights after they have left the workplace?
4. Where does the shared UI run, and which repository holds the part that both use?
5. What do up and down do for the lights: brighter and dimmer in steps, or on and off?
6. Only one program can use the lights port at a time, and the bridge for the Home app already does. How do changes from the UI get to the lights?
