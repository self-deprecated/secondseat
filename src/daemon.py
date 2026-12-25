#!/usr/bin/python3
"""Second Seat broker for grants, capture and input over Unix sockets.

A small supervisor keeps two brokers: one serves, the other is connected to the compositor and
waits for the lock that the serving one holds. The kernel passes it on when its holder dies, and the
standby takes over the listening sockets. Grants live only in the broker that made them, so they
end with it.
"""
import ctypes
import os
import select
import signal
import socket
import sys
import time

# The supervisor needs nothing else, and stays small without it. See `load`.

SOCKET_DIR = "/opt/secondseat/run"
_native = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libsecondseat.so"), use_errno=True)
_native.broker_next.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t,
                                ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
_native.broker_next.restype = ctypes.c_ssize_t
_native.claim_window.argtypes = [ctypes.c_int64, ctypes.c_void_p, ctypes.c_int]
# release_window never sleeps on a claim. Keep the interpreter lock until
# revocation has released all claims, before the cancelled task wakes up.
_quick = ctypes.PyDLL(_native._name)
_quick.release_window.argtypes = [ctypes.c_int64]
_quick.release_window.restype = None
_native.act_name.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
_native.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong]


def load():
    """Imports what a broker needs, in the broker."""
    global gc, json, math, mmap, queue, threading, Audit, keys, Niri, NiriError, watch, overlay
    # Python has its own implementations of the few hashes used here. OpenSSL's take 5 MB.
    sys.modules["_hashlib"] = None
    import gc
    import json
    import math
    import mmap
    import queue
    import threading
    from audit import Audit
    import keys
    from niri import Niri, NiriError
    import watch
    import overlay


def runs(pid, names):
    """Whether this process is the program itself, whatever it calls its windows."""
    from panel import arguments
    parts = (arguments(pid) or [""])[0].casefold().split("/")
    return any(len(name) > 3 and name.casefold() in parts for name in names)


class InlineImage:
    """One broker response, without retaining a second image-sized JSON string."""

    def __init__(self, metadata, data):
        self.metadata = metadata
        self.data = data

    @classmethod
    def from_png(cls, meta, data, limit):
        # The in-memory PNG is the actual payload, possibly just a diff crop.
        # Keep hashes, diff bounds and mark centers in their original spaces.
        import struct
        width, height = struct.unpack_from(">II", data, 16)
        if limit and width > limit:
            import io
            from PIL import Image
            size = limit, max(1, round(height * limit / width))
            with Image.open(io.BytesIO(data)) as original, io.BytesIO() as buf:
                original.resize(size, Image.Resampling.LANCZOS, reducing_gap=2).save(buf, "PNG")
                data = buf.getvalue()
            width, height = size
        meta.update(width=width, height=height, image_bytes=len(data))
        return cls(meta, data)

    def send(self, conn):
        import base64
        head = json.dumps({"ok": True, "metadata": {"ok": True, **self.metadata}})
        conn.sendall(head[:-1].encode() + b', "png": "')
        # Base64 contains no JSON escapes. Only the last chunk may have padding.
        data = memoryview(self.data)
        chunk = 3 * 32768
        for offset in range(0, len(data), chunk):
            conn.sendall(base64.b64encode(data[offset:offset + chunk]))
        conn.sendall(b'"}\n')


class Grant:
    def __init__(self, scope, ttl):
        self.id = os.urandom(16).hex()
        self.scope = scope
        self.expires_at = time.time() + ttl
        self.audit = Audit(self.id, scope.get("app_ids"), self.expires_at, scope.get("allow", ["observe", "act"]))
        self.audit.record("grant_create", True)
        self.revoked = False
        self._cancel_fd = None
        self.targets = set()  # launched and observed windows with no input yet
        self.dialogs = {}  # window id -> app ID, for dialogs that a task opened from a window in scope
        self.running = 0  # tasks using this grant
        self.parked = {}  # by thread: tasks suspended on a timer or read-only observation, or only unwinding
        self.idle = threading.Condition()

    def __enter__(self):
        with self.idle:
            self.running += 1

    @property
    def cancel_fd(self):
        # Timers, redraws and gestures share one level-triggered cancellation signal.
        with self.idle:
            if self._cancel_fd is None:
                self._cancel_fd = os.eventfd(int(self.revoked), os.EFD_CLOEXEC | os.EFD_NONBLOCK)
            return self._cancel_fd

    def wait(self, seconds):
        # The descriptor stays readable for every waiter until the last
        # operation exits. No Python Condition to notify under the grant lock.
        return bool(select.select([self.cancel_fd], [], [], max(0, seconds))[0])

    def __exit__(self, *_):
        with self.idle:
            self.running -= 1
            self.parked.pop(threading.get_ident(), None)
            if not self.running and self._cancel_fd is not None:
                os.close(self._cancel_fd)
                self._cancel_fd = None
            self.idle.notify_all()

    def error(self, need):
        if self.revoked:
            return "revoked"
        if time.time() >= self.expires_at:
            return "expired"
        if need not in self.scope.get("allow", ["observe", "act"]):
            return "out_of_scope"
        return None

    def observe(self, task, read, *args):
        """Suspend on a timer or read, never with input, a launch or a grab in flight.

        A revoke can cancel this continuation and release its claims synchronously.
        A late read reply is discarded before the task can take another step.
        """
        thread = threading.get_ident()
        with self.idle:
            self.parked[thread] = task
            if self.revoked:
                # Only unwinding is left to do, and a revoke need not wait for that.
                task.release_claims()
                self.idle.notify_all()
                raise NiriError("revoked")
        try:
            return read(*args)
        finally:
            with self.idle:
                if self.revoked:
                    raise NiriError("revoked")  # still parked
                del self.parked[thread]


class Writers:
    """One writer at a time for each window and path. The native ingress shares the windows."""

    def __init__(self):
        self.lock = threading.Lock()
        self.paths = set()

    def claim(self, kind, value, owner, brief=False):
        if kind == "window":
            return bool(_native.claim_window(value, id(owner) if not brief else owner.audit.native, brief))
        with self.lock:
            if value in self.paths:
                return False
            self.paths.add(value)
            return True

    def release(self, kind, value):
        if kind == "window":
            _quick.release_window(value)
        else:
            with self.lock:
                self.paths.discard(value)


class Pointer:
    """Recursive. Held over a whole drag, also against the native ingress."""

    def __enter__(self):
        _native.pointer_lock()

    def __exit__(self, *_):
        _native.pointer_unlock()


pointer = Pointer()


class Daemon:
    def __init__(self):
        from niri import Connection
        self.niri = Niri()
        # Grow to cover concurrent tasks on demand. A large idle pool costs
        # latency even on SIGKILL, when the kernel wakes every blocked thread.
        self.data_workers = 1
        self.pool_lock = threading.Lock()
        self.grants = {}
        # Separate from both the ordinary workers and the input/reply
        # channel so Stop cannot queue behind a visual action or a stream.
        self.status_clients = {}
        self.status_lock = threading.Lock()
        channel = Connection(self.niri.control.path)
        channel.request({"AgentWatchControls": self.niri.controls})
        threading.Thread(target=self.controls, args=(channel,), daemon=True).start()
        self.writers = Writers()
        keys.publish(_native.act_character, _native.act_name)
        self.preparations = queue.SimpleQueue()  # grants and newly mapped window IDs
        self.live = None  # created by the first live session
        self.font_sizes = {}  # (window id, requested pattern) -> (pixel size, matched family)

    def controls(self, channel):
        try:
            for line in channel.file:
                owner = int(line)
                grant = next((g for g in list(self.grants.values()) if g.audit.owner == owner), None)
                if grant and not grant.revoked:
                    self.revoke(grant, physical=True)
        finally:
            # Never keep granting input with a broken Stop channel.
            print("lost the Stop channel", file=sys.stderr, flush=True)
            os._exit(1)

    def status(self):
        rows = self.niri.control.request({"AgentPresence": self.niri.controls})["AgentPresence"]
        now = time.time()
        active = {}
        # The compositor tracks native actions and guidance. Include a
        # launch or a read-only observation before the first action too.
        states = {(owner, wid): state for owner, wid, state in rows}
        for g in list(self.grants.values()):
            if g.revoked or g.expires_at <= now:
                continue
            active[g.audit.owner] = {"id": g.id[:8], "state": "idle", "windows": []}
            for wid in g.targets.copy():
                states.setdefault((g.audit.owner, wid), "running")
        ranks = {"idle": -1, "running": 0, "waiting": 1, "paused": 2}
        labels = []
        for (owner, wid), state in sorted(states.items()):
            grant = active.get(owner)
            window = self.niri.windows.get(wid)
            if grant is None or window is None:
                continue
            ws = self.niri.workspaces.get(window["workspace_id"], {})
            space = ws.get("name") or str(ws.get("idx", "?"))
            grant["windows"].append(dict(window_id=wid, app_id=window["app_id"], workspace=space,
                                         workspace_id=window["workspace_id"], state=state,
                                         workspace_name=ws.get("name"), output=ws.get("output")))
            if ranks[state] > ranks[grant["state"]]:
                grant["state"] = state
            if space not in labels:
                labels.append(space)
        state = max((g["state"] for g in active.values()), key=ranks.get, default="idle")
        text = f"{state.capitalize()} · {', '.join(labels) or len(active)}" if active else ""
        return {"text": text, "class": state, "grants": list(active.values())}

    @staticmethod
    def waybar(snapshot):
        # App IDs and workspace names are untrusted Pango markup. Keep the
        # bar compact and put every live target in the hover text.
        def label(value):
            value = " ".join((value or "?").split())[:80]
            return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        grants, state = snapshot["grants"], snapshot["class"]
        count = f"{len(grants)} grant" + ("" if len(grants) == 1 else "s")
        lines = [f"Second Seat · {count}"]
        targets = []
        for grant in grants:
            if not grant["windows"]:
                lines.append(f'{grant["id"]} · Idle')
            for w in grant["windows"]:
                target = f'{label(w["app_id"])} @ {label(w["workspace"])}'
                lines.append(f'{grant["id"]} · {w["state"].capitalize()} · {target}')
                if w["state"] == state and target not in targets:
                    targets.append(target)
        parts = [state.capitalize()]
        if targets:
            parts.append(targets[0] + (f" +{len(targets)-1}" if len(targets) > 1 else ""))
        parts.append(count)
        return {"text": " · ".join(parts) if grants else "", "tooltip": "\n".join(lines), "class": state}

    def watch_status(self, client, waybar):
        # Share one sampler across bars, without tying up input workers.
        with self.status_lock:
            if len(self.status_clients) >= watch.MAX_WATCHERS:
                raise NiriError("busy")
            self.status_clients[client.dup()] = (waybar, None)
            if len(self.status_clients) == 1:
                threading.Thread(target=self.publish_status, daemon=True).start()

    def publish_status(self):
        while True:
            try:
                result = self.status()
            except NiriError as exc:
                result = {"text": "", "class": "locked" if str(exc) == "locked" else "offline", "grants": []}
            messages = {}
            with self.status_lock:
                poll = select.poll()
                for client in self.status_clients:
                    poll.register(client, 0)
                closed = {fd for fd, _ in poll.poll(0)}
                for client, (waybar, previous) in list(self.status_clients.items()):
                    if waybar not in messages:
                        row = self.waybar(result) if waybar else {"ok": True, **result}
                        messages[waybar] = json.dumps(row, separators=(",", ":")).encode() + b"\n"
                    data = messages[waybar]
                    if client.fileno() not in closed:
                        if data == previous:
                            continue
                        try:
                            if client.send(data, socket.MSG_DONTWAIT) == len(data):
                                self.status_clients[client] = (waybar, data)
                                continue
                        except OSError:
                            pass
                    del self.status_clients[client]
                    client.close()
                if not self.status_clients:
                    return
            time.sleep(.1)

    def warm_up(self, server):
        # One data worker and the control leader can serve immediately.
        # Ramp up spare workers only after takeover, avoiding a stampede
        # of runnable threads while the kernel retires the previous pool.
        _native.broker_wait()
        time.sleep(.001)
        with self.pool_lock:
            while self.data_workers < 2:
                threading.Thread(target=self.worker, args=(server,), daemon=True).start()
                self.data_workers += 1
        threading.Thread(target=self.prepare_scope, daemon=True).start()
        time.sleep(.01)
        _native.broker_unlocked()
        self.niri.warm_up()
        # This thread runs only on takeover, never in the waiting standby.
        import tasks
        time.sleep(1)
        try:
            tasks.reap_profiles()
        except OSError:
            pass
        config = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "secondseat", "agent.json")
        if os.path.exists(config):  # the hotkey is in use
            try:
                self.sessions().prepare()
            except (NiriError, OSError):
                pass

    def prepare_scope(self):
        """A new grant names the applications an agent is about to drive, so get those ready."""
        # The standby owns no grants. Keep its font collection and AT-SPI
        # runtime out of memory until it becomes the serving broker.
        time.sleep(.01)
        import a11y
        import semantic
        import tasks
        overlay.prepare_vision()
        # Everything loaded so far stays. Keep collections from scanning it during a request.
        gc.collect()
        gc.freeze()

        # Remember only the AT-SPI address. Warming the local topology
        # reads neither names nor text and never follows embedded clients.
        def mapped(kind, wid, app_id):
            if kind == "window_opened" and time.monotonic() < self.niri.follow_focus_until:
                self.preparations.put(wid)

        self.niri.listeners.add(mapped)
        while True:
            item = self.preparations.get()
            if isinstance(item, (int, tuple)):
                try:
                    retry = isinstance(item, tuple)
                    wid = item[0] if retry else item
                    if semantic.prepare_address(self.niri, wid) is False and not retry:
                        threading.Timer(.05, self.preparations.put, args=((wid,),)).start()
                except (OSError, a11y.dbus.DBusException):
                    pass
                continue
            grant = item
            apps = grant.scope.get("app_ids")
            if grant.error("observe"):
                continue
            try:
                windows = [w["id"] for w in self.niri.list_windows() if apps and w["app_id"] in apps][:4]
                if not windows:
                    a11y.app(None)  # warm the bus ahead of an application launch
                for wid in windows:
                    # Request a fresh frame now instead of waiting for the next background tick.
                    self.niri.frame(wid, wait_ms=0, if_needed=True)
                self.niri.expect_capture(*windows)
                for wid in windows:
                    if grant.error("observe"):
                        break
                    self.niri.check_window(wid)
                    if semantic.prepare(self.niri, wid):
                        self.authorize(grant, "observe", self.niri.windows.get(wid, {}).get("app_id"))
                        self.niri.read_text(wid, prepare=True)
            except (NiriError, OSError, ValueError, a11y.dbus.DBusException):
                pass  # only a head start: whoever uses the window will look again

    def send(self, grant, window_id, events, human_idle_ms=0):
        """The only path to the agent seat. Revocation waits for at most one batch in here."""
        # A pointer grab must never redirect another client's event during a drag.
        if any(isinstance(e, dict) and ("Motion" in e or "Button" in e or "Axis" in e) for e in events):
            with pointer:
                return self._send(grant, window_id, events, human_idle_ms)
        return self._send(grant, window_id, events, human_idle_ms)

    def _send(self, grant, window_id, events, human_idle_ms):
        error = grant.error("act")
        if error:
            raise NiriError(error)
        app_ids = grant.scope.get("app_ids")
        if app_ids is not None and window_id in grant.dialogs:
            # Its app ID can differ, since toolkits only set the application's on its main windows.
            app_ids = [*app_ids, grant.dialogs[window_id]]
        self.niri.input(window_id, events, app_ids, human_idle_ms, grant)

    def dispatch(self, cwd, argv, conn=None):
        if not argv:
            raise ValueError("usage: secondseat doctor|health|ask|stop|debug|status|jump-agent|grant|spawn|windows|capture|stream|record|overlay|point-out|explain|som|confirm|act|a11y|find-text|ocr|wait|watch|audit|run-task|mcp-stdio")
        cmd, rest = argv[0], argv[1:]
        sub = rest.pop(0) if cmd in ("grant", "overlay") and rest else None
        if cmd == "jump-agent":
            if rest:
                raise ValueError("invalid_jump_option")
            return self.niri.jump_agent()
        if cmd == "grant" and sub == "revoke-all":
            if rest:
                raise ValueError("invalid_revoke_option")
            now = time.time()
            active = [g for g in list(self.grants.values()) if not g.revoked and g.expires_at > now]
            # Close admission on all grants before waiting for even one
            # running task or toolkit. The normal drain is idempotent.
            for g in active:
                with g.idle:
                    g.revoked = True
                    g.audit.stop(g._cancel_fd)
            stopped = [self.revoke(g)["tasks_halted"] for g in active]
            return {"revoked": len(active), "tasks_halted": all(stopped),
                    **({} if all(stopped) else {"ok": False, "error": "halt_timeout"})}
        if cmd == "status":
            if len(set(rest)) != len(rest) or set(rest) - {"--watch", "--waybar"}:
                raise ValueError("invalid_status_option")
            waybar = "--waybar" in rest
            if "--watch" in rest:
                return self.watch_status(conn, waybar)
            result = self.status()
            if waybar:
                return self.waybar(result)
            return {**result, "sessions": self.live.status()} if self.live else result
        if cmd == "spawn":
            if "--" not in rest:
                raise NiriError("missing_command")
            sep = rest.index("--")
            rest, command = rest[:sep], rest[sep + 1:]
        if cmd == "debug":
            return self.sessions().debugging(rest)
        text = None
        if cmd == "ask" and rest:
            text, rest = " ".join(rest), []
        flags, i = {}, 0
        while i < len(rest):
            if not rest[i].startswith("--"):
                raise ValueError(f"unexpected argument {rest[i]}")
            if ((cmd == "spawn" and rest[i] == "--foreground") or (cmd == "live-start" and rest[i] == "--open-windows")
                    or (cmd == "live-do" and rest[i] == "--partial") or rest[i] == "--fresh" or (cmd in ("capture", "stream", "record") and rest[i] == "--include-overlay")
                    or (cmd in ("capture", "som") and rest[i] == "--include-image")
                    or (cmd == "capture" and rest[i] == "--frame-hash")
                    or (cmd == "record" and rest[i] == "--stop-on-takeover")
                    or (cmd == "point-out" and rest[i] == "--spotlight")
                    or (cmd == "overlay" and sub == "status" and rest[i] in ("--pause-on-takeover", "--resume"))
                    or (cmd == "overlay" and sub == "cursor" and rest[i] == "--ripple")):
                flags[rest[i][2:]] = True
                i += 1
                continue
            if i + 1 >= len(rest):
                raise ValueError(f"missing value for {rest[i]}")
            flags[rest[i][2:]] = rest[i + 1]
            i += 2
        if cmd == "spawn":
            grant = self.grant(flags["grant"])
            with grant:
                result = {}
                try:
                    result = self.launch(grant, cwd, flags, command)
                    return result
                finally:
                    grant.audit.record("spawn", bool(result), result.get("window_id"), result.get("app_id"))
        if cmd in ("ask", "stop", "live-start", "live-do", "live-end"):
            self.sessions()
            if cmd == "ask":
                return self.live.ask(text)
            if cmd == "stop":
                return self.live.stop()
            if cmd == "live-start":
                return self.live.start(flags["goal"], json.loads(flags["apps"]), flags.get("open-windows", False), conn)
            if cmd == "live-do":
                return self.live.run(flags["session"], json.loads(flags["steps"]), conn, flags.get("partial", False))
            return self.live.end(flags["session"], flags.get("summary"))
        if cmd == "health":
            return {"mode": "agent-seat", "bgseat": True, "capture": "niri-direct",
                    "input": "niri-seat", "daemon_pid": os.getpid()}
        if cmd == "windows":
            self.niri.check_window(None)
            self.niri.expect_look()
            return self.niri.describe_windows()
        if cmd == "audit":
            grant = self.grant(flags["grant"])
            return {"grant_id": grant.id, **grant.audit.snapshot()}
        if cmd in ("overlay", "point-out", "explain"):
            kind = sub if cmd == "overlay" else cmd
            if kind not in overlay.OPTIONS or (cmd == "overlay" and kind in ("point-out", "explain")):
                raise ValueError("unknown_overlay")
            wid = int(flags["window-id"]) if "window-id" in flags else None
            if "grant" not in flags:
                return overlay.command(self.niri, wid, kind, flags, None)
            grant = self.grant(flags["grant"])
            app_id = self.niri.windows.get(wid, {}).get("app_id")
            with grant:
                ok = False
                try:
                    if kind == "clear" and wid is None:
                        if error := grant.error("observe"):
                            raise NiriError(error)
                    else:
                        self.authorize(grant, "observe", app_id)
                    result = overlay.command(self.niri, wid, kind, flags, grant)
                    if error := grant.error("observe"):
                        raise NiriError(error)
                    ok = True
                    return result
                finally:
                    event = "overlay_" + kind if cmd == "overlay" else cmd.replace("-", "_")
                    grant.audit.record(event, ok, wid, app_id)
        if cmd in ("capture", "stream", "record", "a11y", "wait", "find-text", "ocr", "watch", "som", "confirm"):
            target = flags.get("output")
            if "window-id" in flags:
                if target is not None:
                    raise ValueError("conflicting_targets")
                target = int(flags["window-id"])
            elif cmd in ("a11y", "wait", "find-text", "ocr", "som", "confirm") or (cmd == "record" and not target):
                raise ValueError("missing_window")
            if "grant" not in flags:
                return self.observe(cwd, cmd, flags, target, conn=conn)

            # Only attribute observations to the grant the caller actually supplied.
            grant = self.grant(flags["grant"])
            wid = target if type(target) is int else None
            app_id = self.niri.windows.get(wid, {}).get("app_id")
            with grant:
                ok = False
                try:
                    if cmd == "watch" and wid is None:
                        if error := grant.error("observe"):
                            raise NiriError(error)
                        ok = True
                        return self.observe(cwd, cmd, flags, target, grant, conn)
                    self.authorize(grant, "observe", app_id)
                    if wid is not None and wid in self.niri.windows:
                        grant.targets.add(wid)
                    result = self.observe(cwd, cmd, flags, target, grant, conn)
                    if cmd == "record" and not result.get("ok", True):
                        return result  # Include the partial recording and stop reason.
                    self.authorize(grant, "observe", app_id)
                    ok = True
                    return result
                finally:
                    grant.audit.record(cmd, ok, wid, app_id)
        if cmd == "grant" and sub == "create":
            ttl = float(flags["ttl"])
            if not math.isfinite(ttl):
                raise ValueError("invalid_ttl")
            scope = json.loads(flags["scope"])
            if not isinstance(scope, dict) or any(
                    not isinstance(scope[name], list) or not all(isinstance(v, str) for v in scope[name])
                    for name in ("allow", "app_ids", "paths") if name in scope):
                raise ValueError("invalid_scope")
            grant = Grant(scope, ttl)
            now = time.time()
            for old in list(self.grants.values()):
                if old.expires_at <= now:
                    # Keep expired audit chains available without retaining
                    # their compositor connections for the entire grace period.
                    with old.idle:
                        if not old.running and old.audit.stop(old._cancel_fd):
                            old.audit.retire()
                    if old.expires_at < now - 3600:
                        self.grants.pop(old.id, None)
            if (not grant.error("act") or not grant.error("observe")) and scope.get("app_ids") != []:
                self.niri.cover(grant)
            self.grants[grant.id] = grant
            self.preparations.put(grant)
            return {"grant_id": grant.id, "expires_at": grant.expires_at}
        if cmd == "grant" and sub == "revoke":
            return self.revoke(self.grant(flags["id"]))
        if cmd == "act":
            grant = self.grant(flags["grant"])
            action = json.loads(flags["json"])
            wid = action.get("window_id")
            if type(wid) is not int:
                raise NiriError("missing_window")
            app_id = self.niri.windows.get(wid, {}).get("app_id")
            # A second primitive from the same grant may arrive while
            # the compositor is still acknowledging the first. Serialize
            # these bursts without queueing behind a task or another grant.
            single = not action.get("visual") and action.get("type") in ("click", "type", "key", "scroll", "focus")
            with grant:
                ok = False
                try:
                    if not self.writers.claim("window", wid, grant, single):
                        raise NiriError("busy")
                    try:
                        if action.get("visual") is True:
                            ids = [wid]
                            if action["type"] == "drag" and type(action.get("target_window_id")) is int:
                                ids.append(action["target_window_id"])
                            with overlay.gesture(self.niri, ids):
                                result = self.act(grant, action)
                        else:
                            result = self.act(grant, action)
                        ok = True
                        return result
                    finally:
                        self.writers.release("window", wid)
                finally:
                    grant.audit.record("act", ok, wid, app_id)
        if cmd == "run-task":
            with open(os.path.join(cwd, flags["spec"])) as f:
                spec = json.load(f)
            grant = self.grant(flags["grant"])
            import tasks
            with grant:
                result = tasks.Task(self, grant, spec).run()
                wid = spec.get("window_id")
                app_id = self.niri.windows.get(wid, {}).get("app_id") if type(wid) is int else None
                # Linearize completion and its audit entry with revocation.
                # A task may have dropped the GIL to release its last claim
                # after verifying the result in the application.
                with grant.idle:
                    if result["status"] == "done" and (error := grant.error("act")):
                        result.update(status="stopped", reason=error)
                    grant.audit.record("run_task", result["status"] == "done", wid, app_id)
                    return result
        raise ValueError(f"unknown command {cmd}")

    def sessions(self):
        with self.pool_lock:
            if self.live is None:
                import live
                self.live = live.Live(self, SOCKET_DIR)
        return self.live

    def launch(self, grant, cwd, flags, argv, taken=(), ids=None, theirs=None):
        """Register a process session before exec. Never move a mapped window. Those in `taken` are not ours.

        A live session owns the windows that its application opens, whatever app ID they carry. It
        passes the usual ones as `ids`, to recognize a window that a running instance opened.
        """
        import subprocess
        from niri import Connection
        if set(flags) - {"grant", "workspace", "foreground", "wait-window-ms"} or not argv or not argv[0]:
            raise NiriError("invalid_spawn")
        foreground = flags.get("foreground", False)
        workspace = flags.get("workspace", "current" if foreground else "agent")
        timeout = int(flags.get("wait-window-ms", 5000))
        if not 1 <= timeout <= 60000 or not workspace.strip():
            raise NiriError("invalid_spawn")
        if error := grant.error("act"):
            raise NiriError(error)
        if grant.scope.get("app_ids") == []:
            raise NiriError("out_of_scope")

        # No shell interpolation. The child cannot connect to Wayland until
        # Niri has acknowledged its SID. EOF (including broker death) aborts.
        gate = ("import os,sys\n"
                "if os.read(0,1)!=b'1': sys.exit(125)\n"
                "os.dup2(os.open(os.devnull,os.O_RDONLY),0)\n"
                "try: os.execvp(sys.argv[1],sys.argv[1:])\n"
                "except OSError: sys.exit(127)")
        env = os.environ.copy()
        for key in ("XDG_ACTIVATION_TOKEN", "DESKTOP_STARTUP_ID", "WAYLAND_SOCKET"):
            env.pop(key, None)
        proc = subprocess.Popen([sys.executable, "-IS", "-c", gate, *argv], cwd=cwd,
                                start_new_session=True, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        control = Connection(self.niri.control.path)
        before = set(self.niri.windows).union(taken)
        running = {w["pid"] for w in self.niri.list_windows()}
        exited = None
        try:
            deadline = time.monotonic() + timeout / 1000
            with proc.stdin:
                launch = {"pid": proc.pid, "workspace": workspace, "foreground": foreground,
                          "activation_deadline_ms": min(int(grant.expires_at * 1000), int(time.time() * 1000) + timeout),
                          "app_ids": None if ids else grant.scope.get("app_ids"), "hints": ids or []}
                control.request({"AgentLaunch": launch}, grant.cancel_fd)
                with grant.idle:
                    if error := grant.error("act"):
                        raise NiriError(error)
                    proc.stdin.write(b"1")
                    proc.stdin.flush()
            while True:
                if error := grant.error("act"):
                    raise NiriError(error)
                wid = control.request({"AgentLaunchResult": proc.pid}, grant.cancel_fd)["AgentLaunched"]
                if wid is not None and (window := self.niri.windows.get(wid)):
                    if not ids:
                        self.authorize(grant, "act", window["app_id"])
                    grant.targets.add(wid)
                    return {"pid": proc.pid, "window_id": wid, "app_id": window["app_id"],
                            "workspace_id": window["workspace_id"], "workspace": workspace,
                            "foreground": foreground}
                if proc.poll() == 127:
                    raise NiriError("exec_failed")
                if wid is None and (proc.poll() == 0 or ids and deadline - time.monotonic() < timeout / 1000 - 1):
                    # Browsers hand a new window to the instance that is already
                    # running. It has another session ID, so Niri cannot place it.
                    # LibreOffice stays until the document is open.
                    allowed = ids or grant.scope.get("app_ids")
                    opened = [w for w in self.niri.list_windows() if w["id"] not in before
                              and (proc.poll() == 0 or w["pid"] in running)  # otherwise its own is still to come
                              and not (theirs and theirs(w))
                              and (allowed is None or w["app_id"] in allowed or ids and runs(w["pid"], ids))]
                    exited = exited or proc.poll() == 0 and time.monotonic()
                    if not opened and exited and time.monotonic() - exited > 3:
                        raise NiriError("no_new_window")
                    if len(opened) == 1:
                        wid, window = opened[0]["id"], opened[0]
                        if not foreground:
                            if workspace != "current":
                                self.ensure_workspace(control, workspace, window)
                            control.request({"Action": {"MoveWindowToWorkspace": {
                                "window_id": wid, "focus": False, "reference": {"Name": workspace}}}})
                        grant.targets.add(wid)
                        return {"pid": window["pid"], "window_id": wid, "app_id": window["app_id"],
                                "workspace_id": self.niri.windows[wid]["workspace_id"], "workspace": workspace,
                                "foreground": foreground, "existing": True}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NiriError("window_timeout")
                grant.wait(min(.012, remaining))
        finally:
            control.close()
            if proc.poll() is None:
                threading.Thread(target=proc.wait, daemon=True).start()

    def ensure_workspace(self, control, name, window):
        """As the compositor does for a program that it starts itself: the last workspace, which is empty, gets the name."""
        spaces = control.request("Workspaces")["Workspaces"]
        output = next((w["output"] for w in spaces if w["id"] == window["workspace_id"]), None)
        if not any((w["name"] or "").casefold() == name.casefold() for w in spaces):
            empty = [w for w in spaces if w["output"] == output and w["active_window_id"] is None and not w["name"] and not w["is_active"]]
            if empty:
                control.request({"Action": {"SetWorkspaceName": {
                    "name": name, "workspace": {"Id": max(empty, key=lambda w: w["idx"])["id"]}}}})

    def observe(self, cwd, cmd, flags, target, grant=None, conn=None):
        if flags.get("include-image") and cmd in ("capture", "som"):
            # Encode the very same capture as the metadata. Never open a
            # caller-controlled output path for reading (including on a diff
            # that did not produce a new file).
            options = flags.copy()
            del options["include-image"]
            limit = None
            if "max-width" in options:
                limit = int(options.pop("max-width"))
                if not 1 <= limit <= 600000:
                    raise ValueError("invalid_max_width")
            out = options.get("out")
            with os.fdopen(os.memfd_create("secondseat-image"), "rb") as png:
                options["out"] = f"/proc/self/fd/{png.fileno()}"
                meta = self.observe(cwd, cmd, options, target, grant, conn)
                if meta["path"] is None:
                    return dict(meta, image_bytes=0)
                data = png.read()
            if grant and (error := grant.error("observe")):
                raise NiriError(error)
            meta["path"] = os.path.join(cwd, out) if out else None
            if out:
                with open(meta["path"], "wb") as file:
                    file.write(data)
            return InlineImage.from_png(meta, data, limit)
        if cmd in ("som", "confirm"):
            import grounding
            if cmd == "som":
                return grounding.som(self.niri, target, flags, grant, cwd)
            return grounding.confirm(self.niri, target, flags, grant, conn)
        if cmd == "record":
            import record
            return record.run(self.niri, target, cwd, flags, grant, conn)
        if cmd == "watch":
            if isinstance(target, str) or (target is not None and target not in self.niri.windows):
                raise NiriError("unsupported_target" if isinstance(target, str) else "stale_window")
            watch.start(self.niri, conn, target, grant)
            return None  # the watcher does all the talking
        if cmd in ("find-text", "ocr"):
            return self.read_text(cmd, target, flags.get("text"), grant is None)
        if cmd == "a11y":
            import semantic
            elements = semantic.observe(self.niri, target)
            return {"window_id": target, "elements": elements, "snapshot_age_ms": 0}
        if cmd == "wait":
            return self.niri.wait(target, flags["mode"], int(flags.get("stable-ms", 150)),
                                  int(flags.get("timeout-ms", 3000)), grant)
        if cmd == "capture":
            if "since-hash" in flags or "frame-hash" in flags:
                import diff
                return diff.capture(self.niri, target, os.path.join(cwd, flags["out"]),
                                    flags.get("include-overlay", False), flags.get("since-hash"))
            return self.capture(os.path.join(cwd, flags["out"]), target, flags.get("include-overlay", False))
        return self.stream(os.path.join(cwd, flags["out-dir"]), int(flags["frames"]), target, grant,
                           flags.get("include-overlay", False))

    def read_text(self, cmd, wid, needle, cache):
        """Text and where it is, in the window's logical coordinates."""
        if wid not in self.niri.windows:
            raise NiriError("stale_window")
        if cmd == "find-text" and not (needle and needle.strip()):
            raise ValueError("missing text")
        import ocr
        lines, scale, frame, version = self.niri.read_text(wid, watch=cache)
        if wid not in self.niri.windows:
            raise NiriError("stale_window")

        def bounds(box):
            x0, y0, x1, y1 = box
            return [round(v * scale, 1) for v in (x0, y0, x1 - x0, y1 - y0)]

        if cmd == "ocr":
            result = {"window_id": wid, "blocks": [
                {"text": text, "bounds": bounds(ocr.bounds(boxes)), "confidence": round(sum(scores) / len(scores), 3)}
                for text, boxes, scores in lines]}
        else:
            result = {"window_id": wid, "matches": [
                {"text": text, "bounds": bounds(box), "confidence": round(score, 3),
                 "center": [round((box[0] + box[2]) / 2 * scale, 1), round((box[1] + box[3]) / 2 * scale, 1)]}
                for text, box, score in ocr.search(lines, needle)]}
        if cache:
            answer = json.dumps({"ok": True, **result}).encode() + b"\n"
            frame.cache_text(wid, version, needle if cmd == "find-text" else "", answer)
        return result

    @staticmethod
    def authorize(grant, need, app_id):
        if error := grant.error(need):
            raise NiriError(error)
        allowed = grant.scope.get("app_ids")
        if allowed is not None and (app_id is None or app_id not in allowed):
            raise NiriError("out_of_scope")

    def grant(self, grant_id):
        if grant_id not in self.grants:
            raise NiriError("unknown_grant")
        return self.grants[grant_id]

    def capture(self, path, target, include_overlay=False):
        t0 = time.monotonic()
        width, height = self.niri.capture_png(path, target, watch=True, include_overlay=include_overlay)
        return {"path": path, "width": width, "height": height,
                "capture_ms": round((time.monotonic() - t0) * 1000, 2),
                "window_id": target if isinstance(target, int) else None,
                "output": target if isinstance(target, str) else None}

    def stream(self, directory, frames, wid, grant, include_overlay=False):
        if not 1 <= frames <= 10000:
            raise ValueError("invalid_frame_count")
        os.makedirs(directory, exist_ok=True)
        durations = []
        start = prev = time.monotonic()
        for i in range(frames):
            if grant is not None and (error := grant.error("observe")):
                raise NiriError(error)
            path = os.path.join(directory, f"frame_{i:03d}.png")
            self.niri.capture_png(path, wid, next_frame=i > 0, include_overlay=include_overlay)
            now = time.monotonic()
            durations.append((now - prev) * 1000)
            prev = now
        elapsed = prev - start
        return {"frames": frames, "elapsed_ms": round(elapsed * 1000, 2), "fps": round(frames / elapsed, 2),
                "p95_frame_ms": round(sorted(durations)[math.ceil(frames * .95) - 1], 2)}

    def revoke(self, grant, physical=False):
        """Returns only once nothing can act under this grant any more."""
        t0 = time.monotonic()
        with grant.idle:
            grant.revoked = True
            halted = grant.audit.stop(grant._cancel_fd)
            for task in grant.parked.values():
                task.release_claims()
            # Unrelated grants can continue. Live input batches and drags (including
            # button cleanup) never park, so they must exit before we acknowledge.
            if grant.running != len(grant.parked):
                idle = grant.idle.wait_for(lambda: grant.running == len(grant.parked), 5)
            else:
                idle = True
        # Actions that the native ingress is sending have to end as well.
        halted = (halted or grant.audit.drain()) and idle
        if halted:
            grant.audit.retire()
        if not physical and grant.audit.has_overlays():
            overlay.revoke(self.niri, grant)
        result = {"revoked": True, "tasks_halted": halted, "halt_ms": round((time.monotonic() - t0) * 1000, 3)}
        watch.revoked(grant, result["halt_ms"])
        grant.audit.record("revoke", halted)
        if not halted:
            result.update(ok=False, error="halt_timeout")
        return result

    def act(self, grant, a):
        t0 = time.monotonic()
        self.niri.delivery.path = None
        kind, wid = a["type"], a.get("window_id")
        visual = a.get("visual", False)
        if type(visual) is not bool:
            raise ValueError("invalid_visual")
        if visual and kind in ("key", "type", "focus"):
            # Keyboard actions have no pointer destination.
            overlay.send(self.niri, wid, {"Presence": {}}, 1600, grant, "act")
        if kind in ("click_mark", "click_element", "set_value", "move"):
            self.authorize(grant, "act", self.niri.windows.get(wid, {}).get("app_id"))
            self.niri.check_window(wid, grant)
        if kind == "click_mark":
            import grounding
            grounding.click_mark(self, grant, wid, a)
        elif kind in ("click_element", "set_value"):
            import semantic
            semantic.act(self, grant, wid, a)
        elif kind == "focus":
            if a.get("background"):
                raise NiriError("background_focus")
            self.send(grant, wid, ["Focus"])
            self.niri.expect_capture(wid)
        elif kind == "click":
            count = a.get("count", 1)
            if type(count) is not int or count not in (1, 2):
                raise ValueError("invalid_click_count")
            events = keys.click_events(a["x"], a["y"], a.get("button", "left"), count)
            if visual:
                overlay.animate(self.niri, grant, wid, a, a["x"], a["y"], ripple=True)
            self.send(grant, wid, events)
        elif kind == "move":
            if error := grant.error("act"):
                raise NiriError(error)
            allowed = grant.scope.get("app_ids")
            window = self.niri.windows.get(wid)
            if window is None:
                raise NiriError("stale_window")
            if allowed is not None and window["app_id"] not in allowed:
                raise NiriError("out_of_scope")
            if visual:
                overlay.animate(self.niri, grant, wid, a, a["x"], a["y"])
            # Drain a redraw already queued by the previous action. Otherwise
            # it can satisfy the hover wait before GTK dispatches the motion.
            self.niri.frame(wid, grant.cancel_fd, if_needed=True)
            self.send(grant, wid, [keys.motion(a["x"], a["y"])])
            # Avoid GTK coalescing a hover with the following click or drag.
            self.niri.frame(wid, grant.cancel_fd)
        elif kind == "drag":
            dst = a.get("target_window_id", wid)
            if type(dst) is not int or not 0 < dst < 2**64:
                raise ValueError("invalid_target_window")
            self.drag(grant, wid, a["x1"], a["y1"], a["x2"], a["y2"], a.get("steps", 6),
                      a if visual else None, dst)
        elif kind == "scroll":
            if visual:
                overlay.animate(self.niri, grant, wid, a, a["x"], a["y"])
            self.send(grant, wid, [keys.motion(a["x"], a["y"]), {
                "Axis": {"dx": float(a.get("dx", 0)), "dy": float(a.get("dy", 0))}}])
        elif kind == "type":
            self.send(grant, wid, keys.text_events(a["text"]))
        elif kind == "key":
            events = keys.combo_events(a["combo"])
            # XWayland must install its X11 CLIPBOARD owner asynchronously
            # after keyboard enter, before xterm gets Ctrl+Shift+V.
            if (len(events) == 6 and events[2] == keys.key(keys.CHARS["v"][0], True)
                    and {e["Key"]["code"] for e in events[:2]} == {keys.SHIFT, keys.MODS["ctrl"]}):
                self.send(grant, wid, ["PreparePaste"])
                # Give the bridge two display frames on a busy desktop.
                # This wait is cancellable and the chord rechecks the grant.
                grant.wait(.04)
            self.send(grant, wid, events)
        else:
            raise ValueError(f"unknown action {kind}")
        reply = {"dispatch_ms": round((time.monotonic() - t0) * 1000, 2), "error": None}
        if self.niri.delivery.path:
            reply["delivery"] = self.niri.delivery.path
        return reply

    def drag(self, grant, wid, x1, y1, x2, y2, steps=6, visual=None, dst=None):
        if type(steps) is not int or not 1 <= steps <= 512:
            raise ValueError("invalid_drag_steps")
        x1, y1, x2, y2 = map(float, (x1, y1, x2, y2))
        if not all(map(math.isfinite, (x1, y1, x2, y2))):
            raise ValueError("invalid_coordinates")
        if dst is not None and dst != wid:
            return self.cross_drag(grant, wid, dst, [x1, y1], [x2, y2], steps, visual)
        if not visual:
            with pointer:
                return self._drag(grant, wid, x1, y1, x2, y2, steps)
        total = overlay.duration(visual.get("animate_ms", 180))
        approach, label = total // 3, visual.get("label")
        ms = total - approach
        with overlay.motion_guard(self.niri, grant, total) as wait:
            start = overlay.cursor([x1, y1], approach, label)
            overlay.send(self.niri, wid, start, approach + 1600, grant, "act")
            wait(approach / 1000)
            with pointer:
                wait(0)
                mark = overlay.cursor([x2, y2], ms, label, ripple=True, trail=True)
                overlay.send(self.niri, wid, mark, ms + 1600, grant, "act")
                self._drag(grant, wid, x1, y1, x2, y2, steps, ms, wait)

    def cross_drag(self, grant, src, dst, start, end, steps, visual):
        # Claims are nonblocking, so opposing drags cannot deadlock.
        windows = []
        for wid, at in ((src, start), (dst, end)):
            window = self.niri.windows.get(wid)
            if window is None:
                raise NiriError("stale_window")
            self.authorize(grant, "act", window["app_id"])
            if not all(0 <= v < size for v, size in zip(at, window["layout"]["window_size"])):
                raise NiriError("outside_window")
            self.niri.check_window(wid, grant)
            windows.append(window)
        if not self.writers.claim("window", dst, grant):
            raise NiriError("busy")
        ok = False
        try:
            exit_at, entry = self.niri.drag_edges(*windows, start, end)
            total = overlay.duration(visual.get("animate_ms", 360)) if visual else 0
            ms = total // 3
            label = visual.get("label") if visual else None
            left = keys.BUTTONS["left"]
            peer = {"DragPeer": src}
            with overlay.motion_guard(self.niri, grant, max(1, total)) as wait, pointer:
                if visual:
                    overlay.send(self.niri, src, overlay.cursor(start, ms, label), ms + 100, grant, "act")
                    wait(ms / 1000)

                def leg(wid, a, b, count):
                    if visual:
                        mark = overlay.cursor(b, ms, label, ripple=wid == dst, trail=True)
                        mark["Cursor"]["from"] = a
                        overlay.send(self.niri, wid, mark, ms + (1600 if wid == dst else 1), grant, "act")
                    t0 = time.monotonic()
                    for i in range(1, count + 1):
                        f = i / count
                        wait(t0 + max(.012, ms / 1000) * f - time.monotonic())
                        f = f * f * (3 - 2 * f)
                        move = keys.motion(*(x + (y - x) * f for x, y in zip(a, b)))
                        self.send(grant, wid, [peer, move] if wid == dst else [move])

                self.send(grant, src, [{"DragPeer": dst}, keys.motion(*start), keys.button(left, True)])
                try:
                    wait(.005)
                    leg(src, start, exit_at, max(2, steps // 2))
                    # The source responds to motion asynchronously. Never
                    # deliver target coordinates to a plain implicit grab.
                    deadline = time.monotonic() + .25
                    while True:
                        try:
                            self.send(grant, dst, [peer, keys.motion(*entry)])
                            break
                        except NiriError as exc:
                            if str(exc) != "drag_not_started" or time.monotonic() >= deadline:
                                raise
                            wait(.004)
                    leg(dst, entry, end, max(2, steps - steps // 2))
                    # Let the target reply with accept/set_actions before drop.
                    wait(.025)
                    self.send(grant, dst, [peer, keys.button(left, False)])
                    ok = True
                finally:
                    if not ok:
                        self.niri.leave(grant)
        finally:
            self.writers.release("window", dst)
            grant.audit.record("drag_target", ok, dst, windows[1]["app_id"])

    def _drag(self, grant, wid, x1, y1, x2, y2, steps, ms=0, wait=None):
        left = keys.BUTTONS["left"]
        self.send(grant, wid, [keys.motion(x1, y1), keys.button(left, True)])
        try:
            # Paced so that toolkits see a gesture rather than a teleport.
            start = time.monotonic()
            for i in range(1, steps + 1):
                f = i / steps
                if ms:
                    wait(start + ms * f / 1000 - time.monotonic())
                    f = f * f * (3 - 2 * f)
                else:
                    grant.wait(0.0008 if steps <= 12 else 0.0015)
                self.send(grant, wid, [keys.motion(x1 + (x2 - x1) * f, y1 + (y2 - y1) * f)])
            self.send(grant, wid, [keys.button(left, False)])
        except NiriError:
            # Revoked, or the window is gone: never leave the button held down.
            self.niri.leave(grant)
            raise

    def worker(self, server, control=False, leader=False, temporary=False):
        health = json.dumps({"ok": True, **self.dispatch("/", ["health"])}).encode() + b"\n"
        # Reserve a maximum Linux argv plus cwd without faulting that
        # many pages for every idle worker.
        buf = mmap.mmap(-1, 2 * 1024 * 1024 + 16384)
        addr = ctypes.addressof(ctypes.c_char.from_buffer(buf))
        fd = ctypes.c_int()
        while True:
            n = _native.broker_next(server.fileno(), addr, len(buf), fd, health, leader, temporary)
            if n == -2:
                # A burst of streams or long confirmations should not leave
                # every spare worker and its buffers behind until restart.
                with self.pool_lock:
                    if self.data_workers > max(2, len(self.niri.running) + 1):
                        self.data_workers -= 1
                        return
                continue
            if n < 0:
                # Avoid a tight loop on exhaustion of file descriptors.
                time.sleep(.05)
                continue
            if n == 0:  # answered already
                if fd.value < 0:
                    self.niri.expect_look()
                else:
                    self.niri.captured(fd.value)
                self.niri.start_watches()
                continue
            self.niri.running.add(threading.get_ident())
            if not control and len(self.niri.running) >= self.data_workers:
                with self.pool_lock:
                    if len(self.niri.running) >= self.data_workers and self.data_workers < 16:
                        threading.Thread(target=self.worker, args=(server,), kwargs={"temporary": True},
                                         daemon=True).start()
                        self.data_workers += 1
            with socket.socket(fileno=fd.value) as conn:
                self.serve_client(conn, buf[:n], control)
                if conn.fileno() >= 0:
                    _native.broker_done(conn.detach())
            self.niri.running.discard(threading.get_ident())
            self.niri.start_watches()

    def serve_client(self, conn, data, control):
        try:
            cwd, *argv = data.decode().split("\0")[:-1]
            if control and argv[:1] not in (["grant"], ["health"]):
                raise ValueError("invalid_control_request")
            result = self.dispatch(cwd, argv, conn)
            if result is None:
                conn.close()  # a watcher has its own descriptor
                return
            bare = argv[:1] == ["status"] and "--waybar" in argv
            reply = result if bare or isinstance(result, InlineImage) else {"ok": True, **result}
        except KeyError as e:
            reply = {"ok": False, "error": f"missing {e.args[0]}"}
        except Exception as e:  # any failure must still produce the JSON the CLI promises
            reply = {"ok": False, "error": str(e) or type(e).__name__}
        try:
            if isinstance(reply, InlineImage):
                reply.send(conn)
            else:
                conn.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            conn.close()

    def serve(self, server, control):
        """Waits for its turn, then serves until the process ends."""
        if _native.broker_pool(server.fileno(), control.fileno()):
            raise OSError("cannot create broker worker pool")
        # Grant revocation must still be schedulable when every ordinary
        # worker is serving a long stream or waiting for an application.
        threading.Thread(target=self.worker, args=(server,), daemon=True).start()
        threading.Thread(target=self.warm_up, args=(server,), daemon=True).start()
        self.worker(control, True, leader=True)


def listen(name):
    if not os.path.isabs(SOCKET_DIR):
        raise ValueError("Set XDG_RUNTIME_DIR to an absolute user runtime directory")
    path = os.path.join(SOCKET_DIR, name)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.setblocking(False)
    server.listen(64)
    return server


class Supervisor:
    """Owns the listening sockets and nothing else. Stays single-threaded, so that it can fork."""

    def __init__(self):
        mask = os.umask(0o007)
        try:
            self.sockets = listen("broker.sock"), listen("control.sock")
            # Preserve the path used by earlier CLI and MCP installations.
            legacy = os.path.join(SOCKET_DIR, "secondseat.sock")
            try:
                os.unlink(legacy)
            except FileNotFoundError:
                pass
            os.symlink("broker.sock", legacy)
        finally:
            os.umask(mask)
        if _native.broker_init():
            raise OSError("cannot create the serving lock")
        self.brokers = set()  # pids
        self.crashes = []  # when each of the last ten ended

    def spawn(self):
        supervisor = os.getpid()
        pid = os.fork()
        if pid == 0:
            try:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                _native.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG: never outlive the supervisor
                if os.getppid() == supervisor:
                    load()
                    Daemon().serve(*self.sockets)
            finally:
                os._exit(1)
        self.brokers.add(pid)

    def stop(self):
        """Ends every broker before the supervisor, so that nothing is left when the service stops."""
        for pid in self.brokers:
            os.kill(pid, signal.SIGKILL)
        for pid in self.brokers:
            os.waitpid(pid, 0)

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            self.supervise()
        finally:
            self.stop()

    def supervise(self):
        while True:
            while len(self.brokers) < 2:
                self.spawn()
            pid, status = os.wait()
            self.brokers.discard(pid)
            now = time.monotonic()
            self.crashes = [*self.crashes[-9:], now]
            # A broker exits by itself when the compositor went away. Leave that to systemd,
            # and also brokers that keep crashing.
            if os.WIFEXITED(status) or (len(self.crashes) == 10 and now - self.crashes[0] < 10):
                sys.exit(1)
            # Let the new owner drain queued requests before we fork and
            # import another Python runtime on a CPU-constrained machine.
            time.sleep(.01)


def main():
    sys.setswitchinterval(0.001)
    Supervisor().run()


if __name__ == "__main__":
    main()
