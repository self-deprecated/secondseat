"""Runs in the guest as desk; see test-vm."""
import atexit
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest

CLI = "/opt/secondseat/bin/secondseat"
DIR = tempfile.mkdtemp(prefix="secondseat-test-")
atexit.register(shutil.rmtree, DIR, ignore_errors=True)  # /tmp can be in memory


def cli(*args):
    p = subprocess.run([CLI, *map(str, args)], capture_output=True, text=True, timeout=30)
    reply = json.loads(p.stdout)
    assert (p.returncode == 0) == reply["ok"], p
    return reply


def grant(app_ids=("t-a",), ttl=30, **scope):
    return cli("grant", "create", "--scope", json.dumps({"app_ids": list(app_ids), **scope}), "--ttl", ttl)["grant_id"]


def act(gid, **action):
    return cli("act", "--grant", gid, "--json", json.dumps(action))


def windows():
    return cli("windows")["windows"]


def run_task(gid, **spec):
    path = os.path.join(DIR, f"spec-{time.monotonic_ns()}.json")
    with open(path, "w") as f:
        json.dump(spec, f)
    return cli("run-task", "--grant", gid, "--spec", path)


def wait(fn, timeout=5):
    end = time.monotonic() + timeout
    pause = .004
    while not (value := fn()):
        assert time.monotonic() < end, "timed out"
        time.sleep(pause)
        pause = min(.02, pause * 1.5)
    return value


def read(path):
    with open(path) as f:
        return f.read()


def release_locker(locker):
    # The ready byte means the compositor is locked. The process may
    # still be setting up its SIGUSR1 handler. A premature signal can
    # kill swaylock, leaving an intentionally locked desktop behind.
    def ready():
        if locker.poll() is not None:
            raise AssertionError(f"swaylock exited early: {locker.returncode}")
        status = read(f"/proc/{locker.pid}/status").splitlines()
        return any(int(line.split()[1], 16) & (1 << (signal.SIGUSR1 - 1))
                   for line in status if line.startswith(("SigCgt:", "SigBlk:")))
    wait(ready)
    locker.send_signal(signal.SIGUSR1)
    assert locker.wait(timeout=5) == 0, "swaylock did not exit cleanly"


DIALOG_APP = """
import gi, os, sys
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk
app = Gtk.Application(application_id="t.dialog", flags=32)
status = Gtk.Label(label="idle")
def save(_):
    d = Gtk.Window(transient_for=app.get_active_window(), modal=True, title="Save it")
    box, name, go = Gtk.Box(orientation=1), Gtk.Entry(), Gtk.Button(label="Store")
    def store(_):
        open(os.path.join(sys.argv[1], name.get_text()), "w").write("data")
        d.close()
    go.connect("clicked", store)
    box.append(name); box.append(go); d.set_child(box); d.present()
def activate(app):
    w = Gtk.ApplicationWindow(application=app, title="Items")
    box, rows, sw = Gtk.Box(orientation=1), Gtk.Box(orientation=1), Gtk.ScrolledWindow(vexpand=True)
    b = Gtk.Button(label="Save..."); b.connect("clicked", save)
    box.append(b); box.append(status); sw.set_child(rows); box.append(sw); w.set_child(box)
    for i in range(1, 61):
        b = Gtk.Button(label="Twin" if i in (30, 31) else f"Entry {i:02d}")
        b.connect("clicked", lambda b: status.set_label("Picked " + b.get_label()[-2:]))
        rows.append(b)
    w.present()
app.connect("activate", activate)
app.run([])
"""


TRANSFER_APP = r"""
import gi, sys
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk
from pathlib import Path
name, directory = sys.argv[1:]
root = Path(directory)
app = Gtk.Application(application_id=name, flags=32)
def activate(app):
    win = Gtk.ApplicationWindow(application=app, title=name)
    win.set_decorated(False)
    win.set_default_size(360, 360)
    area = Gtk.Label(label=name)
    win.set_child(area)
    keys = Gtk.EventControllerKey()
    win.add_controller(keys)
    clip = win.get_clipboard()
    if name.endswith("Source"):
        drag = Gtk.DragSource(actions=Gdk.DragAction.COPY)
        def prepare(*args):
            (root / "started").touch()
            return Gdk.ContentProvider.new_for_value((root / "token").read_text())
        drag.connect("prepare", prepare)
        area.add_controller(drag)
        def copy(_, key, code, mods):
            if key == Gdk.KEY_c and mods & Gdk.ModifierType.CONTROL_MASK:
                providers = [Gdk.ContentProvider.new_for_bytes(mime, GLib.Bytes.new((root / ext).read_bytes()))
                             for mime, ext in (("image/png", "png"), ("text/html", "html"))]
                clip.set_content(Gdk.ContentProvider.new_union(providers))
                return True
        keys.connect("key-pressed", copy)
    else:
        drop = Gtk.DropTarget.new(str, Gdk.DragAction.COPY)
        def receive(_, value, x, y):
            # Existence signals delivery. Publish only after closing the file.
            pending = root / "drop.part"
            pending.write_text(f"{value} {x} {y}")
            pending.replace(root / "drop")
            return True
        def entering(*args):
            (root / "entered").touch()
            return Gdk.DragAction.COPY
        drop.connect("enter", entering)
        drop.connect("drop", receive)
        area.add_controller(drop)
        def ready(clip, result, path):
            try:
                stream, mime = clip.read_finish(result)
                clip.get_display().flush()
                data = bytearray()
                while chunk := stream.read_bytes(16384, None).get_data():
                    data.extend(chunk)
            except GLib.Error:
                data = b""
            # The reader uses existence as the completion signal. Publish
            # after close, even for an empty or multi-page clipboard result.
            pending = path.with_suffix(".part")
            pending.write_bytes(data)
            pending.replace(path)
        def paste(_, key, code, mods):
            types = {Gdk.KEY_v: ("image/png", "received.png"), Gdk.KEY_h: ("text/html", "received.html"),
                     Gdk.KEY_t: ("text/plain;charset=utf-8", "human")}
            if key in types and mods & Gdk.ModifierType.CONTROL_MASK:
                mime, path = types[key]
                clip.read_async([mime], 0, None, ready, root / path)
                return True
        keys.connect("key-pressed", paste)
    win.present()
app.connect("activate", activate)
app.run([])
"""


def independent(test):
    """Opt in only for PID-scoped cases with no focus, pixel or session dependencies."""
    test.independent = True
    return test


class ParallelCases(unittest.TestSuite):
    def run(self, result, debug=False):
        if debug or result.failfast or result.buffer:
            return super().run(result, debug)
        from concurrent.futures import ThreadPoolExecutor

        class Outcome(unittest.TestResult):
            # Keep original tracebacks. Only the main thread touches the
            # runner's counters, output stream and fail/skip bookkeeping.
            def __init__(self):
                super().__init__()
                self.events = []

            def addSuccess(self, test):
                self.events.append((result.addSuccess, (test,)))

            def addFailure(self, test, err):
                self.events.append((result.addFailure, (test, err)))

            def addError(self, test, err):
                self.events.append((result.addError, (test, err)))

            def addSkip(self, test, reason):
                self.events.append((result.addSkip, (test, reason)))

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [(test, pool.submit(test.run, Outcome())) for test in self]
            for test, job in jobs:
                result.startTest(test)
                for report, args in job.result().events:
                    report(*args)
                result.stopTest(test)
        return result


def load_tests(loader, tests, pattern):
    cases = loader.loadTestsFromTestCase(Edge)
    parallel, serial = ParallelCases(), unittest.TestSuite()
    for test in cases:
        method = getattr(test, test._testMethodName)
        (parallel if getattr(method, "independent", False) else serial).addTest(test)
    return unittest.TestSuite([parallel, serial])


def editor_env():
    """Private keyfile and recent-file writes on tmpfs, even during heavy disk I/O."""
    root = tempfile.mkdtemp(dir=DIR)
    config = os.path.join(root, "config")
    settings = os.path.expanduser("~/.config/glib-2.0")
    if os.path.isdir(settings):
        shutil.copytree(settings, os.path.join(config, "glib-2.0"))
    # The editor fixtures all use plain text. Use the same startup path
    # as edit_note so they needn't scan the full syntax catalogue.
    import sys
    if "/opt/secondseat/lib" not in sys.path:
        sys.path.insert(0, "/opt/secondseat/lib")
    import tasks
    return dict(os.environ, XDG_CONFIG_HOME=config, XDG_DATA_HOME=root + "/data",
                XDG_DATA_DIRS=tasks.plain_text_dirs(root), TMPDIR=root)


def browser_env():
    return dict(os.environ, TMPDIR=DIR, GSK_RENDERER="cairo", WEBKIT_DISABLE_COMPOSITING_MODE="1",
                WEBKIT_DISABLE_DMABUF_RENDERER="1", XDG_CONFIG_HOME="/opt/secondseat/lib/browser-config")


class Edge(unittest.TestCase):
    def setUp(self):
        self.procs = []
        self.spawned = []
        self.app = "t-" + self._testMethodName
        self.independent = getattr(getattr(self, self._testMethodName), "independent", False)

    def tearDown(self):
        for wid in self.spawned:
            self.close_spawned(wid)
        for p in self.procs:
            p.kill()
        for p in self.procs:
            p.wait()
        pids = {p.pid for p in self.procs}
        wait(lambda: not any(w["pid"] in pids or
                             (not self.independent and (w["app_id"] or "").startswith("t-"))
                             for w in windows()))
        self.assertTrue(cli("health")["ok"])

    def terminal(self, app_id):
        """A terminal that logs everything typed into it. Returns (window id, log path)."""
        log = os.path.join(DIR, f"{app_id}-{time.monotonic_ns()}.log")
        p = subprocess.Popen(["foot", "--app-id", app_id, "sh", "-c",
                              f"stty -icanon min 1; : > {log}; exec cat >> {log}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid and w["app_id"] == app_id), None))
        wait(lambda: os.path.exists(log))
        return wid, log

    def spaces(self):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(4)
            sock.connect(os.environ["NIRI_SOCKET"])
            sock.sendall(b'"Workspaces"\n')
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline())["Ok"]["Workspaces"]

    def clean_agent_workspace(self):
        if all(w["name"] != "agent" for w in self.spaces()):
            self.addCleanup(subprocess.run, ["niri", "msg", "action", "unset-workspace-name", "agent"])
            return True
        return False

    def close_spawned(self, w):
        if any(win["id"] == w for win in windows()):
            subprocess.run(["niri", "msg", "action", "close-window", "--id", str(w)], check=True)
            wait(lambda: all(win["id"] != w for win in windows()))

    def spawn_window(self, gid, *args):
        reply = cli("spawn", "--grant", gid, *args)
        self.assertTrue(reply["ok"], reply)
        self.spawned.append(reply["window_id"])
        return reply["window_id"]

    def test_shared_kitty(self):
        """Two OS windows on one wl_keyboard. Interleave physical and synthetic keys."""
        self.clean_agent_workspace()
        app = "t-pair-" + os.urandom(5).hex()
        primary = next(w for w in self.spaces() if w["is_focused"])
        if not any(w["name"] == "agent" for w in self.spaces()):
            empty = next(w for w in self.spaces() if w["output"] == primary["output"]
                         and not w["is_focused"] and w["active_window_id"] is None)
            subprocess.run(["niri", "msg", "action", "set-workspace-name", "--workspace",
                            str(empty["idx"]), "agent"], check=True)

        def open_window(title):
            path = os.path.join(DIR, title)
            p = subprocess.Popen(["kitty", "--single-instance", "--instance-group", app, "--class", app,
                                  "--title", title, "--config", "NONE", "-o", "linux_display_server=wayland",
                                  "-o", "confirm_os_window_close=0", "sh", "-c",
                                  f"stty raw -echo; exec cat >{path}"], stdout=-3, stderr=-3)
            self.procs.append(p)
            win = wait(lambda: next((w for w in windows() if w["app_id"] == app and w["title"] == title), None))
            wait(lambda: os.path.exists(path))
            return win, path

        a, human = open_window("human-tty")
        b, agent = open_window("agent-tty")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(a["pid"], self.procs[0].pid)
        self.assertEqual(a["pid"], b["pid"])
        subprocess.run(["niri", "msg", "action", "move-window-to-workspace", "agent",
                        "--window-id", str(b["id"]), "--focus", "false"], check=True)
        def focused():
            return next((w["id"] for w in windows() if w["is_focused"]), None)
        wait(lambda: focused() == a["id"])
        pair = {w["id"]: w for w in windows()}
        self.assertEqual(pair[a["id"]]["workspace_id"], primary["id"])
        self.assertEqual(pair[b["id"]]["workspace_name"], "agent")
        secret = "private-" + os.urandom(12).hex()
        self.procs.append(subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret]))
        def clipboard():
            return subprocess.run(["wl-paste", "--seat", "seat0", "-n"], capture_output=True, text=True).stdout
        wait(lambda: clipboard() == secret)
        gid = grant([app])
        self.addCleanup(cli, "grant", "revoke", "--id", gid)

        def send(**action):
            r = act(gid, window_id=b["id"], **action)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["delivery"], "seat0-fallback")
            self.assertEqual(focused(), a["id"])

        observer = self.watch("--window-id", a["id"])
        expected = ""
        if os.environ.get("NIRI_TEST_QMP"):
            print("test-input-human", flush=True)
            wait(lambda: read(human))
        for part in ("BUILD", "-42", " ø", " ready"):
            send(type="type", text=part)
            expected += part
            wait(lambda: read(agent) == expected)
        send(type="key", combo="ctrl+shift+v")
        send(type="type", text="!")
        wait(lambda: read(agent).endswith("!"))
        if os.environ.get("NIRI_TEST_QMP"):
            print("test-input-keyboard", flush=True)
            wait(lambda: len(read(human)) >= 6)
        self.assertEqual(read(human), "humanh" if os.environ.get("NIRI_TEST_QMP") else "")
        self.assertEqual(read(agent), expected + "!")
        self.assertEqual(clipboard(), secret)
        self.assertEqual(focused(), a["id"])
        self.assertEqual(act(gid, type="type", window_id=a["id"], text="no")["error"], "human_active")
        # Also catch a transient compositor focus change between two batches.
        while select.select([observer.stdout], [], [], .025)[0]:
            event = json.loads(observer.stdout.readline())
            self.assertNotEqual(event["kind"], "focus_changed", event)
        self.assertEqual(read(human), "humanh" if os.environ.get("NIRI_TEST_QMP") else "")
        self.assertEqual(read(agent), expected + "!")

    def test_spawn_kitty_zero_flash(self):
        """Read WS1 throughout both launches. Check real terminal bytes in both directions."""
        self.clean_agent_workspace()
        log = os.path.join(DIR, "seat0")
        self.procs.append(subprocess.Popen(["foot", "--app-id", "t-human", "sh", "-c",
            f"stty -icanon min 1 -echo; printf '\\033[?25lHuman workspace'; exec cat >{log}"],
            stdout=-3, stderr=-3))
        human = wait(lambda: next((w for w in windows() if w["app_id"] == "t-human" and w["is_focused"]), None))
        wait(lambda: os.path.exists(log))
        # Fill WS1 with a static tiled column. A pre-existing application
        # can animate beside a half-width terminal. Keep testing the full
        # output, including annotations, with normal tiling still enabled.
        subprocess.run(["niri", "msg", "action", "set-column-width", "100%"], check=True)
        secret = "seat0-" + os.urandom(8).hex()
        self.procs.append(subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret]))
        def clipboard():
            return subprocess.run(["wl-paste", "--seat", "seat0", "-n"], capture_output=True, text=True).stdout
        wait(lambda: clipboard() == secret)
        gid = grant(["t-kitty", "t-foot"])
        token = "grüße-åøé"
        back = "éøßüå93"
        f_log, k_log, marker, click = (os.path.join(DIR, x) for x in ("foot", "kitty", "marker", "click"))
        # Enable SGR mouse events for the click, then let Kitty handle the
        # drag itself. Use the actual terminal cell dimensions for selection.
        program = r"""
import os, sys, tty, termios, struct, fcntl
tty.setraw(0)
rows,cols,width,height=struct.unpack("HHHH",fcntl.ioctl(0,termios.TIOCGWINSZ,bytes(8)))
def put(s): os.write(1,s.encode())
# Kitty must acknowledge each mouse mode change before the test injects
# another gesture. A successful write to the PTY only queues the bytes.
def sync():
    put("\033[6n")
    report=b""
    while not report.endswith(b"R"): report += os.read(0,128)
put("\033[?1000h\033[?1006h")
sync()
open(sys.argv[1],"w").write(str(width/cols))
data=b""
while not data.endswith(b"m"): data += os.read(0,128)
put("\033[?1000l\033[?1006l\033[H\033[2J"+sys.argv[4]+"\r\n")
sync()
open(sys.argv[2],"wb").write(data)
with open(sys.argv[3],"wb",buffering=0) as f:
    while True: f.write(os.read(0,512))
"""
        script = os.path.join(DIR, "click.py")
        with open(script, "w") as file:
            file.write(program)
        def screenshot():
            path = os.path.join(DIR, "ws1.png")
            self.assertTrue(cli("capture", "--fresh", "--include-overlay", "--out", path)["ok"])
            with open(path, "rb") as f:
                return f.read()
        # Confirm layout and actual commits before the reference capture.
        wait(lambda: any(w["id"] == human["id"] and w["geometry"][2] > 0 for w in windows()))
        self.assertTrue(cli("wait", "--window-id", human["id"], "--mode", "stable",
                            "--stable-ms", 35, "--timeout-ms", 2500)["ok"])
        with socket.socket(socket.AF_UNIX) as events:
            events.connect(os.environ["NIRI_SOCKET"])
            events.sendall(b'"EventStream"\n')
            stream = events.makefile("rb")
            with stream:
                wait(lambda: "WindowsChanged" in json.loads(stream.readline()))
                reference = screenshot()
                stop = threading.Event()
                samples = []
                def observe():
                    try:
                        while not stop.is_set():
                            samples.append(screenshot() == reference)
                    except Exception:
                        samples.append(False)
                watcher = threading.Thread(target=observe)
                watcher.start()
                try:
                    k = self.spawn_window(gid, "--", "kitty", "--class", "t-kitty", "--config", "NONE",
                        "-o", "linux_display_server=wayland", "-o", "placement_strategy=top-left",
                        "-o", "confirm_os_window_close=0", "sh")
                    f = self.spawn_window(gid, "--", "foot", "--app-id", "t-foot", "-o", "font=monospace:size=12",
                        "sh", "-c", f"stty -icanon min 1 -echo; printf '{back}\\r\\n'; exec cat >{f_log}")
                    wait(lambda: os.path.exists(f_log))
                finally:
                    stop.set()
                    watcher.join(5)
                self.assertGreater(len(samples), 3)
                self.assertTrue(all(samples), f"{samples.count(False)} of {len(samples)} WS1 frames changed")
                self.assertEqual(screenshot(), reference)
                # A round trip on the same socket isn't allowed in event mode.
                # Drain every queued event, including any transient focus change.
                events.settimeout(.025)
                changes = []
                try:
                    for line in stream:
                        ev = json.loads(line)
                        if ("WindowFocusChanged" in ev or "WorkspaceActivated" in ev
                            or ev.get("WindowOpenedOrChanged", {}).get("window", {}).get("is_focused")):
                            changes.append(ev)
                except socket.timeout:
                    pass
                self.assertEqual(changes, [])
        agent = next(w for w in self.spaces() if w["name"] == "agent")
        self.assertFalse(agent["is_active"])
        self.assertEqual({w["id"] for w in windows() if w["workspace_id"] == agent["id"] and w["id"] in (k,f)}, {k,f})
        def send(wid, **a):
            r = act(gid, window_id=wid, **a)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["delivery"], "seat0-fallback" if wid == k else "agent-seat")
        if os.environ.get("NIRI_TEST_QMP"):
            print("test-input-keyboard", flush=True)
            wait(lambda: read(log) == "h")
        summary = cli("status")
        self.assertNotIn(gid, json.dumps(summary))
        current, = [g for g in summary["grants"] if g["id"] == gid[:8]]
        for wid, app in ((k, "t-kitty"), (f, "t-foot")):
            self.assertIn(dict(window_id=wid, app_id=app, workspace="agent", state="running",
                               workspace_id=agent["id"], workspace_name="agent", output=agent["output"]),
                          current["windows"])
        send(k, type="type", text=f"python3 {script} {marker} {click} {k_log} {token}\n")
        cell = float(wait(lambda: os.path.exists(marker) and read(marker)))
        send(k, type="click", x=1, y=2)
        wait(lambda: os.path.exists(click) and read(click))
        self.assertEqual(read(click), "\033[<0;1;1M\033[<0;1;1m")
        send(k, type="drag", x1=1, y1=6, x2=round(cell*(len(token)-.2)), y2=6)
        send(k, type="key", combo="ctrl+shift+c")
        self.assertEqual(subprocess.run(["wl-paste", "--seat", "niri-agent", "-n"], capture_output=True, text=True).stdout, token)
        send(f, type="key", combo="ctrl+shift+v")
        wait(lambda: read(f_log))
        self.assertEqual(read(f_log), token)
        send(f, type="drag", x1=1, y1=6, x2=68, y2=6)
        send(f, type="key", combo="ctrl+shift+c")
        self.assertEqual(subprocess.run(["wl-paste", "--seat", "niri-agent", "-n"], capture_output=True, text=True).stdout, back)
        send(k, type="key", combo="ctrl+shift+v")
        wait(lambda: read(k_log))
        self.assertEqual(read(k_log), back)
        self.assertEqual(clipboard(), secret)
        self.assertEqual(read(log), "h" if os.environ.get("NIRI_TEST_QMP") else "")
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human["id"])
        subprocess.run(["niri", "msg", "action", "focus-workspace", "agent"], check=True)
        try:
            wait(lambda: any(w["is_focused"] and w["id"] in (k, f) for w in windows()))
            visible = [w for w in windows() if w["id"] in (k, f)]
            self.assertEqual(len(visible), 2)
            self.assertTrue(all(w["geometry"][2] > 0 for w in visible))
            subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(k)], check=True)
            wait(lambda: any(w["is_focused"] and w["id"] == k for w in windows()))
            self.assertEqual(act(gid, window_id=k, type="type", text="blocked")["error"], "human_active")
            self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
            self.assertEqual(read(k_log), back)
            self.assertEqual(clipboard(), secret)
        finally:
            subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(human["id"])], check=True)

    def test_spawn_unsuspended_no_devices(self):
        # A v6 client with no input resources. Inspect the protocol array
        # itself and count callbacks without polling captures or sending input.
        code = r"""
#define _GNU_SOURCE
#include <sys/mman.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include "xdg.h"
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm;
static struct wl_surface *surface;
static struct wl_buffer *buffer;
static FILE *logfile;
static void global(void *data, struct wl_registry *r, uint32_t name, const char *iface, uint32_t version) {
    if (!strcmp(iface, "wl_compositor")) compositor = wl_registry_bind(r,name,&wl_compositor_interface,1);
    if (!strcmp(iface, "wl_shm")) shm = wl_registry_bind(r,name,&wl_shm_interface,1);
    if (!strcmp(iface, "xdg_wm_base") && version >= 6) wm = wl_registry_bind(r,name,&xdg_wm_base_interface,6);
}
static const struct wl_registry_listener registry = { .global = global };
static void frame(void *data, struct wl_callback *cb, uint32_t time);
static const struct wl_callback_listener frames = { .done = frame };
static void frame(void *data, struct wl_callback *cb, uint32_t time) {
    if (cb) { wl_callback_destroy(cb); fputc('F', logfile); }
    wl_callback_add_listener(wl_surface_frame(surface), &frames, NULL);
    wl_surface_commit(surface);
}
static void configure(void *data, struct xdg_surface *s, uint32_t serial) {
    xdg_surface_ack_configure(s,serial);
    if (buffer) {
        wl_surface_attach(surface,buffer,0,0);
        wl_surface_damage(surface,0,0,64,64);
        buffer = NULL;
        frame(NULL,NULL,0);
    }
}
static void state(void *data, struct xdg_toplevel *t, int w, int h, struct wl_array *states) {
    uint32_t *s;
    wl_array_for_each(s,states) if (*s == XDG_TOPLEVEL_STATE_SUSPENDED) fputc('S',logfile);
    fputc('C',logfile);
}
static void close_window(void *data, struct xdg_toplevel *t) { _exit(0); }
static void bounds(void *data, struct xdg_toplevel *t, int w, int h) {}
static void capabilities(void *data, struct xdg_toplevel *t, struct wl_array *a) {}
static const struct xdg_surface_listener configs = { configure };
static const struct xdg_toplevel_listener tops = { state, close_window, bounds, capabilities };
int main(int argc, char **argv) {
    logfile=fopen(argv[1],"w");
    setbuf(logfile,NULL);
    struct wl_display *d = wl_display_connect(NULL);
    wl_registry_add_listener(wl_display_get_registry(d),&registry,NULL);
    wl_display_roundtrip(d);
    if (!wm) return 1;
    surface = wl_compositor_create_surface(compositor);
    struct xdg_surface *s = xdg_wm_base_get_xdg_surface(wm,surface);
    xdg_surface_add_listener(s,&configs,NULL);
    struct xdg_toplevel *t = xdg_surface_get_toplevel(s);
    xdg_toplevel_add_listener(t,&tops,NULL);
    xdg_toplevel_set_app_id(t,"t-frames");
    int fd = memfd_create("frame",0);
    if (ftruncate(fd,16384)) return 1;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm,fd,16384);
    buffer = wl_shm_pool_create_buffer(pool,0,64,64,256,WL_SHM_FORMAT_XRGB8888);
    wl_surface_commit(surface);
    while (wl_display_dispatch(d) >= 0) {}
}
"""
        xml = "/usr/share/wayland-protocols/stable/xdg-shell/xdg-shell.xml"
        for mode, name in (("client-header", "xdg.h"), ("private-code", "xdg.c")):
            subprocess.run(["wayland-scanner", mode, xml, name], cwd=DIR, check=True)
        subprocess.run(["cc", "-x", "c", "-", "xdg.c", "-o", "frame-probe", "-lwayland-client"],
                       cwd=DIR, input=code, text=True, check=True)
        self.clean_agent_workspace()
        log = os.path.join(DIR, "callbacks")
        gid = grant(["t-frames"])
        # The launcher forks. Only its child connects to Wayland.
        wid = self.spawn_window(gid, "--", "sh", "-c", '"$@" & wait', "_", os.path.join(DIR, "frame-probe"), log)
        self.assertFalse(next(w["is_focused"] for w in windows() if w["id"] == wid))
        wait(lambda: read(log).count("F") >= 8, timeout=1)
        self.assertIn("C", read(log))
        self.assertNotIn("S", read(log))
        self.assertEqual(act(gid, window_id=wid, type="key", combo="a")["error"], "no_keyboard")
        self.assertEqual(act(gid, window_id=wid, type="click", x=1, y=1)["error"], "no_pointer")
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        # Named agent workspace stays awake after revoke. Also exercise a
        # grant covering another named workspace without sending any input.
        baseline = read(log).count("F")
        wait(lambda: read(log).count("F") >= baseline + 6, timeout=1)
        name = "probe-" + os.urandom(4).hex()
        self.addCleanup(subprocess.run, ["niri", "msg", "action", "unset-workspace-name", name])
        other = self.spawn_window(grant(["t-frames"]), "--workspace", name, "--", os.path.join(DIR, "frame-probe"), log+"2")
        ws = next(w for w in self.spaces() if w["name"] == name)
        self.assertEqual(ws["active_window_id"], other)
        self.assertFalse(ws["is_active"])
        wait(lambda: read(log+"2").count("F") >= 8, timeout=1)
        self.assertNotIn("S", read(log)+read(log+"2"))

    def test_spawn_mcp_foreground_and_scope(self):
        self.clean_agent_workspace()
        human, _ = self.terminal("t-human")
        gid = grant(["t-foot"])
        argv = ["foot", "--app-id", "t-foot", "sh", "-c", "exec sleep 12"]
        self.assertEqual(cli("spawn", "--grant", grant(allow=["observe"]), "--", *argv)["error"], "out_of_scope")
        self.assertEqual(cli("spawn", "--grant", grant(), "--foreground", "--", *argv)["error"], "out_of_scope")
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human)
        req = {"id": 1, "jsonrpc": "2.0", "method": "tools/call",
               "params": {"name": "spawn", "arguments": {"grant_id": gid, "argv": argv,
                          "foreground": True, "workspace": "current", "wait_window_ms": 4000}}}
        line = subprocess.check_output([CLI, "mcp-stdio"], input=json.dumps(req)+"\n", text=True, timeout=6)
        result = json.loads(line)["result"]
        reply = json.loads(result["content"][0]["text"])
        self.assertTrue(reply["ok"], reply)
        wid = reply["window_id"]
        self.spawned.append(wid)
        wait(lambda: any(w["id"] == wid and w["is_focused"] for w in windows()))
        self.assertEqual(reply["workspace_id"], next(w["workspace_id"] for w in windows() if w["id"] == human))
        event = cli("audit", "--grant", gid)["events"][-1]
        self.assertEqual((event["kind"], event["window_id"], event["ok"]), ("spawn", wid, True))
        self.assertNotIn(argv[-1], str(event))
        self.assertEqual(cli("spawn", "--grant", gid, "--", "/no/such/application")["error"], "exec_failed")
        # A late client must not steal focus after the foreground wait fails.
        gate = os.path.join(DIR, "late-window")
        late = cli("spawn", "--grant", gid, "--foreground", "--wait-window-ms", 50, "--",
                   "sh", "-c", 'while [ ! -e "$0" ]; do sleep .01; done; exec "$@"', gate, *argv)
        open(gate, "w").close()
        self.assertEqual(late["error"], "window_timeout")
        other = wait(lambda: next((w for w in windows() if w["app_id"] == "t-foot" and w["id"] != wid), None))
        self.spawned.append(other["id"])
        self.assertEqual(other["workspace_id"], next(w["id"] for w in self.spaces() if w["name"] == "agent"))
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), wid)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertEqual(cli("spawn", "--grant", gid, "--", *argv)["error"], "revoked")

    def test_types_into_unfocused_window_only(self):
        a, log_a = self.terminal("t-a")
        b, log_b = self.terminal("t-b")
        self.assertTrue(act(grant(), type="type", text="only-a", window_id=a)["ok"])
        wait(lambda: read(log_a) == "only-a")
        self.assertEqual(read(log_b), "")
        self.assertTrue(next(w for w in windows() if w["id"] == b)["is_focused"])

    def test_tiled_window_geometry(self):
        a, _ = self.terminal("t-a")
        b, _ = self.terminal("t-b")
        def adjacent():
            layouts = {w["id"]: w["geometry"] for w in windows() if not w["is_floating"]}
            ax, ay, width, height = layouts[a]
            bx, by, _, _ = layouts[b]
            return (None not in (ax, ay, bx, by) and width > 0 and height > 0
                    and bx >= ax + width and by == ay)
        wait(adjacent)

    def test_scope(self):
        self.terminal("t-a")
        b, log_b = self.terminal("t-b")
        gid = grant()
        for action in ({"type": "type", "text": "x"}, {"type": "click", "x": 50, "y": 50}, {"type": "focus"}):
            self.assertEqual(act(gid, **action, window_id=b)["error"], "out_of_scope")
        self.assertEqual(act(gid, type="type", text="x")["error"], "missing_window")
        self.assertEqual(act(grant(allow=["observe"]), type="key", combo="a", window_id=b)["error"], "out_of_scope")
        self.assertEqual(read(log_b), "")

    @independent
    def test_bad_requests(self):
        a, _ = self.terminal(self.app)
        gid = grant([self.app])
        self.assertEqual(act(gid, type="type", text="x", window_id=999999)["error"], "stale_window")
        self.assertEqual(act(gid, type="click", x=5000, y=5, window_id=a)["error"], "outside_window")
        self.assertEqual(act(gid, type="click", x=10, y=10, count=0, window_id=a)["error"], "invalid_click_count")
        self.assertFalse(act(gid, type="scroll", x=50, y=50, dy=float("nan"), window_id=a)["ok"])
        self.assertFalse(act(gid, type="drag", x1=5, y1=5, x2=50, y2=50, steps=-1, window_id=a)["ok"])
        self.assertEqual(act(gid, type="type", text="\x01", window_id=a)["error"], "unsupported_control U+0001")
        self.assertIn("unknown_key", act(gid, type="key", combo="ctrl+nope", window_id=a)["error"])
        self.assertEqual(act("nope", type="move", x=1, y=1)["error"], "unknown_grant")
        self.assertFalse(cli("capture", "--out", "/nonexistent/x.png")["ok"])
        self.assertEqual(cli("capture", "--out", "/dev/null", "--window-id", 999999)["error"], "stale_window")
        self.assertFalse(cli("bogus")["ok"])

    @independent
    def test_unicode_across_keymaps(self):
        a, log = self.terminal(self.app)
        text = "ABC!?naïve café € π XYZ🐧 " + "".join(chr(i) for i in range(0x410, 0x450)) + "END!"
        self.assertTrue(act(grant([self.app]), type="type", text=text, window_id=a)["ok"])
        self.assertTrue(act(grant([self.app]), type="type", text="lower", window_id=a)["ok"])
        wait(lambda: read(log).endswith("lower"))
        self.assertEqual(read(log), text + "lower")

    def test_background_fail_closed(self):
        a, log = self.terminal("t-a")
        b, _ = self.terminal("t-b")
        gid = grant()
        self.assertFalse(act(gid, type="focus", background=True, window_id=a)["ok"])
        for kind in ("web_form", "edit_note", "terminal_cmd"):
            r = run_task(gid, kind=kind, background=True)
            self.assertEqual(r["reason"], "background_window_required")
        self.assertEqual(run_task(gid, kind="terminal_cmd", window_id=b, command="no", marker_prefix="X:",
                                  background=True)["reason"], "out_of_scope")
        self.assertEqual(read(log), "")
        self.assertTrue(next(w for w in windows() if w["id"] == b)["is_focused"])

    def test_overlay_capture_and_stream(self):
        """Check visible output too, so drawing on saved PNGs alone cannot pass."""
        from PIL import Image
        self.isolate_output()
        wid, _ = self.terminal("t-a")
        target = ["--window-id", wid]
        path = os.path.join(DIR, "overlay.png")

        def pink(file):
            with Image.open(file) as im:
                return sum(n for n, (r, g, b) in im.convert("RGB").getcolors(im.width * im.height)
                           if r > 230 and g < 30 and b > 210)

        def capture(*args):
            r = cli("capture", "--out", path, *args)
            self.assertTrue(r["ok"], r)
            return pink(path)

        self.assertTrue(cli("overlay", "highlight", *target, "--bounds", "[25.5,50,175,48]",
                            "--color", "#ff00ff", "--ttl-ms", 8000)["ok"])
        self.assertGreater(capture(*target, "--include-overlay"), 300)
        self.assertEqual(capture(*target), 0)
        self.assertGreater(capture("--include-overlay"), 300)
        self.assertEqual(capture(), 0)
        for annotated in (True, False):
            extra = ["--include-overlay"] if annotated else []
            r = cli("stream", *target, *extra, "--frames", 3, "--out-dir", DIR)
            self.assertEqual(r.get("frames"), 3, r)
            for i in range(3):
                self.assertEqual(pink(os.path.join(DIR, f"frame_{i:03d}.png")) > 300, annotated)
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 1)
        self.assertEqual(capture(*target, "--include-overlay"), 0)
        self.assertEqual(capture("--include-overlay"), 0)

    # Prepare the next GTK process while the preceding test runs. Each
    # fixture has a fresh PID, no mapped surface until requested, and its
    # own AT-SPI connection. Never reuse an earlier test's widgets.
    pending_review = None

    @classmethod
    def tearDownClass(cls):
        if cls.pending_review:
            cls.pending_review.stdin.close()
            cls.pending_review.wait(timeout=5)
            cls.pending_review = None

    @staticmethod
    def prepare_review(wide=False):
        program = """
import gi, sys
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk
# Wait before constructing any accessible widget. A hidden toplevel
# created before a scale change can register stale bounds with AT-SPI.
path = sys.stdin.readline()
if not path:
    sys.exit(0)
Gtk.init()
provider = Gtk.CssProvider()
provider.load_from_string('''
window { background: #f6f7fb; color: #242339; font-family: "DejaVu Sans"; }
label.brand { font-size: 15px; font-weight: bold; color: #6445cd; }
label.title { font-size: 32px; font-weight: bold; letter-spacing: -1px; }
label.detail { font-size: 15px; color: #66647b; }
button { border-radius: 9px; background: white; font-size: 18px; font-weight: bold;
         border: 1px solid #d4d3e2; box-shadow: none; }
button.primary { background: #6445cd; color: white; }
''')
Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, 600)
win = Gtk.Window(title="Review")
win.set_decorated(False)
win.set_resizable(False)
board = Gtk.Fixed()
board.set_size_request(900 + int(sys.argv[1]), 420)
win.set_child(board)
def line(y, text, style):
    label = Gtk.Label(label=text)
    label.add_css_class(style)
    board.put(label, 48, y)
line(25, "STUDIO   /   DOCUMENTS", "brand")
line(70, "Project brief", "title")
line(119, "Design review   ·   Version 3   ·   All changes saved", "detail")
for j, name in enumerate(("Preview", "Share", "Export")):
    b = Gtk.Button(label=name)
    b.set_focusable(False)
    b.set_size_request(218, 56)
    if j == 2: b.add_css_class("primary")
    board.put(b, 61 + j * 280 + int(sys.argv[1]), 300)
def record_buttons(path):
    def record(_gesture, *args):
        with open(path, "a") as log:
            print(args[-1], file=log)
    controller = Gtk.GestureClick()
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("pressed", record, "button-press")
    controller.connect("released", record, "button-release")
    controller.connect("unpaired-release", record, "unpaired-release")
    win.add_controller(controller)
if path.strip():
    record_buttons(path.strip())
win.present()
GLib.MainLoop().run()
"""
        # Use the GTK software renderer for the synthetic review fixture.
        # It avoids starting a separate llvmpipe pool for each tiny window.
        # This fixture requires AT-SPI even on a desktop with the toolkit
        # default disabled. The pixel-only fixture explicitly opts out.
        return subprocess.Popen(["python3", "-c", program, "580" if wide else "0"], stdin=-1, text=True,
                                env=dict(os.environ, GSK_RENDERER="cairo", GTK_A11Y="atspi"))

    def review_window(self, button_log="", *, fresh_display=False, wide=False):
        # A GTK display initialized at the old scale can retain obsolete
        # accessibility bounds. Connect after each HiDPI scale change.
        if fresh_display:
            proc = self.prepare_review(wide)
        else:
            proc = Edge.pending_review or self.prepare_review()
            Edge.pending_review = None
        self.procs.append(proc)
        with proc.stdin:
            proc.stdin.write(button_log + "\n")
        if not fresh_display:
            Edge.pending_review = self.prepare_review()
        win = wait(lambda: next((w for w in windows() if w["pid"] == proc.pid), None))
        # Do not race a toolkit still joining the accessibility bus.
        wait(lambda: any(e["name"] == "Export" and e["bounds"][2] > 0
                         for e in cli("a11y", "--fresh", "--window-id", win["id"]).get("elements", [])))
        return win

    @independent
    def test_help_without_session(self):
        cmds = "doctor health status jump-agent windows grant spawn capture stream record a11y ocr find-text wait watch som act confirm point-out explain overlay run-task audit mcp-stdio"
        paths = ["", *cmds.split(), "grant create", "grant revoke", "grant revoke-all"]
        paths.extend("overlay " + sub for sub in "highlight spotlight callout status cursor clear".split())
        for path in paths:
            for option in ("--help", "-h"):
                out = subprocess.check_output([CLI, *path.split(), option], text=True, env={}, timeout=2)
                self.assertTrue(out.startswith("Usage: secondseat " + path), out)

    @independent
    def test_doctor_ssh(self):
        env = os.environ.copy()
        for key in ("NIRI_SOCKET", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        report = json.loads(subprocess.check_output([CLI, "doctor"], env=env, timeout=8))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["checks"]["broker"]["pid"], cli("health")["daemon_pid"])

    @independent
    def test_doctor(self):
        report = cli("doctor")
        self.assertTrue(report["ok"], report)
        checks = report["checks"]
        self.assertEqual(set(checks), {"niri_ipc", "agent", "outputs", "broker", "at_spi", "portal", "fonts"})
        self.assertEqual(checks["agent"]["seat"], "niri-agent")
        self.assertEqual(checks["agent"]["overlay_version"], 3)
        enabled = subprocess.check_output(["busctl", "--user", "get-property", "org.a11y.Bus",
            "/org/a11y/bus", "org.a11y.Status", "IsEnabled"], text=True).strip() == "b true"
        self.assertIs(checks["at_spi"]["toolkit_enabled"], enabled)
        if not enabled:
            self.assertIn("IsEnabled", checks["at_spi"]["hint"])
        self.assertGreater(checks["broker"]["rss_mb"], 0)
        self.assertEqual(checks["broker"]["pid"], cli("health")["daemon_pid"])
        self.assertTrue(all(o["scale"] > 0 for o in checks["outputs"]["active"]))
        self.assertIn("monospace", checks["fonts"]["families"])
        # A bad session must not hide independent checks.
        p = subprocess.run([CLI, "doctor"], env={**os.environ, "NIRI_SOCKET": "/nonexistent/niri"},
                           capture_output=True, text=True, timeout=8)
        self.assertEqual(p.returncode, 1)
        checks = json.loads(p.stdout)["checks"]
        self.assertTrue(checks["niri_ipc"]["hint"])
        self.assertFalse(checks["agent"]["ok"])
        self.assertTrue(checks["fonts"]["ok"])

    def annotated(self, wid, clean=False):
        from PIL import Image
        path = os.path.join(DIR, "guided.png")
        extra = [] if clean else ["--include-overlay"]
        self.assertTrue(cli("capture", "--window-id", wid, "--out", path, *extra)["ok"])
        with Image.open(path) as im:
            return im.convert("RGB")

    def test_visual_scroll(self):
        from PIL import ImageChops
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]], allow=["act"])
        before = self.annotated(wid, clean=True)
        for dx, dy in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
            r = act(gid, type="scroll", window_id=wid, x=450, y=210, dx=dx, dy=dy,
                    visual=True, animate_ms=20)
            self.assertTrue(r["ok"], r)
            marked = self.annotated(wid)
            # Check the white tip and violet trailing chevron in wheel coordinates.
            self.assertGreater(min(marked.getpixel((421 + dx*8, 210 + dy*8))), 220)
            red, green, blue = marked.getpixel((421 - dx, 210 - dy))
            self.assertGreater(blue - green, 60)
            self.assertLess(red, 210)
            self.assertIsNone(ImageChops.difference(before, self.annotated(wid, clean=True)).getbbox())
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertIsNone(ImageChops.difference(before, self.annotated(wid)).getbbox())

    def test_point_out_spotlight(self):
        from PIL import ImageChops
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]], allow=["observe"])
        before = self.annotated(wid, clean=True)
        args = ["point-out", "--window-id", wid, "--target", "Export", "--note", "Export a PDF",
                "--spotlight", "--animate-ms", 35]
        self.assertEqual(cli(*args, "--grant", grant())["error"], "out_of_scope")
        result = cli(*args, "--grant", gid)
        self.assertTrue(result.get("spotlight"), result)
        marked = self.annotated(wid)
        x, y, w, h = map(round, result["bounds"])
        area = x+1, y+1, x+w-1, y+h-1
        self.assertIsNone(ImageChops.difference(before.crop(area), marked.crop(area)).getbbox())
        self.assertLess(marked.getpixel((10, 10))[0], 175)
        self.assertGreater(sum(marked.crop((620, 180, 840, 290)).convert("L").histogram()[:65]), 3000)
        self.assertIsNone(ImageChops.difference(before, self.annotated(wid, clean=True)).getbbox())
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertIsNone(ImageChops.difference(before, self.annotated(wid)).getbbox())
        self.assertNotIn("Export", json.dumps(cli("audit", "--grant", gid)))

    def test_explain(self):
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]], allow=["observe"])
        def explain(items):
            return cli("explain", "--grant", gid, "--window-id", wid, "--targets", json.dumps(items))
        r = explain(["Preview", {"target": "Export", "note": "Download"}])
        self.assertEqual([s["step"] for s in r["steps"]], [1, 2])
        self.assertLess(r["steps"][0]["bounds"][0], r["steps"][1]["bounds"][0])
        scene = self.annotated(wid).tobytes()
        for bad in ([], ["Share", "Not on screen"], ["Preview"] * 9, [{"target": "Share", "extra": 1}]):
            self.assertFalse(explain(bad)["ok"])
        self.assertTrue(scene == self.annotated(wid).tobytes(), "failed lookup replaced the scene")
        self.assertEqual(cli("overlay", "clear", "--grant", gid)["cleared"], 4)
        self.assertTrue(explain(["Preview", "Share"])["ok"])
        self.assertTrue(explain(["Share"])["ok"])
        self.assertEqual(cli("overlay", "clear", "--grant", gid)["cleared"], 2)

    def test_explain_ownership(self):
        win = self.review_window()
        wid = win["id"]
        target = ["--window-id", wid]
        gid = grant([win["app_id"]], allow=["observe"])
        args = ["explain", *target, "--targets", '["Preview", "Export"]']
        self.assertEqual(cli(*args, "--grant", grant())["error"], "out_of_scope")
        # A caller's independent tag must survive both a scene update
        # and a revoke, even when it looks like a step number.
        self.assertTrue(cli("overlay", "highlight", *target, "--bounds", "[40,30,120,40]", "--id", 1)["ok"])
        self.assertTrue(cli(*args, "--grant", gid)["ok"])
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 1)
        self.assertEqual(cli(*args, "--grant", gid)["error"], "revoked")
        self.assertNotIn("Preview", json.dumps(cli("audit", "--grant", gid)))

    def test_spotlight(self):
        from PIL import Image, ImageChops
        win = self.review_window()
        target = ["--window-id", win["id"]]
        gid = grant([win["app_id"]], allow=["observe"])
        command = ["overlay", "spotlight", *target, "--bounds", "[621,300,218,56]",
                   "--color", "#14e7ab", "--note", "Export PDF"]
        path = os.path.join(DIR, "spotlight.png")

        def capture(*extra):
            r = cli("capture", "--out", path, *target, *extra)
            self.assertTrue(r["ok"], r)
            with Image.open(path) as im:
                return im.convert("RGB")

        clean = capture()

        def restored():
            self.assertIsNone(ImageChops.difference(clean, capture("--include-overlay")).getbbox())

        self.assertEqual(cli(*command, "--grant", grant())["error"], "out_of_scope")
        self.assertFalse(cli("overlay", "spotlight", *target, "--bounds", "[621,300,500,40]")["ok"])
        self.assertFalse(cli("overlay", "spotlight", *target, "--bounds", "[0,0,50,40]",
                             "--color", "#abczz0")["ok"])
        self.assertTrue(cli(*command, "--grant", gid)["ok"])
        marked = capture("--include-overlay")
        self.assertIsNone(ImageChops.difference(clean, capture()).getbbox())
        box = (621, 300, 839, 356)
        self.assertIsNone(ImageChops.difference(clean.crop(box), marked.crop(box)).getbbox())
        for x, y in ((18, 30), (876, 390), (450, 160)):
            for dark, bright in zip(marked.getpixel((x, y)), clean.getpixel((x, y))):
                self.assertAlmostEqual(dark / bright, .6, delta=.04)
        self.assertGreater(marked.getpixel((619, 330))[1], 190)
        self.assertGreater(sum(marked.crop((630, 195, 830, 285)).convert("L").histogram()[:65]), 4000)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["revoked"])
        restored()
        self.assertTrue(cli(*command, "--ttl-ms", 60)["ok"])
        time.sleep(.1)
        restored()
        self.assertTrue(cli(*command)["ok"])
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 1)
        restored()
        self.assertTrue(cli(*command)["ok"])
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                self.assertEqual(cli(*command)["error"], "locked")
            finally:
                release_locker(locker)
        wait(lambda: cli("windows")["ok"])
        restored()
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 0)

    def test_annotated_stream_on_idle_window(self):
        from PIL import Image, ImageChops
        win = self.review_window()
        target = ["--window-id", win["id"]]
        self.assertTrue(cli("overlay", "spotlight", *target, "--bounds", "[621,300,218,56]",
                            "--note", "Export PDF")["ok"])
        self.assertTrue(cli("overlay", "status", *target, "--text", "Agent active")["ok"])
        self.assertTrue(cli("overlay", "cursor", *target, "--x", 105, "--y", 80, "--animate-ms", 0)["ok"])
        self.assertTrue(cli("overlay", "cursor", *target, "--x", 735, "--y", 330,
                            "--animate-ms", 650, "--ripple")["ok"])
        frames = 25
        result = cli("stream", *target, "--frames", frames, "--include-overlay", "--out-dir", DIR)
        self.assertEqual(result.get("frames"), frames, result)
        # A commit timeout on this idle client used to cap motion below 42 FPS.
        self.assertGreater(result["fps"], 45, result)
        last = None
        changes = 0
        for i in range(frames):
            with Image.open(os.path.join(DIR, f"frame_{i:03d}.png")) as im:
                rgb = im.convert("RGB")
                if last and ImageChops.difference(rgb, last).getbbox():
                    changes += 1
                last = rgb
        self.assertGreaterEqual(changes, frames - 3)
        path = os.path.join(DIR, "clean.png")
        self.assertTrue(cli("capture", "--out", path, *target)["ok"])
        with Image.open(path) as clean:
            self.assertGreater(clean.getpixel((20, 20))[0], last.getpixel((20, 20))[0] + 70)

    def test_multi_annotation_scene(self):
        """Check individual marks, replacement, privacy and scene teardown in pixels."""
        from PIL import Image, ImageChops
        win = self.review_window()
        target = ["--window-id", win["id"]]
        gid = grant([win["app_id"]], allow=["observe"])
        path = os.path.join(DIR, "scene.png")

        def capture(annotated):
            r = cli("capture", "--out", path, *target, *(["--include-overlay"] if annotated else []))
            self.assertTrue(r["ok"], r)
            with Image.open(path) as im:
                return im.convert("RGB")

        def mark(kind, *flags):
            reply = cli("overlay", kind, *target, "--grant", gid, "--ttl-ms", 8000, *flags)
            self.assertTrue(reply["ok"], reply)
            return reply

        def scene():
            for j, caption in enumerate(("Read only", "Invite team", "Save a PDF")):
                tag = "step" + str(j + 1)
                mark("highlight", "--id", tag, "--label", j + 1, "--bounds", f"[{61 + 280*j},300,218,56]")
                mark("callout", "--id", tag, "--x", 170 + j*280, "--y", 267, "--text", caption)
            mark("status", "--text", "Agent active · Reviewing actions")

        clean = capture(False)
        scene()
        annotated = capture(True)
        delta = ImageChops.difference(clean, annotated).convert("L")
        self.assertGreater(sum(delta.crop((590, 0, 900, 60)).histogram()[35:]), 2000)
        for x in (170, 450, 730):
            self.assertGreater(sum(delta.crop((x-120, 157, x+120, 237)).histogram()[40:]), 5000)
            self.assertGreater(sum(delta.crop((x-122, 285, x+122, 372)).histogram()[40:]), 800)
        self.assertIsNone(ImageChops.difference(clean, capture(False)).getbbox())
        # Updating an ID only replaces that kind, leaving its paired box intact.
        mark("callout", "--id", "step2", "--x", 450, "--y", 267, "--text", 'Share "draft"')
        change = ImageChops.difference(annotated, capture(True)).getbbox()
        self.assertTrue(change and change[0] > 280 and change[2] < 620 and change[3] < 270, change)
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 7)
        self.assertIsNone(ImageChops.difference(clean, capture(True)).getbbox())
        # Two notes at a shared anchor should use opposite sides.
        for tag in ("Above", "Below"):
            mark("callout", "--id", tag, "--x", 450, "--y", 210, "--text", tag)
        pair = ImageChops.difference(clean, capture(True)).convert("L")
        for y in (112, 246):
            self.assertGreater(sum(pair.crop((365, y, 535, y+60)).histogram()[40:]), 4000)
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 2)
        scene()
        self.assertTrue(cli("grant", "revoke", "--id", gid)["revoked"])
        self.assertIsNone(ImageChops.difference(clean, capture(True)).getbbox())
        gid = grant([win["app_id"]])
        scene()
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                self.assertEqual(cli("overlay", "status", *target, "--text", "Active")["error"], "locked")
            finally:
                release_locker(locker)
        wait(lambda: cli("windows")["ok"])
        self.assertIsNone(ImageChops.difference(clean, capture(True)).getbbox())
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 0)

    def test_overlay_layer_limits_and_grants(self):
        wid, _ = self.terminal("t-a")
        target = ["--window-id", wid]
        gid = grant(allow=["observe"])
        other = grant(["t-b"])
        note = ["overlay", "callout", *target, "--x", 15, "--y", 160, "--text", "Hello", "--grant", gid]
        for tag in ("", " ", "two\nlines", "ø"*33):
            self.assertEqual(cli(*note, "--id", tag)["error"], "invalid_id")
        for i in range(16):
            self.assertEqual(cli(*note, "--id", i)["id"], str(i))
        self.assertEqual(cli(*note, "--id", "overflow")["error"], "overlay_limit")
        self.assertTrue(cli(*note, "--id", 1)["ok"])
        self.assertTrue(cli(*note)["ok"])
        self.assertTrue(cli(*note)["ok"])
        status = ["overlay", "status", *target, "--text", "Reading"]
        self.assertEqual(cli(*status, "--grant", grant(allow=["act"]))["error"], "out_of_scope")
        self.assertTrue(cli(*status, "--grant", gid)["ok"])
        self.assertTrue(cli(*status, "--grant", gid, "--ttl-ms", 80)["ok"])
        self.assertEqual(cli("overlay", "clear", *target, "--grant", other)["error"], "out_of_scope")
        self.assertFalse(cli("overlay", "clear", *target, "--id", "typo")["ok"])
        time.sleep(.15)
        self.assertEqual(cli("overlay", "clear", "--grant", gid)["cleared"], 17)
        records = cli("audit", "--grant", gid)["events"]
        self.assertTrue(any(e["kind"] == "overlay_status" and e["ok"] for e in records))
        self.assertNotIn("Reading", str(records))

    def test_overlay_scope_and_lifetime(self):
        wid, _ = self.terminal("t-a")
        gid, other = grant(), grant(allow=["observe"])
        target = ["--window-id", wid]
        card = ["overlay", "callout", *target, "--x", 1, "--y", 1, "--text", "Secret ✓"]
        self.assertEqual(cli(*card, "--grant", grant(["t-b"]))["error"], "out_of_scope")
        self.assertTrue(cli(*card, "--grant", gid)["ok"])
        self.assertTrue(cli("overlay", "cursor", *target, "--x", 12, "--y", 42, "--ripple",
                            "--grant", other)["ok"])
        self.assertFalse(cli("overlay", "highlight", *target, "--bounds", "[2,3,-4,5]")["ok"])
        self.assertFalse(cli("overlay", "highlight", *target, "--bounds", "[1,2,3,4]", "--color", "oops")["ok"])
        self.assertFalse(cli("overlay", "cursor", *target, "--x", "nan", "--y", 1)["ok"])
        self.assertTrue(cli("grant", "revoke", "--id", gid)["revoked"])
        self.assertEqual(cli(*card, "--grant", gid)["error"], "revoked")
        self.assertEqual(cli("overlay", "clear", "--grant", other)["cleared"], 1)
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 0)
        audit = cli("audit", "--grant", gid)
        self.assertNotIn("Secret", str(audit))
        self.assertTrue(any(e["kind"] == "overlay_callout" and e["ok"] for e in audit["events"]))
        self.assertTrue(cli(*card, "--ttl-ms", 45)["ok"])
        self.assertTrue(cli("overlay", "cursor", *target, "--x", 15, "--y", 15, "--ttl-ms", 8000,
                            "--grant", grant(ttl=.12))["ok"])
        time.sleep(.2)
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 0)

    def test_overlay_hidden_and_clean_ocr(self):
        from PIL import Image, ImageChops
        self.isolate_output()
        human, _ = self.terminal("t-human")
        spaces = self.spaces()
        primary = next(w for w in spaces if w["is_focused"])
        hidden = next(w for w in spaces if w["output"] == primary["output"] and w["active_window_id"] is None)
        focus = ["niri", "msg", "action", "focus-workspace"]
        subprocess.run([*focus, str(hidden["idx"])], check=True)
        try:
            wid = self.show("\\n Pixel Search \\n")
            wait(lambda: cli("find-text", "--window-id", wid, "--text", "Pixel Search")["matches"])
        finally:
            subprocess.run([*focus, str(primary["idx"])], check=True)
        by_id = {w["id"]: w for w in windows()}
        self.assertNotEqual(by_id[human]["workspace_id"], by_id[wid]["workspace_id"])
        path = os.path.join(DIR, "hidden.png")

        def capture(*args):
            self.assertTrue(cli("capture", "--include-overlay", "--out", path, *args)["ok"])
            with Image.open(path) as im:
                return im.convert("RGB")

        target = ["--window-id", wid]
        before, hidden = capture(), capture(*target)
        r = cli("point-out", *target, "--target", "Pixel Search", "--note", "Distinct annotation", "--animate-ms", 0)
        self.assertEqual(r.get("source"), "ocr", r)
        self.assertIsNotNone(ImageChops.difference(hidden, capture(*target)).getbbox())
        # A terminal caret can blink, but no card should appear here.
        diff = ImageChops.difference(before, capture()).convert("L")
        self.assertLess(sum(diff.histogram()[20:]), 500)
        self.assertFalse(cli("find-text", *target, "--text", "Distinct annotation")["matches"])
        self.assertTrue(next(w for w in windows() if w["id"] == human)["is_focused"])
        self.assertEqual(cli("overlay", "clear", *target)["cleared"], 3)

    def test_point_out_and_interrupt_visual_click(self):
        wid = self.dialog_app()
        gid = grant(["t.dialog"])
        r = cli("point-out", "--window-id", wid, "--target", "Save...", "--animate-ms", 30, "--grant", gid)
        self.assertEqual(r.get("source"), "a11y", r)
        self.assertFalse(any(w["title"] == "Save it" for w in windows()))
        self.assertEqual(cli("overlay", "clear", "--window-id", wid)["cleared"], 3)
        x, y = r["center"]
        result = {}
        worker = threading.Thread(target=lambda: result.update(act(
            gid, type="click", window_id=wid, visual=True, animate_ms=900, x=x, y=y)))
        worker.start()
        time.sleep(.1)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        worker.join(2)
        self.assertEqual(result.get("error"), "revoked", result)
        self.assertEqual(cli("overlay", "clear", "--window-id", wid)["cleared"], 0)
        self.assertFalse(any(w["title"] == "Save it" for w in windows()))

    def test_point_out_qt(self):
        # A wide flat control with much more padding than the width of its text.
        # Qt can expose AT-SPI or leave us with the rendered pixels alone.
        script = """
from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QPushButton
app = QApplication([])
app.setDesktopFileName("t-qt")
w = QWidget()
w.setWindowTitle("Ready")
w.setStyleSheet("background: #182637")
box = QVBoxLayout(w)
box.setContentsMargins(16, 16, 16, 16)
button = QPushButton("Start build")
button.setStyleSheet("font: bold 18px 'DejaVu Sans Mono'; color: white; background: #355366; border-radius: 6px")
button.setFixedHeight(58)
button.clicked.connect(lambda: w.setWindowTitle("Clicked"))
box.addWidget(button)
box.addStretch()
w.show()
app.exec()
"""
        p = subprocess.Popen(["python3", "-c", script], stderr=subprocess.DEVNULL,
                             env={**os.environ, "QT_QPA_PLATFORM": "wayland"})
        self.procs.append(p)
        w = wait(lambda: next((w for w in windows() if w["pid"] == p.pid), None))
        wid = w["id"]
        r = cli("point-out", "--window-id", wid, "--target", "Start build", "--animate-ms", 60)
        self.assertIn(r.get("source"), ("a11y", "ocr"), r)
        for actual, expected in zip(r["bounds"], (16, 16, w["geometry"][2] - 32, 58)):
            self.assertAlmostEqual(actual, expected, delta=3)
        self.assertEqual(next(w for w in windows() if w["id"] == wid)["title"], "Ready")
        result = cli("som", "--window-id", wid, "--out", os.path.join(DIR, "marks.png"))
        button, = [m for m in result["marks"] if m["name"] == "Start build"]
        self.assertEqual(button["bounds"], r["bounds"])
        self.assertEqual(button["bounds"], [16, 16, w["geometry"][2] - 32, 58])
        clicked = act(grant(["t-qt"]), type="click_mark", window_id=wid, mark=button["id"],
                      som_id=result["som_id"])
        self.assertTrue(clicked["ok"], clicked)
        wait(lambda: any(w["id"] == wid and w["title"] == "Clicked" for w in windows()))

    def test_proportional_web_ocr(self):
        # Two real GTK renderings of the same controls. Use the clean
        # compositor pixels at 1.25x and disable all toolkit discovery.
        scale = ["niri", "msg", "output", "Virtual-1", "scale"]
        self.addCleanup(subprocess.run, [*scale, "1"], check=True)
        subprocess.run([*scale, "1.25"], check=True)
        program = '''
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk
Gtk.init()
provider = Gtk.CssProvider()
provider.load_from_string("""
window { background: #f5f7fb; color: #17243b; font-family: "DejaVu Sans"; }
.liberation { font-family: "Liberation Sans"; }
button { border-radius: 9px; background: white; border: 1px solid #ccd3de; box-shadow: none; }
.primary { background: #4a43c8; color: white; }
entry { background: white; border: 1px solid #c5cbdd; border-radius: 6px; padding-left: 14px; }
""")
Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, 600)
win = Gtk.Window(title="Deploy")
win.set_decorated(False)
win.set_resizable(False)
board = Gtk.Fixed()
board.set_size_request(640, 396)
win.set_child(board)
for col in range(2):
    for j, text in enumerate(("Approve Build", "Inspect Logs", "Type note here", "READY_TOKEN_77", "badges")):
        if j < 2:
            item = Gtk.Button(label=text)
            if not j: item.add_css_class("primary")
        elif j == 2:
            item = Gtk.Entry(placeholder_text=text)
        else:
            item = Gtk.Label(label=text)
        item.set_focusable(False)
        item.set_size_request(266, 52)
        if col: item.add_css_class("liberation")
        board.put(item, 26 + 320*col, 20 + j*76)
style=Gtk.CssProvider()
style.load_from_string("* { font-size: 13px; } entry { font-weight: bold; }")
Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), style, 605)
win.present()
GLib.MainLoop().run()
'''
        proc = subprocess.Popen(["python3", "-c", program], env=dict(os.environ, GSK_RENDERER="cairo", GTK_A11Y="none"))
        self.procs.append(proc)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == proc.pid), None))
        result = cli("ocr", "--window-id", wid, "--fresh")
        self.assertTrue(result["ok"], result)
        for column in (0, 1):
            texts = [b["text"] for b in result["blocks"] if int(b["bounds"][0] / 320) == column]
            self.assertEqual(texts, ["Approve Build", "Inspect Logs", "Type note here", "READY_TOKEN_77", "badges"])

    def test_point_out_webkit(self):
        from pathlib import Path
        page = Path(DIR, "guidance.html")
        page.write_text("""<!doctype html><title>Guidance</title>
            <style>body{padding:60px}button{padding:18px 30px;font:18px sans-serif}</style>
            <button onclick="document.title='Clicked'">Create project</button>""")
        p = subprocess.Popen(["epiphany-browser", "--private-instance", page.as_uri()],
                             env=browser_env(),
                             stderr=subprocess.DEVNULL)
        self.procs.append(p)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid and w["title"] == "Guidance"), None))
        button = wait(lambda: next((e for e in cli("a11y", "--window-id", wid).get("elements", [])
                                   if e["role"] == "button" and e["name"] == "Create project"), None))
        r = cli("point-out", "--window-id", wid, "--target", "Create project", "--animate-ms", 50)
        self.assertEqual(r.get("source"), "a11y", r)
        self.assertEqual(r["bounds"], button["bounds"])
        self.assertEqual(next(w for w in windows() if w["id"] == wid)["title"], "Guidance")
        result = cli("som", "--window-id", wid, "--out", os.path.join(DIR, "marks.png"))
        button, = [m for m in result["marks"] if m["name"] == "Create project"]
        self.assertEqual(button["bounds"], r["bounds"])

    def fractional_agent(self, workspace):
        def scale(value):
            subprocess.run(["niri", "msg", "output", "Virtual-1", "scale", str(value)], check=True)
            wait(lambda: json.loads(subprocess.check_output(
                ["niri", "msg", "-j", "outputs"]))["Virtual-1"]["logical"]["scale"] == value)
        self.clean_agent_workspace()
        self.addCleanup(scale, 1)
        scale(1.25)
        subprocess.run(["niri", "msg", "action", "set-workspace-name", "--workspace",
                        str(workspace["idx"]), "agent"], check=True)

    def test_chromium_split_geometry(self):
        """Simulated Views DIP panels and Blink pixels, including a nested document."""
        import sys
        from unittest.mock import patch
        sys.path.insert(0, "/opt/secondseat/lib")
        import semantic
        root, left, right, pane1, pane2, nested, button1, button2, clipped = [
            (":1.3", "/" + str(i)) for i in range(9)]
        nodes = [("frame", root), ("document web", left), ("document web", right),
                 ("document web", nested)]
        # 12 DIP of invisible CSD on the left, 80 DIP of visible chrome.
        extents = {pane1: (12, 92, 400, 480), pane2: (416, 92, 496, 480),
                   left: (15, 115, 500, 600), right: (520, 115, 620, 600)}
        members = {left: [left, button1], right: [right, nested, button2, clipped]}
        boxes = {root: [12, 12, 900, 560], button1: [65, 165, 100, 50],
                 button2: [620, 240, 150, 50], clipped: [505, 240, 150, 50]}
        with patch.object(semantic.a11y, "attributes", return_value=[{"class": "BrowserRootView"}]), \
                patch.object(semantic.a11y, "parent", side_effect={left: pane1, right: pane2}.__getitem__), \
                patch.object(semantic.a11y, "boxes", side_effect=lambda ns: [extents[n] for n in ns]), \
                patch.object(semantic.a11y, "tree", side_effect=lambda doc, skip: [("", n) for n in members[doc]]):
            semantic.logical_boxes({"layout": {"window_size": [900, 560]}}, nodes, boxes)
        self.assertEqual(boxes, {root: [0, 0, 900, 560], button1: [40, 120, 80, 40],
                                 button2: [484, 180, 120, 40]})

    def test_viewport_controls(self):
        """A 1.25x scrolling split. Exercise the painted controls with seat0."""
        from PIL import ImageChops

        def action(*args):
            subprocess.run(["niri", "msg", "action", *map(str, args)], check=True)

        primary = next(w for w in self.spaces() if w["is_focused"])
        hidden = next(w for w in self.spaces() if w["output"] == primary["output"]
                      and not w["is_focused"] and w["active_window_id"] is None)
        self.fractional_agent(hidden)
        self.addCleanup(action, "focus-workspace", primary["idx"])
        action("focus-workspace", "agent")
        neighbor, _ = self.terminal("t-split")
        action("set-column-width", 460)
        log = os.path.join(DIR, "viewport-clicks")
        win = self.review_window(log, fresh_display=True, wide=True)
        wid, gid = win["id"], grant([win["app_id"]])
        self.addCleanup(cli, "grant", "revoke", "--id", gid)
        args = ["--window-id", str(wid), "--grant", gid]
        if win["is_floating"]:
            action("move-window-to-tiling")
        physical = os.environ.get("NIRI_TEST_QMP")

        def placed(x, y):
            def ready():
                current = next(w for w in windows() if w["id"] == wid)
                return current["geometry"] == [x, y, 1480, 420]
            wait(ready)

        def state():
            return next((g["state"] for g in cli("status")["grants"] if g["id"] == gid[:8]), None)

        def status():
            self.assertTrue(cli("overlay", "status", *args, "--state", "running", "--ttl-ms", 15000)["ok"])

        def check_pill(right):
            # Compare the clean window with its annotated capture. A stale
            # full-window anchor would put the buttons outside this crop.
            clean = self.annotated(wid, clean=True)
            end = round(right * 1.25)
            def visible():
                diff = ImageChops.difference(clean, self.annotated(wid))
                return diff.crop((end - 160, 20, end - 20, 54)).getbbox()
            wait(visible)
            if right < 1480:
                diff = ImageChops.difference(clean, self.annotated(wid))
                self.assertIsNone(diff.crop((end + 40, 0, clean.width, 90)).getbbox())

        def confirm(side, target, approve):
            proc = subprocess.Popen([CLI, "confirm", *args, "--target", target,
                                     "--prompt", "Proceed?", "--timeout-s", "6"], stdout=-1)
            self.procs.append(proc)
            wait(lambda: state() == "waiting")
            time.sleep(.58)
            print("test-view-" + side + ("-allow" if approve else "-deny"), flush=True)
            result = json.loads(proc.communicate(timeout=7)[0])
            self.assertEqual((result.get("by"), result.get("allowed")), ("click", approve), result)

        placed(0., 20.)
        status()
        check_pill(1024)
        action("focus-window", "--id", neighbor)
        placed(500., 20.)
        check_pill(524)
        if physical:
            for name, expected in (("pause", "paused"), ("resume", "running")):
                print("test-view-right-" + name, flush=True)
                wait(lambda: state() == expected)
                self.assertTrue(next(w for w in windows() if w["id"] == neighbor)["is_focused"])
            action("focus-column-right")
            placed(0., 20.)
            confirm("right", "Export", False)
            confirm("right", "Export", True)
        else:
            action("focus-column-right")
        # A focused oversized column is always left-aligned by Niri.
        # Move it to the opposite edge while floating to exercise the
        # same clip with a negative window origin and keyboard focus.
        action("move-window-to-floating")
        action("move-floating-window", "--x=-990", "--y=90")
        placed(-990.4, 90.4)
        status()
        check_pill(1480)
        if physical:
            confirm("left", "Preview", False)
            confirm("left", "Preview", True)
            status()
            check_pill(1480)
            print("test-view-left-stop", flush=True)
            wait(lambda: state() is None)
            time.sleep(.12)
            self.assertEqual(read(log) if os.path.exists(log) else "", "")

    def test_split_iframe(self):
        """Scroll the strip, page, overflow pane and embedded document independently."""
        from pathlib import Path
        def action(*args):
            subprocess.run(["niri", "msg", "action", *map(str, args)], check=True)
        primary = next(w for w in self.spaces() if w["is_focused"])
        hidden = next(w for w in self.spaces() if w["output"] == primary["output"]
                      and not w["is_focused"] and w["active_window_id"] is None)
        self.fractional_agent(hidden)
        self.addCleanup(action, "focus-workspace", primary["idx"])
        action("focus-workspace", "agent")
        if os.environ.get("NIRI_TEST_QMP"):
            print("test-place-away", flush=True)
        page = Path(DIR, "nested.html")
        page.write_text("""
            <!doctype html><meta charset="utf-8"><title>Loading</title>
            <style>
            *{box-sizing:border-box;scrollbar-width:none}body{margin:0;background:#fdfef9;height:1800px}
            section{position:absolute;top:950px;left:36px;width:365px;height:316px;overflow:auto;background:#edeef5}
            iframe{display:block;width:313px;height:204px;margin:560px 22px 220px;border:0}
            button {display:block;margin-left:12px;width:168px;height:48px}
            </style>
            <section id="pane"><button>Hidden parent</button>
            <iframe id="sub" srcdoc="<!doctype html><style>*{scrollbar-width:none}body{margin:0;height:1400px}
            button{position:absolute;width:136px;height:52px;left:32px;background:#584ac8;color:white;border:0;}
            </style>
            <button style='top:450px'>Clipped</button>
            <button style='top:540px' onclick='parent.done(event)'>Deploy</button>
            <button style='top:782px'>Outside</button>"></iframe>
            <button>Hidden bottom</button></section>
            <div popover id="menu" role="dialog" style="position:fixed;inset:158px auto auto 50px;margin:0">
              <button style="border:2px solid" onclick="document.title='Popover '+event.offsetX+' '+event.offsetY">Publish</button>
            </div>
            <script>
            let clicks=0; function done(e){
              document.title='Pressed '+e.offsetX+' '+e.offsetY+' #'+(++clicks)
              if(clicks===2)menu.showPopover()
            }
            onload=()=>{scrollTo(0,882);pane.scrollTop=552; sub.contentWindow.scrollTo(0,480);document.title='Nested'}
            </script>""")
        browsers = []
        for _ in range(2):
            p = subprocess.Popen(["epiphany-browser", "--private-instance", page.as_uri()],
                                 env=browser_env(),
                                 stderr=subprocess.DEVNULL)
            self.procs.append(p)
            browsers.append(p.pid)
        def loaded():
            pair = [w for w in windows() if w["pid"] in browsers and w["title"] == "Nested"
                    and w["geometry"][0] is not None]
            return sorted(pair, key=lambda w: w["geometry"][0]) if len(pair) == 2 else None
        first, second = wait(loaded)
        left, right = first["id"], second["id"]
        for wid, width in ((left, 482), (right, 483)):
            action("focus-window", "--id", wid)
            action("set-column-width", width)
        gid = grant([first["app_id"]])
        self.addCleanup(cli, "grant", "revoke", "--id", gid)

        def window(wid):
            return next(w for w in windows() if w["id"] == wid)

        def check(wid, offset, top, clicks):
            wait(lambda: window(wid)["geometry"][0] == offset)
            target = ["--grant", gid, "--window-id", wid]
            expected = [90, top, 136, 52]
            def ready():
                elements = cli("a11y", "--fresh", *target).get("elements", [])
                return elements if any(e["name"] == "Deploy" and e["bounds"] == expected for e in elements) else None
            self.assertFalse({"Hidden parent", "Clipped", "Outside", "Hidden bottom"} &
                             {e["name"] for e in wait(ready)})
            # Resizing the browser can replace an AT-SPI node while keeping
            # its label and bounds. Mark the settled surface just before use.
            stable = cli("wait", "--window-id", wid, "--mode", "stable",
                         "--stable-ms", 35, "--timeout-ms", 2500)
            self.assertTrue(stable["ok"], (offset, stable))
            r = cli("point-out", *target, "--target", "Deploy", "--animate-ms", 0)
            self.assertEqual((r["source"], r["bounds"], r["center"]), ("a11y", expected, [158, top + 26]))
            # Check pixels at the button's two edges on the actual 1.25x surface.
            image = self.annotated(wid, clean=True)
            for x in (114, 281):
                self.assertEqual(image.getpixel((x, round((top+8)*1.25))), (88, 74, 200))
            s = cli("som", *target, "--out", page.with_suffix(".png"))
            self.assertEqual([(m["name"], m["source"], m["bounds"]) for m in s["marks"]],
                             [("Deploy", "a11y", expected)], s)
            if clicks:
                r = act(gid, type="click_mark", window_id=wid, mark=1, som_id=s["som_id"])
                self.assertTrue(r["ok"], (offset, r))
                wait(lambda: window(wid)["title"] == f"Pressed 68 26 #{clicks}")
            self.assertTrue(cli("overlay", "clear", *target)["ok"])

        check(right, 520.8, 184, 0)
        action("focus-column-left")
        action("set-column-width", 1263)
        check(right, 1283.2, 184, 1)
        for width, offset in ((1249, -748.0), (2265, -1764.0)):
            if not window(left)["is_focused"]:
                action("focus-column-left")
            action("set-column-width", width)
            wait(lambda: window(left)["geometry"][2] == width)
            action("focus-column-right")
            check(left, offset, 230, 1 if width == 1249 else 2)
            self.assertTrue(window(right)["is_focused"])
        # An HTML top-layer popover now overlaps the iframe. A new mark
        # must drive only its button, even on the offscreen part of the strip.
        target = ["--window-id", left, "--grant", gid]
        def popover():
            s = cli("som", *target, "--out", page.with_suffix(".png"))
            return s if [m["name"] for m in s.get("marks", [])] == ["Publish"] else None
        pop = wait(popover)
        mark, = pop["marks"]
        self.assertEqual(mark["source"], "a11y")
        self.assertEqual(cli("point-out", *target, "--target", "Publish", "--animate-ms", 0)["bounds"],
                         mark["bounds"])
        result = act(gid, type="click_mark", window_id=left, mark=mark["id"], som_id=pop["som_id"])
        self.assertTrue(result["ok"], result)
        wait(lambda: window(left)["title"] == "Popover 82 22")
        self.assertTrue(cli("overlay", "clear", *target)["ok"])
        if not os.environ.get("NIRI_TEST_QMP"):
            return
        args = ["--window-id", str(right), "--grant", gid]
        proc = subprocess.Popen([CLI, "confirm", *args, "--target", "Deploy", "--prompt", "Proceed?",
                                 "--timeout-s", "4"], stdout=-1)
        self.procs.append(proc)
        def state():
            return next(g["state"] for g in cli("status")["grants"] if g["id"] == gid[:8])
        wait(lambda: state() == "waiting")
        time.sleep(.58)
        print("test-split-allow", flush=True)
        decision = json.loads(proc.communicate(timeout=5)[0])
        self.assertEqual((decision.get("by"), decision.get("allowed")), ("click", True), decision)
        # Only the right edge of the large left window is still on the output.
        status = ["overlay", "status", "--window-id", left, "--grant", gid, "--state", "running"]
        self.assertTrue(cli(*status)["ok"])
        self.annotated(left)
        print("test-split-pause", flush=True)
        wait(lambda: state() == "paused")
        self.assertEqual(cli(*status)["error"], "user_paused")
        self.assertEqual(act(gid, type="drag", window_id=right, target_window_id=left,
                             x1=158, y1=210, x2=158, y2=256)["error"], "user_paused")
        print("test-split-stop", flush=True)
        wait(lambda: all(g["id"] != gid[:8] for g in cli("status")["grants"]))

    def test_scrolled_webkit_modal_marks(self):
        from pathlib import Path
        page = Path(DIR, "scrolled.html")
        page.write_text("""<!doctype html><title>Loading</title>
            <style>body{margin:0;height:2300px}button{width:128px;height:60px}
            dialog::backdrop{background:#0005}</style><button>Above</button>
            <div style="position:absolute;top:1180px;left:40px">
              <button onclick="box.showModal();document.title='Modal'">Launch</button>
              <button onclick="document.title='Wrong'">Behind</button>
              <button disabled>Disabled</button><h1>Review plan</h1></div>
            <dialog id="box"><h2>Approval</h2>
              <button onclick="box.close();custom.hidden=false;document.title='Review'">Next</button>
              <button>Cancel</button></dialog>
            <div hidden id="custom" role="dialog" aria-modal="true"
                 style="position:fixed;inset:0;background:#0005;padding:100px">
              <button onclick="document.title='Done'">Confirm</button></div>
            <script>scrollTo(0,1000);document.title='Scrolled'</script>""")
        p = subprocess.Popen(["epiphany-browser", "--private-instance", page.as_uri()],
                             env=browser_env(),
                             stderr=subprocess.DEVNULL)
        self.procs.append(p)
        w = wait(lambda: next((w for w in windows() if w["pid"] == p.pid and w["title"] == "Scrolled"), None))
        wid, gid = w["id"], grant([w["app_id"]])
        def marks(names):
            result = cli("som", "--window-id", wid, "--out", page.with_suffix(".png"), "--grant", gid)
            self.assertEqual([m["name"] for m in result["marks"]], names, result)
            return result
        def click(s, title):
            result = act(gid, type="click_mark", window_id=wid, mark=1, som_id=s["som_id"])
            self.assertTrue(result["ok"], result)
            wait(lambda: any(w["id"] == wid and w["title"] == title for w in windows()))
        first = marks(["Launch", "Behind"])
        x, y, width, height = first["marks"][0]["bounds"]
        self.assertEqual((x, width, height), (40, 128, 60))
        self.assertTrue(180 <= y < 280)
        click(first, "Modal")
        old = act(gid, type="click_mark", window_id=wid, mark=2, som_id=first["som_id"])
        self.assertEqual(old.get("error"), "stale_mark", old)
        click(marks(["Next", "Cancel"]), "Review")
        # A visible, sensitive sibling is still exposed behind an ARIA backdrop.
        self.assertEqual(cli("confirm", "--window-id", wid, "--target", "Behind", "--prompt", "Behind?",
                             "--timeout-s", .1)["error"], "element_not_found")
        click(marks(["Confirm"]), "Done")

    def test_overlay_mcp(self):
        wid = self.dialog_app()
        gid = grant(["t.dialog"])
        tools = [
            ("overlay_spotlight", dict(bounds=[10, 10, 100, 50], color="#5ac", note="Focus")),
            ("overlay_cursor", dict(x=14, y=16.5, ripple=True, animate_ms=0)),
            ("overlay_highlight", dict(id="one", bounds=[0, 0, 50.5, 80], color="#5ac", label="One")),
            ("overlay_status", dict(text="Active · résumé", state="waiting", color="#fea", pause_on_takeover=True)),
            ("overlay_callout", dict(id="one", x=10, y=2, text="Résumé – next", ttl_ms=5000)),
            ("point_out", dict(target="Save...", note="Here", animate_ms=0, spotlight=True)),
            ("explain", dict(targets=["Save..."])),
            ("screenshot", dict(out="/dev/null", include_overlay=True)),
            ("overlay_clear", {}),
        ]
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, method="tools/call",
                                 params=dict(name=name, arguments=dict(window_id=wid, grant_id=gid, **args))))
                 for i, (name, args) in enumerate(tools)]
        p = subprocess.run([CLI, "mcp-stdio"], input="\n".join(lines)+"\n", capture_output=True, text=True, timeout=10)
        replies = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual(len(replies), len(tools))
        for r in replies:
            self.assertFalse(r["result"]["isError"], r)
        self.assertEqual(json.loads(replies[-1]["result"]["content"][0]["text"])["cleared"], 7)

    def test_status_states(self):
        from PIL import ImageChops
        wid = self.review_window()["id"]
        args = ["overlay", "status", "--window-id", wid, "--text", "Reviewing"]
        clean = self.annotated(wid, clean=True)
        for state, tint in (("running", (95, 243, 193)), ("waiting", (255, 190, 81)),
                            ("paused", (255, 119, 152))):
            self.assertEqual(cli(*args, "--state", state).get("state"), state)
            first = self.annotated(wid)
            self.assertIn(tint, first.crop((600, 0, 900, 60)).get_flattened_data())
            wait(lambda: ImageChops.difference(first, self.annotated(wid)).getbbox())
        self.assertTrue(cli(*args, "--state", "running", "--color", "#abc")["ok"])
        self.assertIn((170, 187, 204), self.annotated(wid).crop((600, 0, 900, 60)).get_flattened_data())
        self.assertEqual(cli(*args, "--state", "unknown")["error"], "invalid_state")
        self.assertEqual(cli(*args, "--color", "bad!")["error"], "invalid_color")
        self.assertIsNone(ImageChops.difference(clean, self.annotated(wid, clean=True)).getbbox())
        # Pin a target directly below a still pill. The preferred SOM
        # corner would put its number and the note inside the control row.
        win = next(w for w in windows() if w["id"] == wid)
        gid = grant([win["app_id"]])
        self.assertTrue(cli(*args, "--grant", gid)["ok"])
        box = (630, 15, 872, 50)
        pill = self.annotated(wid).crop(box)
        with socket.socket(socket.AF_UNIX) as control:
            control.settimeout(2)
            control.connect(os.environ["NIRI_SOCKET"])
            mark = {"Marks": {"items": [[[716, 59, 126, 35], False]]}}
            request = {"AgentOverlay": dict(id=wid, mark=mark, ttl_ms=5000)}
            control.sendall(json.dumps(request).encode() + b"\n")
            self.assertIn("Ok", json.loads(control.recv(1024)))
            annotated = self.annotated(wid)
            self.assertIn((188, 174, 255), annotated.crop((680, 58, 875, 122)).get_flattened_data())
            self.assertTrue(cli("overlay", "callout", "--window-id", wid, "--x", 770, "--y", 104,
                                "--text", "Go back")["ok"])
            self.assertIsNone(ImageChops.difference(pill, self.annotated(wid).crop(box)).getbbox())

    def test_workspace_jump(self):
        """One persistent MCP subscription also sees workspace-only metadata changes."""
        created_agent = self.clean_agent_workspace()
        origin = next(w for w in self.spaces() if w["is_focused"])
        name = "t-jump-" + os.urandom(5).hex()
        gid = grant([name])
        self.addCleanup(cli, "grant", "revoke", "--id", gid)
        wid = self.spawn_window(gid, "--", "foot", "--app-id", name, "sleep", "20")
        agent = next(w for w in self.spaces() if w["name"] == "agent")
        def location(w):
            return w["workspace_id"], w["workspace_name"], w["output"]
        def target(row):
            return next(w for g in row["grants"] if g["id"] == gid[:8] for w in g["windows"] if w["window_id"] == wid)
        with subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True) as mcp:
            def call(tool):
                req = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=tool, arguments={}))
                mcp.stdin.write(json.dumps(req) + "\n")
                mcp.stdin.flush()
                self.assertTrue(select.select([mcp.stdout], [], [], 4)[0])
                return json.loads(json.loads(mcp.stdout.readline())["result"]["content"][0]["text"])
            def listed():
                return location(next(w for w in call("windows")["windows"] if w["id"] == wid))
            try:
                expected = agent["id"], "agent", agent["output"]
                self.assertEqual(listed(), expected)
                self.assertEqual(location(target(call("status"))), expected)
                self.assertEqual(location(target(cli("status"))), expected)
                self.assertEqual(location(next(w for w in windows() if w["id"] == wid)), expected)
                self.assertFalse(cli("jump-agent", "--bogus")["ok"])
                self.assertEqual(cli("jump-agent")["direction"], "agent")
                wait(lambda: any(w["id"] == wid and w["is_focused"] for w in windows()))
                self.assertEqual(cli("jump-agent")["direction"], "back")
                wait(lambda: any(w["id"] == origin["id"] and w["is_focused"] for w in self.spaces()))
                if created_agent:
                    subprocess.run(["niri", "msg", "action", "set-workspace-name", "--workspace",
                                    str(agent["idx"]), name], check=True)
                    try:
                        wait(lambda: listed() == (agent["id"], name, agent["output"]))
                        self.assertEqual(cli("jump-agent")["error"], "no_agent_workspace")
                    finally:
                        subprocess.run(["niri", "msg", "action", "set-workspace-name", "--workspace",
                                        str(agent["idx"]), "agent"], check=True)
            finally:
                mcp.terminate()
                if not any(w["id"] == origin["id"] and w["is_focused"] for w in self.spaces()):
                    subprocess.run(["niri", "msg", "action", "focus-workspace", str(origin["idx"])], check=True)

    def test_waybar_watch(self):
        self.clean_agent_workspace()
        app = "t-bar<&>"
        gid = grant([app])
        self.addCleanup(cli, "grant", "revoke", "--id", gid)
        watcher = subprocess.Popen([CLI, "status", "--waybar", "--watch"], stdout=-1, bufsize=0)
        self.procs.append(watcher)
        self.addCleanup(watcher.stdout.close)

        def snapshot():
            self.assertTrue(select.select([watcher.stdout], [], [], 2)[0])
            row = json.loads(watcher.stdout.readline())
            self.assertEqual(set(row), {"text", "class", "tooltip"})
            self.assertNotIn(gid, json.dumps(row))
            return row

        self.assertIn(gid[:8] + " · Idle", snapshot()["tooltip"])
        wid = self.spawn_window(gid, "--", "foot", "--app-id", app, "sleep", "10")
        self.assertFalse(next(w["is_focused"] for w in windows() if w["id"] == wid))
        for state in ("running", "waiting", "paused"):
            self.assertTrue(cli("overlay", "status", "--grant", gid, "--window-id", wid, "--state", state)["ok"])
            row = wait(lambda: r if gid[:8] + " · " + state.capitalize() in (r := snapshot())["tooltip"] else None)
            self.assertIn("t-bar&lt;&amp;&gt; @ agent", row["tooltip"])
            self.assertIn("grant", row["text"])
            self.assertIn(gid[:8], json.loads(subprocess.check_output([CLI, "status", "--waybar"]))["tooltip"])
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        wait(lambda: gid[:8] not in snapshot()["tooltip"])

    def test_resume_options(self):
        w = self.review_window()
        gid = grant([w["app_id"]])
        args = ["overlay", "status", "--window-id", w["id"], "--resume"]
        self.assertEqual(cli(*args, "--state", "running", "--text", "Test")["error"], "invalid_resume")
        for state in ("waiting", "paused"):
            self.assertEqual(cli(*args, "--state", state, "--grant", gid)["error"], "invalid_resume")
        self.assertEqual(cli("status", "--waybar", "--waybar")["error"], "invalid_status_option")
        self.assertIn("--waybar", subprocess.check_output([CLI, "status", "--help"], text=True))

    def test_status_watch(self):
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]])
        watcher = subprocess.Popen([CLI, "status", "--watch"], stdout=-1, bufsize=0)
        self.procs.append(watcher)
        self.addCleanup(watcher.stdout.close)
        def snapshot():
            self.assertTrue(select.select([watcher.stdout], [], [], 2)[0])
            return [g for g in json.loads(watcher.stdout.readline())["grants"] if g["id"] == gid[:8]]
        self.assertEqual(snapshot(), [dict(id=gid[:8], state="idle", windows=[])])
        self.assertTrue(cli("overlay", "status", "--window-id", wid, "--grant", gid,
                            "--state", "waiting", "--text", "Review")["ok"])
        self.assertEqual(wait(lambda: next((g for g in snapshot() if g["windows"]), None))["state"], "waiting")
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        wait(lambda: not snapshot())

    @unittest.skipUnless(os.environ.get("NIRI_TEST_QMP"), "requires VM physical mouse")
    def test_status_physical_controls(self):
        from PIL import ImageChops
        self.isolate_output()
        log = os.path.join(DIR, "hud-input")
        win = self.review_window(log)
        wid, gid = win["id"], grant([win["app_id"]])
        target = ["--window-id", wid, "--grant", gid]
        watcher = self.watch(*target)
        clean = self.annotated(wid, clean=True)
        body = (0, 80, 900, 420)
        def changed():
            return ImageChops.difference(clean, self.annotated(wid)).crop(body).getbbox()
        def glide():
            action = dict(type="click", window_id=wid, visual=True, animate_ms=1800, x=67, y=325)
            p = subprocess.Popen([CLI, "act", "--grant", gid, "--json", json.dumps(action)], stdout=-1)
            self.procs.append(p)
            wait(changed)
            return p
        def state():
            return next(g["state"] for g in cli("status")["grants"] if g["id"] == gid[:8])
        def aborted(p, device):
            event = self.event(watcher, "human_takeover", 1)
            self.assertEqual(event["device"], device)
            if device == "pause":
                self.assertEqual(event["reason"], "user_paused")
            self.assertIsNone(changed(), "cursor still visible after takeover")
            self.assertEqual(json.loads(p.communicate(timeout=.25)[0])["error"], "human_takeover")
            self.assertEqual(state(), "paused")
            self.assertIn((255, 119, 152), self.annotated(wid).crop((400, 0, 900, 60)).get_flattened_data())
            self.assertFalse(os.path.exists(log))
        p = glide()
        self.assertEqual(state(), "running")
        print("test-place-away", flush=True)
        aborted(p, "pointer")
        p = glide()
        print("test-input-keyboard", flush=True)
        aborted(p, "keyboard")
        self.assertEqual(cli("overlay", "status", *target, "--state", "running",
                             "--pause-on-takeover", "--ttl-ms", 8000)["text"], "Running")
        self.assertEqual(state(), "running")
        self.assertIn((95, 243, 193), self.annotated(wid).crop((400, 0, 900, 60)).get_flattened_data())
        # The edge under the mouse changes before click. Keep the pulsing
        # indicator outside this comparison.
        box = (756, 20, 817, 43)
        before = self.annotated(wid).crop(box)
        print("test-hover-pause", flush=True)
        wait(lambda: ImageChops.difference(before, self.annotated(wid).crop(box)).getbbox(), 1)
        p = glide()
        print("test-press-here", flush=True)
        aborted(p, "pause")
        self.assertEqual(act(gid, type="key", window_id=wid, combo="a")["error"], "user_paused")
        running = ["overlay", "status", *target, "--state", "running"]
        self.assertEqual(cli(*running, "--text", "Working")["error"], "user_paused")
        self.assertEqual(cli(*running)["error"], "user_paused")
        self.assertEqual(cli(*running, "--resume", "--ttl-ms", 0)["error"], "invalid_ttl")
        self.assertEqual(act(gid, type="click_element", window_id=wid, name="Missing")["error"], "user_paused")
        task = run_task(gid, kind="terminal_cmd", window_id=wid, background=True, command="no")
        self.assertEqual((task["status"], task["reason"], task["steps"]), ("stopped", "user_paused", []))
        self.assertIn(gid[:8] + " · Paused", json.loads(subprocess.check_output([CLI, "status", "--waybar"]))["tooltip"])
        self.assertEqual(state(), "paused")
        self.assertFalse(os.path.exists(log))
        for use_mcp in (True, False):
            if use_mcp:
                args = dict(grant_id=gid, window_id=wid, state="running", text="Continue", resume=True)
                rpc = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="overlay_status", arguments=args))
                reply = json.loads(subprocess.check_output([CLI, "mcp-stdio"], text=True, input=json.dumps(rpc)+"\n"))
                self.assertFalse(reply["result"]["isError"], reply)
            else:
                self.assertTrue(cli(*running, "--resume")["ok"])
            self.assertEqual(state(), "running")
            self.annotated(wid)
            print("test-press-here", flush=True)
            wait(lambda: state() == "paused")
            self.assertEqual(act(gid, type="key", window_id=wid, combo="a")["error"], "user_paused")
            self.event(watcher, "human_takeover", 1)
        print("test-press-here", flush=True)
        wait(lambda: state() == "running")
        p = glide()
        print("test-click-stop", flush=True)
        event = self.event(watcher, "grant_revoked", 1)
        self.assertEqual(event["grant_id"], gid)
        self.assertEqual(json.loads(p.communicate(timeout=.25)[0])["error"], "revoked")
        self.assertEqual(act(gid, type="key", window_id=wid, combo="a")["error"], "revoked")
        self.assertIsNone(ImageChops.difference(clean, self.annotated(wid)).getbbox())
        time.sleep(.08)
        self.assertFalse(os.path.exists(log))
        print(f"Physical Stop halt {event['halt_ms']} ms", flush=True)

    def test_record(self):
        from PIL import Image, ImageChops
        win = self.review_window()
        wid = win["id"]
        gid = grant([win["app_id"]], allow=["observe"])
        root = tempfile.mkdtemp(dir=DIR)
        args = ["record", "--window-id", wid, "--out", root]
        self.assertEqual(cli(*args, "--frames", 0)["error"], "invalid_frame_count")
        self.assertEqual(cli(*args, "--frames", 2, "--seconds", 1)["error"], "conflicting_limits")
        self.assertEqual(cli(*args, "--seconds", "nan")["error"], "invalid_duration")
        self.assertEqual(cli(*args, "--grant", grant())["error"], "out_of_scope")
        self.assertTrue(cli("overlay", "status", "--window-id", wid, "--state", "waiting", "--text", "Review")["ok"])
        r = cli(*args, "--frames", 8, "--grant", gid, "--include-overlay")
        self.assertEqual(r.get("frames"), 8, r)
        self.assertEqual(r["reason"], "completed")
        self.assertGreater(r["elapsed_ms"], 45)
        self.assertEqual(json.loads(read(os.path.join(root, "meta.json")))["frames"], 8)
        self.assertEqual(cli(*args, "--frames", 2)["error"], "output_exists")
        clean = self.annotated(wid, clean=True)
        with Image.open(os.path.join(root, "frame_007.png")) as im:
            self.assertTrue(ImageChops.difference(clean, im.convert("RGB")).getbbox())
        movie = root + ".mp4"
        r = cli("record", "--window-id", wid, "--out", movie, "--seconds", ".18")
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(r["frames"], 2)
        if r["format"] == "png":
            self.assertEqual(r["fallback"], "ffmpeg_unavailable")
            self.assertTrue(os.path.isfile(os.path.join(r["out"], "meta.json")))
            with Image.open(os.path.join(r["out"], "frame_000.png")) as im:
                self.assertIsNone(ImageChops.difference(clean, im.convert("RGB")).getbbox())
        else:
            with open(movie, "rb") as f:
                self.assertEqual(f.read(8)[4:], b"ftyp")
        self.assertTrue(any(e["kind"] == "record" and e["ok"] for e in cli("audit", "--grant", gid)["events"]))

    def test_record_interrupts(self):
        self.isolate_output()
        win = self.review_window()
        wid = win["id"]

        def start(gid):
            folder = tempfile.mkdtemp(dir=DIR)
            p = subprocess.Popen([CLI, "record", "--out", folder, "--window-id", str(wid), "--seconds", "10",
                                  "--grant", gid, "--include-overlay", "--stop-on-takeover"], stdout=-1)
            self.procs.append(p)
            wait(lambda: os.path.exists(os.path.join(folder, "frame_002.png")))
            return p, folder

        def stopped(p, folder, reason):
            r = json.loads(p.communicate(timeout=2)[0])
            self.assertEqual(r["reason"], reason, r)
            self.assertEqual(r["ok"], reason == "human_takeover")
            self.assertEqual(json.loads(read(os.path.join(folder, "meta.json")))["reason"], reason)
            self.assertEqual(len([s for s in os.listdir(folder) if s.endswith(".png")]), r["frames"])

        gid = grant([win["app_id"]])
        p, folder = start(gid)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        stopped(p, folder, "revoked")
        gid = grant([win["app_id"]])
        p, folder = start(gid)
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                stopped(p, folder, "locked")
            finally:
                release_locker(locker)
        wait(lambda: cli("windows")["ok"])
        if os.environ.get("NIRI_TEST_QMP"):
            self.assertTrue(cli("overlay", "status", "--window-id", wid, "--text", "Active",
                                "--state", "running", "--pause-on-takeover")["ok"])
            p, folder = start(gid)
            print("test-input-keyboard", flush=True)
            stopped(p, folder, "human_takeover")
            self.assertIn((255, 119, 152), self.annotated(wid).crop((600, 0, 900, 60)).get_flattened_data())

    def test_stream(self):
        from PIL import Image
        a, _ = self.terminal("t-a")
        directory = os.path.join(DIR, "frames")
        r = cli("stream", "--window-id", a, "--out-dir", directory, "--frames", 4)
        self.assertEqual(r["frames"], 4)
        self.assertGreater(r["fps"], 0)
        for i in range(4):
            with Image.open(os.path.join(directory, f"frame_{i:03d}.png")) as image:
                image.verify()
        self.assertFalse(cli("stream", "--out-dir", directory, "--frames", 0)["ok"])

    def test_output_overlay_recording(self):
        from PIL import Image, ImageChops
        from pathlib import Path
        monitors = json.loads(subprocess.check_output(["niri", "msg", "--json", "outputs"]))
        active = {k: v for k, v in monitors.items() if v["logical"]}
        spaces = self.spaces()
        primary = next(w["output"] for w in spaces if w["is_focused"])
        folder = Path(tempfile.mkdtemp(dir=DIR))
        gid = grant()
        for name, output in active.items():
            subprocess.run(["niri", "msg", "action", "focus-monitor", name], check=True)
            self.addCleanup(subprocess.run, ["niri", "msg", "action", "focus-monitor", primary])
            self.isolate_output()
            wid, _ = self.terminal("t-monitor-" + name)
            wait(lambda: all(v is not None for w in windows() if w["id"] == wid for v in w["geometry"]))
            win = next(w for w in windows() if w["id"] == wid)
            x, y, w, h = win["geometry"]
            scale = output["logical"]["scale"]

            def capture(*extra):
                path = folder / "out.png"
                r = cli("capture", "--output", name, "--out", path, "--fresh", *extra)
                self.assertTrue(r["ok"], r)
                with Image.open(path) as im:
                    return im.convert("RGB")
            clean = capture()
            self.assertTrue(cli("overlay", "highlight", "--window-id", wid, "--bounds",
                                "[55,85,100,60]", "--color", "#fc08cc", "--ttl-ms", 5000)["ok"])
            marked = capture("--include-overlay")
            diff = ImageChops.difference(marked, clean)
            # Other tiles can animate independently. Compare the entire
            # terminal below its blinking first-line text cursor.
            left, top, right, bottom = (round(v * scale) for v in (x, y + 50, x + w, y + h))
            box = diff.crop((left, top, right, bottom)).getbbox()
            self.assertTrue(box)
            self.assertAlmostEqual(left + (box[0] + box[2]) / 2, (x + 105) * scale, delta=2)
            self.assertAlmostEqual(top + (box[1] + box[3]) / 2, (y + 115) * scale, delta=2)
            dest = folder / name
            args = ["record", "--output", name, "--out", dest, "--include-overlay", "--frames", 3]
            self.assertEqual(cli(*args, "--grant", gid)["error"], "out_of_scope")
            r = cli(*args)
            self.assertTrue(r["ok"], r)
            self.assertEqual((r["output"], r["window_id"], r["frames"]), (name, None, 3))
            with Image.open(dest / "frame_002.png") as im:
                self.assertEqual(im.size, marked.size)
                region = tuple(round(v * scale) for v in (x + 40, y + 70, x + 170, y + 160))
                self.assertIsNone(ImageChops.difference(im.convert("RGB"), marked).crop(region).getbbox())

    def test_select_output(self):
        from PIL import Image
        monitors = json.loads(subprocess.check_output(["niri", "msg", "--json", "outputs"]))
        active = {k: v for k, v in monitors.items() if v["current_mode"] is not None}
        self.assertTrue(active)
        path = os.path.join(DIR, "output.png")
        for name, output in active.items():
            r = cli("capture", "--output", name, "--out", path, "--fresh")
            self.assertTrue(r["ok"], r)
            mode = output["modes"][output["current_mode"]]
            with Image.open(path) as image:
                self.assertEqual(sorted(image.size), sorted((mode["width"], mode["height"])))
                image.verify()
            self.assertEqual(r["output"], name)
            self.assertIsNone(r["window_id"])
            stream = cli("stream", "--output", name, "--frames", 3, "--out-dir", DIR)
            self.assertTrue(stream["ok"], stream)
            for i in range(3):
                with Image.open(os.path.join(DIR, f"frame_{i:03d}.png")) as image:
                    image.verify()
        self.assertFalse(cli("capture", "--output", "missing", "--out", path)["ok"])
        self.assertFalse(cli("stream", "--output", name, "--window-id", 1,
                             "--frames", 1, "--out-dir", DIR)["ok"])

    def isolate_output(self):
        # The two full-output reads are successive, not simultaneous. Isolate
        # the scene so unrelated clients cannot animate between them.
        spaces = self.spaces()
        current = next(w for w in spaces if w["is_focused"])
        if current["active_window_id"] is not None:
            empty = next(w for w in spaces if w["output"] == current["output"] and w["active_window_id"] is None)
            focus = ["niri", "msg", "action", "focus-workspace"]
            subprocess.run([*focus, str(empty["idx"])], check=True)
            self.addCleanup(subprocess.run, [*focus, str(current["idx"])], check=True)

    def test_incremental_capture_matches_full(self):
        """Captures only transfer damage, so compare one against a capture with no history."""
        import sys
        from PIL import Image
        sys.path.insert(0, "/opt/secondseat/lib")
        from niri import Niri
        self.isolate_output()
        a, log = self.terminal("t-a")
        path, gid = os.path.join(DIR, "incremental.png"), grant()
        for wid in (a, None):
            target = () if wid is None else ("--window-id", wid)
            for i in range(6):
                before = read(log)
                act(gid, type="type", text=f"{wid} {i} \u00e9\n" * (i + 1), window_id=a)
                wait(lambda: len(read(log)) > len(before))
                cli("capture", "--out", path, *target)
            subprocess.run(["niri", "msg", "action", "set-window-width", "--id", str(a), "500"], check=True)
            wait(lambda: any(w["id"] == a and w["geometry"][2] == 500 for w in windows()))
            self.assertTrue(cli("wait", "--window-id", a, "--mode", "stable", "--stable-ms", 100,
                                "--timeout-ms", 3000)["ok"])
            cli("capture", "--out", path, *target)
            width, height, rgba = Niri().capture_rgba(wid)
            full = Image.frombytes("RGBA", (width, height), rgba).convert("RGB")
            with Image.open(path) as image:
                image.load()  # checks the CRCs
                self.assertEqual((image.size, image.tobytes()), (full.size, full.tobytes()))

    @independent
    def test_launched_editor_leaves_user_state_alone(self):
        path = os.path.join(DIR, "private.txt")
        open(path, "w").close()
        r = run_task(grant(["org.xfce.mousepad"], paths=[path]), kind="edit_note", path=path, lines=["x"])
        self.assertEqual(r["status"], "done", r)
        # Identify this editor's profile and actually observe its removal.
        from pathlib import Path
        pid = next(w["pid"] for w in windows() if "private.txt" in w["title"])
        marker = next(f for f in Path(tempfile.gettempdir()).glob("secondseat-app-*/.secondseat-pgid")
                      if f.is_file() and f.read_text().strip() == str(pid))
        os.kill(pid, signal.SIGKILL)
        wait(lambda: not marker.parent.exists())
        recent = os.path.expanduser("~/.local/share/recently-used.xbel")
        self.assertNotIn("private.txt", read(recent) if os.path.exists(recent) else "")
        self.assertTrue(os.path.isdir(os.path.expanduser("~/.config/glib-2.0/settings")))

    @independent
    def test_editor_crash_during_visible_edit(self):
        path = os.path.join(DIR, "recover.txt")
        with open(path, "w") as f:
            f.write("original\n")
        gid, result = grant(["org.xfce.mousepad"], paths=[path]), {}
        lines = ["visible edit " * 8, "last line"]
        worker = threading.Thread(target=lambda: result.update(run_task(
            gid, kind="edit_note", path=path, lines=lines)))
        worker.start()
        try:
            pid = wait(lambda: next((w["pid"] for w in windows()
                                     if (w["title"] or "").startswith("*") and path in w["title"]), None))
            os.kill(pid, signal.SIGKILL)
            worker.join(5)
            self.assertEqual((result.get("status"), result.get("recoveries")), ("done", 1), result)
            self.assertEqual(read(path), "original\n" + "\n".join(lines) + "\n")
        finally:
            cli("grant", "revoke", "--id", gid)
            worker.join(2)
            for w in windows():
                if path in (w["title"] or ""):
                    os.kill(w["pid"], signal.SIGKILL)
            wait(lambda: not any(path in (w["title"] or "") for w in windows()))

    def test_two_editor_windows_same_process(self):
        a, b = [os.path.join(DIR, name) for name in ("first.txt", "second.txt")]
        for path in (a, b):
            with open(path, "w") as f:
                f.write("same starting text\n")
        p = subprocess.Popen(["mousepad", a], env=editor_env(), stderr=subprocess.DEVNULL)
        self.procs.append(p)

        def editor(path):
            return wait(lambda: next((w["id"] for w in windows()
                                      if w["pid"] == p.pid and path in w["title"]), None))
        target = editor(a)
        subprocess.run(["mousepad", "--opening-mode=window", b], check=True, timeout=4)
        sibling = editor(b)
        gid = grant(["org.xfce.mousepad"], paths=[a])
        r = run_task(gid, kind="edit_note", background=True, window_id=target, path=a, lines=["append"])
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(read(a), "same starting text\nappend\n")
        self.assertEqual(read(b), "same starting text\n")
        self.assertTrue(next(w for w in windows() if w["id"] == sibling)["is_focused"])

    @independent
    def test_expiry_and_revocation(self):
        a, log = self.terminal(self.app)
        short, gid = grant([self.app], ttl=.075), grant([self.app])
        time.sleep(.1)
        self.assertEqual(act(short, type="type", text="x", window_id=a)["error"], "expired")
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertEqual(act(gid, type="type", text="x", window_id=a)["error"], "revoked")
        self.assertEqual(read(log), "")

    @independent
    def test_revoke_visible_editor_before_save(self):
        # Wait for the editor itself to report an unsaved change. This
        # makes revoke race a real live edit, independent of launch time.
        path = os.path.join(DIR, "cancel-edit.txt")
        with open(path, "w") as f:
            f.write("original\n")
        editor = subprocess.Popen(["mousepad", "--disable-server", path], env=editor_env(), stderr=subprocess.DEVNULL)
        self.procs.append(editor)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == editor.pid), None))
        gid = grant(["org.xfce.mousepad"], paths=[path])
        result = {}
        worker = threading.Thread(target=lambda: result.update(run_task(
            gid, kind="edit_note", window_id=wid, path=path, lines=["visible edit " * 24])))
        worker.start()
        try:
            wait(lambda: any(w["id"] == wid and (w["title"] or "").startswith("*") for w in windows()))
        finally:
            reply = cli("grant", "revoke", "--id", gid)
            worker.join(2)
        self.assertTrue(reply["tasks_halted"], reply)
        self.assertEqual((result["status"], result["reason"]), ("stopped", "revoked"))
        self.assertEqual(read(path), "original\n")
        events = cli("audit", "--grant", gid)["events"]
        self.assertEqual([e["ok"] for e in events if e["kind"] == "run_task"], [False])

    @independent
    def test_revoke_halts_running_task(self):
        a, log = self.terminal(self.app)
        gid, result = grant([self.app]), {}
        t = threading.Thread(target=lambda: result.update(run_task(
            gid, kind="terminal_cmd", window_id=a, command="x", marker_prefix="NEVER:", timeout_s=20)))
        t.start()
        wait(lambda: "x" in read(log))
        self.assertEqual(act(grant([self.app]), type="type", text="other", window_id=a)["error"], "busy")
        reply = cli("grant", "revoke", "--id", gid)
        self.assertTrue(reply["tasks_halted"], reply)
        # A replacement writer can start as soon as revoke acknowledges,
        # even if a read-only probe in the cancelled task is still unwinding.
        self.assertTrue(act(grant([self.app]), type="type", text="replacement", window_id=a)["ok"])
        wait(lambda: read(log).endswith("replacement"))
        t.join(1)
        self.assertEqual((result["status"], result["reason"]), ("stopped", "revoked"))
        self.assertLess(reply["halt_ms"], 100)

    def test_control_available_under_load(self):
        gid = grant()
        clients = []
        try:
            # Keep all ordinary workers busy reading incomplete requests.
            for _ in range(24):
                client = socket.socket(socket.AF_UNIX)
                clients.append(client)
                client.connect("/opt/secondseat/run/secondseat.sock")
                client.sendall(b"/tmp\0")
            start = time.monotonic()
            self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
            self.assertTrue(cli("health")["ok"])
            self.assertLess(time.monotonic() - start, 1)
        finally:
            for client in clients:
                client.close()

    def test_revoke_mid_drag_releases_button(self):
        a, _ = self.terminal("t-a")
        gid, result = grant(), {}
        t = threading.Thread(target=lambda: result.update(
            act(gid, type="drag", x1=50, y1=50, x2=300, y2=300, steps=64, window_id=a)))
        t.start()
        time.sleep(0.02)
        cli("grant", "revoke", "--id", gid)
        t.join(2)
        self.assertEqual(result.get("error"), "revoked", result)
        # If the button were stuck, its grab would swallow this out-of-window rejection.
        self.assertEqual(act(grant(), type="move", x=5000, y=5, window_id=a)["error"], "outside_window")

    def test_target_dies_mid_drag(self):
        a, _ = self.terminal("t-a")
        t = threading.Thread(target=lambda: act(grant(), type="drag", x1=50, y1=50, x2=300, y2=300,
                                              steps=64, window_id=a))
        t.start()
        time.sleep(0.02)
        self.procs[0].kill()
        t.join(2)
        b, log = self.terminal("t-b")
        self.assertTrue(act(grant(["t-b"]), type="type", text="ok", window_id=b)["ok"])
        wait(lambda: read(log) == "ok")
        self.assertEqual(act(grant(["t-b"]), type="move", x=5000, y=5, window_id=b)["error"], "outside_window")

    def transfer_pair(self, fractional=False):
        from pathlib import Path
        root = Path(tempfile.mkdtemp(dir=DIR))
        human, log = self.terminal("t-human")
        spaces = self.spaces()
        primary = next(w for w in spaces if w["is_focused"])
        hidden = next(w for w in spaces if w["output"] == primary["output"] and w["active_window_id"] is None)
        focus = ["niri", "msg", "action", "focus-workspace"]
        pair = []
        if fractional:
            self.fractional_agent(hidden)
        subprocess.run([*focus, str(hidden["idx"])], check=True)
        try:
            launches = {}
            for name in ("t.TransferSource", "t.TransferTarget"):
                proc = subprocess.Popen(["python3", "-c", TRANSFER_APP, name, str(root)],
                                        env=dict(os.environ, GSK_RENDERER="cairo"))
                self.procs.append(proc)
                launches[name] = proc
            for name, proc in launches.items():
                win = wait(lambda: next((w for w in windows() if w["pid"] == proc.pid), None))
                self.assertEqual(win["app_id"], name)
                self.assertEqual(win["workspace_id"], hidden["id"])
                pair.append(win)
            wait(lambda: all(None not in w["geometry"] for w in windows() if w["pid"] in
                             (p.pid for p in launches.values())))
        finally:
            subprocess.run([*focus, str(primary["idx"])], check=True)
        wait(lambda: any(w["id"] == human and w["is_focused"] for w in windows()))
        self.addCleanup(lambda: self.assertEqual(read(log), ""))
        if fractional:
            bounds = sorted(w["geometry"] for w in windows() if w["workspace_id"] == hidden["id"])
            self.assertEqual(len(bounds), 2)
            self.assertLess(bounds[0][0] + bounds[0][2], bounds[1][0])
            self.assertLessEqual(bounds[1][0] + bounds[1][2], 1024)
        return root, human, *pair

    def test_cross_window_drag(self):
        root, human, src, dst = self.transfer_pair(fractional=True)
        token = os.urandom(16).hex()
        (root / "token").write_text(token)
        drag = dict(type="drag", window_id=src["id"], target_window_id=dst["id"],
                    x1=90, y1=100, x2=125, y2=170, visual=True, animate_ms=330, steps=20)
        for app in (src, dst):
            self.assertEqual(act(grant([app["app_id"]]), **drag)["error"], "out_of_scope")
        gid = grant([src["app_id"], dst["app_id"]])
        self.assertEqual(act(gid, **dict(drag, x2=9000))["error"], "outside_window")
        self.assertEqual(act(gid, **dict(drag, target_window_id=None))["error"], "invalid_target_window")
        self.assertFalse((root / "started").exists())
        result = act(gid, **drag)
        self.assertTrue(result["ok"], result)
        wait(lambda: (root / "drop").exists())
        value, x, y = (root / "drop").read_text().split()
        self.assertEqual(value, token)
        self.assertAlmostEqual(float(x), 125, delta=1)
        self.assertAlmostEqual(float(y), 170, delta=1)
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human)

    def test_revoke_cross_window_drag(self):
        root, human, src, dst = self.transfer_pair()
        (root / "token").write_text("cancel this offer")
        gid = grant([src["app_id"], dst["app_id"]])
        drag = dict(type="drag", window_id=src["id"], target_window_id=dst["id"],
                    x1=90, y1=100, x2=125, y2=170, visual=True, animate_ms=600, steps=48)
        result = {}
        worker = threading.Thread(target=lambda: result.update(act(gid, **drag)))
        worker.start()
        wait(lambda: (root / "entered").exists())
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        worker.join(2)
        self.assertEqual(result.get("error"), "revoked", result)
        time.sleep(.05)
        self.assertFalse((root / "drop").exists())
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human)
        # A new grant can use the pointer again without inheriting the offer.
        other = grant([dst["app_id"]])
        self.assertTrue(act(other, type="click", window_id=dst["id"], x=50, y=50)["ok"])

    def test_xterm_pointer_clipboard(self):
        if not shutil.which("xterm"):
            self.skipTest("xterm unavailable")
        human, log = self.terminal("t-human")
        spaces = self.spaces()
        primary = next(w for w in spaces if w["is_focused"])
        hidden = next(w for w in spaces if w["output"] == primary["output"] and w["active_window_id"] is None)
        focus = ["niri", "msg", "action", "focus-workspace"]
        secret = "seat0-" + os.urandom(8).hex()
        self.procs.append(subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret]))
        wait(lambda: subprocess.run(["wl-paste", "--seat", "seat0", "-n"], capture_output=True,
                                    text=True, timeout=3).stdout == secret)
        path = os.path.join(DIR, "xterm.raw")
        token = "agent-" + os.urandom(8).hex()
        source = os.path.join(DIR, "xcopy.txt")
        with open(source, "w") as f:
            f.write(token)
        subprocess.run([*focus, str(hidden["idx"])], check=True)
        try:
            display = os.environ.get("DISPLAY") or next(line[8:] for line in subprocess.check_output(
                ["systemctl", "--user", "show-environment"], text=True).splitlines() if line.startswith("DISPLAY="))
            p = subprocess.Popen(["xterm", "-class", "AstraTerm", "-title", "Test pointer",
                                  "-xrm", "AstraTerm*VT100.Translations: #override Ctrl Shift <Key>V: insert-selection(CLIPBOARD)",
                                  "-e", "bash", "-c", f"stty raw -echo; printf '\\033[?1000h\\033[?1006h\\033[6n'; "
                                  f"read -r -d R && exec cat > {path}"],
                                 env=dict(os.environ, DISPLAY=display), stderr=subprocess.DEVNULL)
            self.procs.append(p)
            term = wait(lambda: next((w for w in windows() if w["app_id"] == "AstraTerm"), None))
            editor = subprocess.Popen(["mousepad", "--disable-server", source], env=editor_env(),
                                      stderr=subprocess.DEVNULL)
            self.procs.append(editor)
            src = wait(lambda: next((w for w in windows() if w["pid"] == editor.pid and "xcopy.txt" in w["title"]), None))
            wait(lambda: any(token in (e.get("value") or "") and "focused" in e.get("states", [])
                             for e in cli("a11y", "--fresh", "--window-id", src["id"]).get("elements", [])))
            wait(lambda: os.path.exists(path))
        finally:
            subprocess.run([*focus, str(primary["idx"])], check=True)
        gid = grant([src["app_id"], term["app_id"]])
        wid = term["id"]
        self.assertTrue(act(gid, type="click", window_id=wid, x=83, y=66)["ok"])
        wait(lambda: "m" in read(path))
        self.assertRegex(read(path), r"\x1b\[<0;\d+;\d+M\x1b\[<0;\d+;\d+m")
        self.assertTrue(act(gid, type="key", window_id=wid, combo="ctrl+shift+v")["ok"])
        time.sleep(.08)
        self.assertNotIn(secret, read(path))
        before = read(path)
        for combo in ("ctrl+a", "ctrl+c"):
            self.assertTrue(act(gid, type="key", window_id=src["id"], combo=combo)["ok"])
        # Wait for the source to publish this exact copy. Sending a second
        # paste on timeout could hide duplication or a lost first chord.
        wait(lambda: subprocess.run(["wl-paste", "--seat", "niri-agent", "-n"], capture_output=True,
                                    text=True, timeout=3).stdout.rstrip("\n") == token)
        self.assertTrue(act(gid, type="key", window_id=wid, combo="ctrl+shift+v")["ok"])
        wait(lambda: token in read(path))
        self.assertEqual(read(path), before + token)
        self.assertNotIn(secret, read(path))
        self.assertEqual(subprocess.check_output(["wl-paste", "--seat", "seat0", "-n"], text=True), secret)
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human)
        self.assertEqual(read(log), "")

    def test_binary_agent_clipboard(self):
        from PIL import Image
        root, human, src, dst = self.transfer_pair(fractional=True)
        Image.frombytes("RGBA", (256, 200), os.urandom(256 * 200 * 4)).save(root / "png", "PNG")
        (root / "html").write_bytes("<strong>café ☕</strong>".encode())
        secret = "seat0-" + os.urandom(16).hex()
        self.procs.append(subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret]))

        def sentinel():
            return subprocess.run(["wl-paste", "--seat", "seat0", "-n"], capture_output=True,
                                  text=True, timeout=3).stdout
        wait(lambda: sentinel() == secret)
        gid = grant([src["app_id"], dst["app_id"]])

        def paste(owner, key, path):
            path.unlink(missing_ok=True)
            self.assertTrue(act(owner, type="key", window_id=dst["id"], combo="ctrl+" + key)["ok"])
            wait(path.exists)
            return path.read_bytes()
        self.assertEqual(paste(gid, "t", root / "human"), b"")
        self.assertTrue(act(gid, type="key", window_id=src["id"], combo="ctrl+c")["ok"])
        self.assertEqual(paste(grant([dst["app_id"]]), "v", root / "received.png"), b"")
        for key, ext in (("v", "png"), ("h", "html")):
            data = paste(gid, key, root / ("received." + ext))
            self.assertEqual(len(data), (root / ext).stat().st_size)
            self.assertEqual(data, (root / ext).read_bytes())
        self.assertEqual(sentinel(), secret)
        self.assertEqual(next(w["id"] for w in windows() if w["is_focused"]), human)

    def test_cross_process_agent_clipboard(self):
        """Real copy/paste between hidden, independent GTK processes."""
        self.check_agent_clipboard(gtk4=False)

    def test_cross_toolkit_agent_clipboard(self):
        """GTK 4 handles paste through the default device, even on a second keyboard."""
        self.check_agent_clipboard(gtk4=True)

    def test_scoped_agent_clipboard(self):
        """Neither ordinary nor default-seat offers survive a change to a narrower grant."""
        self.check_agent_clipboard(gtk4=True, scoped=True)

    def check_agent_clipboard(self, gtk4, scoped=False):
        human, log = self.terminal("t-human")
        focus = ["niri", "msg", "action", "focus-workspace"]
        spaces = self.spaces()
        primary = next(w for w in spaces if w["is_focused"])
        hidden = next(w for w in spaces if w["output"] == primary["output"] and w["active_window_id"] is None)
        token = "agent café " + os.urandom(8).hex()
        secret = "seat0-" + os.urandom(8).hex()
        copy = subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret])
        self.procs.append(copy)

        def clipboard(seat="seat0"):
            return subprocess.run(["wl-paste", "--seat", seat, "-n"], capture_output=True,
                                  text=True, timeout=3).stdout

        wait(lambda: clipboard() == secret)
        ids = []
        subprocess.run([*focus, str(hidden["idx"])], check=True)
        try:
            editors = []
            for name, value in (("source.txt", token), ("destination.txt", "")):
                path = os.path.join(DIR, name)
                with open(path, "w") as f:
                    f.write(value)
                if gtk4 and editors:
                    program = """
import gi, sys
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk
Gtk.init()
w = Gtk.Window(title="destination.txt")
e = Gtk.Entry()
def changed(entry):
    with open(sys.argv[1], "w") as f:
        f.write(entry.get_text())
e.connect("changed", changed)
w.set_child(e)
w.present()
e.grab_focus()
GLib.MainLoop().run()
"""
                    cmd = ["python3", "-c", program, path]
                else:
                    cmd = ["mousepad", "--disable-server", path]
                env = editor_env() if cmd[0] == "mousepad" else dict(os.environ, GSK_RENDERER="cairo")
                p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
                self.procs.append(p)
                editors.append((name, p))
            for name, p in editors:
                win = wait(lambda: next((w for w in windows() if w["pid"] == p.pid and name in w["title"]), None))
                self.assertEqual(win["pid"], p.pid)
                self.assertEqual(win["workspace_id"], hidden["id"])
                ids.append(win["id"])
            wait(lambda: any(token in (e.get("value") or "") for e in
                             cli("a11y", "--fresh", "--window-id", ids[0]).get("elements", [])))
            wait(lambda: any(e.get("role") in ("text", "entry", "text box") for e in
                             cli("a11y", "--fresh", "--window-id", ids[1]).get("elements", [])))
        finally:
            subprocess.run([*focus, str(primary["idx"])], check=True)
        gid = grant(["org.xfce.mousepad", win["app_id"]])
        src, dst = ids

        def key(wid, combo):
            r = act(gid, type="key", window_id=wid, combo=combo, background=True)
            self.assertTrue(r["ok"], r)

        key(dst, "ctrl+v")
        time.sleep(.08)
        self.assertTrue(act(gid, type="type", text="prefix ", window_id=dst, background=True)["ok"])
        if not gtk4:
            key(dst, "ctrl+s")
        wait(lambda: "prefix " in read(path))
        self.assertEqual(read(path).rstrip("\n"), "prefix ")
        if scoped:
            self.assertNotEqual(win["app_id"], "org.xfce.mousepad")
            writer = grant(["org.xfce.mousepad"])
            reader = grant([win["app_id"]])
            for combo in ("ctrl+a", "ctrl+c"):
                self.assertTrue(act(writer, type="key", window_id=src, combo=combo, background=True)["ok"])
            self.assertEqual(clipboard("niri-agent").rstrip("\n"), token)
            # A disjoint reader gets no clipboard on the initial focus change.
            self.assertTrue(act(reader, type="key", window_id=dst, combo="ctrl+v", background=True)["ok"])
            time.sleep(.12)
            self.assertEqual(read(path), "prefix ")
            # Prime authorized offers, then narrow scope without a keyboard leave.
            key(dst, "Right")
            self.assertTrue(act(reader, type="key", window_id=dst, combo="ctrl+v", background=True)["ok"])
            time.sleep(.12)
            self.assertEqual(read(path), "prefix ")
            # A different grant covering both apps may still read this source.
            key(dst, "ctrl+v")
            wait(lambda: read(path) == "prefix " + token)
            self.assertTrue(cli("grant", "revoke", "--id", writer)["revoked"])
            key(dst, "ctrl+v")
            time.sleep(.12)
            self.assertEqual(read(path), "prefix " + token)
            self.assertEqual(clipboard("niri-agent"), "")
            short = grant(["org.xfce.mousepad"], ttl=.25)
            self.assertTrue(act(short, type="key", window_id=src, combo="ctrl+c", background=True)["ok"])
            self.assertEqual(clipboard("niri-agent").rstrip("\n"), token)
            time.sleep(.3)
            key(dst, "ctrl+v")
            time.sleep(.1)
            self.assertEqual(read(path), "prefix " + token)
            self.assertEqual(clipboard(), secret)
            return
        key(src, "ctrl+a")
        key(src, "ctrl+c")
        # Deliberately paste immediately. Copy must survive the change of focus.
        key(dst, "ctrl+v")
        if not gtk4:
            wait(lambda: any(token in (e.get("value") or "") for e in
                             cli("a11y", "--fresh", "--window-id", dst).get("elements", [])))
            key(dst, "ctrl+s")
        wait(lambda: token in read(path))
        self.assertEqual(read(path).rstrip("\n"), "prefix " + token)
        self.assertEqual(clipboard("niri-agent").rstrip("\n"), token)
        self.assertEqual(clipboard(), secret)
        self.assertEqual(read(log), "")
        self.assertTrue(next(w for w in windows() if w["id"] == human)["is_focused"])
        if gtk4:
            # The source is still alive. Lock must discard its offer without
            # disturbing the human clipboard or reviving it on unlock.
            with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
                try:
                    self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                finally:
                    release_locker(locker)
            wait(lambda: cli("windows")["ok"])
            self.assertEqual(clipboard("niri-agent"), "")
            self.assertEqual(clipboard(), secret)
            key(dst, "ctrl+v")
            time.sleep(.08)
            self.assertEqual(read(path).rstrip("\n"), "prefix " + token)

    def test_qt6_gtk_clipboard_roundtrip(self):
        self.toolkit_clipboard("qt")

    def test_foot_gtk_clipboard_roundtrip(self):
        self.toolkit_clipboard("foot")

    def toolkit_clipboard(self, toolkit):
        """Keep both ends hidden. A fresh copy back rules out a local paste echo."""
        human, log = self.terminal("t-human")
        spaces = self.spaces()
        primary = next(w for w in spaces if w["is_focused"])
        hidden = next(w for w in spaces if w["output"] == primary["output"] and w["active_window_id"] is None)
        token = ("café 東京 " if toolkit == "qt" else "agent") + os.urandom(8).hex()
        secret = "seat0-" + os.urandom(8).hex()
        self.procs.append(subprocess.Popen(["wl-copy", "--seat", "seat0", "--foreground", "--", secret]))

        def clipboard(seat="seat0"):
            return subprocess.run(["wl-paste", "--seat", seat, "-n"], capture_output=True,
                                  text=True, timeout=3).stdout.rstrip("\n")

        wait(lambda: clipboard() == secret)
        folder = tempfile.mkdtemp(dir=DIR)
        source = os.path.join(folder, "from-gtk.txt")
        with open(source, "w") as f:
            f.write(token)
        focus = ["niri", "msg", "action", "focus-workspace"]
        subprocess.run([*focus, str(hidden["idx"])], check=True)
        try:
            def launch(cmd, **env):
                # Stop immediately on early exit. Preserve stderr and PID on
                # a map timeout, even when the process itself is still alive.
                with tempfile.TemporaryFile(dir=folder) as log:
                    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log, env={**os.environ, **env})
                    self.procs.append(proc)
                    try:
                        w = wait(lambda: next((w for w in windows() if w["pid"] == proc.pid),
                                              proc.poll() is not None))
                        self.assertIsInstance(w, dict)
                    except AssertionError:
                        log.seek(0)
                        self.fail(f"{cmd[0]} pid={proc.pid} failed to map, exit={proc.poll()}, "
                                  f"stderr={log.read(2048)!r}")
                self.assertEqual(w["workspace_id"], hidden["id"])
                return w

            # This throwaway editor is killed after each round trip. Keep
            # settings, crash recovery and recent-file I/O local to the test.
            gtk = launch(["mousepad", "--disable-server", source], **editor_env())
            # Mousepad can map and expose the document before the text
            # view owns keyboard focus. Let it finish before opening a peer.
            def editor_ready():
                elements = cli("a11y", "--fresh", "--window-id", gtk["id"]).get("elements", [])
                return any(token in (e.get("value") or "") and "focused" in e.get("states", [])
                           for e in elements)
            wait(editor_ready)
            if toolkit == "qt":
                saved = os.path.join(folder, "qt6_saved.txt")
                layout = os.path.join(folder, "qt6_layout.json")
                app = "/tmp/niri-bench-apps/qt6_bench_app.py"
                if os.path.isfile(app):
                    peer = launch(["python3", app, folder, "Clipboard round trip"])
                    wait(lambda: os.path.exists(layout) and read(layout))
                    entry = json.loads(read(layout))["widgets"]["entry"]
                else:
                    # Fresh VM without benchmark fixtures.
                    peer = launch(["python3", "-c", """
from PyQt6.QtWidgets import QApplication, QLineEdit
from PyQt6.QtGui import QShortcut, QKeySequence
import sys
a = QApplication([])
a.setDesktopFileName("t-qt")
e = QLineEdit()
hotkey = QShortcut(QKeySequence("Ctrl+S"), e)
hotkey.activated.connect(lambda: open(sys.argv[1], "w").write(e.text()))
e.show()
a.exec()
""", saved])
                    entry = dict(x=14, y=12)
            else:
                saved = os.path.join(folder, "typed")
                peer = launch(["foot", "--app-id", "t-foot", "sh", "-c",
                               f"stty -icanon min 1; exec cat > {saved}"])
                # The terminal can map before the child has disabled line
                # buffering and opened its output. Wait for the actual consumer.
                wait(lambda: os.path.exists(saved))
        finally:
            subprocess.run([*focus, str(primary["idx"])], check=True)
        gid = grant([gtk["app_id"], peer["app_id"]])

        def send(win, kind="key", **fields):
            r = act(gid, type=kind, window_id=win["id"], background=True, **fields)
            self.assertTrue(r["ok"], r)

        paste = "ctrl+v" if toolkit == "qt" else "ctrl+shift+v"
        if toolkit == "qt":
            send(peer, "click", x=entry["x"], y=entry["y"])
        send(peer, combo=paste)
        time.sleep(.08)
        send(peer, "type", text="prefix")
        if toolkit == "qt":
            send(peer, combo="ctrl+s")
        wait(lambda: os.path.exists(saved) and "prefix" in read(saved))
        self.assertEqual(read(saved).rstrip("\n"), "prefix")
        send(gtk, combo="ctrl+a")
        # Check the text view regained focus before testing the
        # immediate copy/paste handoff. No polling between copy and paste.
        wait(editor_ready)
        send(gtk, combo="ctrl+c")
        send(peer, combo=paste)
        if toolkit == "qt":
            time.sleep(.08)
            send(peer, combo="ctrl+s")
        wait(lambda: token in read(saved))
        self.assertEqual(read(saved).rstrip("\n"), "prefix" + token)
        self.assertEqual(clipboard("niri-agent"), token)
        self.assertEqual(clipboard(), secret)
        if toolkit == "qt":
            send(peer, combo="ctrl+a")
            send(peer, combo="ctrl+c")
        else:
            send(peer, "click", x=35, y=12, count=2)
            send(peer, combo="ctrl+shift+c")
        send(gtk, combo="ctrl+a")
        send(gtk, combo="ctrl+v")
        wait(lambda: any("prefix" + token in (e.get("value") or "") for e in
                         cli("a11y", "--fresh", "--window-id", gtk["id"]).get("elements", [])))
        send(gtk, combo="ctrl+s")
        self.assertEqual(clipboard("niri-agent"), "prefix" + token)
        wait(lambda: read(source).rstrip("\n") == "prefix" + token)
        self.assertEqual(clipboard(), secret)
        self.assertEqual(read(log), "")
        by_id = {w["id"]: w for w in windows()}
        self.assertTrue(by_id[human]["is_focused"])
        for w in (gtk, peer):
            self.assertEqual(by_id[w["id"]]["workspace_id"], hidden["id"])

    def test_clipboard_isolated(self):
        copy = subprocess.Popen(["wl-copy", "--foreground", "--", "sentinel"])
        self.procs.append(copy)
        path = os.path.join(DIR, "clip.txt")
        with open(path, "w") as f:
            f.write("not for the clipboard\n")
        p = subprocess.Popen(["mousepad", "--disable-server", path], env=editor_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        wid = wait(lambda: next((w["id"] for w in windows() if "clip.txt" in w["title"]), None))
        wait(lambda: any("not for the clipboard" in (e.get("value") or "") for e in
                         cli("a11y", "--fresh", "--window-id", wid).get("elements", [])))
        gid = grant(["org.xfce.mousepad"])
        # Test default-seat reads before the client holds any local selection.
        self.assertTrue(act(gid, type="key", combo="ctrl+v", window_id=wid)["ok"])
        self.assertTrue(act(gid, type="type", text="prefix ", window_id=wid)["ok"])
        self.assertTrue(act(gid, type="key", combo="ctrl+s", window_id=wid)["ok"])
        wait(lambda: "prefix " in read(path))
        self.assertNotIn("sentinel", read(path))
        for combo in ("ctrl+a", "ctrl+c", "ctrl+x"):
            self.assertTrue(act(gid, type="key", combo=combo, window_id=wid)["ok"])
        cli("capture", "--out", "/dev/null")
        time.sleep(0.2)
        self.assertEqual(subprocess.run(["wl-paste", "-n"], capture_output=True, text=True, timeout=3).stdout, "sentinel")

    def test_scrolled_semantic_form(self):
        """A pre-existing browser, two long spacers and no name-matching IDs."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs

        submitted = []

        class Portal(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def page(self, markup):
                data = ('<!doctype html><meta charset=utf-8><title>Office request</title>'
                        '<style>body{margin:40px;font-size:21px} input,button{padding:10px;font-size:20px}'
                        'label{display:block;margin:10px}</style>' + markup).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/":
                    self.page('<a href="/unused">Ignore</a><div style="height:1450px"></div>'
                              '<a href="/request">Place a request</a>')
                elif self.path == "/request":
                    self.page('<form method=POST><div style="height:1000px"></div>'
                              '<label>Just a hint <input name="empty"></label>'
                              '<label>Request name <input name="topic"></label>'
                              '<label><input type=radio name="kind" value="Office">Office</label>'
                              '<label><input type=radio name="kind" value="Home">Home</label>'
                              '<label><input type=checkbox name=accept>Approve</label>'
                              '<div style="height:1500px"></div><button>Dispatch</button></form>')
                else:
                    self.send_error(404)

            def do_POST(self):
                import html
                submitted.append(parse_qs(self.rfile.read(int(self.headers['content-length'])).decode()))
                self.page("<h1>Submitted</h1><p>" + html.escape(json.dumps(submitted[-1])) + "</p>")

        with ThreadingHTTPServer(("127.0.0.1", 0), Portal) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                browser = subprocess.Popen(["epiphany-browser", "--private-instance", url],
                                           env=browser_env(),
                                           stderr=subprocess.DEVNULL)
                self.procs.append(browser)
                # Wait for the pre-existing page, not Epiphany's initial empty tab.
                wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == browser.pid
                                         and w["title"] == "Office request"), None))
                primary, log = self.terminal("t-human")
                fields = [
                    dict(type="text", name="topic", label_hints=["request name"], value="Café Å"),
                    dict(type="radio", name="kind", label_hints=["Home"], value="Home"),
                    dict(type="checkbox", name="accept", label_hints=["Approve"], value=True),
                ]
                r = run_task(grant(["org.gnome.Epiphany"]), kind="web_form", url=url, fields=fields,
                             nav_link_hints=["place a request"], submit_hints=["Dispatch"],
                             background=True, window_id=wid, timeout_s=10)
                self.assertEqual(r.get("status"), "done", r)
                self.assertEqual(submitted, [{"topic": ["Café Å"], "kind": ["Home"], "accept": ["on"]}])
                self.assertTrue(next(w for w in windows() if w["id"] == primary)["is_focused"])
                self.assertEqual(read(log), "")
            finally:
                server.shutdown()
                thread.join()

    def test_dynamic_form_with_duplicate_confirm(self):
        """Only the live dialog may resolve a final action, even with a matching button outside."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs

        submitted = []

        class Portal(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def html(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "text/html;charset=utf-8")
                self.end_headers()
                self.wfile.write(("<!doctype html><title>Pickup</title>" + body).encode())

            def do_GET(self):
                self.html("""
                    <form id="request" method="post">
                      <label><input type="radio" name="route" value="mail">Mail</label>
                      <label><input type="radio" name="route" value="collect"
                        onchange="setTimeout(() => document.getElementById('details').hidden=false, 70)">
                        Collect in store</label>
                      <p hidden id="details"><label>Our reference<input name="ref"></label></p>
                      <button type="button" onclick="document.getElementById('check').hidden=false">Review</button>
                      <button name="error" value="early">Approve</button>
                      <div id="check" hidden role="dialog" aria-modal="true">
                        <p>Correct?</p><button name="done" value="yes">Approve</button>
                      </div>
                    </form>""")

            def do_POST(self):
                import html
                submitted.append(parse_qs(self.rfile.read(int(self.headers["content-length"])).decode()))
                self.html("<h1>Submitted</h1><p>" + html.escape(json.dumps(submitted[-1])) + "</p>")

        with ThreadingHTTPServer(("127.0.0.1", 0), Portal) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                browser = subprocess.Popen(["epiphany-browser", "--private-instance", url],
                                           env=browser_env(),
                                           stderr=subprocess.DEVNULL)
                self.procs.append(browser)
                wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == browser.pid), None))
                primary, log = self.terminal("t-human")
                r = run_task(grant(["org.gnome.Epiphany"]), kind="web_form", url=url, complex_js=True,
                             radio_hints=["Collect in store"], dynamic_field_hints=["Our reference"],
                             dynamic_value="Å17", submit_hints=["Review"], modal_confirm_hints=["Approve"],
                             background=True, window_id=wid, timeout_s=10)
                self.assertEqual(r.get("status"), "done", r)
                self.assertEqual(submitted, [{"route": ["collect"], "ref": ["Å17"], "done": ["yes"]}])
                self.assertTrue(next(w for w in windows() if w["id"] == primary)["is_focused"])
                self.assertEqual(read(log), "")
            finally:
                server.shutdown()
                thread.join()

    def test_som_and_stale_mark(self):
        from PIL import ImageChops
        wid = self.dialog_app()
        gid = grant(["t.dialog"])
        args = ["--window-id", wid, "--out", os.path.join(DIR, "som.png"), "--max-marks", 6]
        self.assertEqual(cli("som", *args, "--grant", grant())["error"], "out_of_scope")
        wait(lambda: len(cli("a11y", "--window-id", wid).get("elements", [])) > 6)
        before = self.annotated(wid, clean=True)
        s = cli("som", *args, "--grant", gid)
        self.assertEqual([m["id"] for m in s["marks"]], list(range(1, 7)), s)
        self.assertIsNotNone(ImageChops.difference(before, self.annotated(wid)).getbbox())
        self.assertIsNone(ImageChops.difference(before, self.annotated(wid, clean=True)).getbbox())
        button, = [m for m in s["marks"] if m["name"] == "Entry 01"]
        action = dict(type="click_mark", window_id=wid, mark=button["id"], visual=True, animate_ms=20)
        self.assertEqual(act(gid, som_id="wrong", **action)["error"], "stale_som")
        self.assertTrue(act(gid, som_id=s["som_id"], **action)["ok"])
        def names():
            return [e["name"] for e in cli("a11y", "--fresh", "--window-id", wid)["elements"]]
        wait(lambda: "Picked 01" in names())
        self.assertTrue(act(gid, type="scroll", window_id=wid, x=70, y=180, dx=0, dy=12)["ok"])
        wait(lambda: "Entry 01" not in names() or all(m["bounds"] != button["bounds"] for m in
             cli("a11y", "--fresh", "--window-id", wid)["elements"] if m["name"] == "Entry 01"))
        self.assertEqual(act(gid, som_id=None, **action)["error"], "stale_mark")
        self.assertNotIn("Entry 01", json.dumps(cli("audit", "--grant", gid)))

    def test_diff_capture_and_mcp_marks(self):
        from PIL import Image, ImageChops
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]])
        path = os.path.join(DIR, "diff.png")
        def call(name, **args):
            data = json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                                   params=dict(name=name, arguments=dict(grant_id=gid, **args))))
            line = subprocess.check_output([CLI, "mcp-stdio"], input=data+"\n", text=True, timeout=5)
            return json.loads(json.loads(line)["result"]["content"][0]["text"])
        options = dict(window_id=wid, out=path, include_overlay=True)
        first = call("screenshot", frame_hash=True, **options)
        with Image.open(path) as image:
            before = image.convert("RGB")
        os.unlink(path)
        since = first["frame_hash"]
        same = call("screenshot", since_hash=since, **options)
        self.assertEqual((same["path"], same["diff_bounds"], same["changed"], same["changed_ratio"]),
                         (None, None, False, 0))
        self.assertFalse(os.path.exists(path))
        cli("overlay", "highlight", "--window-id", wid, "--bounds", "[70,300,120,50]")
        delta = call("screenshot", since_hash=since, **options)
        after = self.annotated(wid)
        diff = ImageChops.difference(before, after)
        x, y, u, v = diff.getbbox()
        self.assertEqual(delta["diff_bounds"], [x, y, u-x, v-y])
        # Union the three change masks in Pillow. A pixel with even a
        # one-bit change in any channel still counts exactly once.
        red, green, blue = diff.split()
        unchanged = ImageChops.lighter(red, ImageChops.lighter(green, blue)).histogram()[0]
        self.assertAlmostEqual(delta["changed_ratio"], 1 - unchanged / (before.width*before.height))
        with Image.open(path) as crop:
            self.assertEqual(crop.tobytes(), after.crop((x,y,u,v)).tobytes())
        self.assertEqual(cli("capture", "--window-id", wid, "--out", path,
                             "--since-hash", "invalid")["error"], "invalid_hash")
        s = call("som", window_id=wid, out=path)
        self.assertEqual({m["source"] for m in s["marks"]}, {"a11y"})
        self.assertEqual([m["name"] for m in s["marks"]], ["Preview", "Share", "Export"])
        export, = [m for m in s["marks"] if m["name"] == "Export"]
        result = call("act", action=dict(type="click_mark", window_id=wid, som_id=s["som_id"], mark=export["id"]))
        self.assertTrue(result["ok"], result)
        result = call("confirm", window_id=wid, target="Export", prompt="Export file?", timeout_s=.08)
        self.assertIn(result.get("error"), ("timeout", "cancelled"), result)
        original = next(w for w in windows() if w["id"] == wid)["geometry"]
        subprocess.run(["niri", "msg", "action", "move-floating-window", "--id", str(wid), "--x", "+60"],
                       check=True)
        wait(lambda: next(w for w in windows() if w["id"] == wid)["geometry"] != original)
        result = act(gid, type="click_mark", window_id=wid, som_id=s["som_id"], mark=export["id"])
        self.assertEqual(result.get("error"), "stale_som", result)

    @unittest.skipUnless(os.environ.get("NIRI_TEST_QMP"), "requires VM physical mouse")
    def test_confirm_clicks(self):
        from PIL import ImageChops
        log = os.path.join(DIR, "seat-buttons")
        wid = self.review_window(log)["id"]
        clean = self.annotated(wid, clean=True)
        for choice, approved in (("deny", False), ("allow", True)):
            p = subprocess.Popen([CLI, "confirm", "--window-id", str(wid), "--target", "Export",
                                  "--prompt", "Proceed?", "--timeout-s", "4"], stdout=-1)
            self.procs.append(p)
            wait(lambda: ImageChops.difference(clean, self.annotated(wid)).getbbox())
            before = self.annotated(wid)
            start = time.monotonic()
            # A control click outside the card must reach the GTK capture
            # controller. Neither edge of the early or final HUD clicks may.
            if not approved:
                print("test-click-outside", flush=True)
                wait(lambda: os.path.exists(log) and len(read(log).splitlines()) >= 2)
                print("test-click-deny", flush=True)
            watcher = self.watch("--window-id", wid)
            print("test-place-away", flush=True)
            print("test-hover-" + choice, flush=True)
            wait(lambda: ImageChops.difference(before, self.annotated(wid)).getbbox(), 1)
            time.sleep(max(0, .56 - (time.monotonic() - start)))
            self.assertIsNone(p.poll())
            print("test-click-" + choice, flush=True)
            reply = json.loads(p.communicate(timeout=2)[0])
            self.assertTrue(reply["ok"], reply)
            self.assertEqual((reply["approved"], reply["allowed"], reply["by"]), (approved, approved, "click"))
            time.sleep(.09)
            self.assertEqual(read(log).splitlines(), ["button-press", "button-release"])
            while select.select([watcher.stdout], [], [], .01)[0]:
                self.assertNotEqual(json.loads(watcher.stdout.readline())["kind"], "human_takeover")
            self.assertIsNone(ImageChops.difference(clean, self.annotated(wid)).getbbox())

    @unittest.skipUnless(os.environ.get("NIRI_TEST_QMP"), "requires VM physical mouse")
    def test_confirm_hidpi(self):
        """Hover on first paint, no leaked edges, then a real action and takeover."""
        from PIL import ImageChops
        def scale(value):
            subprocess.run(["niri", "msg", "output", "Virtual-1", "scale", str(value)], check=True)
            wait(lambda: json.loads(subprocess.check_output(
                ["niri", "msg", "-j", "outputs"]))["Virtual-1"]["logical"]["scale"] == value)
        self.addCleanup(scale, 1)
        for factor in (1.5, 2):
            scale(factor)
            log = os.path.join(DIR, f"physical-{factor}")
            win = self.review_window(log, fresh_display=True)
            wid, gid = win["id"], grant([win["app_id"]])
            args = ["--window-id", wid, "--grant", gid]
            clean = self.annotated(wid, clean=True)
            self.assertEqual(clean.size, (int(900*factor), int(420*factor)))
            marks = cli("som", *args, "--out", os.path.join(DIR, "hidpi.png"), "--ttl-ms", 10000)
            share, = [m for m in marks["marks"] if m["name"] == "Share"]
            self.assertTrue(cli("overlay", "clear", *args)["ok"])
            for choice, x in (("deny", 555), ("allow", 345)):
                place = f"test-place-{int(10*factor)}-{choice}"
                print(place, flush=True)
                time.sleep(.15)
                proc = subprocess.Popen([CLI, "confirm", *map(str, args), "--target", "Share",
                                         "--prompt", "Proceed?", "--timeout-s", "5"], stdout=-1)
                self.procs.append(proc)
                box = tuple(round(v*factor) for v in (x-90, 230, x+90, 260))
                def card():
                    frame = self.annotated(wid)
                    if ImageChops.difference(clean, frame).getbbox():
                        return frame.crop(box)
                hot = wait(card)
                start = time.monotonic()
                print("test-place-away", flush=True)
                wait(lambda: ImageChops.difference(hot, card()).getbbox())
                print(place, flush=True)
                wait(lambda: not ImageChops.difference(hot, card()).getbbox())
                time.sleep(max(0, .55 - (time.monotonic() - start)))
                watcher = self.watch(*args)
                approved = choice == "allow"
                print("test-approve-here" if approved else "test-deny-here", flush=True)
                reply = json.loads(proc.communicate(timeout=2)[0])
                self.assertEqual((reply["ok"], reply["approved"], reply["by"]), (True, approved, "click"))
                if approved:
                    # Start before the human releases the button. Only the
                    # intentional click_mark may reach the GTK controller.
                    result = act(gid, type="click_mark", window_id=wid, mark=share["id"],
                                 som_id=marks["som_id"], visual=True, animate_ms=180)
                    self.assertTrue(result["ok"], result)
                    wait(lambda: os.path.exists(log) and len(read(log).splitlines()) >= 2)
                time.sleep(.12)
                self.assertEqual(read(log).splitlines() if os.path.exists(log) else [],
                                 ["button-press", "button-release"] if approved else [])
                while select.select([watcher.stdout], [], [], .03)[0]:
                    self.assertNotEqual(json.loads(watcher.stdout.readline())["kind"], "human_takeover")
                if approved:
                    if factor == 2:
                        # An actual key must end the grace period immediately.
                        print("test-input-keyboard", flush=True)
                        self.assertEqual(self.event(watcher, "human_takeover")["device"], "keyboard")
                    else:
                        time.sleep(max(0, 1.95 - (time.monotonic() - start)))
                    print("test-input-pointer", flush=True)
                    self.assertEqual(self.event(watcher, "human_takeover")["device"], "pointer")
            os.kill(win["pid"], signal.SIGKILL)
            wait(lambda: all(w["id"] != wid for w in windows()))

    def test_frozen_grounding(self):
        healthy = self.review_window()
        win = self.review_window()
        wid = win["id"]
        args = ["--window-id", wid]
        point = ["point-out", *args, "--target", "Export", "--animate-ms", 0]
        self.assertEqual(cli(*point)["source"], "a11y")
        os.kill(win["pid"], signal.SIGSTOP)
        try:
            wait(lambda: "\nState:\tT" in read(f"/proc/{win['pid']}/status"))
            # A fresh toolkit read must time out, without tying up the bus
            # connection used by the other application.
            stalled = subprocess.Popen([CLI, "a11y", "--fresh", "--window-id", str(wid)], stdout=-1)
            self.procs.append(stalled)
            time.sleep(.025)
            live = cli("a11y", "--fresh", "--window-id", healthy["id"])
            self.assertTrue(any(e["name"] == "Export" for e in live["elements"]), live)
            self.assertIsNone(stalled.poll())
            start = time.monotonic()
            marks = cli("som", *args, "--out", os.path.join(DIR, "frozen.png"))
            self.assertLess(time.monotonic() - start, 1)
            self.assertTrue(any(m["source"] == "ocr" and m["name"] == "Export" for m in marks["marks"]), marks)
            self.assertEqual(json.loads(stalled.communicate(timeout=1)[0])["error"], "atspi_timeout")
            start = time.monotonic()
            result = cli(*point)
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(result.get("source"), "ocr", result)
        finally:
            os.kill(win["pid"], signal.SIGCONT)
        self.assertEqual(cli(*point)["source"], "a11y")

    def test_confirm_physical_and_cancel(self):
        from PIL import ImageChops
        win = self.review_window()
        wid, gid = win["id"], grant([win["app_id"]])
        before = self.annotated(wid, clean=True)
        def request():
            p = subprocess.Popen([CLI, "confirm", "--window-id", str(wid), "--grant", gid,
                                  "--target", "Export", "--prompt", "Proceed?", "--timeout-s", "4"], stdout=-1)
            self.procs.append(p)
            wait(lambda: ImageChops.difference(before, self.annotated(wid)).getbbox())
            self.assertIsNone(ImageChops.difference(before, self.annotated(wid, clean=True)).getbbox())
            return p
        def gone():
            wait(lambda: not ImageChops.difference(before, self.annotated(wid)).getbbox())
        if os.environ.get("NIRI_TEST_QMP"):
            for key, allowed in (("esc", False), ("ret", True)):
                p = request()
                print("test-input-ret", flush=True)  # too early
                time.sleep(.56)
                self.assertTrue(act(gid, type="key", window_id=wid, combo="y")["ok"])
                time.sleep(.025)
                self.assertIsNone(p.poll())
                print("test-input-" + key, flush=True)
                reply = json.loads(p.communicate(timeout=2)[0])
                self.assertIs(reply.get("allowed"), allowed, reply)
                self.assertEqual((reply["by"], reply["approved"]), ("keyboard", allowed))
                gone()
        p = request()
        p.kill()
        p.communicate(timeout=2)
        gone()
        p = request()
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.assertEqual(json.loads(p.communicate(timeout=2)[0])["error"], "revoked")
        gone()
        gid = grant([win["app_id"]])
        p = request()
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                self.assertFalse(json.loads(p.communicate(timeout=2)[0])["ok"])
            finally:
                release_locker(locker)
        wait(lambda: cli("windows")["ok"])
        gone()
        p = request()
        self.procs[0].kill()
        self.assertFalse(json.loads(p.communicate(timeout=2)[0])["ok"])

    @unittest.skipUnless(os.environ.get("NIRI_TEST_QMP"), "requires VM physical keyboard")
    def test_confirm_layouts(self):
        from pathlib import Path
        from PIL import ImageChops
        original = Path.home() / ".config/niri/config.kdl"
        config = Path(DIR, "layouts.kdl")
        config.write_text(original.read_text() + '\ninput { keyboard { xkb { layout "de,ru,gr"; }; }; }\n')
        def layouts():
            return json.loads(subprocess.check_output(["niri", "msg", "-j", "keyboard-layouts"]))
        def load(path):
            subprocess.run(["niri", "msg", "action", "load-config-file", "--path", path], check=True)
        old = layouts()
        try:
            load(config)
            wait(lambda: len(layouts()["names"]) == 3)
            win = self.review_window()
            wid = win["id"]
            before = self.annotated(wid, clean=True)
            for index, key in [(0, "z"), (1, "n"), (2, "y"), (2, "esc"), (1, "ret")]:
                for _ in range(3):
                    if layouts()["current_idx"] == index:
                        break
                    subprocess.run(["niri", "msg", "action", "switch-layout", "next"], check=True)
                self.assertEqual(layouts()["current_idx"], index)
                p = subprocess.Popen([CLI, "confirm", "--window-id", str(wid), "--target", "Export",
                                      "--prompt", "Proceed?", "--timeout-s", "4"], stdout=-1)
                self.procs.append(p)
                wait(lambda: ImageChops.difference(before, self.annotated(wid)).getbbox())
                time.sleep(.53)
                print("test-input-" + key, flush=True)
                reply = json.loads(p.communicate(timeout=2)[0])
                self.assertIs(reply.get("allowed"), key in ("z", "y", "ret"), (layouts(), key, reply))
                wait(lambda: not ImageChops.difference(before, self.annotated(wid)).getbbox())
        finally:
            load(original)
            wait(lambda: layouts() == old)

    def test_busy_desktop(self):
        """Switch workspaces during an overlay, then act behind a quiet primary desktop."""
        from PIL import ImageChops
        def workspace(n):
            subprocess.run(["niri", "msg", "action", "focus-workspace", str(n)], check=True)
        def spawn(*args):
            env = editor_env() if args[0] == "mousepad" else dict(os.environ, QT_QPA_PLATFORM="wayland", GSK_RENDERER="cairo")
            p = subprocess.Popen(args, stderr=subprocess.DEVNULL, env=env)
            self.procs.append(p)
            return p.pid
        def window(pid):
            return wait(lambda: next((w for w in windows() if w["pid"] == pid), None))
        def terminals(n):
            return [spawn("foot", "--app-id", "t-busy", "sleep", "60") for _ in range(n)]
        workspace(1)
        primary, log = self.terminal("t-human")
        group1 = terminals(2)
        for pid in group1:
            window(pid)
        try:
            workspace(2)
            editor = spawn("mousepad", "--disable-server")
            qt = spawn("python3", "-c", """
from PyQt6.QtWidgets import QApplication, QPushButton
app = QApplication([])
app.setDesktopFileName("t-busy-qt")
b = QPushButton("Queue job")
b.setFixedSize(300,100)
b.clicked.connect(lambda: b.setWindowTitle("Queued"))
b.show()
app.exec()
""")
            group2 = terminals(3)
            hidden = self.dialog_app()
            for pid in [editor, qt, *group2]:
                window(pid)
            workspace(3)
            group3 = terminals(4)
            canvas = spawn("python3", "-c", """
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib
Gtk.init()
w = Gtk.Window(title="Counters")
w.set_decorated(False)
w.set_resizable(False)
a = Gtk.DrawingArea(content_width=410, content_height=240)
def draw(area, ctx, width, height):
    ctx.set_source_rgb(.1,.1,.2)
    ctx.paint()
    ctx.set_source_rgb(1,1,1)
    ctx.select_font_face("DejaVu Sans Mono",0,1)
    ctx.set_font_size(22)
    ctx.move_to(40,100)
    ctx.show_text("Launch job")
def clicked(*args):
    w.set_title("Launched")
click = Gtk.GestureClick()
click.connect("pressed",clicked)
a.add_controller(click)
a.set_draw_func(draw)
w.set_child(a)
w.present()
GLib.MainLoop().run()
""")
            for pid in group3:
                window(pid)
            paint = window(canvas)
            terminal, background = self.terminal("t-a")
            workspace(4)
            group4 = terminals(5)
            for pid in group4:
                window(pid)
            # Change focus twice during an animated request, then close
            # its target while the compositor still owns the annotation.
            closing = window(group4[-1])
            active = subprocess.Popen([CLI, "overlay", "cursor", "--window-id", str(closing["id"]),
                                       "--x", "150", "--y", "200", "--animate-ms", "900",
                                       "--ttl-ms", "2000"], stdout=-1)
            self.procs.append(active)
            self.assertTrue(json.loads(active.communicate(timeout=2)[0])["ok"])
            workspace(2)
            workspace(3)
            pids = {p.pid for p in self.procs}
            self.assertEqual(sum(w["pid"] in pids for w in windows()), 20)
            os.kill(group4.pop(), signal.SIGTERM)
            wait(lambda: not any(w["id"] == closing["id"] for w in windows()))
            self.assertEqual(cli("som", "--window-id", closing["id"], "--out", "/dev/null")["error"],
                             "stale_window")
            workspace(4)
            group4.extend(terminals(1))
            window(group4[-1])
        finally:
            workspace(1)
            subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(primary)], check=True)
        wait(lambda: any(w["is_focused"] and w["id"] == primary for w in windows()))
        ids = {primary, terminal, hidden, *(window(p)["id"] for p in [*group1, *group2, *group3, *group4, editor, qt, canvas])}
        self.assertEqual(len(ids), 20)
        self.assertEqual(len({w["workspace_id"] for w in windows() if w["id"] in ids}), 4)
        # No new surfaces are pending once every column has a real layout.
        wait(lambda: all(None not in w["geometry"] for w in windows() if w["id"] in ids))
        from PIL import Image
        def desktop():
            path = os.path.join(DIR, "workspace-one.png")
            self.assertTrue(cli("capture", "--include-overlay", "--out", path)["ok"])
            with Image.open(path) as image:
                return image.convert("RGB")
        before = desktop()
        started = time.monotonic()
        g = grant(["t.dialog", "t-a", paint["app_id"]])
        screen = os.path.join(DIR, "busy.png")
        for _ in range(5):
            self.assertTrue(ids <= {w["id"] for w in windows()})
            nodes = cli("a11y", "--window-id", hidden, "--grant", g)["elements"]
            self.assertIn("Save...", [node["name"] for node in nodes])
        self.assertEqual(cli("point-out", "--window-id", hidden, "--target", "Save...", "--animate-ms", 0,
                             "--grant", g)["source"], "a11y")
        self.assertEqual(cli("confirm", "--window-id", hidden, "--target", "Save...", "--prompt", "Save?",
                             "--timeout-s", 2, "--grant", g)["error"], "not_focused")
        gtk = cli("som", "--window-id", hidden, "--out", screen, "--grant", g)
        entry, = [m for m in gtk["marks"] if m["name"] == "Entry 01"]
        self.assertEqual(entry["source"], "a11y")
        reply = act(g, type="click_mark", window_id=hidden, mark=entry["id"],
                    som_id=gtk["som_id"], background=True)
        self.assertTrue(reply["ok"], reply)
        wait(lambda: any(n["name"] == "Picked 01" for n in
                         cli("a11y", "--fresh", "--window-id", hidden, "--grant", g)["elements"]))
        marks = cli("som", "--window-id", paint["id"], "--out", screen, "--grant", g)
        launch, = [m for m in marks["marks"] if m["name"] == "Launch job"]
        self.assertEqual(launch["source"], "ocr")
        r = act(g, type="click_mark", window_id=paint["id"], mark=launch["id"],
                som_id=marks["som_id"], background=True, visual=True, animate_ms=40)
        self.assertTrue(r["ok"], r)
        wait(lambda: window(canvas)["title"] == "Launched")
        self.assertTrue(act(g, type="type", text="busy", window_id=terminal, background=True)["ok"])
        wait(lambda: read(background) == "busy")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(read(log), "")
        self.assertTrue(next(w for w in windows() if w["id"] == primary)["is_focused"])
        # The three terminals can blink their carets. A misplaced
        # spotlight, guidance card or workspace switch must be detected.
        diff = ImageChops.difference(before, desktop()).convert("L")
        self.assertLess(sum(diff.histogram()[20:]), 1000)

    def test_three_distinct_workspaces(self):
        # Occupy each workspace before activating the next. Niri otherwise
        # removes the empty workspace, putting both clients on one workspace.
        def workspace(n):
            subprocess.run(["niri", "msg", "action", "focus-workspace", str(n)], check=True)

        def window_for(p):
            return wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))

        workspace(1)
        primary, log = self.terminal("t-human")
        workspace(2)
        path = os.path.join(DIR, "separate.txt")
        open(path, "w").close()
        editor = subprocess.Popen(["mousepad", "--disable-server", path], env=editor_env(), stderr=subprocess.DEVNULL)
        self.procs.append(editor)
        edit_id = window_for(editor)
        workspace(3)
        terminal = subprocess.Popen(["foot", "--app-id", "t-a", "sh"], stderr=subprocess.DEVNULL)
        self.procs.append(terminal)
        term_id = window_for(terminal)
        workspace(1)
        wait(lambda: any(w["is_focused"] and w["id"] == primary for w in windows()))
        ids = {primary, edit_id, term_id}
        self.assertEqual(len({w["workspace_id"] for w in windows() if w["id"] in ids}), 3)
        gid = grant(["org.xfce.mousepad"], paths=[path])
        wrong = run_task(gid, kind="edit_note", window_id=term_id, path=path, lines=["wrong"], background=True)
        self.assertEqual(wrong["status"], "stopped")
        out = {}
        worker = threading.Thread(target=lambda: out.update(run_task(
            gid, kind="edit_note", window_id=edit_id, path=path, lines=["Édit π"], background=True)))
        worker.start()
        r = run_task(grant(), kind="terminal_cmd", window_id=term_id, command="echo READ:ABC1234",
                     marker_prefix="READ:", background=True, timeout_s=5)
        worker.join(8)
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(read(path), "Édit π\n")
        self.assertEqual(r.get("extracted"), "ABC1234", r)
        self.assertTrue(next(w for w in windows() if w["id"] == primary)["is_focused"])
        self.assertEqual(read(log), "")

    def test_terminal_ocr_all_token_chars(self):
        """Every glyph of the default font, at several sizes, must survive the round trip."""
        text = "0O1lI8B5S2Z6G|abcdefghijkmnopqrstuvwxyzACDEFHJKLMNPQRTUVWXY3479-_./"
        for size in (10, 11, 13, 18):
            p = subprocess.Popen(["foot", "--app-id", "t-a", "-f", f"monospace:size={size}", "-W", "90x20", "sh"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.procs.append(p)
            wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))
            subprocess.run(["niri", "msg", "action", "maximize-column"], check=True)
            r = run_task(grant(), kind="terminal_cmd", window_id=wid, command=f"echo 'T:{text}'",
                         marker_prefix="T:", timeout_s=8)
            self.assertEqual(r.get("extracted"), text, (size, r))
            p.kill()

    @independent
    def test_wait_revocation(self):
        wid, _ = self.terminal(self.app)
        gid = grant([self.app])
        result = {}
        worker = threading.Thread(target=lambda: result.update(
            cli("wait", "--window-id", wid, "--mode", "stable", "--stable-ms", 5000,
                "--timeout-ms", 6000, "--grant", gid)))
        worker.start()
        time.sleep(.08)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        worker.join(timeout=2)
        self.assertEqual(result.get("error"), "revoked", result)
        self.assertEqual(cli("a11y", "--window-id", wid, "--grant", gid)["error"], "revoked")
        self.assertEqual(cli("capture", "--window-id", wid, "--grant", grant([self.app], allow=["act"]),
                             "--out", "/dev/null")["error"], "out_of_scope")

    @independent
    def test_audit_integrity(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0, "/opt/secondseat/lib")
        from audit import Audit
        chain = Audit("example")
        for _ in range(4096 + 2):
            chain.record("capture", True, 1, "test")
        self.assertEqual(chain.snapshot()["events"][0]["seq"], 3)
        lines = chain.lines()
        for i, old, new in ((-3, '"ok": true', '"ok": false'), (1, '"seq": 3', '"seq": 2'), (0, lines[0], lines[2])):
            tampered = lines.copy()
            tampered[i] = tampered[i].replace(old, new)
            self.assertNotEqual(lines, tampered)
            with patch.object(chain, "lines", lambda: tampered), \
                    self.assertRaisesRegex(ValueError, "invalid_audit_chain"):
                chain.snapshot()
        with patch.object(chain, "lines", lambda: lines[:-3] + lines[-1:]), \
                self.assertRaisesRegex(ValueError, "invalid_audit_chain"):
            chain.snapshot()

    def test_semantics_and_audit(self):
        # The input's accessible name is empty, the label is its placeholder.
        program = """
import gi, signal
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib
Gtk.init()
window = Gtk.Window(title="Compose")
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.set_child(box)
entry = Gtk.Entry(placeholder_text="Your message")
entry.set_text("replace me")
box.append(entry)
for title in ("Same", "Same", "Finish"):
    b = Gtk.Button(label=title)
    b.connect("clicked", lambda b: b.set_label("Done"))
    box.append(b)
def external_change():
    entry.set_text("outside edit")
    GLib.idle_add(lambda: print("changed", flush=True))
    return False
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, external_change)
window.present()
GLib.MainLoop().run()
"""
        p = subprocess.Popen(["python3", "-c", program], stdout=-1, stderr=subprocess.DEVNULL)
        self.addCleanup(p.stdout.close)
        self.procs.append(p)
        w = wait(lambda: next((w for w in windows() if w["pid"] == p.pid), None))
        wid = w["id"]
        gid = grant([w["app_id"]])

        def elements():
            return cli("a11y", "--window-id", wid).get("elements", [])
        wait(lambda: any(e["name"] == "Your message" for e in elements()))
        fresh = cli("a11y", "--window-id", wid, "--fresh")
        self.assertEqual(fresh["snapshot_age_ms"], 0)
        self.assertTrue(any(e["value"] == "replace me" for e in fresh["elements"]))
        # No agent input or change of title. A GTK accessibility signal
        # can invalidate an observation before its one-frame limit.
        p.send_signal(signal.SIGUSR1)
        self.assertTrue(select.select([p.stdout], [], [], 4)[0])
        self.assertEqual(p.stdout.readline(), b"changed\n")
        updated = cli("a11y", "--window-id", wid)
        self.assertTrue(any(e["value"] == "outside edit" for e in updated["elements"]), updated)
        self.assertEqual(updated["snapshot_age_ms"], 0)
        secret = "private Åλ★"
        click = dict(type="click_element", window_id=wid, background=True)
        edit = dict(type="set_value", name="Your message", text=secret, role="entry", window_id=wid)
        self.assertEqual(act(grant(), **edit)["error"], "out_of_scope")
        self.assertEqual(act(gid, name="Same", **click)["error"], "ambiguous_element")
        self.assertEqual(act(gid, name="Absent", **click)["error"], "element_not_found")
        if os.environ.get("NIRI_TEST_QMP"):
            # Interrupt a real replacement, including the deferred Ctrl+A
            # and text batch. Only the user's single h may edit the field.
            from PIL import ImageChops
            watcher = self.watch("--window-id", wid)
            action = dict(edit, visual=True, animate_ms=1800)
            proc = subprocess.Popen([CLI, "act", "--grant", gid, "--json", json.dumps(action)], stdout=-1)
            self.procs.append(proc)
            wait(lambda: any(g["id"] == gid[:8] and g["windows"] for g in cli("status")["grants"]))
            # A status row alone does not identify a live glide. Check
            # actual overlay pixels before delivering the interrupt.
            wait(lambda: ImageChops.difference(self.annotated(wid, clean=True), self.annotated(wid)).getbbox())
            print("test-input-keyboard", flush=True)
            try:
                reply = json.loads(proc.communicate(timeout=.5)[0])
            finally:
                # Do not let a delayed QMP key escape into the next test
                # even if the original half-second deadline fails.
                self.assertEqual(self.event(watcher, "human_takeover", 2)["device"], "keyboard")
            self.assertEqual(reply["error"], "human_takeover")
            value = wait(lambda: next((e["value"] for e in elements() if e["name"] == "Your message"
                                      and "h" in e["value"]), None))
            self.assertIn(value.replace("h", ""), ("", "outside edit"))
        self.assertTrue(act(gid, **edit)["ok"])
        self.assertTrue(any(e["value"] == secret for e in elements()))
        self.assertTrue(act(gid, name="Finish", role="push button", **click)["ok"])
        wait(lambda: any(e["name"] == "Done" for e in elements()))
        self.assertTrue(cli("capture", "--window-id", wid, "--out", "/dev/null", "--grant", gid)["ok"])
        cli("grant", "revoke", "--id", gid)
        self.assertEqual(act(gid, **edit)["error"], "revoked")
        report = cli("audit", "--grant", gid)
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual([e["kind"] for e in report["events"] if e["ok"]],
                         ["grant_create", "act", "act", "capture", "revoke"])
        self.assertEqual(report["head"], report["events"][-1]["hash"])

    def test_mcp_inline_images(self):
        import base64
        import io
        from pathlib import Path
        from PIL import Image
        win = self.review_window()
        wid = win["id"]
        path = Path(DIR, "inline.png")
        with subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True) as proc:
            def call(name, **args):
                proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                                                 params=dict(name=name, arguments=args))) + "\n")
                proc.stdin.flush()
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                return json.loads(proc.stdout.readline())
            def check(name, **args):
                result = call(name, **args)["result"]
                self.assertFalse(result["isError"], result)
                text, *images = result["content"]
                self.assertEqual(text["type"], "text")
                return json.loads(text["text"]), images
            def decode(images, size=(900, 420)):
                block, = images
                self.assertEqual((block["type"], block["mimeType"]), ("image", "image/png"))
                data = base64.b64decode(block["data"], validate=True)
                with Image.open(io.BytesIO(data)) as png:
                    self.assertEqual((png.format, png.size), ("PNG", size))
                    png.load()
                return data
            shot, blocks = check("screenshot", window_id=wid, include_image=True, frame_hash=True)
            self.assertIsNone(shot["path"])
            clean = decode(blocks)
            self.assertEqual((shot["width"], shot["height"], shot["image_bytes"]), (900, 420, len(clean)))
            same, blocks = check("screenshot", window_id=wid, include_image=True, since_hash=shot["frame_hash"])
            self.assertFalse(same["changed"])
            self.assertEqual(same["image_bytes"], 0)
            self.assertEqual(blocks, [])
            marks, blocks = check("som", window_id=wid, include_image=True, out=str(path))
            self.assertEqual(len(marks["marks"]), 3)
            self.assertEqual(decode(blocks), path.read_bytes())
            self.assertNotEqual(clean, path.read_bytes())
            for name in ("screenshot", "som"):
                meta, blocks = check(name, window_id=wid, include_image=True, max_width=321, out=str(path))
                small = decode(blocks, (321, 150))
                self.assertEqual((meta["width"], meta["height"], meta["image_bytes"]), (321, 150, len(small)))
                with Image.open(path) as full:
                    self.assertEqual(full.size, (900, 420))
                if name == "som":
                    self.assertEqual(meta["marks"], marks["marks"])
                else:
                    self.assertEqual(path.read_bytes(), clean)
                for bad in (0, -1, 1.5, True, "100"):
                    self.assertEqual(call(name, window_id=wid, include_image=True, max_width=bad)["error"]["code"], -32602)
                self.assertEqual(call(name, window_id=wid, out=str(path), max_width=321)["error"]["code"], -32602)
            _, blocks = check("screenshot", window_id=wid, include_image=True, max_width=1920)
            self.assertEqual(decode(blocks), clean)
            for options in ({}, {"include_image": False}):
                self.assertEqual(check("screenshot", window_id=wid, out=str(path), **options)[1], [])
                self.assertEqual(clean, path.read_bytes())
            self.assertEqual(call("som", window_id=wid, include_image="true")["error"]["code"], -32602)
            self.assertEqual(call("screenshot", include_image=False)["error"]["code"], -32602)
            self.assertTrue(check("doctor")[0]["checks"]["agent"]["ok"])
            rec, _ = check("record", window_id=wid, out=os.path.join(DIR, "inline-record"), frames=2)
            self.assertEqual(rec["frames"], 2)

    def test_mcp_record_disconnect(self):
        from pathlib import Path
        folder = Path(DIR, "dropped-record")
        args = dict(window_id=self.review_window()["id"], out=str(folder), seconds=10)
        with subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True) as proc:
            proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                                             params=dict(name="record", arguments=args))) + "\n")
            proc.stdin.flush()
            wait(lambda: (folder / "frame_002.png").exists())
            proc.stdout.close()
            proc.wait(timeout=2)
            meta = folder / "meta.json"
            wait(lambda: meta.exists() and meta.read_bytes().endswith(b"\n"))
            self.assertEqual(json.loads(meta.read_bytes())["reason"], "disconnected")

    @independent
    def test_mcp_grant_policy(self):
        def rpc(enabled, name, args):
            cmd = [CLI, "mcp-stdio"] + (["--allow-grants"] if enabled else [])
            request = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
            return json.loads(subprocess.check_output(cmd, text=True, input=json.dumps(request)+"\n", timeout=5))

        scope = dict(app_ids=[self.app], allow=["observe"])
        args = dict(scope=scope, ttl=30)
        self.assertEqual(rpc(False, "grant_create", args)["error"]["code"], -32602)
        for bad in (dict(ttl=601), dict(scope={}), dict(scope=dict(scope, app_ids=[])),
                    dict(scope=dict(scope, allow=["other"])), dict(scope=dict(scope, app_ids=[""]))):
            self.assertEqual(rpc(True, "grant_create", {**args, **bad})["error"]["code"], -32602)
        grant_id = json.loads(rpc(True, "grant_create", args)["result"]["content"][0]["text"])["grant_id"]
        reply = rpc(False, "grant_revoke", dict(grant_id=grant_id))
        self.assertTrue(json.loads(reply["result"]["content"][0]["text"])["tasks_halted"])

    @independent
    def test_mcp_session(self):
        wid, log = self.terminal(self.app)
        gid = grant([self.app])
        proc = subprocess.Popen([CLI, "mcp-stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        calls = [{"id": 0, "method": "initialize"},
                 {"method": "notifications/initialized"}, {"id": 1, "method": "tools/list"}]
        for name, args in [
            ("act", {"grant_id": gid, "action": {"type": "type", "window_id": wid, "text": "mcp"}}),
            ("wait", {"window_id": wid, "mode": "stable", "stable_ms": 50}),
            ("a11y", {"window_id": 9999999}),
            ("screenshot", {"out": "/dev/null", "window_id": wid}),
            ("act", {"grant_id": gid}), ("windows", {}),
            ("a11y", {"window_id": wid, "fresh": "true"}),
            ("a11y", {"window_id": 9999999, "fresh": True}),
            ("find_text", {"window_id": wid, "text": "mcp"}), ("ocr", {"window_id": wid}),
            ("audit", {"grant_id": gid}), ("find_text", {"window_id": wid})]:
            calls.append(dict(id=len(calls) - 1, method="tools/call", params={"name": name, "arguments": args}))
        lines = "".join(json.dumps(dict(jsonrpc="2.0", **c)) + "\n" for c in calls)
        out, _ = proc.communicate("bad json\n" + lines, timeout=10)
        parse, *results = map(json.loads, out.splitlines())
        self.assertEqual(parse["error"]["code"], -32700)
        self.assertEqual([r["id"] for r in results], list(range(14)))
        self.assertEqual(results[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual({t["name"] for t in results[1]["result"]["tools"]},
                         {"session_start", "session_do", "session_end",
                          "windows", "spawn", "status", "grant_revoke", "screenshot", "a11y", "act", "wait", "find_text", "ocr", "audit",
                          "overlay_highlight", "overlay_spotlight", "overlay_callout", "overlay_status", "overlay_cursor", "overlay_clear", "point_out", "explain", "som", "confirm", "doctor", "record"})
        wait(lambda: read(log) == "mcp")
        self.assertTrue(results[4]["result"]["isError"])
        self.assertEqual(results[6]["error"]["code"], -32602)
        self.assertEqual(results[8]["error"]["code"], -32602)
        self.assertTrue(results[9]["result"]["isError"])
        self.assertEqual(results[13]["error"]["code"], -32602)
        for i in (2, 3, 5, 7, 10, 11, 12):
            self.assertTrue(json.loads(results[i]["result"]["content"][0]["text"])["ok"])
        self.assertFalse(cli("wait", "--window-id", wid, "--mode", "stable",
                             "--stable-ms", 500, "--timeout-ms", 30)["ok"])

    @independent
    def test_mcp_rejects_malformed_messages(self):
        def call(**arguments):
            return json.dumps(dict(jsonrpc="2.0", id="é\"", method="tools/call",
                                   params=dict(name="screenshot", arguments=arguments)))
        cases = [('{"jsonrpc":"2.0","id":1,"method":"ping"} x', -32700), ('{"id":NaN}', -32700),
                 ("[" * 5000, -32700), ("[]", -32600), ('{"jsonrpc":"2.0","id":{},"method":"ping"}', -32600),
                 (call(), -32602), (call(out="/dev/null", extra=1), -32602), (call(out="a\0b"), -32602),
                 (call(out="/dev/null", window_id=-1), -32602), (call(out="/dev/null", window_id=1.5), -32602),
                 ('{"jsonrpc":"2.0","id":1,"method":"nope"}', -32601)]
        lines = [line for line, _ in cases] + ['{"jsonrpc":"2.0","id":7,"method":"pi\\u006eg"}']
        p = subprocess.run([CLI, "mcp-stdio"], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=10)
        *errors, ping = map(json.loads, p.stdout.splitlines())
        self.assertEqual([e["error"]["code"] for e in errors], [code for _, code in cases])
        self.assertEqual(errors[5]["id"], "é\"")
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 7, "result": {}})

    def test_lock_mid_drag_and_restart(self):
        # Exercise the native lock watch over a persistent connection. The
        # compositor must invalidate it before swaylock signals readiness.
        wid, log, _, pid, worker, result = self.start_drag()
        mcp = subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True)
        watcher = self.watch()
        def listing():
            mcp.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                                            params={"name": "windows"})) + "\n")
            mcp.stdin.flush()
            self.assertTrue(select.select([mcp.stdout], [], [], 4)[0])
            return json.loads(json.loads(mcp.stdout.readline())["result"]["content"][0]["text"])
        try:
            self.assertIn(wid, [w["id"] for w in listing()["windows"]])
            with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
                try:
                    self.assertTrue(select.select([locker.stdout], [], [], 5)[0])
                    self.assertTrue(locker.stdout.read(1))
                    self.assertEqual(listing().get("error"), "locked")
                    self.assertEqual(cli("windows").get("error"), "locked")
                    self.assertEqual(cli("find-text", "--window-id", wid, "--text", "m").get("error"), "locked")
                    self.assertEqual(cli("ocr", "--window-id", wid).get("error"), "locked")
                    self.assertEqual(cli("overlay", "clear")["error"], "locked")
                    self.assertEqual(cli("overlay", "callout", "--window-id", wid, "--x", 20,
                                         "--y", 20, "--text", "Private")["error"], "locked")
                    self.assertEqual(cli("point-out", "--window-id", wid, "--target", "Private")["error"], "locked")
                    self.assertEqual(cli("capture", "--include-overlay", "--out", "/dev/null")["error"], "locked")
                    self.event(watcher, "session_locked")
                    worker.join(2)
                    self.assertEqual(result.get("error"), "locked", result)
                    wait(lambda: "m" in read(log))  # release before disconnect
                    os.kill(pid, signal.SIGKILL)
                    self.assertNotEqual(cli("health")["daemon_pid"], pid)
                    self.assertEqual(cli("windows").get("error"), "locked")
                    wait(lambda: listing().get("error") == "locked")
                finally:
                    release_locker(locker)
            wait(lambda: listing()["ok"])
            self.assertIn(wid, [w["id"] for w in windows()])
        finally:
            mcp.terminate()
            mcp.communicate(timeout=3)

    def test_broker_framing(self):
        for prefix in (b"", b"\x01"):
            body = b"/tmp\0health\0"
            with socket.socket(socket.AF_UNIX) as one:
                one.settimeout(4)
                one.connect("/opt/secondseat/run/control.sock")
                if prefix:
                    one.sendall(prefix)
                    one.sendall(len(body).to_bytes(4, "little"))
                one.sendall(body)
                if not prefix:
                    one.shutdown(socket.SHUT_WR)
                with one.makefile("rb") as replies:
                    self.assertTrue(json.loads(replies.readline())["ok"])
                    self.assertEqual(replies.read(1), b"")
        # A partial second request belongs to this stream, never to a
        # different client served on the same thread.
        def frame(body):
            return b"\0" + len(body).to_bytes(4, "little") + body
        with socket.socket(socket.AF_UNIX) as session:
            session.settimeout(4)
            session.connect("/opt/secondseat/run/secondseat.sock")
            with session.makefile("rb") as replies:
                for command in (b"health", b"windows", b"invalid", b"windows"):
                    packet = frame(b"/tmp\0" + command + b"\0")
                    session.sendall(packet[:2])
                    self.assertTrue(cli("health")["ok"])
                    session.sendall(packet[2:6])
                    session.sendall(packet[6:])
                    self.assertEqual(json.loads(replies.readline())["ok"], command != b"invalid")
                session.sendall(frame(b"/tmp\0windows"))
                self.assertEqual(json.loads(replies.readline())["error"], "invalid_request")
                self.assertEqual(replies.read(1), b"")

    def test_visual_drag_and_lock_cleanup(self):
        wid, log, gid, _, worker, result = self.start_drag(visual=True, animate_ms=240, steps=12)
        # Releasing the button does not clear an unexpired pointer or its ripple.
        worker.join(3)
        self.assertTrue(result.get("ok"), result)
        wait(lambda: "m" in read(log))
        self.assertEqual(cli("overlay", "clear", "--grant", gid)["cleared"], 1)
        self.assertTrue(cli("overlay", "callout", "--window-id", wid, "--x", 1, "--y", 1,
                            "--text", "Long wrapped guidance ✓ " * 25, "--ttl-ms", 30000)["ok"])
        self.assertTrue(cli("capture", "--window-id", wid, "--out", "/dev/null", "--include-overlay")["ok"])
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0])
                self.assertTrue(locker.stdout.read(1))
                self.assertEqual(cli("overlay", "clear")["error"], "locked")
            finally:
                release_locker(locker)
        wait(lambda: cli("windows")["ok"])
        self.assertEqual(cli("overlay", "clear", "--window-id", wid)["cleared"], 0)

    def start_drag(self, steps=512, **kwargs):
        # Foot's SGR mouse mode gives us an acknowledgement from the application
        # of both the press and the release, even after losing our broker.
        log = os.path.join(DIR, f"mouse-{time.monotonic_ns()}.log")
        self.procs.append(subprocess.Popen(
            ["foot", "--app-id", "t-mouse", "sh", "-c",
             f"stty raw -echo; printf '\\033[?1000h\\033[?1006h'; exec cat > {log}"],
            stderr=subprocess.DEVNULL))
        wid = wait(lambda: next((w["id"] for w in windows() if w["app_id"] == "t-mouse"), None))
        wait(lambda: os.path.exists(log))
        old = grant(["t-mouse"])
        pid = cli("health")["daemon_pid"]
        result = {}
        worker = threading.Thread(target=lambda: result.update(
            act(old, type="drag", window_id=wid, x1=50, y1=50, x2=300, y2=300, steps=steps, **kwargs)))
        worker.start()
        wait(lambda: "M" in read(log))
        self.assertTrue(worker.is_alive())
        return wid, log, old, pid, worker, result

    def test_kill_mid_drag(self):
        wid, log, old, pid, worker, result = self.start_drag()
        os.kill(pid, signal.SIGKILL)
        worker.join(2)
        self.assertEqual(result.get("error"), "daemon_disconnected", result)
        self.assertNotEqual(cli("health")["daemon_pid"], pid)
        wait(lambda: "m" in read(log))
        self.assertEqual(act(old, type="type", text="old", window_id=wid)["error"], "unknown_grant")
        new = grant(["t-mouse"])
        self.assertEqual(act(new, type="move", window_id=wid, x=5000, y=5)["error"], "outside_window")
        self.assertTrue(act(new, type="type", text="new", window_id=wid)["ok"])
        wait(lambda: read(log).endswith("new"))
        self.assertNotIn("old", read(log))
        self.assertEqual(read(log).count("M"), 1)

    def test_mcp_window_changes(self):
        """One session must see both opening and closing even after repeated listings."""
        with subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True) as mcp:
            def rpc(method, **params):
                mcp.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)) + "\n")
                mcp.stdin.flush()
                self.assertTrue(select.select([mcp.stdout], [], [], 4)[0])
                return json.loads(mcp.stdout.readline())["result"]

            def listed():
                reply = rpc("tools/call", name="windows", arguments={})
                self.assertFalse(reply["isError"])
                return {w["id"] for w in json.loads(reply["content"][0]["text"])["windows"]}

            try:
                rpc("initialize", protocolVersion="2024-11-05", capabilities={})
                before = listed()
                wid, _ = self.terminal("t-a")
                self.assertNotIn(wid, before)
                for _ in range(3):
                    self.assertIn(wid, listed())
                self.procs[-1].kill()
                wait(lambda: wid not in [w["id"] for w in windows()])
                self.assertNotIn(wid, listed())
            finally:
                mcp.terminate()

    def test_mcp_idle_sessions_and_restart(self):
        # Idle sessions must not tie up the dispatch pool. An established
        # session can reconnect, but a grant from the old broker cannot.
        wid, log = self.terminal("t-a")
        old = grant()
        clients = []
        def call(client, name="windows", **args):
            req = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
            client.stdin.write(json.dumps(req) + "\n")
            client.stdin.flush()
            self.assertTrue(select.select([client.stdout], [], [], 4)[0])
            return json.loads(json.loads(client.stdout.readline())["result"]["content"][0]["text"])
        try:
            for _ in range(20):
                client = subprocess.Popen([CLI, "mcp-stdio"], stdin=-1, stdout=-1, text=True)
                clients.append(client)
                self.assertTrue(call(client)["ok"])
            self.assertIn(wid, [w["id"] for w in windows()])
            os.kill(cli("health")["daemon_pid"], signal.SIGKILL)
            self.assertTrue(cli("health")["ok"])
            wait(lambda: call(client)["ok"])
            action = dict(type="type", window_id=wid, text="once")
            self.assertEqual(call(client, "act", grant_id=old, action=action)["error"], "unknown_grant")
            self.assertTrue(call(client, "act", grant_id=grant(), action=action)["ok"])
            wait(lambda: read(log) == "once")
        finally:
            for proc in clients:
                proc.terminate()
                proc.communicate(timeout=3)

    def watch(self, *args):
        p = subprocess.Popen([CLI, "watch", *map(str, args)], stdout=subprocess.PIPE, bufsize=0)
        self.procs.append(p)
        self.addCleanup(p.stdout.close)
        self.event(p, "ready")
        return p

    def event(self, watcher, kind, timeout=4):
        """The next event of that kind."""
        end = time.monotonic() + timeout
        while select.select([watcher.stdout], [], [], max(0, end - time.monotonic()))[0]:
            line = watcher.stdout.readline()
            self.assertTrue(line, f"stream ended before {kind}")
            if (event := json.loads(line)).get("kind") == kind:
                return event
        self.fail(f"no {kind}")

    def show(self, text):
        """A terminal, which has no accessible text, with that output."""
        p = subprocess.Popen(["foot", "--app-id", "t-a", "-f", "DejaVu Sans Mono:size=13", "sh", "-c",
                              f"printf '{text}'; read line; clear; echo \"Then $line\"; sleep 60"], stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))

    def test_text_from_pixels(self):
        wid = self.show("\\n  \\033[30;42m Deploy 7F3A \\033[0m   \\033[31mCancel\\033[0m\\nplain Il1 O0 text\\n")
        def find(text):
            return cli("find-text", "--window-id", wid, "--text", text)["matches"]
        match, = wait(lambda: find("deploy 7f3a"))
        # Cached answers have the same results and scope checks.
        self.assertEqual(find("deploy 7f3a"), [match])
        self.assertEqual(cli("find-text", "--window-id", wid, "--text", "deploy 7f3a",
                             "--grant", grant(["t-b"]))["error"], "out_of_scope")
        x, y, w, h = match["bounds"]
        self.assertEqual((match["text"], match["center"]), ("Deploy 7F3A", [round(x + w / 2, 1), round(y + h / 2, 1)]))
        self.assertGreater(find("Cancel")[0]["bounds"][0], x + w)
        self.assertEqual(find("Remove"), [])
        blocks = cli("ocr", "--window-id", wid)["blocks"]
        self.assertEqual(cli("ocr", "--window-id", wid)["blocks"], blocks)
        text = " ".join(b["text"] for b in blocks)
        self.assertIn("plain Il1 O0 text", text)
        # New contents replace the retained text at once.
        self.assertTrue(act(grant(), type="type", window_id=wid, text="second page\n")["ok"])
        wait(lambda: find("Then second page"))
        self.assertEqual(find("Cancel"), [])
        self.assertEqual(cli("find-text", "--window-id", 9999999, "--text", "x")["error"], "stale_window")
        self.assertFalse(cli("find-text", "--window-id", wid, "--text", " ")["ok"])
        self.assertEqual(cli("ocr", "--window-id", wid, "--grant", grant(["t-b"]))["error"], "out_of_scope")

    def test_canvas_damage_and_recognition(self):
        """Check sparse updates, tile overflow and resuming incremental reads
        against a second destination that always requests a full frame.
        """
        import fcntl
        from PIL import Image
        program = """
import gi, signal
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib
Gtk.init()
window = Gtk.Window(title="Paint")
window.set_decorated(False)
window.set_resizable(False)
area = Gtk.DrawingArea(content_width=555, content_height=413)
window.set_child(area)
step = 0
def draw(area, ctx, w, h):
    ctx.set_source_rgb(.08 if step < 2 else .26, .12, .13)
    ctx.paint()
    ctx.set_source_rgb(1, 1, 1)
    ctx.select_font_face("DejaVu Sans Mono", 0, 1)
    ctx.set_font_size(22)
    ctx.move_to(40, 100)
    ctx.show_text("Ready" if step == 0 else "Changed")
    ctx.move_to(40, 260)
    ctx.show_text("Continue")
    ctx.set_source_rgb(.2, .5 if step % 2 else .8, .75)
    ctx.rectangle(w - 5, h - 5, 5, 5)
    ctx.rectangle(0, 0, 80, 72)
    ctx.fill()
def advance():
    global step
    step += 1
    area.queue_draw()
    return True
area.set_draw_func(draw)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, advance)
window.present()
GLib.MainLoop().run()
"""
        p = subprocess.Popen(["python3", "-c", program], stderr=subprocess.DEVNULL)
        self.procs.append(p)
        w = wait(lambda: next((w for w in windows() if w["pid"] == p.pid), None))
        wid = w["id"]
        grant([w["app_id"]])
        target = ("--window-id", wid)
        path = os.path.join(DIR, "paint.png")
        fd = os.memfd_create("reference", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
        self.addCleanup(os.close, fd)
        os.ftruncate(fd, 16 << 20)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(os.environ["NIRI_SOCKET"])
            request = json.dumps({"AgentCapture": {"id": wid, "path": f"/proc/{os.getpid()}/fd/{fd}",
                                                   "reset": True}}).encode() + b"\n"
            with sock.makefile("rb") as replies:
                def full():
                    sock.sendall(request)
                    r = json.loads(replies.readline())["Ok"]["AgentCaptured"]
                    size = r["width"], r["height"]
                    pixels = os.pread(fd, size[0] * size[1] * 4, 0)
                    return Image.frombytes("RGBA", size, pixels).convert("RGB").tobytes()

                def find(label):
                    return cli("find-text", *target, "--text", label)["matches"]

                wait(lambda: find("Ready"))
                point = ["point-out", *target, "--target", "Ready", "--animate-ms", 0]
                self.assertEqual(cli(*point).get("source"), "ocr")
                self.assertTrue(cli("overlay", "clear", *target)["ok"])
                scene = cli("explain", *target, "--targets", '["Ready", "Continue"]')
                self.assertEqual([s["source"] for s in scene.get("steps", [])], ["ocr", "ocr"], scene)
                self.assertEqual(cli("overlay", "clear", *target)["cleared"], 4)
                last = None
                for i in range(13):
                    if i:
                        p.send_signal(signal.SIGUSR1)
                    reference = wait(lambda: pixels if (pixels := full()) != last else None)
                    self.assertTrue(cli("capture", *target, "--out", path, "--fresh")["ok"])
                    with Image.open(path) as image:
                        self.assertTrue(image.convert("RGB").tobytes() == reference, f"frame {i}")
                    if i == 1:
                        self.assertEqual(cli(*point).get("error"), "element_not_found")
                        self.assertFalse(find("Ready"))
                        self.assertTrue(find("Changed"))
                    last = reference

    def test_pixel_guard(self):
        """Check atomic capture and watch, including invalidation before lock readiness."""
        import fcntl
        wid, log = self.terminal("t-a")
        gid = grant()
        target = ("--window-id", wid)
        path = os.path.join(DIR, "guarded.png")
        fd = os.memfd_create("guarded", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, fd)
        os.ftruncate(fd, 16 << 20)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW)

        serials = []

        def subscribe():
            with socket.socket(socket.AF_UNIX) as control:
                control.settimeout(2)
                control.connect(os.environ["NIRI_SOCKET"])
                control.sendall(json.dumps({"AgentFrame": {"id": wid, "wait_ms": 0}}).encode() + b"\n")
                with control.makefile("rb") as f:
                    self.assertIn("Ok", json.loads(f.readline()))
            sock = socket.socket(socket.AF_UNIX)
            sock.settimeout(2)
            sock.connect(os.environ["NIRI_SOCKET"])
            message = {"AgentCapture": {"id": wid, "path": f"/proc/{os.getpid()}/fd/{fd}",
                                        "reset": True, "watch": True}}
            sock.sendall(json.dumps(message).encode() + b"\n")
            with sock.makefile("rb") as f:
                line = f.readline()
            if line and json.loads(line)["Ok"]["AgentCaptured"]["guarded"] and not select.select([sock], [], [], 0)[0]:
                serials.append(json.loads(line)["Ok"]["AgentCaptured"]["revision"])
                return sock
            sock.close()

        with wait(subscribe) as first:
            self.assertTrue(cli("capture", *target, "--out", path, "--fresh")["ok"])
            self.assertTrue(act(gid, type="type", text="sample", window_id=wid)["ok"])
            self.assertEqual(first.recv(1), b"")
            wait(lambda: read(log) == "sample")
            # A stale point-out must also fail if the change came after
            # matching but before its IPC request reached the compositor.
            with socket.socket(socket.AF_UNIX) as control:
                control.settimeout(2)
                control.connect(os.environ["NIRI_SOCKET"])
                mark = {"PointOut": dict(bounds=[10, 10, 100, 25], text="Old", animate_ms=0,
                                         revision=serials[-1])}
                control.sendall(json.dumps({"AgentOverlay": dict(id=wid, mark=mark, ttl_ms=5000)}).encode() + b"\n")
                with control.makefile("rb") as f:
                    self.assertEqual(json.loads(f.readline()), {"Err": "stale_frame"})
            self.assertEqual(cli("overlay", "clear", *target)["cleared"], 0)
        with wait(subscribe) as second:
            self.assertTrue(cli("capture", *target, "--out", path, "--fresh")["ok"])
            os.unlink(path)
            with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
                try:
                    self.assertTrue(select.select([locker.stdout], [], [], 5)[0])
                    self.assertTrue(locker.stdout.read(1))
                    self.assertEqual(second.recv(1), b"")
                    self.assertEqual(cli("capture", *target, "--out", path, "--fresh").get("error"), "locked")
                    self.assertFalse(os.path.exists(path))
                finally:
                    release_locker(locker)
        wait(lambda: cli("windows")["ok"])

    def test_revision_watch(self):
        # The compositor, independent of the broker's event reader, must
        # synchronously retire an observation on agent input and close.
        wid, _ = self.terminal("t-a")
        gid = grant()
        def subscribe():
            sock = socket.socket(socket.AF_UNIX)
            sock.settimeout(2)
            sock.connect(os.environ["NIRI_SOCKET"])
            request = {"AgentRevision": {"id": wid, "watch": True}}
            sock.sendall(json.dumps(request).encode() + b"\n")
            with sock.makefile("rb") as f:
                line = f.readline()
            if not line:  # an initial map/commit can race the reply
                sock.close()
                return None
            self.assertIn("AgentRevisionWatched", json.loads(line)["Ok"])
            return sock
        with wait(subscribe) as first:
            self.assertTrue(act(gid, type="type", text="q", window_id=wid)["ok"])
            self.assertEqual(first.recv(1), b"")
        with wait(subscribe) as second:
            self.procs[0].kill()
            wait(lambda: wid not in [w["id"] for w in windows()])
            self.assertEqual(second.recv(1), b"")

    def test_watch_human_takeover(self):
        self.isolate_output()
        wid, log = self.terminal("t-a")
        gid = grant()
        watcher = self.watch("--window-id", wid, "--grant", gid)
        excluded = self.watch("--grant", grant(["t-b"]))
        self.assertTrue(act(gid, type="type", text="a", window_id=wid)["ok"])
        self.assertTrue(act(gid, type="move", x=75, y=62, window_id=wid)["ok"])
        wait(lambda: read(log) == "a")
        time.sleep(.18)

        def quiet(proc):
            while select.select([proc.stdout], [], [], .03)[0]:
                event = json.loads(proc.stdout.readline())
                self.assertNotEqual(event["kind"], "human_takeover", event)

        quiet(watcher)
        # Only the host runner can drive the VM's physical USB devices.
        if os.environ.get("NIRI_TEST_QMP"):
            for device in ("keyboard", "pointer"):
                print("test-input-" + device, flush=True)
                event = self.event(watcher, "human_takeover")
                self.assertEqual((event["window_id"], event["device"]), (wid, device))
                self.assertEqual(set(event), {"ok", "kind", "t_ms", "window_id", "device"})
            wait(lambda: read(log) == "ah")
            quiet(excluded)

        # A watch survives a lock boundary, but a pending keyboard or pointer
        # event from the previous session must never cross it.
        with subprocess.Popen(["swaylock", "--ready-fd", "1", "-c", "192233"], stdout=-1) as locker:
            try:
                self.assertTrue(select.select([locker.stdout], [], [], 5)[0] and locker.stdout.read(1))
                self.event(watcher, "session_locked")
            finally:
                release_locker(locker)
        self.event(watcher, "session_unlocked")
        quiet(watcher)
        if os.environ.get("NIRI_TEST_QMP"):
            print("test-input-keyboard", flush=True)
            self.assertEqual(self.event(watcher, "human_takeover")["device"], "keyboard")
            wait(lambda: read(log) == "ahh")
            quiet(excluded)
        self.assertTrue(cli("grant", "revoke", "--id", gid)["revoked"])
        self.event(watcher, "grant_revoked")

    @independent
    def test_watch_fanout(self):
        wid, _ = self.terminal(self.app)
        first, second = grant([self.app]), grant([self.app])
        streams = [self.watch("--window-id", wid, "--grant", g) for g in (first, second, first)]
        self.assertTrue(act(second, type="type", window_id=wid, text="x")["ok"])
        for stream in streams:
            self.assertEqual(self.event(stream, "frame_damaged")["window_id"], wid)
        self.assertTrue(cli("grant", "revoke", "--id", first)["ok"])
        for stream in streams[::2]:
            self.assertEqual(self.event(stream, "grant_revoked")["grant_id"], first)
            self.assertEqual(stream.stdout.read(), b"")
        self.assertTrue(act(second, type="type", window_id=wid, text="y")["ok"])
        self.assertEqual(self.event(streams[1], "frame_damaged")["window_id"], wid)
        expired = self.watch("--window-id", wid, "--grant", grant([self.app], ttl=.3))
        self.event(expired, "grant_expired")
        self.assertEqual(expired.stdout.read(), b"")

    @independent
    def test_primitive_queue(self):
        from concurrent.futures import ThreadPoolExecutor
        wid, path = self.terminal(self.app)
        gid = grant([self.app])
        tokens = "abcdefghijklmno"
        with ThreadPoolExecutor(6) as pool:
            replies = list(pool.map(lambda c: act(gid, type="type", window_id=wid, text=c), tokens))
        self.assertTrue(all(r["ok"] for r in replies), replies)
        wait(lambda: len(read(path)) >= len(tokens))
        self.assertEqual(sorted(read(path)), list(tokens))

    @independent
    def test_native_actions_match_python(self):
        # The ingress leaves an action with a member it does not know to Python, which ignores it.
        a, log = self.terminal(self.app)
        gid = grant([self.app])
        plain = "".join(chr(c) for c in range(32, 127) if chr(c) not in '"\\')
        actions = [dict(type="type", text=plain), dict(type="type", text='"quoted\\" \n\t')]
        actions += [dict(type="key", combo=c) for c in (
            "a", "shift+a", "A", "ctrl+a", "Return", "Tab", "Up", "space", "alt+b", "BackSpace", "?", "F5")]
        typed = []
        for extra in ({}, {"note": 1}):
            before = len(read(log))
            for action in actions:
                self.assertTrue(act(gid, **action, **extra, window_id=a)["ok"], action)
            wait(lambda: read(log).endswith("\x1b[15~") and len(read(log)) > before)
            typed.append(read(log)[before:])
        self.assertEqual(typed[0], typed[1])
        self.assertTrue(typed[0].startswith(plain))
        for bad in (dict(type="click", x=5000, y=5), dict(type="click", x=5), dict(type="click", x=5, y=5, count=3),
                    dict(type="click", x=5, y=5, button="side"), dict(type="click", x="5", y=5000), dict(type="key"),
                    dict(type="key", combo="ctrl+"), dict(type="key", combo="+"), dict(type="key", combo="hyper+a"),
                    dict(type="type", text=5), dict(type="scroll", x=-1, y=9999, dy=1), dict(type="nothing"), {}):
            native, python = (act(gid, **bad, **extra, window_id=a) for extra in ({}, {"note": 1}))
            self.assertFalse(native["ok"], bad)
            self.assertEqual(native, python, bad)
        kinds = [(e["kind"], e["window_id"], e["app_id"], e["ok"]) for e in cli("audit", "--grant", gid)["events"][1:]]
        self.assertEqual(kinds, [("act", a, self.app, True)] * 28 + [("act", a, self.app, False)] * 26)

    @independent
    def test_revoke_stops_native_actions(self):
        a, log = self.terminal(self.app)
        for _ in range(5):
            gid, sent = grant([self.app]), []
            before = len(read(log))

            def hammer():
                while (reply := act(gid, type="type", text="x", window_id=a))["ok"]:
                    sent.append(reply)
                self.assertEqual(reply["error"], "revoked")
            threads = [threading.Thread(target=hammer) for _ in range(4)]
            for t in threads:
                t.start()
            wait(lambda: len(sent) > 10)
            self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
            for t in threads:
                t.join(3)
            wait(lambda: len(read(log)) - before >= len(sent), timeout=1)
            # Exactly what was acknowledged arrived, and all of it before the revoke.
            self.assertEqual(len(read(log)) - before, len(sent))
            events = cli("audit", "--grant", gid)["events"]
            revoked = next(i for i, e in enumerate(events) if e["kind"] == "revoke")
            self.assertEqual(sum(e["ok"] for e in events[1:revoked]), len(sent))
            self.assertFalse(any(e["ok"] for e in events[revoked + 1:]))
        time.sleep(.1)
        self.assertEqual(len(read(log)) - before, len(sent))

    @independent
    def test_discard_busy_capture(self):
        import sys
        sys.path.insert(0, "/opt/secondseat/lib")
        from niri import Frame
        # A detached slot keeps the test out of the global native registry.
        frame = Frame(os.environ["NIRI_SOCKET"], [], recording=True)
        self.addCleanup(frame.close_recording)
        frame.lock = threading.Lock()
        retired = threading.Event()
        discard = frame.discard_closed
        def finish(wid, wait):
            discard(wid, wait)
            retired.set()
        frame.discard_closed = finish
        for recycle in (False, True):
            with frame.lock:
                frame.reset(101)
                frame.used = 1
                frame.shm[:4] = b"live"
                retired.clear()
                discard(101)
                self.assertEqual(frame.shm[:4], b"live")
                if recycle:
                    frame.reset(102)
            self.assertTrue(retired.wait(2))
            if recycle:
                with frame.lock:
                    self.assertEqual((frame.target, frame.shm[:4]), (102, b"live"))
            else:
                self.assertFalse(frame.used)
                with frame.lock:
                    self.assertIsNone(frame.target)
                    self.assertEqual(frame.shm[:4], bytes(4))

    @independent
    def test_profile_reaping(self):
        import sys
        sys.path.insert(0, "/opt/secondseat/lib")
        import tasks
        def profile(group=None):
            path = tempfile.mkdtemp(prefix=tasks.PROFILE_PREFIX, dir=DIR)
            if group:
                with open(os.path.join(path, tasks.PROFILE_OWNER), "w") as f:
                    f.write(str(group) + "\n")
            return path
        with subprocess.Popen(["true"], start_new_session=True) as child:
            child.wait()
        abandoned, live, unknown = profile(child.pid), profile(os.getpgrp()), profile()
        os.symlink(live, os.path.join(abandoned, "nested"))
        os.symlink(live, os.path.join(DIR, tasks.PROFILE_PREFIX + "link"))
        tasks.reap_profiles(DIR)
        self.assertFalse(os.path.exists(abandoned))
        self.assertTrue(os.path.isdir(live))
        self.assertTrue(os.path.isdir(unknown))

    def test_watch(self):
        a, _ = self.terminal("t-a")
        everything, gid, other = self.watch(), grant(), grant()
        scoped = self.watch("--window-id", a, "--grant", gid)
        self.assertTrue(act(other, type="type", window_id=a, text="x")["ok"])
        self.assertEqual(self.event(scoped, "frame_damaged")["window_id"], a)
        self.assertEqual(cli("watch", "--window-id", a, "--grant", grant(["t-b"]))["error"], "out_of_scope")
        b, _ = self.terminal("t-b")
        self.assertEqual(self.event(everything, "window_opened")["window_id"], b)
        self.assertFalse(self.event(scoped, "focus_changed")["is_focused"])
        cli("grant", "revoke", "--id", other)  # ends no one else's stream
        self.assertTrue(cli("grant", "revoke", "--id", gid)["tasks_halted"])
        self.event(scoped, "grant_revoked")
        self.assertEqual(scoped.stdout.read(), b"")
        last = self.watch("--window-id", a)
        self.procs[0].kill()
        self.event(last, "window_closed")
        self.assertEqual(last.stdout.read(), b"")
        self.assertEqual(self.event(everything, "window_closed")["window_id"], a)

    def dialog_app(self, software=True, **env):
        if software:
            env["GSK_RENDERER"] = "cairo"
        self.procs.append(subprocess.Popen(["python3", "-c", DIALOG_APP, DIR], env={**os.environ, **env},
                                           stderr=subprocess.DEVNULL))
        return wait(lambda: next((w["id"] for w in windows() if w["app_id"] == "t.dialog"), None))

    def test_save_dialog(self):
        wid = self.dialog_app()
        spec = dict(kind="save_dialog", window_id=wid, open_button_name="Save...", dialog_title="Save it",
                    confirm_button_name="Store", timeout_s=8)
        path = os.path.join(DIR, "saved é.txt")
        r = run_task(grant(["t.dialog"], paths=["/elsewhere/x"]), filename="saved é.txt", **spec)
        self.assertEqual(r["reason"], "out_of_scope")
        gid = grant(["t.dialog"], paths=[path])
        r = run_task(gid, filename="saved é.txt", **spec)
        self.assertEqual((r["status"], r.get("path")), ("done", path), r)
        self.assertEqual(read(path), "data")
        self.assertEqual(run_task(gid, filename="saved é.txt", **spec)["reason"], "file_exists")
        self.assertEqual(run_task(gid, filename="a\nb", **spec)["reason"], "invalid_filename")

    def test_scroll_and_click(self):
        """By accessible name, and by sight for an application without accessibility."""
        for env in ({}, {"GTK_A11Y": "none"}):
            wid = self.dialog_app(software=False, **env)
            # A mapped GTK window can still be blank or awaiting layout.
            wait(lambda: cli("find-text", "--window-id", wid, "--text", "Entry 01").get("matches"))
            def click(text):
                return run_task(grant(["t.dialog"]), kind="scroll_and_click", window_id=wid, target_text=text,
                                scroll_point=[200, 400], timeout_s=12)
            for text in ("Entry 52", "Entry 03"):  # down, then back up
                r = click(text)
                self.assertEqual(r["status"], "done", (env, r))
                wait(lambda: cli("find-text", "--window-id", wid, "--text", "Picked " + text[-2:])["matches"])
            self.assertIn(click("Twin")["reason"], ("ambiguous_element", "ambiguous_text"))
            self.procs[-1].kill()
            wait(lambda: wid not in [w["id"] for w in windows()])

    def test_standby_takes_over(self):
        wid, log = self.terminal("t-a")
        for iteration in range(2):  # the second standby starts after the first takeover
            gid = grant()
            pid = cli("health")["daemon_pid"]
            os.kill(pid, signal.SIGKILL)
            start = time.monotonic()
            self.assertNotEqual(cli("health")["daemon_pid"], pid)
            self.assertLess(time.monotonic() - start, 1)
            # Authority ends with the broker that granted it.
            self.assertEqual(act(gid, type="type", window_id=wid, text="old")["error"], "unknown_grant")
            self.assertEqual(cli("audit", "--grant", gid)["error"], "unknown_grant")
            self.assertTrue(act(grant(), type="type", window_id=wid, text="new")["ok"])
            self.assertIn(wid, [w["id"] for w in windows()])
            self.assertTrue(cli("capture", "--window-id", wid, "--out", os.path.join(DIR, "after.png"))["ok"])
            wait(lambda: read(log) == "new" * (iteration + 1))
        self.assertEqual(read(log), "newnew")

    def test_window_list_follows_changes(self):
        """The ingress answers `windows` from a prepared reply, which must never be stale or lost."""
        a, _ = self.terminal("t-a")
        b, _ = self.terminal("t-b")
        for wid in (a, b, a):
            subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(wid)], check=True)
            wait(lambda: [w["id"] for w in windows() if w["is_focused"]] == [wid], 1)
        self.procs[0].kill()
        wait(lambda: a not in [w["id"] for w in windows()], 1)

    @independent
    def test_indented_terminal(self):
        for family, size in (("Liberation Mono", 13), ("Ubuntu Mono", 15), ("DejaVu Sans Mono", 12)):
            p = subprocess.Popen(["foot", "--app-id", self.app, "-f", f"{family}:size={size}", "sh"],
                                 stderr=subprocess.DEVNULL)
            self.procs.append(p)
            wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))
            command = "printf 'heading\\n             Item:Q3x04b\\ntrailer\\n'"
            r = run_task(grant([self.app]), kind="terminal_cmd", window_id=wid, command=command,
                         marker_prefix="Item:", timeout_s=5)
            self.assertEqual(r.get("extracted"), "Q3x04b", (family, r))
            p.kill()
            p.wait()

    @independent
    def test_terminal_font_override(self):
        font = "DejaVu Sans Mono:style=Bold"
        p = subprocess.Popen(["foot", "--app-id", self.app, "-f", font + ":size=15", "sh"],
                             stderr=subprocess.DEVNULL)
        self.procs.append(p)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))
        r = run_task(grant([self.app]), kind="terminal_cmd", window_id=wid, command="echo OUT:0Ol1Xq",
                     marker_prefix="OUT:", font=font, timeout_s=3)
        self.assertEqual(r.get("extracted"), "0Ol1Xq", r)

    @independent
    def test_repeated_terminal_marker(self):
        p = subprocess.Popen(["foot", "--app-id", self.app, "sh"], stderr=subprocess.DEVNULL)
        self.procs.append(p)
        wid = wait(lambda: next((w["id"] for w in windows() if w["pid"] == p.pid), None))
        for command, value in [("echo OUT:old", "old"), ("sleep .3 && echo OUT:new", "new"),
                               ("echo OUT:new", "new")]:
            result = run_task(grant([self.app]), kind="terminal_cmd", window_id=wid, command=command,
                              marker_prefix="OUT:", timeout_s=4)
            self.assertEqual(result.get("extracted"), value, result)

    @independent
    def test_missing_marker_times_out(self):
        a, _ = self.terminal(self.app)
        r = run_task(grant([self.app]), kind="terminal_cmd", window_id=a, command="hi", marker_prefix="NEVER:", timeout_s=.3)
        self.assertEqual(r["status"], "stopped")
        self.assertIn(r["reason"], ("timeout", "marker_not_found"))

    @independent
    def test_edit_keeps_existing_content(self):
        path = os.path.join(DIR, "existing.txt")
        with open(path, "w") as f:
            f.write("keep me")  # no trailing newline
        r = run_task(grant(["org.xfce.mousepad"], paths=[path]), kind="edit_note", path=path, lines=["new: \"q\" $x"])
        editor, = [w for w in windows() if path in (w["title"] or "")]
        os.kill(editor["pid"], signal.SIGKILL)
        wait(lambda: not any(w["pid"] == editor["pid"] for w in windows()))
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(read(path), 'keep me\nnew: "q" $x\n')


if __name__ == "__main__":
    unittest.main()
