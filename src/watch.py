"""One commit subscription and damage check per watched target."""
import ctypes
import json
import os
import select
import socket
import threading
import time

from niri import NiriError, _png

MAX_WATCHERS = 16
_png.watch_send.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
                            ctypes.c_char_p, ctypes.c_size_t]
_png.watch_send.restype = ctypes.c_uint32
_watchers = set()
_groups = {}
_lock = threading.Lock()  # protects membership and all nonblocking sends, never held over capture


class Watcher:
    def __init__(self, group, conn, grant):
        self.group, self.conn, self.grant = group, conn, grant
        self.allowed = None if grant is None else grant.scope.get("app_ids")

    def visible(self, app_id):
        return self.allowed is None or app_id in self.allowed

    def close(self):
        _watchers.discard(self)
        self.group.clients.discard(self)
        self.group.poll.unregister(self.conn)
        self.conn.close()


def send(clients, kind, guard=None, last=False, **fields):
    """Call under _lock. Terminal events may span multiple groups."""
    if not clients:
        return
    line = json.dumps({"ok": True, "kind": kind, "t_ms": round(time.time() * 1000, 3), **fields})
    deliver(clients, line, guard, last)


def deliver(clients, line, guard, last):
    data = line.encode() + b"\n"
    clients = list(clients)
    fds = (ctypes.c_int * len(clients))(*(w.conn.fileno() for w in clients))
    failed = _png.watch_send(-1 if guard is None else guard.fileno(), fds, len(fds), data, len(data))
    for i, w in enumerate(clients):
        if last or failed & (1 << i):
            w.close()


class Group:
    """One epoll loop per target. Each socket is still independently scoped."""

    def __init__(self, niri, target):
        self.niri, self.target = niri, target
        self.clients = set()
        self.focused = target is not None and niri.focused == target
        self.ready = self.locked = False
        self.guard = self.human = None
        self.poll = select.epoll()

    def active(self):
        for w in list(self.clients):
            if w.grant is not None:
                error = w.grant.error("observe")
                if error == "revoked":
                    # The revoker sends the terminal event after every input
                    # has drained. Exclude this watcher from interim updates.
                    continue
                if error:
                    send([w], "grant_expired", last=True, grant_id=w.grant.id)
                elif (window := self.niri.windows.get(self.target)) and not w.visible(window["app_id"]):
                    deliver([w], json.dumps({"ok": False, "error": "out_of_scope"}), None, True)
        return [w for w in self.clients if w.grant is None or not w.grant.revoked]

    def announce(self, watcher):
        fields = {} if watcher.grant is None else {"grant_id": watcher.grant.id}
        send([watcher], "ready", self.guard, window_id=self.target, **fields)

    def changed(self, kind, wid, app_id):
        with _lock:
            clients = self.active()
            if not self.ready or self.locked or not clients:
                return
            if kind == "workspace_focused":
                return  # for live.py
            if kind == "focus_changed":
                if self.target is None:
                    for w in clients:
                        send([w], kind, self.guard, window_id=wid if w.visible(app_id) else None)
                elif (wid == self.target) != self.focused:
                    self.focused = not self.focused
                    send(clients, kind, self.guard, window_id=self.target, is_focused=self.focused)
            elif self.target in (None, wid):
                send([w for w in clients if w.visible(app_id)], kind, self.guard, window_id=wid,
                     app_id=app_id, last=self.target is not None and kind == "window_closed")

    def connect(self, request):
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(2)
        sock.connect(self.niri.control.path)
        sock.sendall(request)
        return sock

    def unlock(self):
        guard = self.connect(b'"AgentWatchUnlock"\n')
        # Stream sockets can split even a small reply. A partial reply
        # left in the socket would look like an immediate lock event.
        with guard.makefile("rb") as response:
            if response.readline(4096) != b'{"Ok":"Handled"}\n':
                guard.close()
                return False
        # A separate subscription keeps physical input independent of commits
        # and leaves the synchronous lock guard readable only on lock.
        human = self.connect(b'"AgentWatchHuman"\n')
        with human.makefile("rb", buffering=0) as response:
            if response.readline(4096) != b'{"Ok":"Handled"}\n':
                human.close()
                guard.close()
                return False
        self.human = human
        self.pending = b""
        self.poll.register(human, select.EPOLLIN)
        self.poll.register(guard, select.EPOLLIN)
        self.guard = guard
        return True

    def activity(self):
        chunk = self.human.recv(4096)
        if not chunk:
            raise NiriError("compositor_disconnected")
        *lines, self.pending = (self.pending + chunk).split(b"\n")
        for line in lines:
            wid, device = json.loads(line)
            if self.target not in (None, wid):
                continue
            with _lock:
                window = self.niri.windows.get(wid)
                if window:
                    fields = {"reason": "user_paused"} if device == "pause" else {}
                    send([w for w in self.active() if w.visible(window["app_id"])],
                         "human_takeover", self.guard, window_id=wid, device=device, **fields)

    def run(self):
        commits = None
        try:
            if not self.unlock():
                raise NiriError("locked")
            request = json.dumps({"AgentFrame": {"id": self.target, "passive": True, "wait_ms": 250}}).encode() + b"\n"
            commits = self.connect(request)
            self.poll.register(commits, select.EPOLLIN)
            mark, _ = self.niri.damage(self.target, None)
            with _lock:
                if select.select([self.guard], [], [], 0)[0]:
                    raise NiriError("locked")
                self.niri.listeners.add(self.changed)
                for w in self.active():
                    self.announce(w)
                self.ready = True
            while self.clients:
                events = dict(self.poll.poll(.25))
                with _lock:
                    # Half-close of the sending side is normal CLI framing.
                    for w in list(self.active()):
                        if w.conn.fileno() in events:
                            # A new subscriber may have reused a closed fd
                            # while epoll was returning the previous hangup.
                            check = select.poll()
                            check.register(w.conn, 0)
                            if check.poll(0):
                                w.close()
                    if not self.clients:
                        break
                    if self.guard.fileno() in events:
                        self.locked = True
                        send(self.clients, "session_locked")
                        self.guard.close()
                        self.human.close()
                if not self.locked and self.human.fileno() in events:
                    self.activity()
                if self.locked:
                    while self.clients and not self.unlock():
                        time.sleep(.1)
                        with _lock:
                            self.active()
                    with _lock:
                        self.locked = False
                        send(self.clients, "session_unlocked", self.guard)
                if commits.fileno() in events and self.clients:
                    # One outstanding request. Rearm before capture so a
                    # concurrent commit either appears in it or wakes us again.
                    reply = b""
                    while not reply.endswith(b"\n"):
                        chunk = commits.recv(4096)
                        if not chunk or len(reply) > 4096:
                            raise NiriError("compositor_disconnected")
                        reply += chunk
                    commits.sendall(request)
                    try:
                        mark, damaged = self.niri.damage(self.target, mark)
                    except NiriError as e:
                        if str(e) != "locked":
                            raise
                        continue
                    if damaged:
                        with _lock:
                            send([w for w in self.active() if self.target is not None or w.allowed is None],
                                 "frame_damaged", self.guard, window_id=self.target, width=mark[2], height=mark[3])
        except (NiriError, OSError) as e:
            with _lock:
                if self.target is not None and str(e) == "stale_window":
                    send(self.clients, "window_closed", self.guard, window_id=self.target, last=True)
                elif self.clients:
                    deliver(self.clients, json.dumps({"ok": False, "error": str(e)}), None, True)
        finally:
            with _lock:
                self.niri.listeners.discard(self.changed)
                if _groups.get(self.target) is self:
                    del _groups[self.target]
                for w in list(self.clients):
                    w.close()
                self.poll.close()
                for sock in (self.guard, self.human, commits):
                    if sock is not None:
                        sock.close()


def start(niri, conn, target, grant):
    with _lock:
        if grant is not None and (error := grant.error("observe")):
            raise NiriError(error)
        if len(_watchers) >= MAX_WATCHERS:
            raise NiriError("busy")
        group = _groups.get(target)
        new = group is None or not group.clients
        if new:
            group = Group(niri, target)
            _groups[target] = group
        if group.locked or (group.ready and select.select([group.guard], [], [], 0)[0]):
            raise NiriError("locked")
        sock = socket.socket(fileno=os.dup(conn.fileno()))
        watcher = Watcher(group, sock, grant)
        group.poll.register(sock, 0)
        _watchers.add(watcher)
        group.clients.add(watcher)
        if new:
            threading.Thread(target=group.run, daemon=True).start()
        elif group.ready:
            group.announce(watcher)


def revoked(grant, halt_ms):
    with _lock:
        send([w for w in _watchers if w.grant is grant], "grant_revoked", last=True, grant_id=grant.id, halt_ms=halt_ms)
