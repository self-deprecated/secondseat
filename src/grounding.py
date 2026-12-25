"""Window-local, short-lived visual references and physical approval requests."""
import math
import os
import select
import threading
import time

from niri import Connection, NiriError, window_json
import ocr
import overlay
import semantic


def geometry(niri, wid):
    with niri.changed:
        window = niri.windows.get(wid)
        if not window:
            raise NiriError("stale_window")
        return window["pid"], window["app_id"], window["workspace_id"], window_json(window)["geometry"]


@semantic.a11y.query_budget()
def controls(niri, wid):
    """Return live actionable targets, or None for a pixel-only surface.

    An empty list is authoritative. A disabled or empty dialog must never
    fall through to recognition of the controls behind it.
    """
    from semantic import a11y
    niri.check_window(wid)
    window = niri.windows.get(wid)
    if not window:
        raise NiriError("stale_window")
    peers = [w for w in niri.list_windows() if w["pid"] == window["pid"] and w["id"] != wid]
    if any(w["title"] == window["title"] for w in peers):
        raise NiriError("ambiguous_window")
    try:
        root = a11y.toplevel(window["pid"], window["title"], bool(peers)) if window["pid"] else None
    except a11y.dbus.DBusException as exc:
        # A session without an accessibility bus can still use clean pixels.
        if exc.get_dbus_name() not in ("org.freedesktop.DBus.Error.ServiceUnknown",
                                       "org.freedesktop.DBus.Error.NoServer",
                                       "org.freedesktop.DBus.Error.FileNotFound"):
            raise
        return None
    if not root:
        return None

    # Start at the embedded viewport when the toolkit already knows it.
    # Otherwise walk the whole toplevel, including newly attached children.
    panels = a11y.embedded_panels(root)
    nodes = a11y.tree(panels[0] if len(panels) == 1 else root, skip=())
    docs = [n for role, n in nodes if role == "document web" and n[0] != root[0]]
    # Keep the host hierarchy for viewport and iframe clipping even when
    # a modal narrows the list of actionable candidates below.
    hierarchy = nodes
    if docs:
        buses = {doc[0] for doc in docs}
        nodes = [(role, n) for role, n in nodes if n[0] in buses]

    # ARIA dialogs in WebKitGTK can omit STATE_MODAL even with aria-modal.
    dialogs = [n for role, n in nodes if role in ("dialog", "alert") and n != root]
    visible = [n for n, state in zip(dialogs, a11y.states(dialogs))
               if a11y.has(state, a11y.State.SHOWING) and
               (docs or a11y.has(state, a11y.State.MODAL))]
    if len(visible) > 1:
        return []
    if visible:
        nodes = a11y.tree(visible[0], skip=())
    items = [(role, node) for role, node in semantic.controls(nodes) if role in semantic.CONTROLS]
    if not items and not (visible or docs):
        return None
    details, metadata = a11y.Details(), {}
    details.fetch(items, metadata, read_values=False)
    semantic.logical_boxes(window, hierarchy, details.boxes)
    found = []
    for role, node in items:
        name, state = metadata.get(node, ("", 0))
        if (node not in details.boxes or a11y.has(state, a11y.State.DEFUNCT)
                or not a11y.has(state, a11y.State.SHOWING)
                or not a11y.has(state, a11y.State.SENSITIVE)):
            continue
        if role in ("text", "list item", "table cell") and not any(
                a11y.has(state, flag) for flag in (a11y.State.FOCUSABLE, a11y.State.EDITABLE,
                                                  a11y.State.SELECTABLE)):
            continue
        x, y, w, h = details.boxes[node]
        found.append((role, name or details.attrs.get(node, {}).get("placeholder-text", ""),
                      [x, y, w, h], node))
    return found


def visual(niri, wid):
    lines, scale, frame, version = niri.read_text(wid)
    for line, boxes, scores in lines:
        # Split neighboring labels on a common baseline, preserving word spaces.
        start = 0
        for end in range(len(line) + 1):
            if end < len(line):
                x, y, right, bottom = boxes[end]
                if line[end] != " " or right - x < max(20, (bottom - y) * 1.4):
                    continue
            name = line[start:end]
            if name and any(c.isalnum() for c in name) and sum(scores[start:end]) >= .52 * len(name):
                ink = ocr.bounds(boxes[start:end])
                x, y, right, bottom = overlay.enclosing_control(frame, wid, version, ink)
                box = [round(v * scale, 2) for v in (x, y, right - x, bottom - y)]
                yield "text", name, box, None
            start = end + 1


def same_box(a, b):
    x, y, w, h = a
    u, v, r, s = b
    area = max(0, min(x+w, u+r)-max(x, u)) * max(0, min(y+h, v+s)-max(y, v))
    return area >= .65 * min(w*h, r*s)


def candidates(niri, wid, size, limit, grant):
    width, height = size
    found = []
    if grant and (error := grant.error("observe")):
        raise NiriError(error)
    try:
        items = controls(niri, wid)
    except semantic.a11y.Unresponsive:
        items = None
    source = "a11y"
    if items is None:
        if grant and (error := grant.error("observe")):
            raise NiriError(error)
        items, source = visual(niri, wid), "ocr"
    for role, name, box, node in items:
        x, y, w, h = box
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > width+.5 or y+h > height+.5:
            continue
        if any(same_box(box, mark["bounds"]) for mark, _ in found):
            continue
        found.append((dict(role=role, name=name[:200], source=source, bounds=box,
                           center=[round(x+w/2, 2), round(y+h/2, 2)]), (node, name)))
        if len(found) >= limit:
            break
    return found


# One current reference per window. An unguessable ID is a version, never authority.
# A dedicated unlock watch invalidates it even across a quick lock/unlock.
_current = {}
_lock = threading.Lock()


def som(niri, wid, flags, grant, cwd):
    if flags.keys() - {"window-id", "out", "grant", "ttl-ms", "max-marks"}:
        raise ValueError("invalid_som_option")
    limit = int(flags.get("max-marks", 48))
    ttl = int(flags.get("ttl-ms", 15000))
    if not 1 <= limit <= 96:
        raise ValueError("invalid_max_marks")
    if not 1 <= ttl <= 600000:
        raise ValueError("invalid_ttl")
    path = os.path.join(cwd, flags["out"])
    guard = Connection(niri.control.path)
    try:
        guard.request("AgentWatchUnlock")
        where = geometry(niri, wid)
        found = candidates(niri, wid, where[-1][2:], limit, grant)
        found.sort(key=lambda pair: (pair[0]["bounds"][1], pair[0]["bounds"][0]))
        marks = [dict(id=i, **m) for i, (m, _) in enumerate(found, 1)]
        token = os.urandom(12).hex()
        owner = grant.audit.owner if grant else None
        art = {"Marks": {"items": [[m["bounds"], m["source"] == "ocr"] for m in marks]}}
        # Serialize publication with its annotated capture so another request
        # cannot replace numbers between those operations.
        with _lock:
            if geometry(niri, wid) != where or select.select([guard.sock], [], [], 0)[0]:
                raise NiriError("stale_som")
            now = time.monotonic()
            overlay.send(niri, wid, art, ttl, grant)
            for key, entry in list(_current.items()):
                if key == wid or entry[1] <= now or key not in niri.windows or len(_current) >= 32:
                    _current.pop(key)[-1].close()
            niri.capture_png(path, wid, include_overlay=True)
            if (time.monotonic() >= now + ttl / 1000 or geometry(niri, wid) != where
                    or select.select([guard.sock], [], [], 0)[0]):
                raise NiriError("stale_som")
            _current[wid] = token, now + ttl / 1000, owner, where, found, guard
            guard = None
        return dict(window_id=wid, som_id=token, path=path, marks=marks)
    finally:
        if guard:
            guard.close()


def click_mark(daemon, grant, wid, action):
    import keys
    niri = daemon.niri
    daemon.authorize(grant, "act", niri.windows.get(wid, {}).get("app_id"))
    daemon.authorize(grant, "observe", niri.windows.get(wid, {}).get("app_id"))
    with _lock:
        entry = _current.get(wid)
        if not entry:
            raise NiriError("stale_som")
        token, deadline, owner, where, found, guard = entry
        if action.get("som_id") not in (None, token) or owner not in (None, grant.audit.owner):
            raise NiriError("stale_som")
        number = action.get("mark")
        if type(number) is not int or not 1 <= number <= len(found):
            raise NiriError("stale_mark")
        mark, (node, original_name) = found[number - 1]

    def current():
        if (_current.get(wid) is not entry or time.monotonic() >= deadline
                or geometry(niri, wid) != where or select.select([guard.sock], [], [], 0)[0]):
            raise NiriError("stale_som")

    count = action.get("count", 1)
    if type(count) is not int or count not in (1, 2):
        raise ValueError("invalid_click_count")
    x, y = mark["center"]
    events = keys.click_events(x, y, action.get("button", "left"), count)
    with _lock:
        current()
    if action.get("visual"):
        overlay.animate(niri, grant, wid, action, x, y, ripple=True)
    # Use a fresh toolkit read or fresh pixels, after any glide. Compare node
    # identity too, so another button with the same label cannot take its place.
    retry_until = time.monotonic() + .6
    while True:
        revision = niri.revision(wid)
        live = controls(niri, wid)
        if live is None:
            live = visual(niri, wid) if node is None else ()
        if not any((role, name, box, key) == (mark["role"], original_name, mark["bounds"], node)
                   for role, name, box, key in live):
            raise NiriError("stale_mark")
        with _lock:
            current()
            try:
                daemon.send(grant, wid, [{"RequireRevision": revision}, *events])
                return
            except NiriError as exc:
                # A commit during traversal (e.g. scrollbar fade) can
                # invalidate the guard. Only retry an explicit pre-input
                # rejection, from scratch, never an uncertain dispatch.
                if str(exc) != "stale_mark" or time.monotonic() >= retry_until:
                    raise
        if grant.wait(.012):
            raise NiriError("revoked")


def approval_target(niri, wid, target, grant):
    items = controls(niri, wid)
    if items is None:
        return overlay.resolve(niri, wid, [target], grant)[0][:3]
    matches = [(box, node) for _, name, box, node in items
               if name.strip().casefold() == target.strip().casefold()]
    if len(matches) != 1:
        raise NiriError("ambiguous_target" if matches else "element_not_found")
    return "a11y", *matches[0]


def confirm(niri, wid, flags, grant, client):
    if flags.keys() - {"window-id", "target", "prompt", "timeout-s", "color", "grant"}:
        raise ValueError("invalid_confirm_option")
    timeout = float(flags.get("timeout-s", 15))
    if not .001 <= timeout <= 600:
        raise ValueError("invalid_timeout")
    target, prompt = overlay.text(flags["target"]), overlay.text(flags["prompt"])
    tint = overlay.color(flags.get("color"))
    where = geometry(niri, wid)
    if niri.focused != wid:
        raise NiriError("not_focused")
    source, bounds, node = approval_target(niri, wid, target, grant)
    channel = Connection(niri.control.path)
    poll = select.poll()
    poll.register(client, 0)
    owner = apps = None
    if grant:
        if error := grant.error("observe"):
            raise NiriError(error)
        poll.register(grant.cancel_fd, select.POLLIN)
        timeout = min(timeout, grant.expires_at - time.time())
        owner, apps = grant.audit.owner, grant.scope.get("app_ids")
    deadline = time.monotonic() + timeout
    try:
        channel.request("AgentWatchUnlock")
        with _lock:
            if grant and (error := grant.error("observe")):
                raise NiriError(error)
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining < 1:
                raise NiriError("timeout")
            mark = {"Confirm": dict(bounds=bounds, prompt=prompt, color=tint)}
            channel.request({"AgentOverlay": dict(id=wid, owner=owner, app_ids=apps,
                                                   ttl_ms=remaining, mark=mark)})
        poll.register(channel.sock, select.POLLIN)
        while True:
            remaining = deadline - time.monotonic()
            ready = dict(poll.poll(max(0, min(40, math.ceil(remaining * 1000)))))
            if client.fileno() in ready:
                raise NiriError("caller_disconnected")
            if grant and (error := grant.error("observe")):
                raise NiriError(error)
            if time.monotonic() >= deadline:
                raise NiriError("timeout")
            if niri.focused != wid or where != geometry(niri, wid):
                raise NiriError("focus_changed")
            if channel.sock.fileno() in ready:
                answer = channel.file.readline()
                click = answer.startswith(b"click-")
                answer = answer.removeprefix(b"click-")
                if answer not in (b"allow\n", b"deny\n"):
                    raise NiriError("cancelled")
                allowed = answer == b"allow\n"
                if allowed and approval_target(niri, wid, target, grant) != (source, bounds, node):
                    raise NiriError("stale_mark")
                if (time.monotonic() >= deadline or poll.poll(0) or niri.focused != wid
                        or geometry(niri, wid) != where):
                    raise NiriError("cancelled")
                return dict(window_id=wid, source=source, bounds=bounds, allowed=allowed,
                            approved=allowed, by="click" if click else "keyboard",
                            decision="allow" if allowed else "deny")
    finally:
        # The layer is owned by this connection alone. Closing it removes the
        # card without touching unrelated annotations on the same window.
        channel.close()
