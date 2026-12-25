# Install

You need two parts from the same revision: the patched niri (`niri-with-agent-seat`) and the broker (`secondseat`). The flake has both
for x86_64-linux and aarch64-linux. Only x86_64 is tested. The patch is for
[niri c1146c0](https://github.com/YaLTeR/niri/tree/c1146c0befd31358910c78672ee987ee336b889a), which calls itself 25.11.

Keep a way back: note your present NixOS generation, or keep another session at the login screen.

## NixOS with Home Manager

The [README](../README.md#install) has the configuration. Some notes:

- With standalone Home Manager, import `secondseat.homeManagerModules.default` there, and set the compositor in NixOS.
- `secondseat.overlays.default` puts both packages in `pkgs`, built with your Nixpkgs instead of the tested, locked one.
- The module turns on accessibility for applications, because that is how text and controls are read. It sets
  `ACCESSIBILITY_ENABLED=1` and `QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1`, and `org.a11y.Status.IsEnabled` at login.
  `services.secondseat.enableAccessibility = false;` leaves that to you.
- Leave out `services.secondseat.agent` if you only want to connect agents over MCP.
- Text recognition compares with installed fonts, so install the ones your applications use.

Build before you switch. The first build compiles niri, which takes a while.

```sh
nixos-rebuild build --flake .#your-host
sudo nixos-rebuild switch --flake .#your-host
```

Then log out and in again. Until then the old compositor keeps running, and Second Seat cannot work with it.

To remove it, take out the module and the compositor package, switch, and log in again.

## Without Nix

This is possible, but not supported or tested as such.

1. Apply `niri-patch/secondseat.patch` to the niri commit above, copy `niri-patch/agent.rs` and `niri-patch/overlay.rs` to its `src/`,
   and build it.
2. `deploy/package.nix` shows how the rest is built, and what it needs: Python 3.14 with dbus-python and Pillow, FreeType,
   libdeflate, zlib, fontconfig, AT-SPI and Quickshell, and PipeWire for the microphone.
3. Run `secondseat-daemon` as a user service in the niri session. `deploy/home-manager.nix` has the units.

## Check it after logging in

The systemd user manager needs
`NIRI_SOCKET` and the session bus. The unit runs in the graphical session and creates
a private `$XDG_RUNTIME_DIR/secondseat` directory. Applications launched by tasks
(Mousepad, Foot, Epiphany) must be available to the user service.

Run these as the desktop user, either in the new session or from a plain
SSH shell on the same host.

```sh
systemctl --user is-active secondseat.service
secondseat doctor
secondseat status --waybar
secondseat windows
```

The desktop CLI and MCP server use `$XDG_RUNTIME_DIR/secondseat/broker.sock`.
When the variable is missing, they try `/run/user/$UID`. The directory must
belong to the caller and must not be writable by other users. Older brokers
use `secondseat.sock`. A separate `control.sock` handles health checks and CLI
grant requests.

When needed, `doctor` probes user-owned `niri.*.sock` files for a live IPC
reply and looks for the user's `bus` socket in the same runtime directory.
Explicit session variables take precedence, including in nested sessions.
With multiple live compositors, set `NIRI_SOCKET` to select one. No
`systemd-run --user` wrapper is needed.

Look for `"ok":true`, seat `niri-agent` and the expected display scales.
If the broker check fails, inspect `systemctl --user status secondseat.service`
and `journalctl --user -u secondseat.service -b`. If the seat check fails,
check the running compositor with `niri msg version` and verify the NixOS
package override before restarting the session.

`doctor` works with the broker stopped. It probes Niri IPC, the actual seat name and
overlay protocol version (3), active output names and scales, the serving PID and
its RSS in MiB, the AT-SPI bus, the desktop portal and fontconfig families. Each
failed check has a repair hint. The command prints one JSON line and exits 1 if
any check fails. Run it as the desktop user. The portal check is diagnostic.
Direct captures do not use the portal.

Check `checks.at_spi.toolkit_enabled` even if the registry is reachable. A
value of `false` means the session has accessibility disabled. A value of
`null` means the property could not be read. Both produce an advisory hint.
Firefox, Chromium and Qt 6 may expose an empty tree in that situation. To
enable accessibility for the current session, run the following and relaunch
the applications with the environment above. Some Chromium builds also need
`--force-renderer-accessibility`.

```sh
busctl --user set-property org.a11y.Bus /org/a11y/bus org.a11y.Status IsEnabled b true
```

Before granting input on a busy desktop, run `secondseat windows`, check the
window ID, app ID and workspace, then inspect a `som` PNG for that ID. A
successful AT-SPI bus check alone cannot tell you whether a particular app
exposes controls. Look for `source: "a11y"` in the marks. Start with a
short-lived grant scoped to a disposable window's app. The scope covers **all**
windows with that app ID, including those on other workspaces.

For a first read-only check, replace 12 with the ID of a disposable window.
The second command removes its annotations. Neither command sends input.

```sh
secondseat som --window-id 12 --out "$XDG_RUNTIME_DIR/marks.png"
secondseat overlay clear --window-id 12
```
