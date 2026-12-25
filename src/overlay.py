"""Window guidance and physical controls. Coordinates are always relative to window geometry."""
from contextlib import contextmanager
import json
import math
import select
import time

from niri import Connection, NiriError, _png


OPTIONS = {
    "clear": set(),
    "cursor": {"x", "y", "animate-ms", "label", "ripple", "ttl-ms"},
    "spotlight": {"bounds", "note", "color", "ttl-ms"},
    "highlight": {"id", "bounds", "label", "color", "ttl-ms"},
    "status": {"text", "ttl-ms", "state", "color", "pause-on-takeover", "resume"},
    "callout": {"id", "x", "y", "text", "ttl-ms"},
    "point-out": {"target", "note", "animate-ms", "ttl-ms", "spotlight"},
    "explain": {"targets", "ttl-ms"},
}


def duration(value):
    if type(value) is not int or not 0 <= value <= 10000:
        raise ValueError("invalid_animation")
    return value


def point(x, y):
    x, y = float(x), float(y)
    if not math.isfinite(x) or not math.isfinite(y):
        raise ValueError("invalid_coordinates")
    return [x, y]


def color(value):
    if value is None:
        return None
    hex_color = value.removeprefix("#")
    if len(hex_color) == 3:
        hex_color = "".join(c * 2 for c in hex_color)
    if len(hex_color) != 6 or any(c not in "0123456789abcdefABCDEF" for c in hex_color):
        raise ValueError("invalid_color")
    return list(bytes.fromhex(hex_color))


def text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value.encode()) > 2048:
        raise ValueError("invalid_text")
    return value


def cursor(at, ms, label=None, ripple=False, trail=False):
    return {"Cursor": dict(at=at, animate_ms=ms, label=text(label) if label is not None else None,
                           ripple=ripple, trail=trail)}


def send(niri, wid, mark, ttl, grant, need="observe", tag=None):
    owner = apps = None
    if grant is not None:
        if error := grant.error(need):
            raise NiriError(error)
        if not getattr(niri.delivery, "unowned", False):
            owner = grant.audit.owner
        apps = grant.scope.get("app_ids")
        if mark is not None:
            remaining = grant.expires_at - time.time()
            if remaining < .001:
                raise NiriError("expired")
            if remaining < ttl / 1000:
                ttl = int(remaining * 1000)
    return niri.annotate(dict(id=wid, owner=owner, app_ids=apps, ttl_ms=ttl, mark=mark, tag=tag,
                              gesture=getattr(niri.delivery, "gesture", None)),
                         grant.audit.native if grant else None)


def revoke(niri, grant):
    # The caller has stopped the grant and drained any in-flight sends.
    try:
        niri.annotate({"owner": grant.audit.owner})
    except NiriError as e:
        # Either event clears every annotation synchronously in niri.
        if str(e) not in ("locked", "compositor_disconnected"):
            raise


def enclosing_control(frame, wid, version, ink):
    """Expand centered ink only if its clean frame is still retained."""
    with frame.lock:
        if frame.target != wid or frame.slot.version != version:
            return ink
        import ocr
        box = ocr.ControlBox(*ink)
        ocr._lib.ocr_control(frame.slot.rgba, *frame.slot.size[:2], box)
        return tuple(box)


def prepare_vision():
    """Warm the fallback worker and font cache together, after broker promotion."""
    import ocr
    ocr.worker.submit(ocr.prepare).result()


def resolve(niri, wid, targets, grant, *, neighbors=False, point_out=False):
    """Resolve the scene against one live tree and at most one clean OCR result."""
    import semantic
    window = niri.windows.get(wid)
    if not window:
        raise NiriError("stale_window")
    width, height = window["layout"]["window_size"]
    # On a compact unfamiliar window, start the fallback while the toolkit
    # supplies its tree. Scoped requests keep all work inside the grant.
    # Check the session before contacting any toolkit, including one
    # already known to the broker. Both paths recheck the live target.
    if not _png.broker_unlocked():
        raise NiriError("locked")
    pending = None
    if grant is None:
        # Only unscoped visual lookups enable background recognition on
        # small previews already retained by the window-list observer.
        niri.vision_until = time.monotonic() + 30
        if width * height <= 1_000_000 and not semantic.has_controls(wid):
            ready = niri.ready_text(wid)
            if ready is None:
                import ocr
                pending = ocr.worker.submit(niri.read_text, wid, watch=True, wake=True)
            elif point_out and wid in niri.pixel_candidates:
                # A unique, exact full line in a live, clean canvas can be
                # grounded directly. Partial and fuzzy matches still go
                # through fresh toolkit discovery first.
                import ocr
                name = " ".join(targets[0].split()).casefold()
                if (sum(" ".join(line.split()).casefold() == name for line, _, _ in ready[0]) == 1
                        and len(ocr.search(ready[0], targets[0])) == 1):
                    return locate(niri, wid, targets, None, grant, neighbors, ready)
    try:
        return locate(niri, wid, targets, pending, grant, neighbors)
    finally:
        if pending is not None:
            pending.cancel()


def locate(niri, wid, targets, pending, grant, neighbors, pixels=None):
    import semantic
    import ocr
    try:
        # A one-shot lookup needs no ongoing AT-SPI signal subscription.
        pairs, _ = semantic.snapshot(niri, wid, for_overlay=True) if pixels is None else ([], None)
        elements = (element for _, element in pairs)
    except NiriError as e:
        if str(e) in ("locked", "stale_window", "compositor_disconnected"):
            raise
        elements = []
    except semantic.a11y.dbus.DBusException:
        elements = []
    window = niri.windows.get(wid)
    if not window:
        raise NiriError("stale_window")
    width, height = window["layout"]["window_size"]
    controls = {}
    for element in elements:
        name = " ".join(element["name"].split()).casefold()
        x, y, w, h = element["bounds"]
        if not name or x < 0 or y < 0 or x+w > width or y+h > height:
            continue
        # A toolkit can expose both a button and its own label.
        if name not in controls or (element["role"] in semantic.CONTROLS and
                                    controls[name]["role"] not in semantic.CONTROLS):
            controls[name] = element

    matches = []
    for target in targets:
        name = " ".join(target.split()).casefold()
        if name in controls:
            other = [e["bounds"] for k, e in controls.items() if k != name][:64] if neighbors else []
            matches.append(("a11y", controls[name]["bounds"], other, None))
            continue
        if pixels is None:
            if grant and (error := grant.error("observe")):
                raise NiriError(error)
            pixels = pending.result() if pending is not None else niri.read_text(wid, watch=True, wake=True)
        lines, scale, frame, version = pixels
        found = ocr.search(lines, target)
        if not found:
            niri.check_window(wid)
            raise NiriError("element_not_found")

        def logical(ink):
            x0, y0, x1, y1 = enclosing_control(frame, wid, version, ink)
            return [round(v * scale, 2) for v in (x0, y0, x1-x0, y1-y0)]

        ink = found[0][1]
        bounds = logical(ink)
        other = ([logical(box) for _, boxes, _ in lines[:64] if boxes and (box := ocr.bounds(boxes)) != ink]
                 if neighbors else [])
        with frame.lock:
            if frame.target != wid or frame.slot.version != version:
                raise NiriError("stale_frame")
            revision = frame.pixel_revision
        matches.append(("ocr", bounds, [b for b in other if b != bounds], revision))
    return matches


def command(niri, wid, kind, flags, grant):
    start = time.monotonic()
    # In particular, never turn a misspelled clear filter into a global clear.
    if flags.keys() - OPTIONS[kind] - {"window-id", "grant"}:
        raise ValueError("invalid_overlay_option")
    if kind == "clear":
        return {"cleared": send(niri, wid, None, 0, grant)}
    if wid is None:
        raise NiriError("missing_window")
    ttl = int(flags.get("ttl-ms", 4000))
    if not 1 <= ttl <= 600000:
        raise ValueError("invalid_ttl")
    result = {"window_id": wid}
    ms = duration(int(flags.get("animate-ms", 180)))
    if kind == "explain":
        targets = json.loads(flags["targets"])
        if not isinstance(targets, list) or not 1 <= len(targets) <= 8:
            raise ValueError("invalid_targets")
        names, notes = [], []
        for spec in targets:
            if isinstance(spec, str):
                spec = {"target": spec}
            if not isinstance(spec, dict) or spec.keys() - {"target", "note"}:
                raise ValueError("invalid_target")
            names.append(text(spec["target"]))
            notes.append(text(spec.get("note", spec["target"])))
        steps, items = [], []
        for i, (source, bounds, _, _) in enumerate(resolve(niri, wid, names, grant)):
            steps.append(dict(step=i + 1, target=names[i], source=source, bounds=bounds))
            items.append([bounds, notes[i]])
        result.update(steps=steps)
        mark = {"Explain": dict(items=items)}
    elif kind == "point-out":
        target = text(flags["target"])
        note = text(flags.get("note", target))
        spotlight = flags.get("spotlight", False)
        source, bounds, neighbors, revision = resolve(
            niri, wid, [target], grant, neighbors=not spotlight, point_out=True)[0]
        x, y, w, h = bounds
        result.update(source=source, target=target, bounds=bounds, center=[x+w/2, y+h/2])
        result["spotlight"] = spotlight
        mark = {"PointOut": dict(bounds=bounds, neighbors=neighbors, text=note, revision=revision,
                                 animate_ms=ms, spotlight=spotlight)}
    elif kind == "status":
        state = flags.get("state")
        if state is not None:
            if state not in ("running", "waiting", "paused"):
                raise ValueError("invalid_state")
            result["state"] = state
        result.update(text=text(flags.get("text", state.capitalize()) if state else flags["text"]))
        mark = {"Status": dict(text=result["text"], state=state, color=color(flags.get("color")),
                               pause_on_takeover=flags.get("pause-on-takeover", False),
                               resume=flags.get("resume", False))}
    elif kind in ("highlight", "spotlight"):
        bounds = json.loads(flags["bounds"])
        if not isinstance(bounds, list) or len(bounds) != 4 or any(
                type(v) not in (int, float) or not math.isfinite(v) for v in bounds):
            raise ValueError("invalid_bounds")
        result.update(bounds=bounds)
        style = dict(bounds=bounds, color=color(flags.get("color")))
        if kind == "spotlight":
            mark = {"Spotlight": dict(style, note=flags.get("note"))}
        else:
            mark = {"Highlight": dict(style, label=flags.get("label"))}
    elif kind in ("cursor", "callout"):
        at = point(flags["x"], flags["y"])
        result.update(x=at[0], y=at[1])
        if kind == "cursor":
            mark = cursor(at, ms, flags.get("label"), flags.get("ripple", False))
        else:
            result.update(text=text(flags["text"]))
            mark = {"Callout": dict(at=at, text=result["text"])}
    else:
        raise ValueError("unknown_overlay")
    if kind == "point-out" and ms:
        # A following screenshot should see the pointer at the selected control.
        with gesture(niri, [wid]), motion_guard(niri, grant, ms, "observe") as wait:
            send(niri, wid, mark, ttl, grant)
            wait(min(ms, ttl) / 1000)
            niri.check_window(wid)
    else:
        tag = flags.get("id")
        send(niri, wid, mark, ttl, grant, tag=tag)
        if tag is not None:
            result["id"] = tag
    result["elapsed_ms"] = round((time.monotonic() - start) * 1000, 3)
    return result


@contextmanager
def gesture(niri, ids):
    """Keep the takeover fence through the last input, even after the timer returns."""
    guard = Connection(niri.control.path)
    try:
        niri.delivery.gesture = guard.request({"AgentGesture": ids})["AgentGesture"]
        niri.delivery.guard = guard
        yield
    finally:
        niri.delivery.gesture = niri.delivery.guard = None
        guard.close()


@contextmanager
def motion_guard(niri, grant, ms, need="act"):
    """Stop a gesture even when the session locked and unlocked during a wait."""
    active = getattr(niri.delivery, "guard", None)
    guard = active or Connection(niri.control.path)

    def wait(seconds):
        if ms:
            fds = [guard.sock]
            if grant is not None:
                seconds = min(seconds, grant.expires_at - time.time())
                fds.append(grant.cancel_fd)
            readable, _, _ = select.select(fds, [], [], max(0, seconds))
            if guard.sock in readable:
                raise NiriError("human_takeover" if guard.file.readline() else "locked")
        if grant is not None and (error := grant.error(need)):
            raise NiriError(error)

    try:
        if ms and not active:
            guard.request("AgentWatchUnlock")
        yield wait
    finally:
        if not active:
            guard.close()


def animate(niri, grant, wid, action, x, y, *, ripple=False):
    """Wait for the glide before input. Both lock and revoke interrupt the wait."""
    ms = duration(action.get("animate_ms", 180))
    mark = cursor(point(x, y), ms, action.get("label"), ripple)
    if action["type"] == "scroll":
        mark["Cursor"]["scroll"] = point(action.get("dx", 0), action.get("dy", 0))
    with motion_guard(niri, grant, ms) as wait:
        send(niri, wid, mark, ms + 1600, grant, "act")
        wait(ms / 1000)
