# Tests in a virtual machine

These run against a real niri session with physical input from QEMU, which the private desktop of [`tests/live`](../live/README.md)
cannot provide. The machine is not part of this repository. It has to be prepared by hand:

- Ubuntu with the build dependencies of niri, GCC, FreeType, libdeflate and zlib, a session user `desk` and an administrator `ops`
- a directory with `gssh USER COMMAND`, which runs a command in the machine, and `qmp.py`, which sends it mouse and keyboard events

```sh
export NIRI_VM_DIR=/path/to/that/directory
tests/vm/deploy-vm                       # build and install there
tests/vm/test-vm                         # all of it
tests/vm/test-vm -v Edge.test_watch      # some of it
tests/vm/test-mcp-vm                     # a workflow over MCP, on an idle 1280x800 desktop
```

`check_browsers.py` checks Chromium and Firefox over MCP in a disposable nested session, with a private D-Bus and home.
