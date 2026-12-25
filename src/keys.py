"""Text and key combos to evdev events for the agent seat's extendable keymap."""
_ROWS = [
    (2, "1234567890-=", "!@#$%^&*()_+"),
    (16, "qwertyuiop[]", "QWERTYUIOP{}"),
    (30, "asdfghjkl;'`", "ASDFGHJKL:\"~"),
    (43, "\\zxcvbnm,./", "|ZXCVBNM<>?"),
]
CHARS = {" ": (57, False), "\n": (28, False), "\t": (15, False)}
for _first, _plain, _shifted in _ROWS:
    for _i, (_a, _b) in enumerate(zip(_plain, _shifted)):
        CHARS[_a] = (_first + _i, False)
        CHARS[_b] = (_first + _i, True)

NAMED = {
    "return": 28, "enter": 28, "backspace": 14, "tab": 15, "escape": 1, "esc": 1, "space": 57,
    "delete": 111, "insert": 110, "home": 102, "end": 107, "pageup": 104, "page_up": 104,
    "pagedown": 109, "page_down": 109, "up": 103, "down": 108, "left": 105, "right": 106,
    "menu": 127, "plus": 13, "minus": 12,
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
}
MODS = {"ctrl": 29, "control": 29, "shift": 42, "alt": 56, "super": 125, "mod": 125, "meta": 125}
# Chromium Ozone drops keys without a DOM code even with an XKB symbol.
# Some DOM codes (Back, Home, Refresh, New) also invoke browser shortcuts.
# Use non-navigation slots from the agent's evdev 139..182 range.
SYMBOL_CODES = (140, 144, 161, 167, 168, 169, 179, 180)
SHIFT = 42
BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}


def key(code, pressed):
    return {"Key": {"code": code, "pressed": pressed}}


def tap(code):
    return [key(code, True), key(code, False)]


def text_events(text):
    events = []
    slots = {}
    shifted = False
    for i, ch in enumerate(text):
        # Hold Shift through a run of capitals or punctuation. Release
        # before switching keymaps and at every input batch boundary.
        code, shift = CHARS.get(ch, (None, False))
        if shift != shifted:
            events.append(key(SHIFT, shift))
            shifted = shift
        if code is None:
            if ord(ch) < 32 or 127 <= ord(ch) < 160:
                raise ValueError(f"unsupported_control U+{ord(ch):04X}")
            if ch not in slots:
                # Agent Symbols maps XKB 147..190 (evdev 139..182) in this same batch.
                slots = {}
                for other in text[i:]:
                    if other not in CHARS:
                        slots.setdefault(other, SYMBOL_CODES[len(slots)])
                        if len(slots) == len(SYMBOL_CODES):
                            break
                symbols = [" "] * (SYMBOL_CODES[len(slots) - 1] - 139 + 1)
                for symbol, evdev in slots.items():
                    symbols[evdev - 139] = symbol
                events.append({"Symbols": "".join(symbols)})
            code = slots[ch]
        events += tap(code)
    if shifted:
        events.append(key(SHIFT, False))
    return events


def modifiers(names):
    held = []
    for m in names.split("+") if names else []:
        if m.strip().lower() not in MODS:
            raise ValueError(f"unknown_modifier {m}")
        held.append(MODS[m.strip().lower()])
    return held


def combo_events(combo):
    mods, _, last = combo.rpartition("+")
    last = last.strip()
    held = modifiers(mods)
    if last.lower() in NAMED:
        code = NAMED[last.lower()]
    elif last in CHARS:
        code, shift = CHARS[last]
        if shift and not mods:
            held.append(SHIFT)
    elif last.lower() in MODS:
        code = MODS[last.lower()]
    else:
        raise ValueError(f"unknown_key {last}")
    return [key(m, True) for m in held] + tap(code) + [key(m, False) for m in reversed(held)]


def motion(x, y):
    return {"Motion": {"x": float(x), "y": float(y)}}


def button(code, pressed):
    return {"Button": {"button": code, "pressed": pressed}}


def click_events(x, y, name="left", count=1):
    code = BUTTONS[name]
    return [motion(x, y)] + [button(code, True), button(code, False)] * count


def publish(character, name):
    """Hands these tables to the native ingress."""
    for ch, (code, shift) in CHARS.items():
        character(ord(ch), code, shift)
    for table, modifier in ((NAMED, False), (MODS, True)):
        for text, code in table.items():
            name(text.encode(), code, modifier)
