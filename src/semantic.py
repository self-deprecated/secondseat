"""Read-only AT-SPI grounding. All writes still go through the scoped Niri seat."""
import ctypes
from concurrent.futures import Future
import json
import select
import threading
import time

from dbus.mainloop.glib import DBusGMainLoop

import a11y
from atspi import STATES
import keys
from niri import Connection, NiriError, _png

ALIASES = {"entry": "text", "textbox": "text", "push button": "button",
           "checkbox": "check box", "radio": "radio button"}
CONTROLS = {"button", "toggle button", "text", "combo box", "check box", "radio button",
            "menu item", "check menu item", "radio menu item", "menu", "link", "page tab",
            "spin button", "slider", "list item", "tree item", "table cell", "switch", "password text"}
STATE_NAMES = [(1 << i, name) for i, name in enumerate(STATES)]
_glib = ctypes.CDLL("libglib-2.0.so.0")
_glib.g_main_context_iteration.argtypes = [ctypes.c_void_p, ctypes.c_int]


_png.tree_withdraw.restype = ctypes.c_uint64
_png.tree_publish.restype = None
_png.tree_publish.argtypes = [ctypes.c_uint64, ctypes.c_int64, ctypes.c_double,
                              ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]


def canonical(role):
    return ALIASES.get(role, role)


def inside(box, viewport):
    x, y, w, h = box
    u, v, width, height = viewport
    return w > 0 and h > 0 and x >= u and y >= v and x+w <= u+width and y+h <= v+height


def logical_boxes(window, nodes, boxes):
    """Align the web content and browser chrome in window-local logical pixels."""
    if not nodes:
        return
    root = nodes[0][1]
    docs = [node for role, node in nodes if role == "document web"]
    if not docs:
        return
    embedded = [doc for doc in docs if doc[0] != root[0]]
    if embedded:
        webkit_boxes(nodes, embedded, boxes)
        return
    if (a11y.attributes([root])[0] or {}).get("class") not in ("BrowserRootView", "RootView"):  # Chromium, Electron
        return

    # Chromium Views uses DIP, Blink uses device pixels. Anchor the union of
    # adjacent panels (not each pane) to the visible XDG geometry. The outer
    # document owns its nested frames, which already include frame offsets.
    width, height = window["layout"]["window_size"]
    panes, web = [], set()
    for doc in docs:
        if doc in web:
            continue
        panel = a11y.parent(doc)
        if not panel:
            continue
        (dx, dy, dw, dh), (x, y, w, h) = a11y.boxes([doc, panel])
        if w <= 0 or h <= 0 or h > height or dw <= 0:
            continue
        scale = round(120 * dw / w) / 120
        if scale <= 0 or abs(dh - scale * h) > 2:
            continue
        members = {node for _, node in a11y.tree(doc, skip=())}
        web.update(members)
        panes.append((members, x, y, w, h, dx, dy, scale))
    if not panes:
        return
    left = min(p[1] for p in panes)
    right = max(p[1]+p[3] for p in panes)
    top = max(p[2]+p[4] for p in panes) - height
    if abs(right - left - width) > 1:
        # A partial panel without a known origin cannot be mapped safely.
        for node in web:
            boxes.pop(node, None)
        return
    for node in boxes.keys() - web:
        bx, by, bw, bh = boxes[node]
        boxes[node] = [bx - left, by - top, bw, bh]
    for members, x, y, w, h, dx, dy, scale in panes:
        for node in members & boxes.keys():
            bx, by, bw, bh = boxes[node]
            box = ((bx - dx) / scale, (by - dy) / scale, bw / scale, bh / scale)
            if not inside(box, (0, 0, w, h)):
                del boxes[node]
                continue
            boxes[node] = [round(v, 2) for v in (box[0] + x - left, box[1] + y - top, *box[2:])]


def shadow(window, root):
    """Where the visible window begins for a toolkit that counts from the edge of the shadow it draws around it."""
    x, y, width, height = a11y.extents(root)
    w, h = window["layout"]["window_size"]
    if x == y == 0 and 8 < width - w < 140 and 8 < height - h < 140:
        # GTK 3, where the window floats. What fills it from side to side begins at its corner.
        inner = [b for b in a11y.boxes(a11y._each([root], "Accessible", "GetChildren")[0] or []) if abs(b[2] - w) <= 2]
        return (inner[0][0], min(b[1] for b in inner)) if inner else (0, 0)
    if x == y == 0 and 0 <= w - width <= 16 and 16 < h - height < 80:
        # Qt with a title bar of its own, which it does not count, and an edge on the other sides.
        edge = (w - width) / 2
        return -edge, -(h - height - edge)
    # Firefox. A window of it without tabs also has a title bar that is not part of these extents.
    if abs(height - h) > 2:
        y += height - h
    return (x, y) if 0 <= x < 80 and 0 <= y < 80 and abs(width - w) <= 2 and 0 <= h - height + 2 < 80 else (0, 0)


def webkit_boxes(nodes, docs, boxes):
    """WebKit already applied every scroll offset, including iframe scroll.
    Intersect with the enclosing frame panels before adding the GTK host
    origin once. The AT-SPI scroll pane itself can be in document coordinates.
    """
    buses = {doc[0] for doc in docs}
    roles = {n: role for role, n in nodes if n[0] in buses}
    # A single document has one viewport. For multiple panes, resolve all
    # parent links in one batch so controls can be matched to their own host.
    parents = dict(zip(roles, a11y.parents(roles))) if len(docs) > 1 else {}
    viewports = {}
    for doc in docs:
        node, frames = doc, []
        for _ in range(32):
            # WebKit may advertise the root under a well-known bus alias.
            parent = parents.get(node) or a11y.parent(node)
            if not parent or not parent[0]:
                raise NiriError("no_viewport")
            if parent[0] != doc[0]:
                break
            if roles.get(node) == "scroll pane" and roles.get(parent) == "panel":
                frames.append(parent)
            if parent in docs and not frames:
                raise NiriError("no_viewport")
            node = parent
        else:
            raise NiriError("no_viewport")
        ox, oy, width, height = a11y.extents(parent)
        viewports[doc] = ox, oy, [(0, 0, width, height), *a11y.boxes(frames)]

    for node in boxes.keys() & roles.keys():
        doc = node if parents else docs[0]
        for _ in range(32):
            if doc in viewports:
                break
            doc = parents.get(doc)
        else:
            del boxes[node]  # detached or unknown origin
            continue
        ox, oy, clips = viewports[doc]
        box = boxes[node]
        if all(inside(box, clip) for clip in clips):
            x, y, w, h = box
            boxes[node] = [x + ox, y + oy, w, h]
        else:
            del boxes[node]


_repairs = {}  # parents with detached AT-SPI children on the previous read
_known = {}  # window id -> (application, controls and their metadata) as of the last snapshot


def read_again(wid, title, multiple, focused, twins):
    """Refresh the tree, controls and metadata together, or return None on a cache miss."""
    app, candidates, metadata = _known.get(wid, (None, None, None))
    if app is None:
        return None
    toplevels, items, details = a11y.refresh(app, candidates, metadata, _repairs.pop(wid, ()))
    if multiple:
        labels = {item[0]: item[6] for item in items}
        toplevels = [node for node in toplevels if title and labels.get(node) == title]
    metadata = {}
    root = a11y.choose(wid, toplevels, focused, twins)
    if not root:
        return None
    repairs = []
    nodes = a11y.arrange(root, items, metadata, skip=(), children_now=details.children_now,
                         repairs=repairs)
    if nodes is None:
        return None
    if repairs and all(node[0] == app[0] for node in repairs):
        _repairs[wid] = repairs
    candidates = controls(nodes)
    details.fetch(candidates, metadata)  # whatever is new since then
    return app[0], nodes, candidates, metadata, details


def controls(nodes):
    nodes = [(canonical(role), node) for role, node in nodes]
    return [(role, node) for role, node in nodes if role in CONTROLS or role in ("label", "static", "heading")]


_addresses = {}  # recent window ID -> (PID, unique AT-SPI application address)


@a11y.query_budget()
def prepare_address(niri, wid):
    """Resolve one address and warm a bounded local hierarchy without querying text."""
    window = niri.windows.get(wid)
    if not window or not window["pid"] or wid in _known:
        return
    app = a11y.app(window["pid"])
    # The window can map just before its toolkit joins the accessibility
    # bus. Retry discovery once without blocking unrelated preparation.
    if not app:
        return False
    if wid in niri.windows:
        if len(_addresses) >= 16:
            del _addresses[next(iter(_addresses))]
        _addresses[wid] = window["pid"], app
        # Some toolkits materialize accessible children lazily. Request only
        # roles and child references. Do not retain the tree or follow embeds.
        if niri.focused == wid and not niri.running and _png.broker_unlocked():
            nodes = a11y.tree(app, skip=(), limit=24, local_only=True)
            # A local tree with surfaces but no controls can benefit from
            # preparing pixels. This is only a hint, never a cached match.
            if len(nodes) > 1 and not controls(nodes) and wid in niri.windows:
                niri.pixel_candidates.add(wid)


def first_read(window, multiple, metadata, focused, twins):
    pid, app = _addresses.get(window["id"], (None, None))
    if app and pid == window["pid"] and not multiple:
        # The window is still checked live. Batch the root and cache
        # requests, and walk the live tree if the cache is incomplete.
        roots, items, _ = a11y.refresh(app, [], {})
        if len(roots) == 1:
            root = roots[0]
            nodes = a11y.arrange(root, items, metadata, skip=())
            if nodes is None:
                nodes = a11y.tree(root, skip=())
            return root[0], nodes
    root = a11y.toplevel(window["pid"], window["title"], multiple, window["id"], focused, twins)
    if not root:
        raise NiriError("window_unreadable")
    return root[0], a11y.cached_tree(root, metadata, skip=())


@a11y.query_budget()
def snapshot(niri, wid, *, for_overlay=False, revision_guard=None):
    # The check at the end decides whether anything is returned. This one keeps a locked session
    # or a closed window from costing a full first read.
    if not for_overlay and wid not in _known:
        niri.check_window(wid)
    w = niri.windows.get(wid)
    if not w or not w["pid"]:
        raise NiriError("stale_window")
    peers = [x for x in niri.list_windows() if x["pid"] == w["pid"] and x["id"] != wid]
    focused, twins = niri.focused == wid, 1 + sum(x["title"] == w["title"] for x in peers)
    known = read_again(wid, w["title"], bool(peers), focused, twins)
    if known is None:
        metadata, details = {}, a11y.Details()
        try:
            bus, nodes = first_read(w, bool(peers), metadata, focused, twins)
        except NiriError:
            if twins > 1:
                raise NiriError("ambiguous_window") from None
            raise
        candidates = controls(nodes)
        details.fetch(candidates, metadata)
    else:
        bus, nodes, candidates, metadata, details = known
    if any(node[0] != bus for _, node in candidates):
        _known.pop(wid, None)  # a document from another process does not fit in one round trip
    else:
        for closed in set(_known) - set(niri.windows):
            _known.pop(closed, None)
            _repairs.pop(closed, None)
        for closed in set(a11y._windows) - set(niri.windows):
            a11y._windows.pop(closed, None)
        _known[wid] = (bus, a11y.ROOT), candidates, metadata
    boxes, values, attrs = details.boxes, details.values, details.attrs
    logical_boxes(w, nodes, boxes)
    if nodes:
        x, y = shadow(w, nodes[0][1])
        if x or y:
            boxes = {n: (b[0] - x, b[1] - y, b[2], b[3]) for n, b in boxes.items()}
    elements = []
    for role, node in candidates:
        if node not in boxes or node not in metadata:
            continue
        x, y, width, height = boxes[node]
        name, bits = metadata[node]
        if width <= 0 or height <= 0 or not a11y.has(bits, a11y.State.SHOWING):
            continue
        name = str(name or attrs.get(node, {}).get("placeholder-text", ""))
        if not name and role not in CONTROLS:
            continue
        elements.append((node, dict(role=role, name=name, value=values.get(node),
                                    states=[s for mask, s in STATE_NAMES if bits & mask],
                                    bounds=[x, y, width, height])))
    # An overlay lookup publishes nothing until AgentOverlay has checked
    # the live window and session in the same dispatch as the annotation.
    # All other readers need their own post-toolkit compositor check.
    if for_overlay:
        return elements, None
    if revision_guard:
        # A watched revision is withdrawn synchronously on lock, close,
        # input or commit. While it is live it also serves as the final
        # compositor check, without queueing behind the next redraw.
        sock, version = revision_guard
        poll = select.poll()
        poll.register(sock, select.POLLIN)
        if not poll.poll(0):
            return elements, version
    return elements, niri.revision(wid)


@a11y.query_budget()
def prepare(niri, wid):
    """Populate discovery hints, without fetching text, on an observation grant.

    GTK4 populates the cache lazily. Limit speculative enumeration and skip
    remote subtrees and large applications. Only a complete, single-process
    cache can supply hints. Return true for a tree without controls or labels.
    A live read still resolves the toplevel again.
    """
    for closed in set(_known) - set(niri.windows):
        _known.pop(closed, None)
        _repairs.pop(closed, None)
    if wid in _known:
        return not _known[wid][1]
    window = niri.windows.get(wid)
    if not window or not window["pid"] or sum(w["pid"] == window["pid"] for w in niri.list_windows()) != 1:
        return
    root = a11y.toplevel(window["pid"], window["title"], False)
    if not root:
        return
    items = a11y.cached_items(root[0])
    if not items or len(items) > 128:
        return
    metadata = {}
    nodes = a11y.arrange(root, items, metadata, skip=())
    if nodes is None and window["app_id"] != "org.gnome.Epiphany":
        if not a11y.tree(root, skip=(), limit=128, local_only=True):
            return
        items = a11y.cached_items(root[0])
        if len(items) > 128:
            return
        metadata.clear()
        nodes = a11y.arrange(root, items, metadata, skip=())
    if nodes and wid in niri.windows:
        _, candidates, _ = _known.setdefault(wid, ((root[0], a11y.ROOT), controls(nodes), metadata))
        if not candidates:
            # There are no text or control nodes. Try vision on the
            # already retained image instead of opening a signal bus.
            return True
        # Establish the signal subscription before the first live read.
        # Avoid displacing another active reader or waiting on its toolkit.
        global _observation
        if _observation is None and _read_lock.acquire(False):
            try:
                if _observation is None:
                    _observation = Observation(root[0])
            finally:
                _read_lock.release()


class Observation:
    """One read-only snapshot for observers of the same UI frame.

    Watch the toolkit as well as the compositor. A hidden window can emit
    accessibility changes even without a repaint. Semantic actions bypass
    this entirely. A non-signalling toolkit can lag by at most 16 ms.
    """

    def __init__(self, app):
        self.app = app
        self.guard = None
        self.bus = a11y.connect_private(DBusGMainLoop())
        try:
            self.bus.add_match_string("type='signal',sender='%s'" % app)
            self.bus.add_match_string("type='signal',interface='org.freedesktop.DBus',"
                                      "member='NameOwnerChanged',arg0='%s'" % app)
            self.bus.call_blocking("org.a11y.atspi.Registry", "/org/a11y/atspi/registry",
                                   "org.a11y.atspi.Registry", "RegisterEvent", "sass", ("object", [], app), timeout=a11y.remaining())
        except Exception:
            self.bus.close()
            raise
        self.last = time.monotonic()
        threading.Thread(target=self.expire, daemon=True).start()

    def withdraw(self):
        generation = _png.tree_withdraw()
        if self.guard is not None:
            self.guard.close()
            self.guard = None
        return generation

    def drain(self):
        for _ in range(64):
            if not _glib.g_main_context_iteration(None, False):
                return self.bus.get_is_connected()
        return False

    def publish(self, generation, wid, guard, elements):
        self.guard = guard
        data = json.dumps({"ok": True, "window_id": wid, "elements": elements}).encode()[:-1]
        _png.tree_publish(generation, wid, self.last * 1000, guard.sock.fileno(), self.bus.get_unix_fd(),
                          data, len(data))

    def expire(self):
        global _observation
        while True:
            time.sleep(.016)
            with _read_lock:
                if _observation is not self:
                    return
                now = time.monotonic()
                if self.guard is not None and now - self.last >= .016:
                    self.withdraw()
                if now - self.last > .25:
                    self.bus.close()
                    _observation = None
                    return


_observation = None
_read_lock = threading.Lock()


def has_controls(wid):
    """Prediction for speculative pixel reads only. Never decides a match."""
    known = _known.get(wid)
    return bool(known and known[1])


def live(niri, wid):
    pairs, revision = snapshot(niri, wid)
    return [e for _, e in pairs], revision


# One read in progress per toplevel. Readers arriving during a slow
# refresh join the *next* batch. Its live read starts after every caller
# has arrived, so even --fresh never joins a read already in flight.
_readers = {}
_readers_lock = threading.Lock()


class Batch:
    def __init__(self):
        self.result = Future()
        self.start = threading.Event()


@a11y.query_budget()
def observe(niri, wid):
    with _readers_lock:
        batch = _readers.get(wid)
        leader = batch is None
        if leader:
            batch = Batch()
            if wid not in _readers:
                batch.start.set()
            _readers[wid] = batch
    if not leader:
        result = batch.result.result()
        niri.check_window(wid)
        return result

    # The deadline starts when a reader arrives, including any time
    # behind a previous batch. Keep one sequencer per toplevel.
    batch.start.wait()
    with _readers_lock:
        _readers[wid] = None
    try:
        a11y.remaining()
        result = _observe(niri, wid)
        batch.result.set_result(result)
        return result
    except Exception as e:
        batch.result.set_exception(e)
        raise
    finally:
        with _readers_lock:
            following = _readers[wid]
            if following is None:
                del _readers[wid]
            else:
                following.start.set()


def _observe(niri, wid):
    """Only native ingress reuses a snapshot. All misses (including
    --fresh and scoped reads) reach the application and verify liveness.
    """
    global _observation
    known = _known.get(wid)
    if not known or not _read_lock.acquire(False):
        return live(niri, wid)[0]
    try:
        generation = _observation.withdraw() if _observation else _png.tree_withdraw()
        app = known[0][0]
        window = niri.windows.get(wid)
        if not window or any(w["pid"] == window["pid"] and w["id"] != wid for w in niri.list_windows()):
            return live(niri, wid)[0]
        if _observation and _observation.app != app:
            _observation.bus.close()
            _observation = None
        if _observation is None:
            try:
                _observation = Observation(app)
            except (OSError, a11y.dbus.DBusException):
                return live(niri, wid)[0]
        sample = _observation
        if not sample.drain():
            sample.bus.close()
            _observation = None
            return live(niri, wid)[0]
        guard = Connection(niri.control.path)
        try:
            sample.last = time.monotonic()
            try:
                reply = guard.request({"AgentRevision": {"id": wid, "watch": True}})
                version = reply.get("AgentRevisionWatched")
            except (OSError, NiriError) as e:
                if str(e) in ("locked", "stale_window"):
                    raise
                # A commit can invalidate the guard before its reply.
                return live(niri, wid)[0]
            pairs, after = snapshot(niri, wid, revision_guard=(guard.sock, version) if version is not None else None)
            elements = [element for _, element in pairs]
            current = _known.get(wid)
            if version == after and current and current[0][0] == app:
                sample.publish(generation, wid, guard, elements)
            return elements
        finally:
            if sample.guard is not guard:
                guard.close()
    finally:
        _read_lock.release()


def act(daemon, grant, wid, action):
    role = canonical((action.get("role") or "").strip().casefold())
    name = action["name"].strip().casefold()
    edit = action["type"] == "set_value"
    pairs, _ = snapshot(daemon.niri, wid)
    matches = [(node, e) for node, e in pairs
               if (not role or e["role"] == role) and (not edit or e["role"] == "text")
               and e["name"].strip().casefold() == name]
    if not role:
        # A button often also contains an accessible label with the same name.
        matches = [(node, e) for node, e in matches if e["role"] in CONTROLS] or matches
    if len(matches) != 1:
        raise NiriError("ambiguous_element" if matches else "element_not_found")
    node, element = matches[0]
    states = element["states"]
    if "sensitive" not in states or (edit and "editable" not in states):
        raise NiriError("element_disabled")
    if edit:
        value = action["text"]
        if (not isinstance(value, str) or "\t" in value or "\r" in value
                or ("\n" in value and "multi-line" not in states)):
            raise ValueError("invalid_text")
        events = keys.combo_events("ctrl+a") + (keys.text_events(value) if value else keys.tap(14))
    x, y, width, height = element["bounds"]
    if action.get("visual"):
        import overlay
        overlay.animate(daemon.niri, grant, wid, action, x + width / 2, y + height / 2, ripple=True)
        # A dialog may have been rebuilt during the glide. Do not send a
        # semantic click to the control that happens to occupy its old spot.
        current = dict(snapshot(daemon.niri, wid)[0]).get(node)
        if (not current or current["bounds"] != element["bounds"] or current["name"] != element["name"]
                or current["role"] != element["role"] or "sensitive" not in current["states"]
                or (edit and "editable" not in current["states"])):
            raise NiriError("element_changed")
    daemon.send(grant, wid, keys.click_events(x + width / 2, y + height / 2))
    if edit:
        def until(probe):
            def checked():
                if error := grant.error("act"):
                    raise NiriError(error)
                daemon.niri.check_window(wid)
                return probe()
            return a11y.wait(checked, 1, sleep=grant.wait)

        if not until(lambda: a11y.has_state(node, a11y.State.FOCUSED)):
            raise NiriError("element_focus_failed")
        daemon.send(grant, wid, events)
        if not until(lambda: a11y.text(node) == value):
            raise NiriError("value_unconfirmed")
