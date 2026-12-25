"""AT-SPI lookups over D-Bus.

libatspi makes several blocking round trips per node, one node at a time, which dominated task time.
Here all calls for one tree level are in flight together, and a node is just (bus name, object path).
"""
from contextlib import contextmanager
from contextvars import ContextVar
import time

import dbus

from atspi import ROLES, State, role_name

# A toolkit may stop mid-walk. Bound a whole lookup, including retries,
# embedded documents and every outstanding reply in a wide level.
_deadline = ContextVar("atspi_deadline", default=None)
TIMEOUTS = {"org.freedesktop.DBus.Error.NoReply", "org.freedesktop.DBus.Error.Timeout"}


class Unresponsive(dbus.DBusException):
    pass


@contextmanager
def query_budget():
    if _deadline.get() is not None:
        yield
        return
    token = _deadline.set(time.monotonic() + .75)
    try:
        yield
    except dbus.DBusException as exc:
        # GetAddress and RegisterEvent are blocking bus methods rather
        # than batched toolkit calls. Normalize their timeouts too.
        if exc.get_dbus_name() in TIMEOUTS:
            raise Unresponsive("atspi_timeout") from exc
        raise
    finally:
        _deadline.reset(token)


def remaining():
    end = _deadline.get()
    if end is None:
        return .4
    left = end - time.monotonic()
    if left < .002:
        raise Unresponsive("atspi_timeout")
    return min(.4, left)


IFACE = "org.a11y.atspi."
ROOT = "/org/a11y/atspi/accessible/root"

# Subtrees that never hold task-relevant content but are expensive to walk.
SKIP = frozenset({"menu bar", "tool bar", "menu", "scroll bar", "separator"})

_idle = []  # bus connections not in use by any thread
_pids = {}  # unique bus name -> pid; the bus never reuses a unique name


def _connect():
    while _idle:
        bus = _idle.pop()
        if bus.get_is_connected():
            return bus
    return connect_private()


def connect_private(mainloop=None):
    address = dbus.SessionBus(private=True).call_blocking(
        "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", "", (), timeout=remaining())
    bus = dbus.bus.BusConnection(address, mainloop=mainloop)
    bus.set_exit_on_disconnect(False)
    return bus


def _call(calls):
    """Send an entire level before waiting, without a GLib main loop per batch."""
    if not calls:
        return []
    # PendingCall.block() processes incoming replies on this thread, so a
    # connection has one user at a time. On an error it is not reused.
    bus = _connect()
    try:
        replies = _batch(bus, calls)
    except BaseException:
        # Never reuse a connection with outstanding calls or stale replies.
        bus.close()
        raise
    _idle.append(bus)
    return replies


def _batch(bus, calls):
    replies = [None] * len(calls)
    pending = []
    timed_out = False
    for i, (dest, path, interface, method, args) in enumerate(calls):
        msg = dbus.lowlevel.MethodCallMessage(dest, path, interface, method)
        msg.set_auto_start(False)
        if args:
            msg.append(*args[1:], signature=args[0])

        def done(reply, index=i):
            nonlocal timed_out
            if reply.get_type() == dbus.lowlevel.MESSAGE_TYPE_METHOD_RETURN:
                replies[index] = reply.get_args_list()
            elif reply.get_error_name() in TIMEOUTS:
                timed_out = True

        pending.append(bus.send_message_with_reply(msg, done, timeout_s=remaining()))
    for reply in pending:
        reply.block()
        if timed_out:
            # Never publish a partial tree or wait again for each lost sibling.
            raise Unresponsive("atspi_timeout")
    return replies


def _each(nodes, interface, method, args=None, default=None):
    """One call on every node, unwrapping the single return value."""
    results = _call([(*n, IFACE + interface, method, args) for n in nodes])
    return [default if r is None else r[0] if len(r) == 1 else r for r in results]


def _property(nodes, name):
    args = ("ss", IFACE + "Accessible", name)
    return [r and r[0] for r in _call([(*n, "org.freedesktop.DBus.Properties", "Get", args) for n in nodes])]


def app(pid):
    apps = _each([(IFACE + "Registry", ROOT)], "Accessible", "GetChildren")[0] or []
    new = [name for name, _ in apps if name not in _pids]
    for name, r in zip(new, _call([("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                    "GetConnectionUnixProcessID", ("s", n)) for n in new])):
        if r:
            _pids[name] = r[0]
    return next((node for node in apps if _pids.get(node[0]) == pid), None)


@query_budget()
def toplevel(pid, title, multiple, wid=None, focused=False, twins=1):
    """Resolve the accessible toplevel, failing closed on a duplicate title that nothing else tells apart."""
    root = app(pid)
    if not root:
        return None
    children = _each([root], "Accessible", "GetChildren")[0] or []
    if not multiple and len(children) == 1:
        return choose(wid, children)
    return choose(wid, [node for node, name in zip(children, names(children)) if title and name == title], focused, twins)


_windows = {}  # window ID -> its accessible toplevel


def choose(wid, nodes, focused=False, twins=1):
    """The one of these toplevels that is this window. The compositor has `twins` windows with this title."""
    if wid is not None and (twins > 1 or len(nodes) > 1):
        if _windows.get(wid) in nodes:
            return _windows[wid]
        if len(nodes) < twins:
            return None  # one of them does not have its title here yet, and it could be this one
        taken = {node for other, node in _windows.items() if other != wid}
        nodes = [node for node in nodes if node not in taken]
        if len(nodes) > 1 and focused:
            # Good for now, but not to be remembered: an application can be a moment behind.
            nodes = [node for node, bits in zip(nodes, states(nodes)) if has(bits, State.ACTIVE)]
            return nodes[0] if len(nodes) == 1 else None
    if len(nodes) != 1:
        return None
    if wid is not None:
        _windows[wid] = nodes[0]
    return nodes[0]


@query_budget()
def tree(root, skip=SKIP, until=None, limit=4000, local_only=False):
    """[(role, node)] in document order, leaving out nodes that vanish meanwhile.

    With `until`, stops below the first level that has a node of that role.
    """
    roles, children = {}, {}
    level = [root]
    while level and len(roles) < limit:
        if local_only and (len(level) + len(roles) > limit or any(n[0] != root[0] for n in level)):
            # Speculative enumeration must not follow embeds into another
            # process or issue an unbounded batch for a single wide level.
            return []
        n = len(level)
        results = _call([(*x, IFACE + "Accessible", method, None)
                         for method in ("GetRole", "GetChildren") for x in level])
        below = []
        for node, role, kids in zip(level, results[:n], results[n:]):
            if role is None or kids is None:
                continue
            role = role_name(role[0])
            if role in skip:
                continue
            roles[node] = role
            children[node] = [k for k in kids[0] if k not in roles]
            below += children[node]
        if until and until in (roles.get(x) for x in level):
            break
        level = below
    out, stack = [], [root]
    while stack:
        node = stack.pop()
        if node in roles:
            out.append((roles.pop(node), node))
            stack += reversed(children[node])
    return out


def cached_items(bus):
    """The toolkit's own list of its accessibles, or [] where it keeps none in the current format."""
    items = _each([(bus, "/org/a11y/atspi/cache")], "Cache", "GetItems")[0] or []
    return items if all(len(item) == 10 for item in items) else []


@query_budget()
def cached_tree(root, metadata=None, skip=SKIP):
    """Like `tree`, in one call where the toolkit has a complete cache (GTK 4 and WebKit)."""
    out = arrange(root, cached_items(root[0]), metadata, skip)
    return tree(root, skip=skip) if out is None else out


@query_budget()
def arrange(root, items, metadata=None, skip=SKIP, *, children_now=None, repairs=None):
    """The tree below `root` from a cache listing, or None if that is incomplete."""
    roles, children, counts = {}, {}, {}
    for node, _, parent, index, count, _, label, role, _, words in items:
        if metadata is not None:
            metadata[node] = (label, sum(word << 32 * i for i, word in enumerate(words)))
        roles[node], counts[node] = role_name(role), count
        children.setdefault(parent, []).append((index, node))
    # WebKit gives each node an index but reports -1 for its child
    # count. Check those child lists together. An incomplete cache or
    # a tree that changed meanwhile still requires a live traversal.
    out, stack, verify = [], [root], {}
    repaired = 0
    while stack:
        node = stack.pop()
        below = children.get(node, [])
        if node not in roles:
            return None
        role = roles.pop(node)
        if role not in skip:
            out.append((role, node))
            ordered = [child for _, child in sorted(below)]
            if counts[node] >= 0 and counts[node] != len(below):
                # GTK can leave detached accessibles in GetItems after
                # a click. Resolve the real children of just this parent.
                # If any are new, reparented or repeated the caller must
                # still traverse the live tree from scratch.
                if repaired >= 4 or counts[node] > len(below):
                    return None
                # A detached child can persist for many snapshots. Batch the
                # next live query with GetItems, never reuse the old answer.
                if repairs is not None:
                    repairs.append(node)
                if children_now is not None and node in children_now:
                    actual = children_now[node]
                else:
                    actual = _each([node], "Accessible", "GetChildren")[0]
                if (actual is None or len(actual) != counts[node]
                        or not set(actual).issubset(ordered)):
                    return None
                ordered = actual
                repaired += 1
            if counts[node] < 0:
                if len(verify) >= 128:
                    return None
                verify[node] = ordered
            stack.extend(reversed(ordered))
    if verify:
        actual = _each(verify, "Accessible", "GetChildren")
        if any(expected != found for expected, found in zip(verify.values(), actual)):
            return None
    return out


def by_role(root, role):
    return [n for r, n in tree(root, until=role) if r == role]


@query_budget()
def embedded_panels(root):
    """Find GTK panels with an embedded process, without walking all the
    browser chrome. GTK's cache does not include remote children. Only
    probe panels with fewer cached children than the advertised count.
    """
    bus = root[0]
    parents, missing = {}, {}
    for node, _, above, _, count, _, _, role, _, _ in cached_items(bus):
        parents[node] = above
        if role == ROLES.index("panel") and count > 0:
            missing[node] = count
    for above in parents.values():
        if above in missing:
            missing[above] -= 1

    # GTK fills its cache as nodes are first asked for, so the ancestry is often incomplete.
    # It only matters when the process has other toplevels.
    alone = _each([(bus, ROOT)], "Accessible", "GetChildren")[0] == [root]

    def belongs(node):
        for _ in range(len(parents)):
            if node == root:
                return True
            node = parents.get(node)
            if not node:
                break
        return False

    candidates = [n for n, count in missing.items() if count > 0 and (alone or belongs(n))]
    children = _each(candidates, "Accessible", "GetChildren")
    return [n for n, kids in zip(candidates, children)
            if any(name and name != bus for name, _ in kids or [])]


def texts(nodes):
    """Each node's text, or None where it has none."""
    return _each(nodes, "Text", "GetText", ("ii", 0, -1))


def text(node):
    return texts([node])[0]


def names(nodes):
    return [name or "" for name in _property(nodes, "Name")]


def name(node):
    return names([node])[0]


def attributes(nodes):
    return _each(nodes, "Accessible", "GetAttributes", default={})


def states(nodes):
    """Each node's states as a bit set, to be tested with `has`."""
    return [sum(word << 32 * i for i, word in enumerate(words))
            for words in _each(nodes, "Accessible", "GetState", default=[])]


def has(bits, state):
    return bool(bits >> int(state) & 1)


def has_state(node, state):
    return has(states([node])[0], state)


def extents(node):
    """(x, y, w, h) relative to the accessible window; empty if the node is gone."""
    return boxes([node])[0]


def boxes(nodes):
    return _each(nodes, "Component", "GetExtents", ("u", 1), (0, 0, 0, 0))


def role(node):
    r = _each([node], "Accessible", "GetRole")[0]
    return None if r is None else role_name(r)


def parents(nodes):
    return _property(nodes, "Parent")


def parent(node):
    return parents([node])[0]


def document_uri(nodes):
    return _each(nodes, "Document", "GetAttributeValue", ("s", "URI"))


def wait(fn, timeout, poll=0.002, sleep=time.sleep):
    """Polls fn until it returns something truthy; returns that, or None."""
    end = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() >= end:
            return None
        sleep(poll)


class Details:
    """Live bounds, editable values and any gaps in the toolkit cache, for controls to be listed."""

    def __init__(self):
        self.boxes, self.values, self.attrs = {}, {}, {}
        self.names, self.states = {}, {}
        self.asked = set()

    def calls(self, candidates, metadata, read_values=True):
        """What to send for these candidates; pass the replies to `store` in the same order."""
        calls, self.outputs = [], []

        def queue(node, dest, interface, method, args=None):
            if (id(dest), node) not in self.asked:
                self.asked.add((id(dest), node))
                calls.append((*node, interface, method, args))
                self.outputs.append((dest, node))

        for role, node in candidates:
            if node in metadata and not has(metadata[node][1], State.SHOWING):
                continue  # not listed anyway. LibreOffice has 1500 entries in menus that are closed
            queue(node, self.boxes, IFACE + "Component", "GetExtents", ("u", 1))
            if node not in metadata:
                queue(node, self.names, "org.freedesktop.DBus.Properties", "Get", ("ss", IFACE + "Accessible", "Name"))
                queue(node, self.states, IFACE + "Accessible", "GetState")
            if role == "text":
                if read_values:
                    queue(node, self.values, IFACE + "Text", "GetText", ("ii", 0, -1))
                if node not in metadata or not metadata[node][0]:
                    queue(node, self.attrs, IFACE + "Accessible", "GetAttributes")
        return calls

    def store(self, replies, metadata):
        for (dest, node), reply in zip(self.outputs, replies):
            if reply:
                dest[node] = reply[0]
        for node, words in self.states.items():
            if node not in metadata:
                metadata[node] = (self.names.get(node, ""), sum(word << 32 * i for i, word in enumerate(words)))

    def fetch(self, candidates, metadata, *, read_values=True):
        self.store(_call(self.calls(candidates, metadata, read_values)), metadata)


def refresh(app, candidates, metadata, repairs=()):
    """(toplevels, cache items, details) of an application, in one round trip.

    The details are for the controls of an earlier snapshot. They come after the listing on the
    same connection, so they are never older than it.
    """
    details = Details()
    calls = details.calls(candidates, metadata)
    checks = [(*node, IFACE + "Accessible", "GetChildren", None) for node in repairs]
    children, items, *replies = _call([(*app, IFACE + "Accessible", "GetChildren", None),
                                       (app[0], "/org/a11y/atspi/cache", IFACE + "Cache", "GetItems", None),
                                       *checks, *calls])
    details.children_now = {node: reply[0] for node, reply in zip(repairs, replies) if reply}
    replies = replies[len(checks):]
    items = items[0] if items else []
    fresh = {}
    details.store(replies, fresh)
    return (children[0] if children else [],
            items if all(len(item) == 10 for item in items) else [], details)
