"""The text of a web page as the browser has it: exact, in reading order, and also below the visible part."""
import a11y
import semantic
from atspi import State, role_name

INLINE = {"static", "link", "button", "toggle button", "text", "password text", "check box", "radio button", "combo box",
          "image", "label", "subscript", "superscript", "mark", "switch", "slider", "spin button", "time", "math",
          "content insertion", "content deletion", "progress bar", "menu item", "push button menu", "hidden"}
FIELDS = {"text", "password text", "combo box", "check box", "radio button", "switch", "spin button", "slider"}
LIMIT = 2500  # nodes, before only the visible part is read
WIDE = 9000
HOLE = "\ufffc"  # stands for a child in the text of its parent


def root_of(niri, window):
    peers = [w for w in niri.list_windows() if w["pid"] == window["pid"] and w["id"] != window["id"]]
    return a11y.toplevel(window["pid"], window["title"], bool(peers), window["id"], niri.focused == window["id"],
                         1 + sum(w["title"] == window["title"] for w in peers))


def chromium(root):
    return (a11y.attributes([root])[0] or {}).get("class") in ("BrowserRootView", "RootView")


class Page:
    def __init__(self):
        self.dates = []  # (name, its fields) of each date or time, in the order of the page
        self.lines = []  # (text, whether it is on screen, its node)
        self.controls = []  # (role, name, on screen, how many lines come before it, its node)
        self.drawn = False  # has a part that only pixels can tell about
        self.busy = False  # still loading
        self.partial = False  # only the visible part of a very long page

    def split(self):
        """What is on screen, and what comes after it."""
        shown = [i for i, (_, visible, _) in enumerate(self.lines) if visible]
        if not shown:
            return "", ""
        here = "\n".join(text for text, visible, _ in self.lines if visible)
        # What stays in place, such as a cookie bar, can come last in the page. It says nothing about where the rest is.
        middle = shown[len(shown) // 2]
        return here, "\n".join(text for text, visible, _ in self.lines[middle + 1:] if not visible)

    def has(self, name, fields=False):
        wanted = " ".join(name.split()).casefold()
        return any(title.casefold() == wanted and (not fields or role in FIELDS) for role, title, *_ in self.controls)

    def find(self, name, fields=False):
        """The node, the way to scroll to something this page has (-1 up, 1 down), and whether that is needed for
        plain text. None if it is not there."""
        wanted = " ".join(name.split()).casefold()
        shown = [i for i, (_, visible, _) in enumerate(self.lines) if visible] or [0]
        first, middle = shown[0], shown[len(shown) // 2]
        found = [(visible, at, node) for role, title, visible, at, node in self.controls
                 if title.casefold() == wanted and (not fields or role in FIELDS)]
        plain = not found
        if not found and not fields:
            found = [(visible, i, node) for i, (text, visible, node) in enumerate(self.lines)
                     if wanted in " ".join(text.split()).casefold()]
        if not found:
            return None
        visible, at, node = found[0]
        # Something at the edge can count as on screen, and still not be entirely there.
        return node, -1 if at < (middle if visible else first) else 1, plain and visible


@a11y.query_budget()
def elements(niri, wid, found):
    """The controls on screen of a page that has already been read, for one with too much around them to list."""
    window = niri.windows.get(wid)
    controls = [(role, name, node) for role, name, visible, _, node in found.controls if visible]
    root = root_of(niri, window)
    if not root or not controls:
        return []
    width, height = window["layout"]["window_size"]
    nodes = [node for *_, node in controls]
    scale = 1
    if chromium(root):
        # Chromium counts the page in the pixels of the screen, from the corner of the panel it is in.
        document = next((d for d in _above(nodes[0], root)[::-1] if a11y.role(d) == "document web"), None)
        if not document:
            return []
        (dx, dy, dw, _), (_, _, w, h) = a11y.boxes([document, a11y.parent(document)])
        if abs(w - width) > 1 or not 0 < h <= height or dw <= 0:
            return []  # something is next to it
        scale = dw / w
        left, top = dx, dy - (height - h) * scale
    else:
        left, top = semantic.shadow(window, root)
    listed = []
    for (role, name, node), box, bits, text in zip(controls, a11y.boxes(nodes), a11y.states(nodes), a11y.texts(nodes)):
        x, y, w, h = [round(v / scale, 2) for v in (box[0] - left, box[1] - top, *box[2:])]
        if w > 0 and h > 0 and x >= 0 and y >= 0 and x + w <= width and y + h <= height:
            states = [s for mask, s in semantic.STATE_NAMES if bits & mask]
            listed.append(dict(role=role, name=name, value=text if role in FIELDS else None, states=states,
                               bounds=[x, y, w, h], node=node))
    return listed


@a11y.query_budget()
def in_front(niri, wid, nodes):
    """For each control: what covers it, or "" when it is in reach. None where that is not known.
    A browser calls everything behind a dialog visible, but it can also tell what is really at a point."""
    window = niri.windows.get(wid)
    root = root_of(niri, window)
    if not root:
        return [None] * len(nodes)
    scale = 1
    if not chromium(root):
        # Firefox answers in logical pixels, and takes the question in those of the screen.
        output = next(ws["output"] for ws in niri.control.request("Workspaces")["Workspaces"] if ws["id"] == window["workspace_id"])
        scale = niri.control.request("Outputs")["Outputs"][output]["logical"]["scale"]
    return [_covered(root, node, scale) for node in nodes]


def _above(node, root):
    line = [node]
    while len(line) < 60 and (up := a11y.parent(line[-1])) and up != root and not str(up[1]).endswith("/null"):
        line.append(up)
    return line


def _covered(root, node, scale):
    x, y, w, h = a11y.extents(node)
    x, y = x + w / 2, y + h / 2
    hit = a11y._each([root], "Component", "GetAccessibleAtPoint", ("iiu", int(x * scale), int(y * scale), 1))[0]
    if w <= 0 or not hit or str(hit[1]).endswith("/null"):
        return None
    ours, theirs = _above(node, root), _above(hit, root)
    if node in theirs or hit in ours:
        return ""
    shared = next((n for n in theirs if n in ours), None)
    if not shared:
        return None
    theirs = theirs[:theirs.index(shared)]
    around, cover, spot, view = a11y.boxes([shared, theirs[-1], hit, root])
    if not (spot[0] - 2 <= x <= spot[0] + spot[2] + 2 and spot[1] - 2 <= y <= spot[1] + spot[3] + 2):
        return None  # that is not there at all, so the answer means nothing
    # A label over its own check box, or a link over a whole card, is meant to be there.
    if cover[2] * cover[3] < 3 * w * h or around[2] * around[3] < view[2] * view[3] / 4:
        return ""
    inside = list(walk([theirs[-1]])[0] or [])[:200]
    names, roles = a11y.names(theirs + inside), [a11y.role(n) for n in theirs + inside]
    named = [(r, " ".join(n.split())) for r, n in zip(roles, names) if n and n.strip()]
    return next((n for r, n in named if r in ("dialog", "alert")), None) or (named[0][1] if named else "something without a name")


def scroll_to(node, height):
    """Has the browser bring it into view, away from the edges. An element that only touches one is not usable."""
    x = int(a11y.extents(node)[0])
    return any(bool(a11y._each([node], "Component", method, args)[0])
               for method, args in (("ScrollToPoint", ("uii", 1, x, int(height * .4))), ("ScrollTo", ("u", 6))))


@a11y.query_budget()
def read(niri, wid):
    """None when this window has no page, or one that is too large to read in time."""
    window = niri.windows.get(wid)
    if not window or not window["pid"]:
        return None
    root = root_of(niri, window)
    if not root:
        return None
    documents = documents_of(root)
    if not documents:
        return None
    page = Page()
    roles, children = walk(documents)
    if roles is None:
        page.partial = True
        roles, children = walk(documents, True)
        if roles is None:
            return None
    nodes = [n for n in roles if roles[n] != "hidden"]
    bits = dict(zip(nodes, a11y.states(nodes)))
    texts = dict(zip(nodes, a11y.texts(nodes)))
    inline = [n for n in nodes if roles[n] in INLINE or roles[n] == "heading"]
    names = dict(zip(inline, a11y.names(inline)))
    scales = [n for n in nodes if roles[n] in ("slider", "spin button", "progress bar") and not (texts[n] or "").strip()]
    texts.update((n, number) for n, number in zip(scales, numbers(scales)) if number and (number != "0" or roles[n] != "spin button"))

    page.drawn = "canvas" in roles.values()
    page.busy = any(d in bits and a11y.has(bits[d], State.BUSY) for d in documents)

    def shown(node):
        return node in bits and a11y.has(bits[node], State.SHOWING)

    def words(node):
        """An inline element, the way a person would read it out."""
        if roles[node] == "hidden":
            return " "
        role, name, text = roles[node], " ".join((names.get(node) or "").split()), texts[node] or ""
        if role in semantic.CONTROLS and name:
            page.controls.append((role, name, shown(node), len(page.lines), node))
        if role in FIELDS:
            if role == "password text":
                value = "hidden" if text else ""
            elif role in ("check box", "radio button", "switch"):
                value = "on" if a11y.has(bits[node], State.CHECKED) else "off"
            elif role == "combo box" and not text.replace(HOLE, "").strip() and shown(node):
                value = next((" ".join(n.split()) for n, _, chosen, _ in options(node) if chosen), "")
            else:
                # An editor with paragraphs has its text in them.
                value = " ".join((" ".join(words(c) for c in children[node]) if HOLE in text else text).split())
            return f"[{name}: {value}]" if value else f"[{name}]"
        if role in ("button", "toggle button", "push button menu"):
            return f"[{name}]" if name else ""
        if role == "image":
            return f"({name})" if name else ""
        if children[node] and (HOLE in text or not text):
            pieces, kids = weave(text, children[node])
            inner = "".join(p + (words(kids[i]) if roles[kids[i]] in INLINE else f" {words(kids[i])} ") if i < len(kids) else p
                            for i, p in enumerate(pieces))
            return inner if inner.strip() else name
        return text or name

    def weave(text, kids):
        """The text around each child. Browsers differ in which children have a place in it."""
        pieces = text.split(HOLE)
        for fitting in (kids, [c for c in kids if roles[c] != "static"]):
            if len(fitting) == len(pieces) - 1:
                return pieces, fitting
        if len(pieces) == 1 and text.strip():  # the children repeat the text, except for controls and blocks
            kids = [c for c in kids if roles[c] not in INLINE or roles[c] in semantic.CONTROLS]
            return pieces + [""] * len(kids), kids
        return [""] * (len(kids) + 1), kids

    def block(node):
        line, visible = "", []
        text = texts.get(node) or ""
        # A paragraph with words of its own is where it is, whatever is in it. A page is always "on screen".
        own = bool(text.replace(HOLE, "").strip()) and roles[node] != "document web"

        def flush():
            nonlocal line, visible
            for part in line.split("\n"):
                if part := " ".join(part.replace(HOLE, " ").split()):
                    page.lines.append((part, shown(node) and (own or not visible or any(visible)), node))
            line, visible = "", []
        pieces, kids = weave(text, children[node])
        for i, piece in enumerate(pieces):
            line += piece
            if i < len(kids):
                c = kids[i]
                if roles[c] in INLINE:
                    if i and not piece and roles[c] != "static" and roles[kids[i - 1]] != "static":
                        line += " "  # two links next to each other, such as tags, with only style between them
                    line += words(c) + ("" if text.strip() else " ")
                    visible.append(shown(c))
                else:
                    flush()
                    block(c)
        flush()

    for document in documents:
        if document in roles and shown(document):
            block(document)
    above, parts = {c: n for n in children for c in children[n]}, {}
    for node in (n for n in roles if roles[n] == "spin button"):
        up = above.get(node)
        while up and roles[up] != "document web":
            if name := (a11y.name(up) or "").strip():
                parts.setdefault(up, (name, []))[1].append((names.get(node) or "", node))
                break
            up = above.get(up)
    page.dates = list(parts.values())
    return page


def options(node):
    """The choices of a drop-down list: (name, node, whether it is chosen, whether it can be)."""
    kids = a11y._each([node], "Accessible", "GetChildren")[0] or []
    roles, children = walk(kids)
    found = [n for kid in kids if kid in roles for n in ordered(kid, children) if not children[n]] if roles else []
    states = a11y.states(found)
    mark = State.SELECTED if any(a11y.has(bits, State.SELECTED) for bits in states) else State.SHOWING
    return [(name or "", n, a11y.has(bits, mark), a11y.has(bits, State.ENABLED))
            for n, name, bits in zip(found, a11y.names(found), states)]


def numbers(nodes):
    """Where sliders and number fields stand. Chromium only tells it here. Nothing for an empty part of a date."""
    values = a11y._call([(*n, "org.freedesktop.DBus.Properties", "Get", ("ss", a11y.IFACE + "Value", "CurrentValue")) for n in nodes])
    return [f"{v[0]:g}" if v and isinstance(v[0], float) else "" for v in values]


def shown_values(nodes):
    """What these fields of a date hold. None where it does not tell."""
    return [text.strip() or number or None
            for text, number in zip((t or "" for t in a11y.texts(nodes)), numbers(nodes))]


def is_open(options):
    """Whether a drop-down list is open. Closed, it shows its choice at most."""
    return sum(a11y.has(bits, State.SHOWING) for bits in a11y.states([node for _, node, *_ in options[:60]])) > 1


def select(node):
    """Chooses this from its list, as a screen reader does. Chromium takes it as the person's choice, Firefox ignores it."""
    a11y._each([node], "Action", "DoAction", ("i", 0))


def unfolded(nodes):
    """Of these entries, the ones in a menu or list that is open. Chromium also shows the choice of a closed one."""
    above = a11y.parents(nodes)  # None for one that is gone by now
    there = [up for up in above if up]
    showing = {up for up, bits in zip(there, a11y.states(there)) if bits is None or a11y.has(bits, State.SHOWING)}
    return [n for n, up in zip(nodes, above) if up in showing]


def ordered(node, children):
    return [node] + [n for c in children[node] for n in ordered(c, children)]


def messages(niri, wid):
    """What the browser itself asks or says over a page: the text of its dialogs."""
    window = niri.windows.get(wid)
    root = root_of(niri, window)
    if not root:
        return ""
    # Chromium has its dialogs next to its window, Firefox somewhere in it.
    level, found = [n for n in a11y._each([a11y.app(window["pid"])], "Accessible", "GetChildren")[0] or []
                    if n == root or a11y.role(n) in ("dialog", "alert")], []
    for _ in range(25):
        if not level:
            break
        roles, bits = [a11y.role(n) for n in level], a11y.states(level)
        showing = [(n, r) for n, r, b in zip(level, roles, bits) if a11y.has(b, State.SHOWING)]
        found += [n for n, r in showing if r in ("dialog", "alert")]
        inner = [n for n, r in showing if r not in ("dialog", "alert", "document web", "menu bar", "tool bar", "page tab list")]
        level = [k for kids in a11y._each(inner, "Accessible", "GetChildren") for k in kids or []]
    said = []
    for dialog in found:
        roles, children = walk([dialog], True)
        nodes = [n for n in ordered(dialog, children or {dialog: []}) if (roles or {}).get(n) in
                 ("dialog", "alert", "heading", "label", "static", "button", "text", "check box") and (n == dialog or not
                  (roles[n] in ("label", "static") and any(n in children[b] for b in roles if roles[b] == "button")))]
        parts = [f"[{name}]" if roles[n] in ("button", "text", "check box") else name for n, name in zip(nodes, a11y.names(nodes)) if name]
        said.append("\n".join(dict.fromkeys(parts)))
    return "\n\n".join(filter(None, said))


def tells(niri, wid):
    """Whether this window has any page to tell of, even an empty one."""
    try:
        root = root_of(niri, niri.windows[wid])
        return bool(root and documents_of(root))
    except (a11y.dbus.DBusException, KeyError):
        return False


@a11y.query_budget()
def documents_of(root):
    """The outermost pages below a window, without walking into them."""
    found, level, depth = [], [root], 0
    while level and depth < 24:
        n = len(level)
        replies = a11y._call([(*x, a11y.IFACE + "Accessible", method, None) for method in ("GetRole", "GetChildren") for x in level])
        below = []
        for node, role, kids in zip(level, replies[:n], replies[n:]):
            if role is None or kids is None:
                continue
            if role_name(role[0]) == "document web":
                found.append(node)
            else:
                below += kids[0]
        level, depth = below[:600], depth + 1
        if found and not any(k for k in level):
            break
        if found:  # other tabs and side bars are at about the same depth
            depth = max(depth, 20)
    states = a11y.states(found)
    return [d for d, bits in zip(found, states) if a11y.has(bits, State.SHOWING)][:3]


def walk(roots, prune=False):
    """The roles and children of everything below. With `prune`, not below what is out of view."""
    roles, children, level = {}, {}, list(roots)
    methods = ("GetRole", "GetChildren", "GetState")[:3 if prune else 2]
    while level:
        if len(roles) + len(level) > (WIDE if prune else LIMIT):
            return None, None
        n = len(level)
        replies = a11y._call([(*x, a11y.IFACE + "Accessible", method, None) for method in methods for x in level])
        below = []
        for i, node in enumerate(level):
            role, kids = replies[i], replies[n + i]
            if role is None or kids is None:
                continue
            if prune:
                words = replies[2 * n + i]
                if words is None or not a11y.has(sum(w << 32 * j for j, w in enumerate(words[0])), State.SHOWING):
                    roles[node], children[node] = "hidden", []  # keeps its place in the text around it
                    continue
            roles[node] = semantic.canonical(role_name(role[0]))
            children[node] = [] if roles[node] == "combo box" else [k for k in kids[0] if k not in roles]
            below += children[node]
        level = below
    for node in children:
        children[node] = [c for c in children[node] if c in roles]
    return roles, children
