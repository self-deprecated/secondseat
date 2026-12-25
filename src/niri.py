"""Persistent niri IPC: requests, live window state, and agent-seat primitives."""
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
import select
import socket
import sys
import threading
import time
import traceback

_png = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libsecondseat.so"))
_png.broker_windows.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_char_p]
_png.input_init.argtypes = [ctypes.c_char_p]
_batch_args = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
_png.input_send.restype = ctypes.c_char_p
_png.input_leave.argtypes = [ctypes.c_void_p]
_png.input_leave.restype = None
_png.overlay_send.argtypes = [*_batch_args, ctypes.POINTER(ctypes.c_uint)]
_png.input_send.argtypes = [*_batch_args, ctypes.POINTER(ctypes.c_int)]
_png.overlay_send.restype = ctypes.c_char_p
_png.png_new.restype = ctypes.c_void_p
_png.png_free.argtypes = [ctypes.c_void_p]
_png.png_reset.argtypes = [ctypes.c_void_p]
_png.png_reset.restype = None
_png.frame_capture.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_char_p,
                               ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_void_p, ctypes.c_size_t]


_png.frame_blocks.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
_png.slot_mutex_size.restype = ctypes.c_size_t


class Slot(ctypes.Structure):
    """struct slot in slot.h: the part of a frame that the native ingress uses as well."""
    _fields_ = [("target", ctypes.c_int64), ("png", ctypes.c_void_p), ("rgba", ctypes.c_void_p),
                ("path", ctypes.c_char * 64), ("size", ctypes.c_uint32 * 5), ("damage", ctypes.c_uint32),
                ("version", ctypes.c_uint32), ("fd", ctypes.c_int32), ("fresh", ctypes.c_int32),
                ("live", ctypes.c_int32), ("lock", ctypes.c_uint64 * (_png.slot_mutex_size() // 8)), ("text", ctypes.c_void_p),
                ("guard", ctypes.c_int32), ("guarded_version", ctypes.c_uint32), ("guarded_at", ctypes.c_double)]


_png.slot_init.argtypes = [ctypes.POINTER(Slot), ctypes.c_size_t]
for _name in ("slot_lock", "slot_trylock", "slot_unlock", "slot_current"):
    getattr(_png, _name).argtypes = [ctypes.POINTER(Slot)]


_png.slot_target.argtypes = [ctypes.POINTER(Slot), ctypes.c_int64]
_png.slot_target.restype = None
_png.slot_text.restype = None
_png.slot_text.argtypes = [ctypes.POINTER(Slot), ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p]


class SlotLock:
    """The slot's own mutex, which Python threads and the native ingress both take."""

    def __init__(self, slot):
        self.slot = slot

    def acquire(self, blocking=True):
        return not (_png.slot_lock if blocking else _png.slot_trylock)(self.slot)

    def release(self):
        _png.slot_unlock(self.slot)

    def locked(self):
        if self.acquire(False):
            self.release()
            return False
        return True

    def __enter__(self):
        self.acquire()

    def __exit__(self, *_):
        self.release()


FRAMES = 6  # capture targets whose last frame is retained
SPECULATIVE_FRAMES = 2  # default output and one likely window
SHM_SIZE = 64 << 20  # enough for a 4K RGBA frame; tmpfs pages are only used once written
# How long to keep encoding a target's new frames after it was last observed. An agent often looks
# again shortly after, and then finds the frame ready unless something changed at that moment.
WATCH_S = 1.0
# After that, keep the screen loosely current for as long as an agent may be thinking.
LINGER_S = 60
LINGER_PERIOD_S = 0.25


class NiriError(Exception):
    pass


class Connection:
    """One IPC connection; niri serves requests on it in order."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.sock = None

    def close(self):
        if self.sock is not None:
            if hasattr(self, "file"):
                self.file.close()
            self.sock.close()
            self.sock = None

    def request(self, req, cancel_fd=None):
        data = json.dumps(req, allow_nan=False).encode() + b"\n"
        with self.lock:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.connect(self.path)
                self.file = self.sock.makefile("rb")
            try:
                self.sock.sendall(data)
                if cancel_fd is not None and cancel_fd in select.select([self.sock, cancel_fd], [], [])[0]:
                    # Disconnect to discard the unconsumed reply. Never reuse that stream.
                    self.file.close()
                    self.sock.close()
                    self.sock = None
                    raise NiriError("revoked")
                line = self.file.readline()
            except OSError:
                line = b""
            if not line:
                self.file.close()
                self.sock.close()
                self.sock = None
                raise NiriError("compositor_disconnected")
        reply = json.loads(line)
        if "Err" in reply:
            raise NiriError(reply["Err"])
        return reply["Ok"]


class Frame:
    """Pixels and encoded PNG of the last capture of one target; both are updated by damage."""

    def __init__(self, path, running, annotated=False, *, recording=False, app_ids=None):
        self.annotated = annotated
        # Recording slots belong to a single request. Never publish them to
        # native capture/OCR or let another request reset their frame clock.
        self.recording = recording
        self.app_ids = app_ids
        # A memfd disappears on exit, including a forced broker restart.
        self.fd = os.memfd_create("secondseat-frame", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.path = f"/proc/{os.getpid()}/fd/{self.fd}"
        os.ftruncate(self.fd, SHM_SIZE)
        # The compositor maps this file, and only trusts one that cannot shrink under it.
        fcntl.fcntl(self.fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW)
        self.shm = mmap.mmap(self.fd, SHM_SIZE)
        self.slot = Slot(rgba=ctypes.addressof(ctypes.c_char.from_buffer(self.shm)), png=_png.png_new(),
                         path=self.path.encode(), fd=-1)
        if not recording and _png.slot_init(self.slot, ctypes.sizeof(Slot)):
            raise OSError("cannot create frame")
        self.requests_running = running
        self.waits = Connection(path)
        self.reply = ctypes.create_string_buffer(4096)
        self.lock = None if recording else SlotLock(self.slot)
        self.used = 0
        self.linger_until = 0
        self.pause_until = 0
        self.wake = threading.Event()
        self.start_lock = threading.Lock()
        self.started = False
        self.guard = None
        self.reset(None)

    def pixel_hash(self):
        w, h = self.slot.size[:2]
        version = self.slot.version
        if self.digest is None or self.digest[0] != version:
            digest = hashlib.sha256(f"{w}x{h}:".encode())
            digest.update(memoryview(self.shm)[:w * h * 4])
            self.digest = version, digest.hexdigest()
        return self.digest[1]

    def close_recording(self):
        assert self.recording
        if self.slot.fd >= 0:
            os.close(self.slot.fd)
        _png.png_free(self.slot.png)
        self.shm.close()
        os.close(self.fd)

    def reset(self, target):
        self.preview_area = 0
        self.watch_until = 0
        self.watch_grant = None
        self.armed = False
        self.ahead = None
        self.anticipating = False
        self.target = target
        _png.slot_target(self.slot, -1 if isinstance(target, str) else target or 0)
        self.slot.fresh = True
        self.slot.size[:] = 0, 0, 0, 0, 0
        self.slot.version += 1
        _png.slot_text(self.slot, self.slot.version, None, None)
        self.pixel_revision = None
        self.slot.guard = -1
        if self.guard:
            self.guard.close()
            self.guard = None
        self.requests = {}
        self.contrast = None
        self.digest = None  # (version of the pixels, hash)
        self.lines = None  # (version of the pixels, Future of recognized lines)

    def discard(self):
        """Under the slot lock, release pixels and invalidate compositor history."""
        self.slot.live = False
        self.used = 0
        self.reset(None)
        _png.png_reset(self.slot.png)
        try:
            self.shm.madvise(mmap.MADV_REMOVE)
        except OSError:
            try:
                self.shm.madvise(mmap.MADV_DONTNEED)
            except OSError:
                pass  # memory reclamation must never stop the event stream

    def discard_closed(self, wid, wait=False):
        """Return cold mappings to the kernel without blocking the event stream."""
        if self.target != wid:
            return
        if not self.lock.acquire(wait):
            # WindowClosed arrives only once. If a reader has the slot,
            # wait off the event thread, then recheck ownership under lock.
            threading.Thread(target=self.discard_closed, args=(wid, True), daemon=True).start()
            return
        try:
            if self.target == wid:
                self.discard()
        finally:
            self.lock.release()

    def request(self, next_frame, watch):
        key = next_frame, bool(self.slot.fresh), watch
        if key not in self.requests:
            output = isinstance(self.target, str)
            self.requests[key] = json.dumps({"AgentCapture": {
                "id": None if output else self.target, "output": self.target if output else None,
                "path": self.path, "next_frame": next_frame, "reset": key[1], "watch": watch,
                "include_overlay": self.annotated, "paced": self.recording, "app_ids": self.app_ids}}).encode() + b"\n"
        return self.requests[key]

    def update(self, next_frame=False, path=None, encode=True):
        """Brings the pixels up to date, and the PNG unless told not to; returns (width, height)."""
        # An output has no single surface to wait on. Check actual scene
        # damage after each notification, including commits from other outputs.
        output_stream = next_frame and not self.recording and not self.annotated and not isinstance(self.target, int)
        deadline = time.monotonic() + 0.024 if output_stream else 0
        while True:
            self._capture(next_frame, path, encode)
            if not output_stream or self.slot.damage:
                return tuple(self.slot.size[:2])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return tuple(self.slot.size[:2])
            self.waits.request({"AgentFrame": {"id": None, "passive": True,
                                               "wait_ms": max(1, int(remaining * 1000))}})

    def _capture(self, next_frame, path, encode, guard=None):
        slot = self.slot
        if slot.fd < 0:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(self.waits.path)
                slot.fd = sock.detach()
        request = self.request(next_frame, guard is not None)
        fd = slot.fd if guard is None else guard.fileno()
        slot.fresh = True  # unless this succeeds
        result = _png.frame_capture(fd, request, len(request), slot.png,
                                    os.fsencode(path) if path is not None else None, encode, slot.rgba,
                                    slot.size, ctypes.byref(slot, Slot.damage.offset), self.reply, len(self.reply))
        if result or slot.damage:
            slot.version = (slot.version + 1) & 0xffffffff
        if result == 1:
            raise NiriError(json.loads(self.reply.value)["Err"])
        if result == -1:
            if guard is None:
                os.close(slot.fd)
                slot.fd = -1
            raise NiriError("compositor_disconnected")
        slot.fresh = False
        if result:
            raise NiriError("write_failed")

    def watch_pixels(self, encode):
        """Under the frame lock, capture and subscribe in one compositor callback."""
        # A guard is disposable: any commit can disconnect it.
        # Keep the regular request connection independent of it.
        slot = self.slot
        slot.guard = -1
        self.pixel_revision = None
        if self.guard:
            self.guard.close()
            self.guard = None
        guard = socket.socket(socket.AF_UNIX)
        try:
            guard.connect(self.waits.path)
            slot.guarded_at = time.monotonic() * 1000
            self._capture(False, None, encode, guard)
            captured = json.loads(self.reply.value)["Ok"]["AgentCaptured"]
            self.pixel_revision = captured.get("revision")
            if captured["guarded"]:
                self.guard = guard
                slot.guarded_version = slot.version
                slot.guard = guard.fileno()
        finally:
            if self.guard is not guard:
                guard.close()

    def cache_text(self, wid, version, needle, answer):
        """Only publish answers alongside their source pixels. The native
        reader must still check the guard or ask Niri for live damage.
        """
        with self.lock:
            if self.target == wid and self.slot.version == version:
                _png.slot_text(self.slot, version, needle.encode(), answer)

    def watch(self, seconds, grant=None, ahead=None, condition=None, recognize=False):
        """Keep this target's PNG ready for a while. Starts with the next `start_watch`.

        With `ahead`, first prepares the current contents, after that many seconds.
        """
        self.watch_grant = grant
        self.anticipating = False
        until = time.monotonic() + seconds
        self.watch_until = max(until, self.watch_until) if ahead is not None else until
        self.ahead = None if ahead is None else (ahead, condition, recognize)
        self.armed = seconds > 0 or ahead is not None

    def start_watch(self):
        if self.armed:
            with self.start_lock:
                if not self.started:
                    threading.Thread(target=self.prepare, daemon=True).start()
                    self.started = True
                self.armed = False
                self.wake.set()

    def watching(self):
        grant = self.watch_grant
        return time.monotonic() < self.watch_until and (grant is None or not grant.error("act"))

    def prepare(self):
        """While being observed, encode changes at commit time. A real request
        still checks the compositor for damage, using a watched socket
        where available. Never infer freshness from the age of an image.
        """
        watch = Connection(self.waits.path)
        while True:
            # Between an agent's steps, keep the screen loosely up to date: then its next
            # look only has to transfer the latest changes.
            linger = (self.used and not isinstance(self.target, int)
                      and time.monotonic() < self.linger_until)
            woken = self.wake.wait(LINGER_PERIOD_S if linger else .25)
            if not woken and not linger:
                # A dead window should not leave a sleeping task for the
                # kernel to wake on every group exit. Serialize retirement
                # with start_watch so a new observation cannot lose a wake.
                with self.start_lock:
                    if self.wake.is_set():
                        continue
                    self.started = False
                watch.close()
                return
            self.wake.clear()
            try:
                if not woken:
                    # The compositor is busy meanwhile, which would hold up input or a revocation.
                    if not self.requests_running and time.monotonic() >= self.pause_until:
                        self.refresh(self.target)
                    continue
                if self.anticipating and self.requests_running:
                    self.anticipating = False
                    self.watch_until = 0
                    continue
                ahead, self.ahead = self.ahead, None
                if ahead is not None:
                    delay, condition, recognize = ahead
                    target = self.target
                    if delay:
                        time.sleep(delay)
                    if condition is None or condition():
                        self.refresh(target, prepare_mask=condition is not None, recognize=recognize)
                while self.watching():
                    target = self.target
                    watch.request({"AgentFrame": {"id": target if isinstance(target, int) else None,
                                                  "passive": True, "wait_ms": 100}})
                    # Avoid scheduling an extra readback while a live
                    # request is waiting for the compositor or toolkit.
                    if self.watching() and not self.requests_running:
                        self.refresh(target)
            except (NiriError, OSError, ValueError):
                pass  # the window is gone, or the session is locked

    def refresh(self, target, prepare_mask=False, recognize=False):
        """Updates the PNG in memory, unless the frame is in use or was given to another target."""
        if self.lock.acquire(False):
            try:
                if target != self.target:
                    return
                if not isinstance(target, int):
                    self.update()
                    return
                if self.slot.size[3] or not _png.slot_current(self.slot):
                    self.watch_pixels(encode=True)
                w, h = self.slot.size[:2]
                if (prepare_mask and w * h <= 512 * 1024 and not self.requests_running
                        and (not self.contrast or self.contrast[0] != self.slot.version)
                        and _png.slot_current(self.slot)):
                    import ocr
                    self.contrast = self.slot.version, ocr.contrast(w, h, memoryview(self.shm)[:w * h * 4])
                if not (recognize and self.contrast and self.contrast[0] == self.slot.version
                        and not self.requests_running and _png.slot_current(self.slot)):
                    return
                version, mask = self.contrast
            finally:
                self.lock.release()

            # A compact preview window just moved into the
            # background. Work from the detached mask without holding up
            # input, publishers or a new capture. Never publish across damage.
            import ocr
            from concurrent.futures import Future
            lines = ocr.read(mask)
            if not lines or not self.lock.acquire(False):
                return
            try:
                if (self.target == target and self.slot.version == version and _png.slot_current(self.slot)
                        and (not self.lines or self.lines[0] != version)):
                    result = Future()
                    result.set_result(lines)
                    self.lines = version, result
                    self.contrast = None
            finally:
                self.lock.release()


def window_json(w):
    layout = w["layout"]
    # Relative to the workspace view, in logical units including any scrolling.
    x, y = layout["tile_pos_in_workspace_view"] or (None, None)
    if x is not None:
        x += layout["window_offset_in_tile"][0]
        y += layout["window_offset_in_tile"][1]
    return {"id": w["id"], "app_id": w["app_id"], "title": w["title"], "pid": w["pid"],
            "workspace_id": w["workspace_id"], "is_focused": w["is_focused"],
            "is_floating": w["is_floating"], "geometry": [x, y, *layout["window_size"]]}


class Niri:
    def __init__(self):
        path = os.environ["NIRI_SOCKET"]
        self.delivery = threading.local()
        self.controls = int.from_bytes(os.urandom(8))
        self.control = Connection(path)
        _png.input_init(os.fsencode(path))
        self.frame_conn = Connection(path)
        self.running = set()  # threads serving a request
        self.frames = [Frame(path, self.running) for _ in range(FRAMES)]
        # Never publish annotated pixels to native capture, watch, wait or OCR.
        # This slot stays non-live, even when its target is also in the clean pool.
        self.annotated = Frame(path, self.running, annotated=True)
        self.frames_lock = threading.Lock()
        self.captures = 0

        self.workspaces = {}
        self.jump_lock = threading.Lock()
        self.jump_return = None
        self.windows = {}
        self.focused = None
        self.follow_focus_until = 0
        self.vision_until = 0
        self.pixel_candidates = set()
        self.last_look = 0
        self.listeners = set()  # called with (kind, window id, app id) on every change
        self.changed = threading.Condition()
        ready = threading.Event()
        threading.Thread(target=self._events, args=(path, ready), daemon=True).start()
        ready.wait(5)

    def _events(self, path, ready):
        """Niri drops a listener that falls 64 events behind, as on a very busy computer. That is not the end of the
        session: listen again, which begins with all that there is."""
        while True:
            try:
                sock = socket.socket(socket.AF_UNIX)
                sock.connect(path)
                sock.sendall(b'"EventStream"\n')
                self._listen(sock, path, ready)
            except OSError as e:
                print(f"the compositor went away: {e}", file=sys.stderr, flush=True)
                break
            except Exception:
                traceback.print_exc()  # one bad event must not leave the broker deaf
            print("lost the event stream, listening again", file=sys.stderr, flush=True)
            sock.close()
            time.sleep(.05)
        os._exit(1)  # systemd restarts us with the session

    def _listen(self, sock, path, ready):
        for line in sock.makefile("rb"):
            ev = json.loads(line)
            news = []
            with self.changed:
                previous = self.focused
                if "WorkspacesChanged" in ev:
                    # Rename and output changes invalidate the native reply and
                    # MCP subscriptions even if no window itself has changed.
                    self.workspaces = {w["id"]: w for w in ev["WorkspacesChanged"]["workspaces"]}
                elif "WorkspaceActivated" in ev:
                    active = ev["WorkspaceActivated"]
                    space = self.workspaces.get(active["id"])
                    if space:
                        for other in self.workspaces.values():
                            if other["output"] == space["output"]:
                                other["is_active"] = other is space
                            if active["focused"]:
                                other["is_focused"] = other is space
                    if active["focused"]:
                        news.append(("workspace_focused", active["id"], None))
                elif "WindowsChanged" in ev:
                    before, self.windows = self.windows, {w["id"]: w for w in ev["WindowsChanged"]["windows"]}
                    if ready.is_set():  # what happened while nobody listened
                        news += [("window_closed", i, w["app_id"]) for i, w in before.items() if i not in self.windows]
                        news += [("window_opened", i, w["app_id"]) for i, w in self.windows.items() if i not in before]
                    self.focused = next((i for i, w in self.windows.items() if w["is_focused"]), None)
                    ready.set()
                elif "WindowOpenedOrChanged" in ev:
                    w = ev["WindowOpenedOrChanged"]["window"]
                    if w["id"] not in self.windows:
                        news.append(("window_opened", w["id"], w["app_id"]))
                    self.windows[w["id"]] = w
                    if w["is_focused"]:
                        self.focused = w["id"]
                elif "WindowClosed" in ev:
                    w = self.windows.pop(ev["WindowClosed"]["id"], None)
                    if w:
                        news.append(("window_closed", w["id"], w["app_id"]))
                elif "WindowFocusChanged" in ev:
                    self.focused = ev["WindowFocusChanged"]["id"]
                elif "WorkspaceActiveWindowChanged" in ev:
                    # Also while a panel has the keyboard, which the focus does not tell.
                    news.append(("window_fronted", ev["WorkspaceActiveWindowChanged"]["active_window_id"], None))
                elif "WindowLayoutsChanged" in ev:
                    for wid, layout in ev["WindowLayoutsChanged"]["changes"]:
                        if wid in self.windows:
                            self.windows[wid]["layout"] = layout
                else:
                    continue
                # The ingress answers `windows` with this until the next change.
                reply = json.dumps({"ok": True, **self.describe_windows()}).encode() + b"\n"
                apps = "".join(f"{i} {json.dumps(w['app_id'])}\n" for i, w in self.windows.items())
                _png.broker_windows(reply, len(reply), apps.encode(), os.fsencode(path))
                self.changed.notify_all()
            if "WindowClosed" in ev:
                # Keep the default output warm. A closed window's pixels
                # and OCR results have no further consumers.
                wid = ev["WindowClosed"]["id"]
                self.pixel_candidates.discard(wid)
                with self.frames_lock:
                    for frame in self.frames:
                        frame.discard_closed(wid)
                self.annotated.discard_closed(wid)
            if self.focused != previous:
                if previous is not None and time.monotonic() < self.follow_focus_until:
                    # Losing foreground focus invalidates layout guards. Keep
                    # the last small, already observed window ready for a
                    # background request after the focus transition settles.
                    for frame in self.frames:
                        if frame.used and frame.target == previous and frame.lock.acquire(False):
                            try:
                                if (frame.target == previous and frame.contrast and not frame.watching()
                                        and not self.running):
                                    frame.watch(0, ahead=.20, condition=lambda: not self.running,
                                                recognize=(previous in self.pixel_candidates and
                                                           time.monotonic() < self.vision_until))
                                    frame.start_watch()
                            finally:
                                frame.lock.release()
                app = self.windows.get(self.focused, {}).get("app_id")
                news.append(("focus_changed", self.focused, app))
                if self.focused is not None:
                    self.prepare_focus()
            for listener in list(self.listeners) if news else ():
                for item in news:
                    listener(*item)

    def prepare_focus(self):
        # A newly focused window changes much of the screen. Bring an already
        # retained output up to date over the transition, before windows() and
        # the next observation. Never start capturing on an idle standby.
        if self.running:
            return
        for frame in self.frames:
            if frame.used and frame.target is None and time.monotonic() < frame.linger_until:
                if frame.lock.acquire(False):
                    try:
                        if frame.target is None and time.monotonic() >= frame.pause_until and not frame.watching():
                            frame.watch(.12, ahead=.02)
                            frame.anticipating = True
                            frame.start_watch()
                    finally:
                        frame.lock.release()
                break

        # Following an unscoped window list, retain a first frame of a
        # newly focused small window, just as we do for the current focus.
        # After its initial configure, also normalize contrast for a compact
        # image. Leave recognition to a request with fresh pixels.
        wid = self.focused
        window = self.windows.get(wid)
        if not window or time.monotonic() >= self.follow_focus_until:
            return
        w, h = window["layout"]["window_size"]
        if w * h > 1_000_000 or any(f.used and f.target == wid for f in self.frames):
            return
        frame = self._frame(wid, blocking=False, preview_area=w*h)
        if frame is not None:
            try:
                frame.watch(0, ahead=.012, condition=lambda: self.focused == wid and not self.running)
            finally:
                frame.lock.release()
            frame.start_watch()

    def expect_look(self):
        now = time.monotonic()
        self.follow_focus_until = now + LINGER_S
        focused = self.focused
        # A burst of window-list polls during an edit or a workspace
        # transition should not keep scheduling full-output readbacks.
        # This only coalesces speculative work. Captures still check damage.
        if self.running or now - self.last_look < .15:
            return
        self.last_look = now
        # A window-specific request already deferred whole-output work.
        # Listing windows during an edit must not cancel that deferral.
        targets = [focused] if focused is not None else []
        if not any(f.used and f.target is None and f.pause_until > now for f in self.frames):
            targets.insert(0, None)
        self.expect_capture(*targets)

    def describe_windows(self):
        with self.changed:
            return {"windows": [dict(window_json(w), **self.location(w)) for w in self.list_windows()]}

    def location(self, window):
        ws = self.workspaces.get(window["workspace_id"], {})
        return {"workspace_name": ws.get("name"), "output": ws.get("output")}

    def jump_agent(self):
        """Operator action. Remember the origin even across outputs."""
        with self.jump_lock:
            self.check_window(None)
            spaces = self.control.request("Workspaces")["Workspaces"]
            agent = next((w for w in spaces if w["name"] == "agent"), None)
            if agent is None:
                raise NiriError("no_agent_workspace")
            back = agent["is_focused"]
            origin = next((w["id"] for w in spaces if w["is_focused"]), None)
            target = self.jump_return if back else agent["id"]
            if back and not any(w["id"] == target for w in spaces):
                action = {"FocusWorkspacePrevious": {}}
            else:
                action = {"FocusWorkspace": {"reference": {"Id": target}}}
            self.control.request({"Action": action})
            self.jump_return = None if back else origin
            return {"direction": "back" if back else "agent"}

    def list_windows(self):
        with self.changed:
            return [dict(w, is_focused=i == self.focused) for i, w in sorted(self.windows.items())]

    def input(self, window_id, events, app_ids, human_idle_ms, grant):
        """Sends one batch, if the native grant is still valid by then."""
        request = json.dumps({"AgentInput": {"id": window_id, "app_ids": app_ids, "human_idle_ms": human_idle_ms,
                                             "owner": grant.audit.owner,
                                             "gesture": getattr(self.delivery, "gesture", None),
                                             "expires_ms": int(grant.expires_at * 1000),
                                             "events": events}}, allow_nan=False).encode() + b"\n"
        fallback = self._send_batch(grant, request)
        self.delivery.path = "seat0-fallback" if fallback else "agent-seat"

    def cover(self, grant):
        """Keep covered apps drawing for this grant's input connection lifetime."""
        request = json.dumps({"AgentCoverage": {"app_ids": grant.scope.get("app_ids"),
                                                "owner": grant.audit.owner, "controls": self.controls,
                                                "expires_ms": int(grant.expires_at * 1000)}})
        self._send_batch(grant, request.encode() + b"\n")

    @staticmethod
    def _send_batch(grant, request):
        error = ctypes.create_string_buffer(4096)
        fallback = ctypes.c_int()
        if failed := _png.input_send(grant.audit.native, request, len(request), error, len(error), ctypes.byref(fallback)):
            raise NiriError(json.loads(failed))
        return fallback.value

    def leave(self, grant):
        _png.input_leave(grant.audit.native)

    def annotate(self, params, grant=None):
        request = json.dumps({"AgentOverlay": params}, allow_nan=False).encode() + b"\n"
        error = ctypes.create_string_buffer(4096)
        count = ctypes.c_uint()
        if failed := _png.overlay_send(grant, request, len(request), error, len(error), ctypes.byref(count)):
            raise NiriError(json.loads(failed))
        return count.value

    def drag_edges(self, src, dst, start, end):
        """Intersect the gesture with each window in desktop logical space.
        Gaps and unrelated windows receive neither input nor annotations.
        """
        monitors = {ws["id"]: ws["output"] for ws in self.control.request("Workspaces")["Workspaces"]}
        outputs = self.control.request("Outputs")["Outputs"]

        def rect(window):
            x, y, w, h = window_json(window)["geometry"]
            name = monitors.get(window["workspace_id"])
            origin = outputs.get(name, {}).get("logical")
            if x is None or not origin:
                raise NiriError("missing_geometry")
            return (x + origin["x"], y + origin["y"]), (w, h)

        (x, y), size = rect(src)
        (u, v), other = rect(dst)
        dx, dy = u + end[0] - x - start[0], v + end[1] - y - start[1]
        if dx == dy == 0:  # overlapping windows on separate workspaces
            dx = 1

        def edge(at, size, direction):
            bounds = [max(a, s - 1) if d > 0 else 0 for a, s, d in zip(at, size, direction)]
            t = min((b - a) / d for a, b, d in zip(at, bounds, direction) if d)
            return [max(0, min(s - .01, a + d * t)) for a, d, s in zip(at, direction, size)]

        return edge(start, size, (dx, dy)), edge(end, other, (-dx, -dy))

    def refresh_period(self, wid=None):
        """The target's output cadence, or the fastest active display for shared tasks."""
        outputs = self.control.request("Outputs")["Outputs"]
        rates = {name: o["modes"][o["current_mode"]]["refresh_rate"] for name, o in outputs.items()
                 if o["current_mode"] is not None}
        if isinstance(wid, str):
            if wid not in rates:
                raise NiriError("no output")
            return 1000 / (rates[wid] or 60000)
        if wid is not None and len(rates) > 1:
            workspace = self.windows.get(wid, {}).get("workspace_id")
            for ws in self.control.request("Workspaces")["Workspaces"]:
                if ws["id"] == workspace and rates.get(ws["output"]):
                    return 1000 / rates[ws["output"]]
        return 1000 / (max(rates.values(), default=0) or 60000)

    def frame(self, window_id, cancel_fd=None, wait_ms=24, if_needed=False):
        self.frame_conn.request({"AgentFrame": {"id": window_id, "wait_ms": wait_ms,
                                               "if_needed": if_needed}}, cancel_fd)

    def physical(self):
        """(ms since last physical key event or None, window focused at the time)."""
        s = self.control.request("AgentStatus")["AgentStatus"]
        return s["physical_idle_ms"], s["physical_window"]

    def _frame(self, window_id, blocking=True, preview_area=0):
        """Return a locked frame for this target, or None for speculative work under contention."""
        while True:
            with self.frames_lock:
                self.captures += 1
                frame = next((f for f in self.frames if f.used and f.target == window_id), None)
                if frame is None:
                    # Focus changes, listings and grants are hints. During
                    # rapid workspace changes, leave room for actual readers
                    # instead of filling the entire pool with guesses.
                    pool = self.frames
                    if not blocking and sum(bool(f.used) for f in pool) >= SPECULATIVE_FRAMES:
                        # Keep at most one speculative window beside the
                        # output. A grant or window listing takes precedence
                        # over a focus hint. Among hints prefer the smaller
                        # image. Never displace an explicit observation.
                        pool = [f for f in pool if isinstance(window_id, int)
                                and preview_area < f.preview_area and not f.watching()]
                        if not pool:
                            return None
                    # Recycle the pages and PNG buffers of closed windows
                    # before evicting any live target or faulting in new pages.
                    def eviction_key(f):
                        closed = isinstance(f.target, int) and f.target not in self.windows
                        # Keep a warm default output across application
                        # switches while there are other recyclable slots.
                        return f.lock.locked(), not closed, bool(f.used and f.target is None), f.used
                    frame = min(pool, key=eviction_key)
                    if frame.lock.acquire(blocking=False):
                        if preview_area < frame.preview_area:
                            # A new target has no use for the previous
                            # target's high-water PNG buffers and mapped tail.
                            frame.discard()
                        frame.reset(window_id)
                        frame.preview_area = preview_area
                        frame.used = self.captures
                        frame.slot.live = True
                        return frame
                    if not blocking:
                        return None
                if not preview_area:
                    frame.preview_area = 0
                frame.used = self.captures
            if not frame.lock.acquire(blocking):
                return None
            if frame.target == window_id:
                return frame
            frame.lock.release()

    def prefer_window(self):
        # Skip redundant speculative GPU readback of the whole screen
        # when the observer has narrowed its attention to a window.
        for other in self.frames:
            if other.target is None:
                other.watch_until = 0
                other.pause_until = time.monotonic() + WATCH_S

    def expect_capture(self, *targets):
        """Start preparing frames that the agent is likely to ask for next."""
        if targets and isinstance(targets[0], int):
            self.prefer_window()
        # One at a time, since the compositor does the work and the first is the most urgent.
        for i, target in enumerate(targets):
            frame = self._frame(target, blocking=False)
            if frame is None:
                continue
            # A focused-window transition may already be following
            # output commits. Do not queue a redundant full-screen read
            # just as the first interactive capture is about to arrive.
            if target is None:
                frame.pause_until = 0
            if target is not None or not frame.watching():
                frame.watch(0 if isinstance(target, int) else 0.1, ahead=.02 * i)
            frame.lock.release()
            frame.start_watch()

    def start_watches(self):
        """Called once a reply is out, so that preparing the next frame does not delay it."""
        for frame in self.frames:
            frame.linger_until = time.monotonic() + LINGER_S
            frame.start_watch()

    def warm_up(self):
        """Warm unused buffers in the background. Locking the session must not block startup."""
        # Retain the initial output so the first real observation can use damage.
        self.start_watches()
        self.expect_capture(None)

    def revision(self, wid):
        """Check lock and liveness and return the compositor's input/commit serial."""
        return self.control.request({"AgentRevision": {"id": wid}})["AgentRevision"]

    def check_window(self, wid, grant=None):
        """AgentFrame checks both session lock and liveness in the compositor."""
        params = {"id": wid, "wait_ms": 0, "if_needed": True}
        if grant is not None:
            params["owner"] = grant.audit.owner
        self.control.request({"AgentFrame": params})

    def frame_hash(self, wid):
        frame = self._frame(wid)
        try:
            frame.update(encode=False)
            return frame.pixel_hash()
        finally:
            frame.lock.release()

    def damage(self, target, seen):
        """Compares the pixels of a target with those `seen` earlier: (a new mark, whether they changed)."""
        frame = self._frame(target)
        try:
            w, h = frame.update(encode=False)
            mark = frame, frame.slot.version, w, h
            return mark, seen is not None and mark != seen
        finally:
            frame.lock.release()

    def ready_text(self, wid):
        """Read only completed OCR covered by a live compositor guard."""
        for frame in self.frames:
            if frame.target != wid or not frame.lock.acquire(False):
                continue
            try:
                slot = frame.slot
                if (frame.target == wid and frame.lines and frame.lines[0] == slot.version
                        and frame.lines[1].done() and not frame.lines[1].exception()
                        and _png.slot_current(slot)):
                    return frame.lines[1].result(), slot.size[4] / slot.size[0], frame, slot.version
            finally:
                frame.lock.release()

    def read_text(self, wid, prepare=False, watch=False, wake=False):
        """Share recognition only for the same retained pixels. A grant
        can prepare one small image without triggering a second capture.
        A guarded capture can cover both the initial lookup and the
        post-recognition liveness check. Slow readers recheck with Niri.
        """
        from concurrent.futures import Future
        for attempt in range(2):
            frame = self._frame(wid)
            try:
                slot = frame.slot
                if prepare:
                    w, h = slot.size[:2]
                    if not w or w * h > 1024 * 1024 or not _png.slot_current(slot):
                        return
                elif watch:
                    if not _png.slot_current(slot):
                        # A guarded capture already started the callback lease.
                        # Older hidden windows need an explicit wake-up.
                        if wake and (frame.guard is None or time.monotonic() * 1000 - slot.guarded_at >= 350):
                            self.check_window(wid)
                        try:
                            frame.watch_pixels(encode=False)
                        except NiriError as e:
                            if str(e) != "compositor_disconnected":
                                raise
                            # A new commit can close a watch before its reply.
                            frame.update(encode=False)
                    w, h = slot.size[:2]
                else:
                    w, h = frame.update(encode=False)
                version = slot.version
                scale = slot.size[4] / w
                leader = frame.lines is None or frame.lines[0] != version
                if not leader:
                    if prepare:
                        return
                    _, result = frame.lines
                elif w * h <= 512 * 1024:
                    # Pin a compact canvas through recognition to avoid
                    # copying it under the GIL. Release large pages early.
                    import ocr
                    if frame.contrast and frame.contrast[0] == version:
                        mask = frame.contrast[1]
                    else:
                        mask = ocr.contrast(w, h, memoryview(frame.shm)[:w * h * 4])
                    frame.contrast = None
                    lines = ocr.read(mask)
                    result = Future()
                    result.set_result(lines)
                    if lines:
                        frame.lines = version, result
                    leader = False
                else:
                    pixels = frame.shm[:w * h * 4]
                    result = Future()
                    frame.lines = version, result
            finally:
                frame.lock.release()

            if leader:
                try:
                    import ocr
                    result.set_result(ocr.read(ocr.contrast(w, h, pixels)))
                except Exception as exc:
                    result.set_exception(exc)
                finally:
                    # Do not keep errors or an initially blank frame.
                    if result.exception() or not result.result():
                        with frame.lock:
                            if frame.lines and frame.lines[1] is result:
                                frame.lines = None
            lines = result.result()
            if prepare:
                return
            if lines or attempt:
                current = False
                if watch:
                    with frame.lock:
                        current = frame.target == wid and slot.version == version and _png.slot_current(slot)
                if not current:
                    if watch and wake:
                        # Damage during recognition requires a fresh image,
                        # even when the window itself is still alive.
                        with frame.lock:
                            if frame.target == wid:
                                frame.watch_pixels(encode=False)
                            if (frame.target != wid or slot.version != version
                                    or slot.size[4] / slot.size[0] != scale):
                                if not attempt:
                                    continue
                                raise NiriError("stale_frame")
                    else:
                        self.check_window(wid)
                return lines, scale, frame, version
            self.frame(wid, wait_ms=100)  # it may be blank only because it has yet to draw

    def _wait_sample(self, wid):
        """Arm the next wakeup in the same compositor callback as the capture."""
        frame = self._frame(wid)
        try:
            try:
                frame.watch_pixels(encode=False)
            except NiriError as exc:
                if str(exc) != "compositor_disconnected":
                    raise
                # A commit can invalidate the guarded socket before we
                # receive its reply. Read through the regular channel.
                frame.update(encode=False)
            # Other readers may replace the slot or its guard while we sleep.
            return frame.pixel_hash(), frame.guard.dup() if frame.guard else None
        finally:
            frame.lock.release()

    def wait(self, wid, mode, stable_ms, timeout_ms, grant=None):
        if mode not in ("stable", "change") or not (0 < stable_ms <= 600000 and 0 < timeout_ms <= 600000):
            raise ValueError("invalid_wait")
        start = time.monotonic()
        deadline = start + timeout_ms / 1000
        previous, guard = self._wait_sample(wid)
        since = time.monotonic()
        # A surface commit is only a wakeup. An unchanged redraw must not restart stability.
        # Don't hold the shared frame lock or block other windows' waits while sleeping.
        conn = Connection(self.control.path)
        try:
            while time.monotonic() < deadline:
                until = min(deadline, since + stable_ms / 1000) if mode == "stable" else deadline
                if grant is not None and (error := grant.error("observe")):
                    raise NiriError(error)
                cancel = grant.cancel_fd if grant is not None else None
                remaining = max(0, until - time.monotonic())
                if guard is not None:
                    # Refresh before the hidden-window frame lease expires.
                    readers = [guard] if cancel is None else [guard, cancel]
                    ready = select.select(readers, [], [], min(.2, remaining))[0]
                    if cancel in ready:
                        raise NiriError("revoked")
                    guard.close()
                else:
                    # Multi-output and pending-input captures have no guard.
                    # Drive callbacks and bound the gap to the next sample.
                    delay = max(1, min(32, int(remaining * 1000)))
                    conn.request({"AgentFrame": {"id": wid, "wait_ms": delay}}, cancel)
                current, guard = self._wait_sample(wid)
                now = time.monotonic()
                changed = current != previous
                if changed:
                    previous, since = current, now
                if now > deadline:
                    break
                if (mode == "change" and changed) or (mode == "stable" and now - since >= stable_ms / 1000):
                    # A returned wait hash can seed a later diff. Only retain
                    # the exact observed version, never a later redraw.
                    import diff
                    frame = self._frame(wid)
                    try:
                        if frame.digest == (frame.slot.version, current):
                            w, h = frame.slot.size[:2]
                            diff.retain((wid, False, w, h, current), memoryview(frame.shm)[:w*h*4])
                    finally:
                        frame.lock.release()
                    self.check_window(wid)
                    return {"mode": mode, "frame_hash": current, "elapsed_ms": round((now - start) * 1000, 2)}
        finally:
            if guard is not None:
                guard.close()
            conn.close()
        raise NiriError("timeout")

    def still(self, wid, stable_ms, timeout_ms, grant):
        """Like `wait` for a stable window, but a caret or a small spinner does not count as movement."""
        start = time.monotonic()
        deadline = start + timeout_ms / 1000
        since, size, sums = start, None, None
        conn = Connection(self.control.path)
        try:
            while True:
                frame = self._frame(wid)
                try:
                    try:
                        frame.watch_pixels(encode=False)
                    except NiriError as exc:
                        if str(exc) != "compositor_disconnected":
                            raise
                        frame.update(encode=False)
                    w, h = frame.slot.size[:2]
                    first = (w, h) != size
                    if first:
                        size, sums = (w, h), (ctypes.c_uint32 * (((w + 15) // 16) * ((h + 15) // 16)))()
                    # A caret that fades redraws its whole field.
                    moved = _png.frame_blocks(frame.slot.rgba, w, h, sums) > max(4, min(24, len(sums) // 160))
                    guard = frame.guard.dup() if frame.guard else None
                finally:
                    frame.lock.release()
                now = time.monotonic()
                if moved and now != start:
                    since = start if first and since == start else now
                try:
                    if now - since >= stable_ms / 1000 or now >= deadline:
                        return now - since >= stable_ms / 1000
                    left = min(deadline, since + stable_ms / 1000) - now
                    if guard is not None:
                        ready = select.select([guard, grant.cancel_fd], [], [], min(.2, left))[0]
                        if grant.cancel_fd in ready:
                            raise NiriError("revoked")
                        if ready and grant.wait(.012):  # a burst of commits is one movement
                            raise NiriError("revoked")
                    else:
                        conn.request({"AgentFrame": {"id": wid, "wait_ms": max(1, min(32, int(left * 1000)))}}, grant.cancel_fd)
                finally:
                    if guard is not None:
                        guard.close()
        finally:
            conn.close()

    def capture_png(self, path, window_id=None, next_frame=False, watch=False, include_overlay=False):
        if include_overlay:
            frame = self.annotated
            with frame.lock:
                if frame.target != window_id:
                    frame.reset(window_id)
                try:
                    return frame.update(next_frame, path)
                finally:
                    # An annotated full desktop can be much larger than
                    # the next mark. Streams use their own recording slot.
                    if not isinstance(window_id, int) and not next_frame:
                        frame.discard()
        frame = self._frame(window_id)
        try:
            size = frame.update(next_frame, path)
            frame.watch(WATCH_S if watch else 0)
        finally:
            frame.lock.release()
        return size

    def captured(self, index):
        """What follows a capture that the ingress answered itself."""
        frame = self.frames[index]
        if isinstance(frame.target, int):
            self.prefer_window()
        else:
            frame.pause_until = 0
        with self.frames_lock:
            self.captures += 1
            frame.used = self.captures
            frame.preview_area = 0
        if frame.lock.acquire(False):
            frame.watch(WATCH_S)
            frame.lock.release()

    def capture_rgba(self, window_id=None, watch_grant=None, reuse=None):
        """(width, height, bytes) for visual checks and terminal OCR."""
        frame = self._frame(window_id)
        try:
            w, h = frame.update(encode=False)
            frame.watch(WATCH_S if watch_grant is not None else 0, watch_grant)
            frame.start_watch()
            # A short sequence of reads can share an immutable copy, but
            # only after the compositor checked every read for damage.
            if reuse is not None:
                key = (frame, frame.slot.version, w, h)
                if reuse and reuse[0] == key:
                    return reuse[1]
            snapshot = w, h, frame.shm[:w * h * 4]
            if reuse is not None:
                reuse[:] = key, snapshot
            return snapshot
        finally:
            frame.lock.release()
