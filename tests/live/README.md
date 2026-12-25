# Live tests

Each script runs in a private desktop: sway without a screen, a nested Niri whose host window counts as the person's own
keyboard and mouse, the broker, and scripted stand-ins for the model, the speech service, the microphone and the speaker.
Nothing reaches the network or the real session.

```sh
nix build .#secondseat -o /tmp/pkg
nix build --impure -f tests/live/test-niri.nix -o /tmp/test-niri   # takes a few minutes the first time
nix build --impure -f tests/live/env.nix -o /tmp/env
export SECONDSEAT=$(readlink /tmp/pkg) NIRI=$(readlink /tmp/test-niri) LAB=$(readlink /tmp/env) OUT=/tmp/out
tests/live/rig test_person.py                 # everything in one file
tests/live/rig test_ask.py steer hold_back    # some of it
CHAOS_S=30 tests/live/rig test_chaos.py 5     # a person and three agents at random, with this seed
```

`test_desktop.py` runs LibreOffice, Kate and three file managers. They are large, so they are built apart, and the script gets
their path first: `tests/live/rig test_desktop.py $(nix build --impure --no-link --print-out-paths -f tests/live/apps.nix) office`.

`demo.py` records the video of the README, with a real model, and `demo/edit.py` adds the captions and the voice. It needs
`demo/env.nix` as `DEMO`, its `fonts.conf` as `FONTS`, `KDL=demo`, `MODE=1600x900` and speech files in `$OUT/say`.

Separate scripts and tests can run at the same time, each with an `OUT` of its own. Screenshots of failures land there.
`real.py` runs everyday tasks with a real model, through a socket `$OUT/bridge.sock` that leads to a provider on the host.
