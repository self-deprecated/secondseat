#!/usr/bin/python3
"""Independent, read-only session checks. Do not import the broker or its native library."""
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys

SOCKET_DIR = "/opt/secondseat/run"
OVERLAY_VERSION = 3


def request(path, payload):
    if not os.path.isabs(path):
        raise ValueError("Missing or invalid session socket path")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        sock.connect(path)
        sock.sendall(payload)
        if payload.startswith(b"/"):
            sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(1 << 20))


def owned_socket(path):
    try:
        info = path.stat()
        return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
    except OSError:
        return False


def discover():
    # An explicit nested session must never fall back to another login.
    uid = os.getuid()
    root = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}")
    try:
        info = root.lstat()
        if not (root.is_absolute() and stat.S_ISDIR(info.st_mode)
                and info.st_uid == uid and not info.st_mode & 0o022):
            return
    except OSError:
        return
    os.environ["XDG_RUNTIME_DIR"] = str(root)
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and owned_socket(root / "bus"):
        from urllib.parse import quote
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + quote(str(root / "bus"))
    if not os.environ.get("NIRI_SOCKET"):
        # A stale socket can remain after a crash. Only accept live IPC.
        for path in sorted(root.glob("niri.*.sock")):
            if not owned_socket(path):
                continue
            try:
                if request(str(path), b'"Version"\n')["Ok"]["Version"]:
                    os.environ["NIRI_SOCKET"] = str(path)
                    break
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return root / "secondseat"


def ipc(command):
    path = os.environ.get("NIRI_SOCKET")
    if not path:
        raise ValueError("NIRI_SOCKET is unset")
    reply = request(path, json.dumps(command).encode() + b"\n")
    if "Err" in reply:
        raise ValueError(reply["Err"])
    return reply["Ok"][command]


def agent():
    status = ipc("AgentStatus")
    return {"seat": status.get("seat"), "overlay_version": status.get("overlay_version"),
            "required_version": OVERLAY_VERSION}


def outputs():
    return {"active": [{"name": name, "scale": output["logical"]["scale"]}
                       for name, output in ipc("Outputs").items() if output.get("logical")]}


def broker(directory):
    if SOCKET_DIR:
        directory = Path(SOCKET_DIR)
    if directory is None:
        raise ValueError("Missing or unsafe runtime directory")
    for name in ("control.sock", "broker.sock", "secondseat.sock"):
        path = directory / name
        if owned_socket(path) or (SOCKET_DIR and path.is_socket()):
            health = request(str(path), b"/\0health\0")
            break
    else:
        raise ValueError("No broker socket in runtime directory")
    if not health.get("ok"):
        raise ValueError(health.get("error", "Unhealthy broker"))
    pid = int(health["daemon_pid"])
    pages = int(Path(f"/proc/{pid}/statm").read_text().split()[1])
    return {"pid": pid, "mode": health["mode"], "rss_mb": round(pages * os.sysconf("SC_PAGE_SIZE") / 2**20, 2)}


def bus_check(name):
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise ValueError("No session bus")
    import dbus
    bus = dbus.SessionBus(private=True)
    if name == "at_spi":
        # A reachable registry is independent of whether toolkits publish
        # their trees. Keep the two diagnostics distinct, even on older buses.
        try:
            enabled = bool(bus.call_blocking("org.a11y.Bus", "/org/a11y/bus",
                "org.freedesktop.DBus.Properties", "Get", "ss", ("org.a11y.Status", "IsEnabled"), timeout=1))
        except dbus.DBusException:
            enabled = None
        address = bus.call_blocking("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus",
                                    "GetAddress", "", (), timeout=1)
        bus = dbus.bus.BusConnection(address)
        bus.set_exit_on_disconnect(False)
        identifier = bus.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                       "org.freedesktop.DBus", "GetId", "", (), timeout=1)
        result = {"reachable": bool(identifier), "toolkit_enabled": enabled}
        if not enabled:
            state = "disabled" if enabled is False else "unknown"
            result["hint"] = (
                f"Toolkit accessibility is {state}. Firefox, Chromium and Qt6 may expose zero AT-SPI nodes. "
                "Enable services.secondseat.enableAccessibility or run "
                "busctl --user set-property org.a11y.Bus /org/a11y/bus org.a11y.Status IsEnabled b true "
                "and relaunch applications with ACCESSIBILITY_ENABLED=1 and QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1. "
                "For Chromium, use --force-renderer-accessibility if needed.")
        return result
    bus.call_blocking("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                      "org.freedesktop.DBus.Peer", "Ping", "", (), timeout=1)
    return {"reachable": True}


def fonts():
    families = {}
    for alias in ("sans", "monospace", "serif"):
        family, path = subprocess.check_output(
            ["fc-match", "-f", "%{family[0]}\n%{file}", alias], text=True, timeout=2).split("\n", 1)
        if not family or not os.access(path, os.R_OK):
            raise ValueError(f"No readable {alias} face")
        families[alias] = family
    return {"families": families}


def main():
    directory = discover()
    checks = {}

    def check(name, probe, hint, valid=bool):
        try:
            fields = probe()
            ok = bool(valid(fields))
        except Exception as error:
            fields, ok = {"error": str(error)[:300]}, False
        checks[name] = {"ok": ok, **fields}
        if not ok:
            checks[name]["hint"] = hint

    check("niri_ipc", lambda: {"version": ipc("Version")}, "Run inside Niri with NIRI_SOCKET exported.")
    check("agent", agent, "Select niri-with-agent-seat and restart the graphical session.",
          lambda a: a["seat"] == "niri-agent" and a["overlay_version"] == OVERLAY_VERSION)
    check("outputs", outputs, "Enable a display in the Niri configuration.", lambda o: o["active"])
    check("broker", lambda: broker(directory), "Check systemctl --user status secondseat.service and its session environment.",
          lambda b: b["mode"] == "agent-seat")
    check("at_spi", lambda: bus_check("at_spi"), "Install at-spi2-core and python-dbus and enable accessibility.",
          lambda b: b["reachable"])
    check("portal", lambda: bus_check("portal"), "Check xdg-desktop-portal.service and its Niri backend.")
    check("fonts", fonts, "Install fontconfig and scalable sans, serif and monospace fonts.")
    ok = all(c["ok"] for c in checks.values())
    print(json.dumps({"ok": ok, "checks": checks}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
