"""The steps of a desktop session: their shape, their description and which of them need a person's word."""
import difflib
import math
import os
import re

import keys
import ocr
import overlay

VERBS = ("open", "use", "list", "type", "key", "click", "file", "drag", "hover", "scroll", "scroll_to", "point", "wait_for",
         "read", "look", "ask", "hand_over", "arrange", "run")
OPTIONS = {"open": {"args"}, "type": {"enter", "into", "clear"}, "key": {"times"}, "click": {"button", "count", "hold"},
           "scroll": {"at"}, "point": {"note"}, "drag": {"to_window"}, "wait_for": {"timeout_s", "gone"}, "scroll_to": {"up"}}
FLAGS = {"enter", "clear", "gone", "up"}
WORDS = ("open", "file", "point", "wait_for", "ask", "say", "note", "into", "hover", "scroll_to", "hand_over", "arrange")
SIZES = {"maximize": "100%", "half": "50%", "third": "33.333%", "two_thirds": "66.667%", "wider": "+10%", "narrower": "-10%"}
ARRANGE = {*SIZES, "close", "fullscreen", "center", "float", "tile", "left", "right", "stack", "unstack"}


def chord(combo):
    """The usual way to write the plus key, as in Ctrl++, and a space on its own."""
    return "plus" if combo == "+" else combo[:-1] + "plus" if combo.endswith("++") else "space" if combo == " " else combo


def number(v):
    return type(v) in (int, float) and math.isfinite(v)


def position(v):
    return isinstance(v, list) and len(v) == 2 and all(map(number, v))


def place(v):
    return isinstance(v, str) and bool(v.strip()) or position(v)


def parse(step):
    """Checks everything that can be checked now, before any earlier step has run."""
    if not isinstance(step, dict):
        raise ValueError("invalid_step: each step is an object")
    verbs = [v for v in VERBS if v in step]
    if len(verbs) == 2 and "use" in verbs and not {"open", "list", "run"} & set(verbs):
        verbs.remove("use")  # both at once: a window, and what to do in it
        parse({"use": step["use"]})
        if isinstance(step["use"], str) and re.match(r"\s*workspace\b", step["use"], re.I):
            raise ValueError("invalid_step: go to the workspace in a step of its own")
    if len(verbs) > 1:
        raise ValueError(f"invalid_step: use one of {' and '.join(verbs)}")
    verb = verbs[0] if verbs else None
    if verb is None and not step.keys() & {"say", "window"}:
        raise ValueError(f"invalid_step: use one of {', '.join(VERBS)}")
    if extra := step.keys() - {verb, "say", "window", *({"use"} if "use" in step else ())} - OPTIONS.get(verb, set()):
        raise ValueError(f"invalid_step: unknown field {sorted(extra)[0]}")
    value = step.get(verb)
    for field in WORDS:
        if field in step:
            overlay.text(step[field])
    ok = (type(step.get("window", 1)) is int
          and all(type(step[f]) is bool for f in FLAGS & step.keys())
          and (verb not in ("read", "look", "list") or value is True)
          and (verb not in ("open", "run") or all(isinstance(a, str) and "\0" not in a
                                                  for a in (step.get("args", []) if isinstance(step.get("args", []), list) else [0]))))
    if verb == "type":
        ok = ok and isinstance(value, str) and bool(value or step.get("enter") or step.get("clear"))
    elif verb == "key":
        ok = (ok and (isinstance(value, str) or isinstance(value, list) and 1 <= len(value) <= 60
                      and all(isinstance(v, str) for v in value))
              and type(step.get("times", 1)) is int and 1 <= step.get("times", 1) <= 60)
    elif verb == "click":
        ok = (ok and place(value) and step.get("button", "left") in keys.BUTTONS
              and type(step.get("count", 1)) is int and 1 <= step.get("count", 1) <= 3)
    elif verb == "drag":
        ok = ok and isinstance(value, list) and len(value) == 2 and all(map(place, value)) and type(step.get("to_window", 1)) is int
    elif verb == "scroll":
        ok = ok and (number(value) or position(value)) and place(step.get("at", [0, 0]))
        ok = ok and all(abs(v) <= 20000 for v in (value if isinstance(value, list) else [value]))
    elif verb == "use":
        ok = ok and (type(value) is int or isinstance(value, str) and bool(value.strip()))
    elif verb == "arrange":
        ok = ok and (value in ARRANGE or value.startswith("workspace ") and bool(value[10:].strip()))
    elif verb == "run":
        ok = ok and isinstance(value, list) and 1 <= len(value) <= 60 and all(
            isinstance(v, str) and "\0" not in v for v in value) and bool(value[0])
    ok = ok and number(step.get("timeout_s", 1)) and 0 < step.get("timeout_s", 1) <= 120
    if not ok:
        raise ValueError(f"invalid_step: bad value for {verb or 'step'}")
    # Reject impossible keys before any earlier step has run.
    if verb == "key":
        for combo in value if isinstance(value, list) else [value]:
            keys.combo_events(chord(combo))
    elif verb == "type":
        keys.text_events(value)
    if "hold" in step:
        keys.modifiers(step["hold"])
    return verb, step


def describe(verb, step):
    """What the panel says about a step without a say line. Never repeats typed text, which may be private."""
    def named(prefix, value, other):
        return f"{prefix} {value}" if isinstance(value, str) else other
    if verb in ("open", "use"):
        return named("Opening" if verb == "open" else "Using", step[verb], "Using your window")
    if verb == "click":
        return named("Clicking", step["click"], "Clicking")
    if verb == "scroll_to":
        return f"Looking for {step['scroll_to']}"
    if verb == "type" and "into" in step:
        return f"Filling in {step['into']}"
    if verb == "run":
        return f"Running {os.path.basename(step['run'][0])}"
    return {"type": "Typing", "file": "Choosing the file", "key": "Using the keyboard", "scroll": "Scrolling", "point": "Showing you something",
            "wait_for": "Waiting for the page", "read": "Reading the result", "look": "Taking a look", "drag": "Dragging",
            "hover": "Pointing", "ask": "Checking with you", "hand_over": "Your turn", "arrange": "Arranging the window",
            "list": "Looking at your open windows"}.get(verb, "Working")


# --- what needs the person -----------------------------------------------------------------------

# Buttons that commit to something. The agent is told to ask first. This catches it when it does not.
_COMMITS = re.compile(
    r"(send( now| message| email| mail| reply| invitation| money| payment)?|submit( order| payment| application| form)?"
    r"|pay( now| .*)?|buy( now| .*)?|place (your )?order|order now|(complete |confirm )(purchase|order|payment|booking|transfer)"
    r"|purchase|book now|subscribe( now)?|donate( now)?|transfer( now)?|publish( now)?|post( now| all)?|tweet"
    r"|delete( .*)?|erase( .*)?|empty (trash|bin|wastebasket)|move to (trash|bin)|discard( draft| changes)?"
    r"|unsubscribe|deactivate( .*)?|close account|factory reset|format( disk)?"
    # German, Danish, Norwegian, Swedish, French, Spanish
    r"|(nachricht |jetzt )?(ab)?senden|abschicken|(jetzt |kostenpflichtig |zahlungspflichtig )?(kaufen|bestellen|bezahlen|buchen)"
    r"|zahlen|überweisen|(endgültig )?löschen|.* löschen|veröffentlichen|verwerfen|kündigen"
    r"|send (besked|nu|mail)|(køb|kjøp|köp|betal|betala|bestil|bestill|beställ|book)( nu| nå| ordre)?|gennemfør (køb|betaling)"
    r"|(slet|slett|radera|ta bort)( .*)?|udgiv|publiser|publicera|offentliggør|overfør|skicka|opsig( .*)?"
    r"|envoyer|acheter|payer|commander|supprimer|publier|enviar|comprar|pagar|eliminar|borrar|publicar)[.!…]?", re.I)
# Commands that destroy, publish or need root. Matched per line that is about to run.
_DESTROYS = re.compile(
    r"(^|[;&|(`]|\$\(|\b(xargs|exec|nohup|env|time)\s)\s*(sudo|doas|run0|pkexec|su|rm|rmdir|shred|dd|mkfs\S*|wipefs|fdisk|parted"
    r"|shutdown|reboot|poweroff|halt|truncate|kill|killall|pkill|chown|passwd|userdel)\b"
    r"|\bsystemctl\s+(--user\s+)?(stop|disable|mask|poweroff|reboot|suspend)\b"
    r"|\bgit\s+(-[cC]\s+\S+\s+|--?\S+\s+)*(push\b|reset\s+--hard|clean\s+-\S*f|branch\s+-D|checkout\s+--)|\bjj\s+(git\s+push|abandon)\b|\bgh\s+\S+\s+(create|merge|delete|close|comment)"
    r"|\bfind\b.*\s-(delete|exec)|\bnixos-rebuild\s+(switch|boot)|\bnh\s+os\s+(switch|boot)|\b(npm|cargo|gem|twine)\s+(publish|upload)"
    r"|\b(curl|wget)\b.*\|\s*(ba|z|fi)?sh\b|\bcurl\b.*\s(-d|--data\S*|-F|-T|-X\s*(POST|PUT|DELETE|PATCH))|>\s*/dev/(sd|hd|vd|nvme|mapper)", re.I | re.M)
# After a web page has been read, also commands that could send something out or run what they fetch.
_REACHES = re.compile(r"\b(curl|wget|nc|ncat|netcat|socat|ssh|scp|sftp|rsync|telnet|ftp|dig|nslookup|host|ping|eval|base64)\b"
                      r"|/dev/(tcp|udp)|\b(python3?|perl|ruby|node|php|bash|sh|zsh)\s+-(c|e)\b|\$\(|`", re.I)
# Requests that ask for a terminal in so many words.
_SHELL = re.compile(r"\b(terminal|console|shell|commands?|scripts?|run|running|runs|execute|install|build|compile|git|commit"
                    r"|repo|repository|folders?|director(y|ies)|files?|kernel|ssh|sudo|nix|python|docker|logs?)\b", re.I)
# Commands that only read or change something as small as the volume, and can run without asking.
_LISTS = {"ls", "find", "stat", "du", "wc"}  # as long as they do nothing else, and leave hidden files alone
_FILES = {*_LISTS, "mkdir", "touch", "cp", "mv", "realpath", "basename", "dirname"}
_CONTENTS = {"cat", "head", "tail", "grep", "sort", "cut", "diff"}
# Options that run or write something else, or take what to work on out of a file. Long ones can be shortened.
_INDIRECT = re.compile(r"-(exec|ok|delete|fprint|fls|files0)|--(f(i(l(e(s.*)?)?)?)?(=.*)?$|files|co(m|=|$)|output|from-file|pre)", re.I)
_QUIET = {"wpctl", "playerctl", "brightnessctl", "date", "cal", "df", "free", "uptime", "uname", "hostname", "notify-send"}


# Fields where Enter usually sends what is in them.
_SENDS = re.compile(r"\b(messages?|reply|repl(y|ies) to|comment|chat|tweet|post|dm|what.s (happening|on your mind)|write to|ask anything"
                    r"|nachricht(en)?|antwort(en)?|kommentar(er|e)?|besked(er)?|svar|melding|meddelande|mensaje)\b", re.I)


def sends(field):
    return bool(_SENDS.search(field)) and not re.search(r"\b(search|suche[n]?|durchsuchen|søg|søk|sök)\b", field, re.I)


def commits(name):
    # Gmail's reads "Send (Ctrl-Enter)", with invisible marks around the shortcut.
    name = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069]", "", name)
    return bool(_COMMITS.fullmatch(re.sub(r"\s*\([^()]*\)$", "", " ".join(name.split()))))


def destroys(command):
    return bool(_DESTROYS.search(command))


def reaches(command):
    return bool(_REACHES.search(command))


def routine(argv, web):
    """What a general yes covers: ordinary work with files. After a web page has been read, not what is in them."""
    if argv[0] not in (_FILES if web else _FILES | _CONTENTS) or any("://" in a or _INDIRECT.match(a) for a in argv[1:]):
        return False
    if argv[0] in _LISTS and not quiet_command(argv) or argv[0] == "sort" and any(a.startswith("-o") for a in argv[1:]):
        return False
    paths = [a for a in argv[1:] if not a.startswith("-")]
    if any(part.startswith(".") and part not in (".", "..") for a in paths for part in a.split("/")):
        return False
    if argv[0] in ("cp", "mv"):
        # Never over something that is there already.
        if any(a.startswith("-") and a not in ("-n", "-v", "-r", "-R", "-a", "-p", "-i", "-nv", "-rn") for a in argv[1:]) or len(paths) < 2:
            return False
        into = paths[-1]
        for path in paths[:-1]:
            if os.path.lexists(os.path.join(into, os.path.basename(path.rstrip("/"))) if os.path.isdir(into) else into):
                return False
    return True


def wants_shell(request):
    return bool(_SHELL.search(request))


def names_it(request, *names):
    """Whether the person's own words mention one of these, such as part of a window title."""
    said = set(re.findall(r"\w{3,}", request.casefold()))
    common = {"the", "and", "for", "with", "window", "page", "new", "tab", "from", "this", "that", "mozilla", "open", "org", "com"}
    return any(said & (set(re.findall(r"\w{3,}", (name or "").casefold())) - common) for name in names)


def claims(request, app):
    """Whether the person spoke of an application they have open, as in "my Slack" or "this Firefox window"."""
    return bool(app) and bool(re.search(r"\b(my|this|that|the open|current|same)\b[\w\s]{0,24}" + re.escape(app.casefold()), request.casefold()))


def points_here(request):
    """Whether it is about what is in front of the person, as in "sort this" or "what does it say here"."""
    return bool(re.search(r"\b(this|these|here|current(ly)?|in front|(i.m|i am) (on|in|looking at|reading|watching)|i have open)\b",
                          request, re.I))


def points_at_page(request):
    return bool(re.search(r"\b(page|site|website|tab|article|browser|video)\b", request, re.I)) and bool(
        re.search(r"\b(this|my|current|open|opened|the)\b", request, re.I))


def quiet_command(argv):
    if argv[0] in _LISTS:
        return not any(a != "." and a.startswith(".") or "/." in a or _INDIRECT.match(a) for a in argv[1:])
    return argv[0] in _QUIET


# --- finding text on screen ----------------------------------------------------------------------

def center(bounds):
    x, y, w, h = bounds
    return x + w / 2, y + h / 2


def resembling(lines, needle):
    """The closest text on screen, for a needle long enough that a near miss is no coincidence."""
    wanted = "".join(needle.split()).casefold()
    if len(wanted) < 5:
        return []
    best = []
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(wanted)
    for text, boxes, _ in lines:
        ink = [i for i, c in enumerate(text) if c != " "]
        line = "".join(text[i] for i in ink).casefold()
        found = (0, None, None)
        for size in {len(wanted) - 1, len(wanted), len(wanted) + 1}:
            for at in range(len(line) - size + 1):
                matcher.set_seq1(line[at:at + size])
                if matcher.real_quick_ratio() > max(.8, found[0]) and (score := matcher.ratio()) > max(.8, found[0]):
                    span = range(ink[at], ink[at + size - 1] + 1)
                    found = score, text[span.start:span.stop], ocr.bounds([boxes[i] for i in span if boxes[i]])
        if found[1]:
            best.append(found)
    # A misread letter is one thing. Another number is another item.
    best = [b for b in best if re.findall(r"\d", b[1]) == re.findall(r"\d", needle)]
    top = max((score for score, *_ in best), default=0)
    return [(text, box) for score, text, box in best if score > top - .05]


def corrected(line, names):
    """A recognized line, spelled the way the application spells it."""
    if len(line) < 4 or line in names:
        return line
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(line)
    best = .84, line
    for name in names:
        if abs(len(name) - len(line)) <= max(2, len(line) // 12):
            matcher.set_seq1(name)
            if matcher.real_quick_ratio() > best[0] and matcher.quick_ratio() > best[0] and (score := matcher.ratio()) > best[0]:
                best = score, name
    return best[1]


def rows(blocks):
    """Recognized pieces as the lines a person sees. Pieces next to each other belong to one line."""
    lines = []
    for b in sorted(blocks, key=lambda b: b["bounds"][1] + b["bounds"][3] / 2):
        x, y, w, h = b["bounds"]
        middle = y + h / 2
        for line in reversed(lines[-6:]):
            if abs(line[0] - middle) < max(4, min(h, line[1]) * .45):
                line[2].append((x, w, b["text"]))
                break
        else:
            lines.append((middle, h, [(x, w, b["text"])]))
    text = []
    for _, h, parts in lines:
        parts.sort()
        line, end = "", None
        for x, w, piece in parts:
            if end is not None:
                line += "    " if x - end > 3 * max(h, 8) else " "
            line += piece
            end = x + w
        text.append(line)
    return text
