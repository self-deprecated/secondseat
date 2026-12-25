"""Closed-loop tasks: observe, act through the agent seat, verify, then recover or stop."""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import a11y
import keys
import ocr
import semantic
from niri import NiriError

HUMAN_IDLE_MS = 1500
# Browser tasks run in a throwaway profile: no user cookies or restored tabs, and no ad-block list
# download, which holds up the first page load until it finishes or times out.
BROWSER_ENV = {
    "XDG_CONFIG_HOME": os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser-config"),
    # Forms are not worth the GPU context and shader setup, which took a quarter of the time to first use.
    "GSK_RENDERER": "cairo", "WEBKIT_DISABLE_COMPOSITING_MODE": "1",
}


class Stop(Exception):
    """Ends the task without success."""


class EditorGone(Exception):
    pass


class HumanActive(Exception):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def same_text(a, b):
    return a.casefold().split() == b.casefold().split()


PROFILE_PREFIX = "secondseat-app-"
PROFILE_OWNER = ".secondseat-pgid"


def reap_profiles(base=None):
    """Recover marked profiles after a broker dies. A GUI and its helpers
    can outlive that broker. Leave their process groups alone, and never
    infer ownership from a directory name or follow a marker symlink.
    """
    base = base or tempfile.gettempdir()
    with os.scandir(base) as entries:
        for entry in entries:
            if not entry.name.startswith(PROFILE_PREFIX):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o700):
                    continue
                path = os.path.join(entry.path, PROFILE_OWNER)
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as f:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    data = f.read(32)
                if not re.fullmatch(rb"[1-9][0-9]{0,8}\n", data):
                    continue
                try:
                    os.killpg(int(data), 0)
                except ProcessLookupError:
                    shutil.rmtree(entry.path)
            except OSError:
                continue  # uncertain ownership, another cleanup, or still in use


def private_dir(variable, default, dest, copied=None, exclude=()):
    """A stand-in for one of the user's XDG directories, for an app that a task launches.

    Omit excluded files, copy private settings and link the remaining resources.
    """
    source = os.environ.get(variable) or os.path.expanduser(default)
    os.mkdir(dest)
    for name in os.listdir(source) if os.path.isdir(source) else ():
        original, own = os.path.join(source, name), os.path.join(dest, name)
        if name in exclude:
            continue
        if name != copied:
            os.symlink(original, own)
        elif os.path.isdir(original):
            shutil.copytree(original, own)
        else:
            shutil.copy2(original, own)
    return {variable: dest}


def plain_text_dirs(tmp):
    """Keep themes, icons, settings and styles for the private plain-text
    editor, without parsing every GtkSourceView syntax definition on startup.
    """
    dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    result = []
    for i, original in enumerate(dirs.split(":")):
        if not os.path.isdir(os.path.join(original, "gtksourceview-4", "language-specs")):
            result.append(original)
            continue
        dest = os.path.join(tmp, f"share-{i}")
        os.mkdir(dest)
        for item in os.listdir(original):
            source, own = os.path.join(original, item), os.path.join(dest, item)
            if item == "gtksourceview-4":
                os.mkdir(own)
                os.symlink(source + "/styles", own + "/styles")
            else:
                os.symlink(source, own)
        result.append(dest)
    return ":".join(result)


def read_file(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b""


class Task:
    def __init__(self, daemon, grant, spec):
        self.daemon = daemon
        self.niri = daemon.niri
        self.grant = grant
        self.spec = spec
        self.start = time.monotonic()
        self.deadline = self.start + float(spec.get("timeout_s", 30))
        self.recoveries = 0
        self.yields = 0
        self.steps = []
        self.claims = set()
        self.target_id = spec.get("window_id")

    def run(self):
        kind = self.spec.get("kind")
        out = {}
        try:
            handler = {
                "edit_note": self.edit_note,
                "terminal_cmd": self.terminal_cmd,
                "web_form": self.web_form,
                "cross_app_transfer": self.cross_app_transfer,
                "bgseat_task": self.bgseat_task,
                "save_dialog": self.save_dialog,
                "scroll_and_click": self.scroll_and_click,
            }.get(kind)
            if handler is None:
                raise Stop("unknown_kind")
            self.check()
            if self.spec.get("background") and self.target_id is None:
                raise Stop("background_window_required")
            if kind in ("terminal_cmd", "bgseat_task", "save_dialog", "scroll_and_click") and self.target_id is None:
                raise Stop("missing_window")
            if self.target_id is not None:
                self.target(self.target_id)
                self.claim("window", self.target_id)
            else:
                self.niri.check_window(None)
            out = handler() or {}
            self.check()  # never report success on a grant that is gone
            status, reason = "done", None
        except Stop as e:
            status, reason = "stopped", str(e)
        except (NiriError, ValueError, KeyError, OSError, a11y.dbus.DBusException) as e:
            status, reason = "stopped", str(e) or type(e).__name__
        finally:
            self.release_claims()
        return {"ok": True, "status": status, "reason": reason, **out, "recoveries": self.recoveries,
                "yields": self.yields, "elapsed_ms": self.elapsed(), "steps": self.steps}

    # -- shared primitives --------------------------------------------------------------------

    def release_claims(self):
        # Also called by a revoke, while this task is suspended.
        while self.claims:
            self.daemon.writers.release(*self.claims.pop())

    def pause(self, delay):
        if delay > 0:
            self.grant.observe(self, self.grant.wait, delay)

    def claim(self, kind, value):
        key = (kind, value)
        if key in self.claims:
            return
        # Check before any task setup (including secondary windows). Each
        # input batch also checks atomically in case Pause arrives later.
        if kind == "window":
            self.niri.check_window(value, self.grant)
        if not self.daemon.writers.claim(kind, value, self):
            raise Stop("busy")
        self.claims.add(key)

    def target(self, wid, app_id=None):
        if type(wid) is not int:
            raise Stop("invalid_window")
        window = self.niri.windows.get(wid)
        if window is None:
            raise Stop("stale_window")
        if app_id and window["app_id"] != app_id:
            raise Stop("wrong_application")
        self.require_scope(window["app_id"])
        return window

    def elapsed(self):
        return round((time.monotonic() - self.start) * 1000, 1)

    def step(self, name):
        self.steps.append([name, self.elapsed()])

    def check(self):
        error = self.grant.error("act")
        if error:
            raise Stop(error)
        if time.monotonic() > self.deadline:
            raise Stop("timeout")

    def until(self, fn, timeout, poll=0.002):
        """Poll a read-only probe. No input, claims, grabs or app launches in fn."""
        def probe():
            self.check()
            return self.grant.observe(self, fn)
        return a11y.wait(probe, timeout, poll, self.pause)

    def input(self, window_id, events):
        """One atomic batch; raises HumanActive while the user types in the same window."""
        self.check()
        try:
            self.daemon.send(self.grant, window_id, events, HUMAN_IDLE_MS)
        except NiriError as e:
            if str(e) == "human_active":
                raise HumanActive from None
            if str(e) in ("revoked", "expired"):
                raise Stop(str(e)) from None
            raise

    def input_when_idle(self, window_id, events):
        while True:
            try:
                return self.input(window_id, events)
            except HumanActive:
                self.wait_for_human()

    def human_typing(self, window_id):
        idle, window = self.niri.physical()
        return idle is not None and window == window_id and idle < HUMAN_IDLE_MS

    def wait_for_human(self):
        self.yields += 1
        self.step("yield_to_human")
        def idle():
            elapsed, _ = self.niri.physical()
            return elapsed is None or elapsed >= HUMAN_IDLE_MS
        self.until(idle, 60, 0.05)

    def launch(self, argv, private_state=False, plain_text=False, **env):
        """Starts an app with its own temporary directory, removed when the app exits."""
        self.check()
        if self.spec.get("background"):
            raise Stop("background_launch_forbidden")
        tmp = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
        try:
            if private_state:
                # GTK writes settings and the recent files list with fsync on its main thread, which
                # froze the editor for up to 1.5 s when the disk was busy. Automated edits have no
                # business updating either. Keep settings (including recovery prompts),
                # but start with an empty recent list instead of importing private history.
                env |= private_dir("XDG_CONFIG_HOME", "~/.config", tmp + "/config", "glib-2.0")
                env |= private_dir("XDG_DATA_HOME", "~/.local/share", tmp + "/data", exclude=("recently-used.xbel",))
                if plain_text:
                    env["XDG_DATA_DIRS"] = plain_text_dirs(tmp)
            self.check()
            proc = subprocess.Popen(argv, env={**os.environ, "TMPDIR": tmp, **env}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        # start_new_session makes the child its own process group leader.
        # If interrupted before publication, prefer leaking an unmarked
        # directory to deleting a profile still being used by a live app.
        try:
            with open(os.path.join(tmp, PROFILE_OWNER), "x") as owner:
                owner.write(f"{proc.pid}\n")
        except OSError:
            pass

        def reap():
            proc.wait()
            # A helper can outlive the process that launched it. The next
            # startup can also reclaim this profile if the broker dies.
            for attempt in range(61):
                try:
                    os.killpg(proc.pid, 0)
                except ProcessLookupError:
                    shutil.rmtree(tmp, ignore_errors=True)
                    break
                except OSError:
                    break
                time.sleep(.025 if attempt == 0 else 1)
        threading.Thread(target=reap, daemon=True).start()
        return proc

    def windows(self):
        return self.niri.list_windows()

    def accessible(self, wid):
        w = self.target(wid)
        siblings = [x for x in self.windows() if x["pid"] == w["pid"] and x["id"] != wid]
        if any(x["title"] == w["title"] for x in siblings):
            raise Stop("ambiguous_window")
        return a11y.toplevel(w["pid"], w["title"], bool(siblings))

    def require_scope(self, app_id=None, path=None):
        scope = self.grant.scope
        if app_id and scope.get("app_ids") is not None and app_id not in scope["app_ids"]:
            raise Stop("out_of_scope")
        if path and scope.get("paths") is not None and \
                os.path.realpath(path) not in map(os.path.realpath, scope["paths"]):
            raise Stop("out_of_scope")

    # -- text editor --------------------------------------------------------------------------

    def edit_note(self):
        s = self.spec
        self.edit(s["path"], s["lines"], s.get("app_id", "org.xfce.mousepad"),
                  s.get("expect_base_sha256"), s.get("allow_relaunch", True), s.get("max_recoveries", 4))

    def edit(self, path, lines, app_id, base_sha, allow_relaunch=True, max_recoveries=4):
        self.require_scope(app_id, path)
        if app_id != "org.xfce.mousepad":
            raise Stop("unsupported_editor")
        self.claim("path", os.path.realpath(path))
        editor = Editor(self, path, lines, app_id, base_sha)
        while True:
            try:
                return editor.attempt()
            except HumanActive:
                self.step("yield_to_human")
                self.yields += 1
                raise Stop("human_active") from None
            except (EditorGone, a11y.Unresponsive, NiriError, Stop) as failure:
                # The window can disappear between discovery, claim, an
                # AT-SPI read and the next input. The event stream can lag
                # the compositor reply. Never relaunch on a timeout alone.
                if isinstance(failure, (NiriError, Stop)) and str(failure) != "stale_window":
                    raise
                if editor.wid is not None:
                    if not self.until(lambda: editor.wid not in self.niri.windows, 1, .01):
                        if isinstance(failure, EditorGone):
                            raise Stop("editor_unresponsive") from None
                        raise
                elif not isinstance(failure, EditorGone):
                    raise
                self.step("editor_gone")
                if not allow_relaunch or self.target_id is not None:
                    raise Stop("editor_closed") from None
                if self.recoveries >= max_recoveries:
                    raise Stop("max_recoveries") from None
                self.recoveries += 1

    # -- terminal -----------------------------------------------------------------------------

    def read_marker(self, window_id, marker, timeout, before=None):
        """OCRs the value after `marker`, requiring two consecutive identical readings."""
        last = None
        baseline = {}
        sizes = self.daemon.font_sizes
        font = self.spec.get("font", "monospace")
        key = (window_id, font)
        previous_frame = None
        quick_until = time.monotonic() + 0.012 if before else 0
        searched_all = False
        snapshots = []

        def probe():
            nonlocal last, previous_frame, searched_all
            frame = self.niri.capture_rgba(window_id, reuse=snapshots)
            # A focus cursor or partial echo can arrive before shell output.
            # Don't exhaust every font size while the line is still arriving.
            quick = time.monotonic() < quick_until
            if frame == previous_frame and (last or searched_all or quick):
                found = last
                if not found and searched_all:
                    # No new shell output yet. Yield the vCPU to the client
                    # instead of copying and checking the same pixels at 2 kHz.
                    self.niri.frame(window_id, self.grant.cancel_fd, wait_ms=12)
            else:
                previous_frame, searched_all = frame, not quick
                size = sizes.get(key)
                found = ocr.read_after_marker(*frame, marker, size, font, quick)
                if not found and size and not quick:  # zoomed since last time
                    found = ocr.read_after_marker(*frame, marker, font=font)
            previous, last = last, found
            if not found:
                return None
            value, size, y = found
            sizes[key] = size
            if found != previous:
                return None
            if before is not None:
                # A slow command may leave an older result visible for many
                # frames. Compare at the detected font size before accepting it.
                if size not in baseline:
                    baseline[size] = ocr.read_after_marker(*before, marker, size, font)
                old = baseline[size]
                if old and old[0] == value and y <= old[2]:
                    return None
            return value
        return self.until(probe, timeout, 0.0005)

    def terminal_cmd(self):
        window_id, marker = self.spec["window_id"], self.spec["marker_prefix"]
        self.check()
        if not marker or any(c not in ocr.GLYPHS for c in marker):
            raise Stop("unsupported_marker")
        # Give a suspended terminal a chance to flush queued output. Idle
        # terminals need not paint anything in response to a frame callback.
        self.niri.frame(window_id, self.grant.cancel_fd, wait_ms=4, if_needed=True)
        before = self.niri.capture_rgba(window_id)
        self.input_when_idle(window_id, keys.text_events(self.spec["command"] + "\n"))
        self.step("typed")
        value = self.read_marker(window_id, marker, self.deadline - time.monotonic(), before)
        if not value:
            raise Stop("marker_not_found")
        self.step("read")
        return {"extracted": value}

    def cross_app_transfer(self):
        path = self.spec["dest_path"]
        self.require_scope(path=path)
        source = self.target(self.spec["source_window_id"])
        self.claim("window", source["id"])
        value = self.read_marker(source["id"], self.spec["marker_prefix"], 10)
        if not value:
            raise Stop("marker_not_found")
        self.step("read")
        self.edit(path, [value], self.spec.get("app_id", "org.xfce.mousepad"), sha256(read_file(path)))
        return {"extracted": value}

    # -- browser ------------------------------------------------------------------------------

    def web_form(self):
        app_id = "org.gnome.Epiphany"
        self.require_scope(app_id)
        url = self.spec["url"]
        if urlsplit(url).scheme not in ("http", "https"):
            raise Stop("bad_url")
        if self.target_id is not None:
            window = self.target(self.target_id, app_id)
        else:
            proc = self.launch(["epiphany-browser", "--private-instance", url], **BROWSER_ENV)
            window = self.until(lambda: next(
                (w for w in self.windows() if w["app_id"] == app_id and w["pid"] == proc.pid), None), 15)
            if not window:
                raise Stop("browser_not_found")
            self.claim("window", window["id"])
        self.step("window")
        page = WebPage(self, window)
        s, wid = self.spec, window["id"]
        # A supplied browser may still be starting, especially in an offline profile.
        if self.target_id is not None:
            self.niri.frame(wid, self.grant.cancel_fd, wait_ms=0)
        if s.get("nav_link_hints"):
            link = self.until(lambda: page.link(s["nav_link_hints"]), 25)
            if not link:
                raise Stop("link_not_found")
            page.click(link)
            self.step("navigate")
        if s.get("complex_js"):
            fields = page.dynamic_form(s)
        else:
            fields = s.get("fields")
            if fields is None:
                fields = [
                    dict(name="title", type="text", value=s["title_value"]),
                    dict(name="notes", type="textarea", value=s["notes_value"]),
                    dict(name="confirm", type="checkbox", value=True),
                ]
                if s.get("priority"):
                    fields.append(dict(name="priority", type="select", value=s["priority"]))
            plan = self.until(lambda: page.form(fields, s.get("submit_hints", ["submit"])), 25)
            if not plan:
                raise Stop("form_not_found")
            self.step("form")
            for (idx, field), following in zip(plan, [i for i, _ in plan[1:]] + [page.submit]):
                page.focus(idx)
                page.fill(idx, field, following)
                self.step("filled_" + field.get("name", field["type"]))
            page.focus(page.submit)
            page.verify()
            self.input_when_idle(wid, keys.combo_events("Return"))
        page.next_look = time.monotonic() + .012
        self.step("submitted")
        text = self.until(lambda: page.confirmation(fields), 8)
        if not text:
            raise Stop("no_confirmation")
        self.step("confirmed")
        code = re.search(r"CONFIRM\w*:\s*(\S+)", text)
        return {"confirmation": code.group(1) if code else text[:200]}

    # -- background window --------------------------------------------------------------------

    def bgseat_task(self):
        s, wid = self.spec, self.spec["window_id"]
        app = self.until(lambda: self.accessible(wid), 3)
        if not app:
            raise Stop("window_unreadable")
        # Reading the widget tree takes about as long as the gestures, so do both at once.
        reader = ThreadPoolExecutor(1)
        tree = reader.submit(a11y.cached_tree, app)
        reader.shutdown(wait=False)
        self.input_when_idle(wid, keys.click_events(*s["click_point"]))
        if s.get("drag_points"):
            start, end = s["drag_points"]
            self.daemon.drag(self.grant, wid, *start, *end)
            self.step("dragged")
        if s.get("scroll_point"):
            self.input_when_idle(wid, [keys.motion(*s["scroll_point"]), {"Axis": {"dx": 0., "dy": 3.}}])
            self.step("scrolled")
        self.input_when_idle(wid, keys.click_events(*s["text_point"]))
        self.input_when_idle(wid, keys.text_events(s["text"]))
        self.step("typed")
        nodes = self.grant.observe(self, tree.result)
        entries = [n for role, n in nodes if role in ("text", "entry")]
        if not self.until(lambda: s["text"] in a11y.texts(entries), 5):
            raise Stop("verify_text")
        self.step("verified_text")
        verify = s.get("verify_saved_label", True)
        if verify:
            labels = [n for role, n in nodes if role in ("label", "static")]
            expected = "SAVED: " + s["text"]
            if expected in map(str.strip, a11y.names(labels)):
                raise Stop("stale_saved_label")
            before = self.niri.capture_rgba(wid)
        self.input_when_idle(wid, keys.combo_events(s.get("save_combo", "ctrl+s")))
        if verify:
            def saved():
                nonlocal labels
                window = self.target(wid)
                for label, name in zip(labels, a11y.names(labels)):
                    if name.strip() != expected or not a11y.has_state(label, a11y.State.SHOWING):
                        continue
                    # The accessibility tree can lead the actual repaint. Check
                    # the label region, so unrelated animation does not count.
                    box = a11y.extents(label)
                    after = self.niri.capture_rgba(wid, watch_grant=self.grant)
                    size = window["layout"]["window_size"]
                    new = self.region(after, size, box)
                    return new and new != self.region(before, size, box)
                labels = [n for role, n in a11y.cached_tree(app) if role in ("label", "static")]
                return False
            if not self.until(saved, 3):
                raise Stop("save_unconfirmed")
        self.step("saved")

    # -- dialogs and lists --------------------------------------------------------------------

    def control(self, wid, roles, name=None):
        """The one usable control with these roles, and that name if given; None if there is not exactly one."""
        try:
            pairs, _ = semantic.snapshot(self.niri, wid)
        except NiriError as e:
            if str(e) in ("window_unreadable", "ambiguous_window"):
                return None  # it may have only just opened
            raise
        found = [(node, e) for node, e in pairs if e["role"] in roles and "sensitive" in e["states"]
                 and (name is None or same_text(e["name"], name))]
        return found[0] if len(found) == 1 else None

    def click(self, wid, box):
        x, y, width, height = box
        self.input_when_idle(wid, keys.click_events(x + width / 2, y + height / 2))

    def save_dialog(self):
        """Opens a Save As dialog, enters a file name, confirms, and checks that the file is there."""
        s, wid = self.spec, self.spec["window_id"]
        filename, pid = s["filename"], self.target(wid)["pid"]
        if not isinstance(filename, str) or not filename.strip() or any(ord(c) < 32 for c in filename):
            raise Stop("invalid_filename")
        # The dialog decides on the directory, so the grant has to name a file that this can only be.
        allowed = self.grant.scope.get("paths")
        path = None
        if allowed is not None:
            path = next((p for p in allowed if p == filename or os.path.basename(p) == filename), None)
            if path is None:
                raise Stop("out_of_scope")
        elif os.path.isabs(filename):
            path = filename
        if path is not None:
            self.claim("path", os.path.realpath(path))
            if os.path.lexists(path) and not s.get("overwrite"):
                raise Stop("file_exists")
        before = os.stat(path) if path is not None and os.path.exists(path) else None

        def dialog():
            found = [w for w in self.windows() if w["pid"] == pid and w["id"] not in known
                     and same_text(w["title"] or "", s["dialog_title"])]
            if len(found) > 1:
                raise Stop("ambiguous_window")
            return found[0] if found else None

        known = {w["id"] for w in self.windows()}
        if any(w["pid"] == pid and same_text(w["title"] or "", s["dialog_title"]) for w in self.windows()):
            raise Stop("dialog_already_open")
        opener = self.until(lambda: self.control(wid, {"button"}, s["open_button_name"]), 5)
        if not opener:
            raise Stop("open_button_not_found")
        self.click(wid, opener[1]["bounds"])
        window = self.until(dialog, 5)
        if not window:
            raise Stop("dialog_not_found")
        did = window["id"]
        self.claim("window", did)
        # In scope for this task only: it belongs to the same process as the window in scope, and
        # opened in response to the click there.
        self.grant.audit.extended(True)
        self.grant.dialogs[did] = window["app_id"]
        try:
            self.fill_dialog(did, filename)
        finally:
            self.grant.dialogs.pop(did, None)
            self.grant.audit.extended(bool(self.grant.dialogs))

        def saved():
            try:
                now = os.stat(path)
            except FileNotFoundError:
                return False
            return before is None or (now.st_mtime_ns, now.st_ino) != (before.st_mtime_ns, before.st_ino)
        if path is not None and not self.until(saved, 3, .001):
            raise Stop("file_not_saved")
        self.step("saved")
        return {"path": path, "verified": "file" if path is not None else "dialog_closed"}

    def fill_dialog(self, did, filename):
        self.step("dialog")
        entry = self.until(lambda: self.control(did, {"text"}), 5)
        if not entry or "editable" not in entry[1]["states"]:
            raise Stop("filename_field_not_found")
        node, element = entry
        self.click(did, element["bounds"])
        if not self.until(lambda: a11y.has_state(node, a11y.State.FOCUSED), 2, .001):
            raise Stop("focus_failed")
        replace = keys.combo_events("ctrl+a") if element["value"] else []
        self.input_when_idle(did, replace + keys.text_events(filename))
        if not self.until(lambda: a11y.text(node) == filename, 2, .001):
            raise Stop("verify_text")
        self.step("filename")

        confirm = self.until(lambda: self.control(did, {"button"}, self.spec["confirm_button_name"]), 2)
        if not confirm or a11y.text(node) != filename:
            raise Stop("confirm_button_not_found")
        self.click(did, confirm[1]["bounds"])
        if not self.until(lambda: did not in self.niri.windows, 5, .001):
            raise Stop("dialog_still_open")  # it may be asking something, such as whether to overwrite

    def scroll_and_click(self):
        """Scrolls a list until an item is in view, then clicks it."""
        s, wid = self.spec, self.spec["window_id"]
        point = tuple(map(float, s["scroll_point"]))
        if not s["target_text"].strip():
            raise Stop("invalid_text")
        # A canvas may never register on AT-SPI. Give the toolkit a brief
        # discovery window, then use the same verified visual search.
        # Repeatedly querying the registry cannot make a pixel-only app
        # register. Bound discovery, and check again before acting on OCR.
        app = self.until(lambda: self.accessible(wid), .10)
        found = app and self.listed_item(app, s["target_text"])
        if found:
            self.click_listed(wid, point, *found)
        else:
            self.click_seen(wid, point, s["target_text"])
        return {"clicked": s["target_text"]}

    def scroll(self, wid, point, dy):
        self.input_when_idle(wid, [keys.motion(*point), {"Axis": {"dx": 0., "dy": float(dy)}}])

    @staticmethod
    def listed_item(app, text):
        """(item, the viewport it scrolls in) by accessible name, also for items out of view."""
        metadata = {}
        tree = a11y.cached_tree(app, metadata)
        nodes = [(role, n) for role, n in tree if semantic.canonical(role) in semantic.CONTROLS]
        missing = [n for _, n in nodes if n not in metadata]
        labels = dict(zip(missing, a11y.names(missing)))
        found = [n for _, n in nodes if same_text(labels[n] if n in labels else metadata[n][0], text)]
        if len(found) > 1:
            raise Stop("ambiguous_element")
        if not found:
            return None
        pane = found[0]
        for _ in range(32):
            pane = a11y.parent(pane)
            if not pane or not pane[0] or pane == app:
                return None
            if a11y.role(pane) == "scroll pane":
                return found[0], pane

    def click_listed(self, wid, point, node, pane):
        def boxes():
            return a11y.boxes([node, pane])

        def offset(pair):
            """How far the item is from the middle of the viewport. Zero once it can be clicked."""
            (_, y, w, h), (_, top, _, height) = pair
            if w <= 0 or h <= 0 or height <= 0:
                raise Stop("element_hidden")
            if y >= top and y + h <= top + height:
                return 0
            return y + h / 2 - top - height / 2

        pair = boxes()
        per_step = max(1, pair[1][3]) ** (2 / 3)  # what GTK scrolls for one step of the wheel
        stuck = 0
        while distance := offset(pair):
            steps = max(-60, min(60, round(distance / per_step) or (1 if distance > 0 else -1)))
            self.scroll(wid, point, steps)
            self.until(lambda: offset(boxes()) != distance, .3, .001)
            # Settle the actual coordinates, not just visibility. Once
            # visible the offset is zero even if a row is still moving.
            pair = self.settled(boxes)
            moved = distance - offset(pair)
            stuck = stuck + 1 if not moved else 0
            if stuck == 3:
                raise Stop("cannot_scroll")
            if moved * steps > 0 and offset(pair):
                per_step = moved / steps
        self.step("scrolled")
        if not a11y.has_state(node, a11y.State.SENSITIVE):
            raise Stop("element_disabled")
        # Compare actual pixels, including the final position, and avoid
        # hashing the full window just to test equality.
        before = self.niri.capture_rgba(wid)
        if boxes() != pair or not same_text(a11y.name(node), self.spec["target_text"]):
            raise Stop("element_moved")
        self.click(wid, pair[0])
        accepted = (a11y.State.FOCUSED, a11y.State.SELECTED, a11y.State.CHECKED)

        def selected():
            bits = a11y.states([node])[0]
            return any(a11y.has(bits, state) for state in accepted)
        if not self.until(selected, 2, .001):
            raise Stop("click_unconfirmed")
        if not self.until(lambda: self.niri.capture_rgba(wid) != before, 2, .001):
            raise Stop("click_unconfirmed")
        self.step("clicked")

    def settled(self, read, still=.012):
        """Reads until the value stays the same for a few frames."""
        last, since = read(), time.monotonic()
        while time.monotonic() - since < still:
            self.check()
            self.pause(.002)
            if (value := read()) != last:
                last, since = value, time.monotonic()
        return last

    def seen(self, wid):
        """(lines, scale) of the window once its text stays in place. Anything else may keep changing."""
        until = min(self.deadline, time.monotonic() + 2)
        previous = None
        while True:
            lines, scale, _, _ = self.niri.read_text(wid)
            if lines == previous or time.monotonic() > until:
                self.target(wid)
                return lines, scale
            previous = lines
            self.niri.frame(wid, self.grant.cancel_fd, wait_ms=32)

    def click_seen(self, wid, point, text):
        """The same by reading the pixels, for applications that do not describe their contents."""
        def look():
            self.check()
            lines, scale = self.grant.observe(self, self.seen, wid)
            exact = [box for _, box, score in ocr.search(lines, text) if score > .7]
            if len(exact) > 1:
                raise Stop("ambiguous_text")
            return exact[0] if exact else None, scale, lines

        # Up to the top first, since the item may be above.
        for steps in (-60, 3):
            previous = None
            while True:
                box, scale, lines = look()
                if not box and steps > 0 and lines == previous:
                    # A busy client can miss the first two frame deadlines.
                    # Re-read before declaring the end. Never replay a scroll
                    # that might already have been delivered.
                    self.niri.frame(wid, self.grant.cancel_fd, wait_ms=80)
                    box, scale, lines = look()
                if box or lines == previous:
                    break
                previous = lines
                self.scroll(wid, point, steps)
            if box:
                break
        if not box:
            raise Stop("text_not_found")
        self.step("scrolled")
        x0, y0, x1, y1 = (v * scale for v in box)
        # A late AT-SPI registration can supply an unambiguous node, or
        # reject an ambiguous match, before any click leaves the broker.
        app = self.accessible(wid)
        found = app and self.listed_item(app, text)
        if found:
            return self.click_listed(wid, point, *found)
        before = self.niri.frame_hash(wid)
        self.click(wid, (x0, y0, x1 - x0, y1 - y0))
        if not self.until(lambda: self.niri.frame_hash(wid) != before, 2):
            raise Stop("click_unconfirmed")
        self.step("clicked")

    @staticmethod
    def region(frame, size, box):
        w, h, rgba = frame
        x, y, width, height = box
        sx, sy = w / size[0], h / size[1]
        left, right = max(0, round(x * sx)), min(w, round((x + width) * sx))
        top, bottom = max(0, round(y * sy)), min(h, round((y + height) * sy))
        if left >= right or top >= bottom:
            return None
        return b"".join(rgba[4 * (row * w + left):4 * (row * w + right)] for row in range(top, bottom))


class Editor:
    """A text file open in a GTK editor, driven to contain base + lines."""

    def __init__(self, task, path, lines, app_id, base_sha):
        self.task = task
        self.niri = task.niri
        self.path = path
        self.canonical = os.path.realpath(path)
        self.app_id = app_id
        self.lines = lines
        base = read_file(path)
        if base_sha and sha256(base) != base_sha:
            raise Stop("file_conflict")
        self.on_disk = base  # last content we know to be legitimate
        self.proc = None
        self.wid = None
        self.pid = None
        self.expected = None

    def matches(self, w):
        title = (w["title"] or "").removeprefix("*")
        document = title.removesuffix(" - Mousepad")
        if w["app_id"] != self.app_id:
            return False
        if document in (self.path, self.canonical):
            return True
        # A basename alone cannot disambiguate arbitrary pre-existing documents.
        return (self.proc is not None and w["pid"] == self.proc.pid and
                document == os.path.basename(self.path))

    def main_window(self):
        if self.task.target_id is not None:
            def identified():
                w = self.task.target(self.task.target_id, self.app_id)
                if self.matches(w):
                    return w
                # A just-mapped editor can publish its document title late.
                # Never wait through an already identified different path.
                if (w["title"] or "").removeprefix("*").startswith("/"):
                    raise Stop("wrong_document")
            window = self.task.until(identified, 2, .01)
            if window is None:
                raise Stop("wrong_document")
            return window
        return next((w for w in self.niri.list_windows() if self.matches(w)), None)

    def watch(self):
        """Raises on anything that makes continuing unsafe."""
        self.task.check()
        w = self.niri.windows.get(self.wid)
        if not w:
            raise EditorGone
        self.check_dialog()
        if not self.matches(w):
            raise Stop("wrong_document")
        if os.path.realpath(self.path) != self.canonical or read_file(self.path) != self.on_disk:
            raise Stop("file_conflict")

    def check_dialog(self):
        for w in self.niri.list_windows():
            if w["pid"] != self.pid or w["id"] == self.wid:
                continue
            # Mousepad can share one process between separate documents.
            # Accept only distinct, fully identified editor windows.
            title = (w["title"] or "").removeprefix("*")
            if (self.wid is not None and w["app_id"] == self.app_id and title.startswith("/")
                    and title.endswith(" - Mousepad") and not self.matches(w)):
                continue
            if self.wid is not None or not self.matches(w):
                raise Stop("unexpected_dialog")

    def open(self):
        if read_file(self.path) != self.on_disk:
            raise Stop("file_conflict")
        window = self.main_window()
        if window is None:
            self.proc = self.task.launch(["mousepad", "--disable-server", self.path], private_state=True,
                                         plain_text=self.path.lower().endswith(".txt"))
            self.pid, self.wid = self.proc.pid, None

            def probe():
                self.check_dialog()
                if self.proc.poll() is not None and not self.main_window():
                    raise EditorGone
                return self.main_window()
            window = self.task.until(probe, 10)
            if window is None:
                raise Stop("editor_not_found")
        self.wid, self.pid = window["id"], window["pid"]
        self.task.claim("window", self.wid)
        self.task.step("window")

        def find_text():
            self.watch()
            app = self.task.accessible(self.wid)
            return app and next((n for n in a11y.by_role(app, "text") if a11y.extents(n)[2] > 1), None)
        self.node = self.observe_until(find_text, 5)
        if self.node is None:
            raise Stop("editor_unreadable")

    def observe_until(self, probe, timeout, poll=.002):
        # A busy toolkit can miss a D-Bus reply without closing. Retry
        # only observations, with the original deadline and a fresh bus.
        # Each probe rechecks the exact document, dialogs and file before
        # querying GTK. Never replay a keystroke on a live editor.
        def observe():
            try:
                return probe()
            except a11y.Unresponsive:
                self.watch()
                if self.task.human_typing(self.wid):
                    raise HumanActive
                return None
        return self.task.until(observe, timeout, poll)

    def wait_text(self, predicate, timeout=2):
        def probe():
            self.watch()
            text = a11y.text(self.node)
            if text is not None and predicate(text):
                # Base the edit on the exact text that passed verification.
                # A second, unchecked read could incorporate another writer.
                self.expected = text
                return True
            if self.task.human_typing(self.wid):
                raise HumanActive
            return False
        return self.observe_until(probe, timeout, .0005 if self.task.spec.get("background") else .001)

    def attempt(self):
        if self.wid is None or self.wid not in self.niri.windows:
            self.open()
        loaded = self.on_disk.decode("utf-8")
        if not self.wait_text(lambda t: t == loaded or t == self.expected):
            raise Stop("unexpected_content")
        self.task.step("observed")
        self.type_missing()
        self.save()

    def missing(self, text):
        present = text.split("\n")
        return [line for line in self.lines if line not in present]

    def type_missing(self):
        text = self.expected
        # A visible edit stays interruptible with one small burst per
        # displayed frame. Replay and hidden edits use bounded batches.
        shared = not self.task.spec.get("background") and not self.task.recoveries
        # Keep visible typing bounded even on high-refresh monitors, with
        # at most 60 verified bursts per second. A user can interrupt between bursts.
        period, next_frame = max(self.niri.refresh_period(), 1 / 60) if shared else 0, 0
        burst = 4 if shared else 64
        addition = "".join(line + "\n" for line in self.missing(text))
        if addition and text and not text.endswith("\n"):
            addition = "\n" + addition
        for i in range(0, len(addition), burst):
            part = addition[i:i + burst]
            if shared:
                self.task.pause(next_frame - time.monotonic())
                next_frame = time.monotonic() + period
            self.task.grant.observe(self.task, self.watch)
            events = keys.combo_events("ctrl+end") if i == 0 else []
            self.task.input(self.wid, events + keys.text_events(part))
            self.expected += part
            if not self.wait_text(lambda t: t == self.expected):
                raise Stop("text_mismatch")
        self.task.step("typed")

    def save(self):
        data = self.expected.encode()
        if data != self.on_disk:
            self.watch()
            self.task.input(self.wid, keys.combo_events("ctrl+s"))

            def saved():
                self.task.check()
                if self.wid not in self.niri.windows:
                    if read_file(self.path) == data:
                        self.on_disk = data
                    raise EditorGone
                self.check_dialog()
                return read_file(self.path) == data
            if not self.task.until(saved, 3, .0005):
                if self.task.human_typing(self.wid):
                    raise HumanActive
                raise Stop("file_conflict" if read_file(self.path) != self.on_disk else "save_failed")
            self.on_disk = data
        # The visible title drops its modified marker once the save is complete.
        if not self.task.until(lambda: self.watch() or self.clean_title(), 2, .0005):
            if self.task.human_typing(self.wid):
                raise HumanActive
            raise Stop("not_saved")
        if not self.wait_text(lambda t: t == self.expected) or self.missing(self.expected):
            raise Stop("text_mismatch")
        # A user can start typing after Ctrl+S, even before GTK updates
        # its text and modified flag. Do not claim a clean handoff then.
        if self.task.human_typing(self.wid):
            raise HumanActive
        self.task.step("saved")

    def clean_title(self):
        w = self.niri.windows.get(self.wid)
        return w is not None and not (w["title"] or "").startswith("*")


class WebPage:
    """Discover controls via AT-SPI. Only the agent seat changes focus or form state."""

    roles = {"entry": "text", "text": "text", "combo box": "select", "check box": "checkbox",
             "radio button": "radio", "button": "button", "push button": "button", "link": "link"}

    def __init__(self, task, window):
        self.task = task
        self.window = window
        self.doc = None
        self.current = None
        self.app = None
        self.panel = None  # the widget that shows the document
        self.checks = []
        self.next_look = 0
        self.url = urlsplit(task.spec["url"])
        self.navigated = False

    def send(self, events):
        self.task.input_when_idle(self.window["id"], events)

    def document(self):
        self.task.target(self.window["id"], self.window["app_id"])
        # Finding the document means walking the browser's own widgets, so try the last one first.
        if self.doc and self.shows(a11y.document_uri([self.doc])[0]):
            return self.doc
        self.app = self.app or self.task.accessible(self.window["id"])
        if not self.app:
            return None
        if self.panel is None:
            panels = a11y.embedded_panels(self.app)
            if len(panels) == 1:
                self.panel = panels[0]
        docs = a11y.by_role(self.panel or self.app, "document web")
        if not docs and self.panel:
            self.panel = None
            docs = a11y.by_role(self.app, "document web")
        matches = [d for d, uri in zip(docs, a11y.document_uri(docs)) if self.shows(uri)]
        return matches[0] if len(matches) == 1 else None

    def shows(self, uri):
        url = urlsplit(uri or "")
        if (url.scheme, url.netloc) != (self.url.scheme, self.url.netloc):
            return False
        return self.navigated or (url.path or "/", url.query) == (self.url.path or "/", self.url.query)

    @staticmethod
    def match(items, kind, hints, name=None):
        """Prefer exact labels and IDs, require a unique best match."""
        ranked = []
        for i, (role, label, ident) in enumerate(items):
            if role != kind:
                continue
            score = 0
            if name and ident == name.casefold():
                score = 4
            for hint in hints:
                hint = hint.strip().casefold()
                if not hint:
                    continue
                if hint == ident:
                    score = max(score, 3)
                if hint == label:
                    score = max(score, 3)
                elif re.search(r"\b" + re.escape(hint) + r"\b", label):
                    score = max(score, 2)
            if score:
                ranked.append((score, i))
        ranked.sort(reverse=True)
        if ranked and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
            return ranked[0][1]
        return None

    def scan(self):
        self.doc = self.document()
        self.controls = []
        items = []
        if not self.doc:
            return items
        # GetItems already includes names and states at the instant of this scan.
        # Only ask separately for controls absent from that reply, e.g. remote subtrees.
        metadata = {}
        found = [(self.roles[role], node) for role, node in a11y.cached_tree(self.doc, metadata) if role in self.roles]
        self.controls = [node for _, node in found]
        missing = [node for node in self.controls if node not in metadata]
        metadata.update(zip(missing, zip(a11y.names(missing), a11y.states(missing))))
        for (kind, node), attrs in zip(found, a11y.attributes(self.controls)):
            label, states = metadata[node]
            if kind == "text" and (attrs.get("tag") == "textarea" or a11y.has(states, a11y.State.MULTI_LINE)):
                kind = "textarea"
            items.append((kind, label.strip().casefold(), attrs.get("id", "").casefold()))
        self.kinds = [kind for kind, _, _ in items]
        return items

    def link(self, hints):
        index = self.match(self.scan(), "link", hints)
        if index is not None:
            self.navigated = True
            return self.controls[index]

    def form(self, fields, submit_hints):
        items = self.scan()
        self.submit = self.match(items, "button", submit_hints)
        if self.submit is None:
            return None
        plan = {}
        for field in fields:
            name = field.get("name")
            hints = field.get("label_hints", []) + ([name] if name else [])
            if field["type"] == "radio":
                hints = [str(field["value"]), *hints]
            idx = self.match(items, field["type"], hints, name)
            if idx is None or idx in plan:
                return None
            plan[idx] = field
        self.anchor = next((i for i in sorted(plan) if self.kinds[i] in ("text", "textarea")), None)
        return sorted(plan.items())

    def dynamic_form(self, spec):
        """Radio-triggered async reveal, review, then an in-page confirmation dialog."""
        def discover(kind, hints):
            items = self.scan()
            idx = self.match(items, kind, hints)
            if idx is not None and a11y.has_state(self.controls[idx], a11y.State.SHOWING):
                return self.controls[idx]

        radio = self.task.until(lambda: discover("radio", spec["radio_hints"]), 12, .01)
        if not radio:
            raise Stop("radio_not_found")

        def selected():
            return a11y.has_state(radio, a11y.State.CHECKED)

        if not selected():
            self.click(radio)
            if not self.task.until(selected, .08):
                # The browser may have consumed the click to dismiss its own popup.
                # Retry only this idempotent selection and only on the same document.
                self.send(keys.combo_events("Escape"))
                if discover("radio", spec["radio_hints"]) != radio:
                    raise Stop("radio_changed")
                if not selected():
                    self.click(radio)
                if not self.task.until(selected, .5):
                    raise Stop("radio_not_selected")
        self.checks.append(selected)
        self.task.step("radio_selected")

        field = dict(type="text", label_hints=spec["dynamic_field_hints"], value=spec["dynamic_value"])

        def revealed():
            plan = self.form([field], spec["submit_hints"])
            if not plan:
                return None
            node = self.controls[plan[0][0]]
            state = a11y.states([node])[0]
            if (a11y.has(state, a11y.State.SHOWING) and a11y.has(state, a11y.State.EDITABLE)
                    and a11y.extents(node)[2] > 0):
                return plan

        plan = self.task.until(revealed, 10, .004)
        if not plan:
            raise Stop("dynamic_field_not_found")
        self.task.step("revealed")
        idx = plan[0][0]
        self.focus(idx)
        self.fill(idx, field, self.submit)
        self.verify()
        self.click(self.controls[self.submit])
        self.task.step("review")

        def confirm_button():
            doc = self.document()
            if not doc:
                return None
            # Resolve the dialog and its buttons against the same toolkit
            # snapshot. Fall back to live traversal on incomplete caches.
            metadata = {}
            cache = a11y.cached_items(doc[0])
            tree = a11y.arrange(doc, cache, metadata)
            if tree is None:
                tree = a11y.tree(doc)
            dialogs = [n for role, n in tree if role in ("dialog", "alert")]
            visible = [n for n, state in zip(dialogs, a11y.states(dialogs)) if a11y.has(state, a11y.State.SHOWING)]
            if len(visible) != 1:
                return None
            contents = a11y.arrange(visible[0], cache) or a11y.tree(visible[0])
            buttons = [n for role, n in contents if self.roles.get(role) == "button"]
            buttons = [n for n, state in zip(buttons, a11y.states(buttons))
                       if a11y.has(state, a11y.State.SHOWING) and a11y.has(state, a11y.State.SENSITIVE)]
            items = [("button", (metadata[n][0] if n in metadata else a11y.name(n)).strip().casefold(),
                      attrs.get("id", "").casefold()) for n, attrs in zip(buttons, a11y.attributes(buttons))]
            idx = self.match(items, "button", spec["modal_confirm_hints"])
            if idx is not None:
                return buttons[idx]

        confirm = self.task.until(confirm_button, 5, .002)
        if not confirm:
            raise Stop("modal_confirm_not_found")
        self.verify()
        self.click(confirm)
        return [field]

    def viewport(self):
        if self.panel is None:
            node = a11y.parent(self.doc)
            while node and a11y.role(node) not in ("panel", None):
                node = a11y.parent(node)
            if not node or a11y.role(node) is None:
                raise Stop("no_viewport")
            self.panel = node
        return a11y.extents(self.panel)

    def settle(self, node, moved_from=None):
        """Waits until the page has stopped scrolling; returns the node's extents.

        Smooth scrolling moves in steps, so equal readings only count once they span several frames.
        With `moved_from`, first gives a scroll up to half a second to take effect.
        """
        start = since = time.monotonic()
        last = a11y.extents(node)
        while True:
            self.task.check()
            self.task.pause(.004)
            now, box = time.monotonic(), a11y.extents(node)
            if box != last:
                last, since = box, now
            elif now - since >= .05 and (last[1] != moved_from or now - start >= .5):
                return last

    def click(self, node, settle=False):
        # WebKit coordinates are relative to the viewport. Only scroll the
        # agent pointer and remeasure after each change, including on resize.
        # Sample target and viewport together on the common path. After
        # scrolling, remeasure both before dispatching any further input.
        if self.panel is not None and not settle:
            box, viewport = a11y.boxes([node, self.panel])
        else:
            box = self.settle(node) if settle else a11y.extents(node)
            viewport = self.viewport()
        stuck = 0
        for _ in range(24):
            ox, oy, width, height = viewport
            x, y, w, h = box
            cx, cy = x + w / 2, y + h / 2
            if not (w > 0 and h > 0 and 0 <= cx < width):
                raise Stop("outside_viewport")
            if 0 <= cy < height:
                self.send(keys.click_events(ox + cx, oy + cy))
                return
            # Long pages can traverse several screenfuls. Re-measure
            # after each wheel batch, including any scroll clamped at an end.
            dy = max(-24, min(24, round((cy - height / 2) / 60)))
            self.send([keys.motion(ox + width / 2, oy + height / 2),
                       {"Axis": {"dx": 0., "dy": float(dy)}}])
            box = self.settle(node, y)
            viewport = self.viewport()
            # A page that is still loading may ignore the first scroll.
            stuck = stuck + 1 if box[1] == y else 0
            if stuck == 3:
                break
        raise Stop("outside_viewport")

    def focus(self, idx):
        """Anchor on an editable control. Tab moves across intervening fields and scrolls."""
        node = self.controls[idx]
        if self.kinds[idx] == "radio":
            # The entire group is one Tab stop. Counting its individual
            # options can focus a different control and start another scroll.
            # Select by the requested node and observe the result before
            # sending any more keys. Never follow a pending click with Space.
            def selected():
                return a11y.has_state(node, a11y.State.CHECKED)

            if not (selected() and a11y.has_state(node, a11y.State.FOCUSED)):
                self.click(node, settle=True)
                if not self.task.until(selected, .25):
                    # Retry only this idempotent selection, after resolving
                    # the same live radio on the same document again.
                    if (self.document() != self.doc or
                            ("radio button", node) not in a11y.cached_tree(self.doc)):
                        raise Stop("radio_changed")
                    if not selected():
                        self.click(node, settle=True)
                    if not self.task.until(selected, .75):
                        raise Stop("verify_radio")
            self.current = idx
            return
        if self.current is None:
            if self.anchor is None:
                # A form with only choice controls has no safe text click.
                # Walk focus without toggling or submitting anything.
                for _ in range(len(self.controls) + 10):
                    self.send(keys.combo_events("Tab"))
                    if self.task.until(lambda: a11y.has_state(node, a11y.State.FOCUSED), .04):
                        self.current = idx
                        return
                raise Stop("no_focus_anchor")
            anchor = self.anchor
            first = self.controls[anchor]
            # A browser can swallow the first click while attaching its web
            # view. Retry promptly, retaining a longer budget under load.
            for timeout in (.04, .12, .32):
                self.click(first)
                if self.task.until(lambda: a11y.has_state(first, a11y.State.FOCUSED), timeout, .00075):
                    break
                self.send(keys.combo_events("Escape"))
            else:
                raise Stop("anchor_focus_failed")
            self.current = anchor
            if idx == anchor:
                return  # the focus probe above already established this
        if idx != self.current:
            self.send(self.steps_to(idx))
        if not self.task.until(lambda: a11y.has_state(node, a11y.State.FOCUSED), .5, .001):
            raise Stop("focus_failed_" + str(idx))
        self.current = idx

    def steps_to(self, idx):
        """Key events that move the focus there from the current control."""
        combo = "Tab" if idx > self.current else "shift+Tab"
        return keys.combo_events(combo) * abs(idx - self.current)

    def selected(self, combo):
        options = [n for _, n in a11y.tree(combo, skip=()) if n != combo]
        return next((a11y.name(n) for n, bits in zip(options, a11y.states(options))
                     if a11y.has(bits, a11y.State.SELECTED)), None)

    def fill(self, idx, field, following):
        """Sets one control and verifies it, moving the focus on to `following` meanwhile."""
        node = self.controls[idx]
        kind, value = field["type"], str(field["value"])
        if kind in ("text", "textarea"):
            original = a11y.text(node)
            check = lambda: a11y.text(node) == value
            events = keys.combo_events("ctrl+a") if original != "" else []
            events += keys.text_events(value) if value else keys.tap(14)
            correct = original == value
        elif kind == "select":
            check = lambda: self.selected(node) == value
            events = keys.text_events(value)
            correct = check()
        elif kind == "radio":
            # The value identifies the desired option, including "No" or "0".
            check = lambda: a11y.has_state(node, a11y.State.CHECKED)
            if not check():
                raise Stop("verify_radio")
            self.checks.append(check)
            return
        elif kind == "checkbox":
            want = value.casefold() not in ("no", "off", "false", "0", "")
            check = lambda: a11y.has_state(node, a11y.State.CHECKED) == want
            events = keys.tap(57)
            correct = check()
        else:
            raise Stop("unsupported_control")
        if not correct:
            # Radio groups take a single Tab stop, so counting controls does not work there.
            ahead = "radio" not in self.kinds
            self.send(events + (self.steps_to(following) if ahead else []))
            if ahead:
                self.current = following
            if not self.task.until(check, 1, .001):
                raise Stop("verify_" + kind)
        self.checks.append(check)

    def verify(self):
        if not all(check() for check in self.checks):
            raise Stop("form_changed")

    def confirmation(self, fields):
        self.navigated = True
        doc = self.document()
        if not doc:
            return None
        # Reading a whole page keeps it from getting on with the submission, so while the form
        # is still there, only look now and then whether it shows a confirmation in place.
        now = time.monotonic()
        if now < self.next_look and a11y.states([self.controls[self.submit]])[0]:
            return None
        self.next_look = now + .015
        nodes = a11y.cached_tree(doc)
        if any(role in ("entry", "text") for role, _ in nodes):
            return None
        text = "\n".join(filter(None, a11y.texts([n for _, n in nodes])))
        if not re.search(r"\b(submitted|confirm\w*|success\w*|saved|created)\b", text, re.I):
            return None
        for field in fields:
            if field["type"] in ("text", "textarea", "select"):
                value = str(field["value"])
                if value not in text and json.dumps(value)[1:-1] not in text:
                    return None
        return text
