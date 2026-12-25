"""Desktop sessions a person can follow, next to their own work.

A session starts from an MCP client, with an approval card, or from the person's own request on the
panel (`secondseat ask`). In that case agent.py talks to the model.

Several sessions can run at once. At most one is on stage: it brings its windows forward while the
person watches. The others work in windows that are not in front. A session leaves the stage as soon
as the person turns to something else, and no session takes the focus from a person who is typing.
Every window belongs to at most one session.
"""
from contextlib import contextmanager
import collections
import functools
import glob
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import traceback

from apps import catalog, find_app, named_early
import keys
import ocr
import semantic
from niri import Connection, NiriError
import overlay
import debug
import page
from panel import Helper, Panel, arguments, descends, lineage
from steps import (SIZES, center, chord, claims, commits, corrected, describe, destroys, names_it, parse, routine, points_at_page, points_here,
                   quiet_command, reaches, resembling, rows, sends, wants_shell)

TTL_S = 900  # an MCP session
OWN_TTL_S = 3600  # the person's own session, renewed with every request
IDLE_S = 300
SHIELD_S = 8  # how long it stays between two calls, because taking it away can close a menu
REPLY_S = 40  # how long an answer stays open for a follow-up
KEEP_S = 900  # how long a closed conversation can still be continued
ASK_S = 45  # below the usual 60 s limit of an MCP client
OWN_ASK_S = 600
GLIDE_MS = 260
MAX_SESSIONS = 6
PICTURE = 1568  # the longest side that models look at without scaling it down
USED = "person_used_window: the person did something in this window. Look at what is there now before you continue"
MENU = {"menu item", "check menu item", "radio menu item"}
RETURN = re.compile(r"((ctrl|control|shift|alt)\+)*(return|enter|kp_enter)|ctrl\+[jmo]")
DIALOGUE = re.compile(r"\.?(n?vim?|vimx?|nano|micro|emacs.*|hx|helix|python[\d.]*|ipython\d?|bpython|node|deno|bun|irb|ghci|psql|mysql"
                      r"|sqlite3|redis-cli|ssh|mosh.*|less|more|man|bat|top|htop|btop|tmux.*|screen|zellij|fzf|gdb|lldb|lazygit|gitui"
                      r"|ranger|yazi|lf|mc|claude|codex|pi|opencode|gemini|bash|zsh|fish|nu|sh)(-wrapped)?")
DATE = re.compile(r"(?:(?P<year>\d{4})-(?P<month>\d\d)-(?P<day>\d\d))?[T ]?(?:(?P<hour>\d\d):(?P<minute>\d\d))?")
# The fields of a date, by how their names begin in some languages.
PARTS = dict(year=("year", "år", "jahr", "ann", "año"), month=("month", "måned", "månad", "monat", "mois", "mes"),
             day=("day", "dag", "tag", "jour", "día"), hour=("hour", "time", "timm", "stunde", "heure", "hora"),
             minute=("minut",), half=("am/pm", "am", "pm"))
CHOICE = re.compile(r"(?:^|\0)--?(?:chooser-file|choosefiles?|selection-path)[=\0]([^\0]+)")  # yazi, ranger, lf
FILES = re.compile(r"^(open|save|choose|select|upload|import|export)\b.*\b(files?|folders?|as|images?|documents?|page)\b|^(file upload|save|save as|open)$"
                   r"|^(åbn|gem|vælg|gem som|datei(en)?|öffnen|speichern|ordner|enregistrer|ouvrir|abrir|guardar)\b", re.I)
CHOOSES = re.compile(r"\b(open|save|choose|select|åbn|gem|vælg|öffnen|speichern|auswählen|ouvrir|enregistrer|abrir|guardar)\b", re.I)
PORTALS = re.compile(r"xdg-desktop-portal|org\.freedesktop\.impl\.portal", re.I)


def shell_state(pid):
    """Whether the one shell of a terminal is waiting for input. None if this is not such a window."""
    shells = []
    try:
        for path in glob.glob(f"/proc/{pid}/task/*/children"):
            with open(path) as f:
                for child in map(int, f.read().split()):
                    with open(f"/proc/{child}/stat") as stat:
                        state, _, group, session, tty, foreground, *_ = stat.read().rsplit(")", 1)[1].split()
                    if int(session) == child and int(tty):
                        shells.append((child, state == "S" and group == foreground))
        if len(shells) != 1:
            return None
        child, waiting = shells[0]
        # A startup file or a prompt can still be running something.
        with open(f"/proc/{child}/task/{child}/children") as f:
            return waiting and not f.read().strip()
    except (OSError, ValueError):
        return None


@functools.lru_cache(64)
def web_based(pid):
    """Electron applications, and browsers under another name."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            command = f.read(4096).lower()
        return any(mark in command + os.readlink(f"/proc/{pid}/exe").lower().encode() for mark in (b"electron", b"app.asar", b"chrom"))
    except OSError:
        return False


@functools.lru_cache(64)
@functools.lru_cache(64)
def chromium_inside(program):
    """Whether a program is Chromium or Electron, or a launcher that ends up at one."""
    seen, level = set(), [os.path.realpath(program)]
    for _ in range(5):  # a wrapper around a script around a sandbox
        below = []
        for path in level[:40]:
            if path in seen:
                continue
            seen.add(path)
            # Nix has a directory per package. Elsewhere the program is next to its files.
            package = re.match(r"/nix/store/[^/]+(?=/|$)", path)
            for where in ("/", "/*/", "/*/*/", "/*/*/*/") if package else ():
                # OBS and Zoom have the first of these too, for a browser inside, but not the second.
                if any(os.path.isdir(os.path.join(os.path.dirname(p), "resources")) for p in glob.glob(package[0] + where + "chrome_100_percent.pak")):
                    return True
            if re.search(r"/(electron|chromium|chrome)[^/]*$", path) or os.path.exists(os.path.dirname(path) + "/resources/app.asar"):
                return True
            try:
                if not os.path.isfile(path) or os.path.getsize(path) > 1 << 18:
                    continue
                with open(path, "rb") as f:
                    text = f.read()
            except OSError:
                continue
            if b"ELECTRON_" in text or b"app.asar" in text:
                return True
            name = re.split(r"[-_.]", os.path.basename(program))[0].casefold()
            below += [p for p in dict.fromkeys(os.path.realpath(os.fsdecode(m)) for m in re.findall(rb"/(?:nix/store|opt|usr/lib)/[^\s\"':;$)\0]+", text))
                      if "electron" in p.casefold() or len(name) > 1 and name in p.casefold()]
        level = below
    return False


def started_by(pid, leader):
    """Whether this process belongs to what was started as `leader`, also after the program has replaced itself."""
    try:
        return os.getsid(pid) == leader
    except (OSError, TypeError):
        return False


def from_portal(window):
    """Whether the desktop opened this window for another application, such as a file dialog. That can also be a file
    manager in a terminal."""
    return bool(PORTALS.search(window["app_id"] or "") or any(PORTALS.search("".join(arguments(p)[:1])) for p in lineage(window["pid"])))


def answer_file(window):
    """A file manager in a terminal that has been asked to choose a file: its process, where it writes the choice, and
    whether that is for saving."""
    for entry in os.listdir("/proc"):
        if entry.isdigit() and (found := CHOICE.search("\0".join(arguments(entry)[1:]))) and descends(int(entry), window["pid"]):
            for argv in map(arguments, lineage(window["pid"])):  # termfilechooser: multiple directory save path out
                if found[1] in argv[4:]:
                    return int(entry), found[1], argv[argv.index(found[1], 4) - 2] == "1"
            return int(entry), found[1], False
    return None


def kitty_text(path):
    """What is on the screen of a Kitty that was started with a control socket of its own, exactly."""
    command = {"cmd": "get-text", "version": [0, 26, 0], "no_response": False, "payload": {"extent": "screen"}}
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        sock.connect(path)
        sock.sendall(b"\x1bP@kitty-cmd" + json.dumps(command).encode() + b"\x1b\\")
        reply = b""
        while not reply.endswith(b"\x1b\\"):
            if not (chunk := sock.recv(1 << 16)):
                break
            reply += chunk
    reply = json.loads(reply[reply.index(b"{"):reply.rindex(b"}") + 1])
    if not reply.get("ok"):
        raise ValueError("no_text")
    return reply["data"].rstrip()


class Card:
    """A question to the person. One is shown at a time, the rest wait their turn."""

    def __init__(self, session, kind, **fields):
        self.session, self.kind, self.fields = session, kind, fields
        self.id = os.urandom(4).hex()
        self.answer = None
        self.shown = False
        self.since = 0  # when it came up
        self.focused = False  # has the keyboard, after the hotkey


def in_dialogue(pid):
    """Whether the program in front of the shell is one that waits for the person, such as an editor. It does not end by itself."""
    try:
        for path in glob.glob(f"/proc/{pid}/task/*/children"):
            with open(path) as f:
                for child in map(int, f.read().split()):
                    with open(f"/proc/{child}/stat") as stat:
                        foreground = int(stat.read().rsplit(")", 1)[1].split()[5])
                    if foreground > 0 and foreground != child:
                        with open(f"/proc/{foreground}/comm") as comm:
                            return bool(DIALOGUE.fullmatch(comm.read().strip()))
    except (OSError, ValueError, IndexError):
        pass
    return False


class NothingPasted(NiriError):
    pass


class Moved(Exception):
    """A dialog opened over the window of this step."""


class Early:
    """An application that is opening while the person is still talking."""

    def __init__(self, app):
        self.app = app
        self.window = self.control = None
        self.ready = threading.Event()
        self.over = False


class Session:
    def __init__(self, goal, apps):
        self.id = os.urandom(8).hex()
        self.goal, self.apps = goal, apps
        self.record = None  # what is kept of it for debugging
        self.noted_at = 0
        self.said = goal  # all requests of the conversation
        self.grant = None
        self.where = None  # "watch" on stage, or "background"
        self.aside = False  # left the stage because the person turned to something else
        self.early = None  # opened while the person was still talking
        self.prompted = False  # requested on the panel, by the person
        self.working = False  # the model has not answered yet
        self.resting = False  # closed, but the person can continue the conversation
        self.phase, self.say, self.step, self.total = "", "", 0, 0
        self.trail = collections.deque(maxlen=30)  # what it did, in its own words
        self.interrupt = False
        self.web = self.vouched = False  # has read a web page, and may use a terminal regardless
        self.consented = None  # what the person allowed for the current step
        self.allowed = False  # the person has just said yes to the next step
        self.windows = set()
        self.borrowed = set()  # windows that the person opened
        self.named = set()  # those that they attached or mentioned
        self.pasted = set()  # terminals with something on the line that was not typed
        self.copied = None  # the window and keys of the last copy
        self.waited = {}  # by window: the page whose loading has been waited for
        self.fields = {}  # by window: the name of the field that was typed into last
        self.typing = {}  # by terminal: what was typed and not run yet
        self.sockets = {}  # by window: where Kitty tells its text
        self.behind = {}  # by dialog: the window it came from
        self.news = []  # windows that appeared because of a step
        self.current = None
        self.paused = self.ended = self.hushed = False
        self.done = False  # the person finished what they were asked to do
        self.shared = set()  # app IDs that only listen to the person's own seat
        self.shield = False
        self.front = None
        self.fronted_at = self.acted_at = 0
        self.launching = False
        self.starting = ()  # app IDs of the window that is about to open
        self.touched = 0
        self.typed = None  # the window in which the person used the keyboard, until the agent knows
        self.typed_at = 0, 0  # the first and last of those keys
        self.gone = None, None, 0  # the last of its windows that closed, its process, and when
        self.sent_at = self.fresh_at = 0  # when it last used the mouse or keyboard, and last opened an application
        self.launched = None, None, 0  # the last window that `open` got, what started it, and until when it can be a splash screen
        self.listed = None, []  # the window that was read last, and its controls then
        self.trusted = False  # the person has allowed all commands for this request
        self.pids = {}  # of its windows, also after they have closed
        self.begun = set()  # windows that something has been typed in
        self.picked = None  # the window where the last step has chosen from a list
        self.list = None  # the drop-down list that the last step has opened
        self.began = self.aside_at = 0
        self.caller = None  # tells when the agent has gone away in the middle
        self.visited = None  # the window in which the person moved the mouse between two calls
        self.left_as = {}  # by window: its condition at the end of the last call
        self.pointing = False  # a click or drag is under way
        self.next_grant = None  # takes over once the current run has ended
        self.unsettled = None  # what to wait for before looking at the window again
        self.guard = None  # the compositor's fence around the current input
        self.sent = 0  # inputs delivered by the current step
        self.human_at = 0
        self.used_at = time.monotonic()
        self.running = threading.Lock()

    @property
    def on_stage(self):
        return self.where == "watch" and not self.ended and not self.resting and self.grant is not None


class Live:
    def __init__(self, daemon, directory):
        self.daemon, self.niri = daemon, daemon.niri
        self.directory = directory
        self.panel = Panel(directory, self.pressed, self.lost)
        self.changed = threading.Condition(threading.RLock())
        self.sessions = {}
        self.main = None  # the person's own session
        self.record = None  # what is kept of their conversation for debugging, from the hotkey on
        self.cards = []
        self.prompt = None  # what the prompt or the answer to it shows
        self.helper = None
        self.origin = None
        self.apps = []
        self.context = {}
        self.early = None
        self.interrupted = False, ""  # whether it was paused before the hotkey, and what it showed
        self.launches = threading.Lock()
        self.hand = (0, None, None)  # the last physical input: when, window, device
        self.focused = self.home = None  # the window with the focus, and the last one of the person's own
        self.requested = (0, None)  # the last window that we have asked the compositor to focus
        self.requests = collections.deque(maxlen=12)  # and those before it
        self.stray = (0, None)  # a single key in an agent's window that had just come to the front
        self.moved = (0, None)  # when the person last went to a window of their own, and which
        self.asked_at = 0  # when the prompt was opened or used
        self.typed_at = (0, None)  # the last key press in a window that no session has
        self.excused = 0  # keys until then that no window got were meant for the panel
        self.left = None  # the window with focus before a session took it
        self.events = collections.deque()
        self.wake, self.waker = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        self.closed_at = 0
        self.opened = None, 0  # the newest window, and when it came
        self.travelled = 0  # when an agent last went to another workspace
        self.following = False
        self.niri.listeners.add(self.heed)

    # --- for debugging --------------------------------------------------------------------------

    def debugging(self, words):
        """`secondseat debug on|off|open`. Without a word, how it is."""
        if words not in ([], ["on"], ["off"], ["open"], ["status"]):
            raise ValueError("usage: secondseat debug [on|off|open|status]")
        if words in (["on"], ["off"]):
            debug.switch(words == ["on"])
            self.render()
        if words == ["open"]:
            path = debug.pages()
            browser = find_app(catalog(), "browser")
            subprocess.Popen([*browser["argv"], "file://" + path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        return debug.status()

    def recording(self, record, **about):
        """The one that is going on, or a new one. None unless the person wants them."""
        if not debug.enabled():
            return None
        if record is None:
            record = debug.Recording()
            record.log("begins", version=os.path.dirname(os.path.abspath(__file__)), **about)
        return record

    def note(self, s, event, **fields):
        if record := s.record if s else self.record:
            record.log(event, **fields)

    def snapshot(self, s, wid, when):
        """The window as the next step finds it. Only windows of the session."""
        if not s.record or not debug.enabled() or wid not in s.windows or wid not in self.niri.windows:
            return
        try:
            w, h = self.niri.windows[wid]["layout"]["window_size"]
            image = self.daemon.observe("/", "capture", {"include-image": True,
                                                         "max-width": str(max(1, round(w * self.factor(s, wid))))}, wid, s.grant)
        except (NiriError, OSError, ValueError, KeyError):
            return  # closed, locked or stopped
        if hasattr(image, "metadata"):
            self.note(s, when, window=wid, size=[w, h], picture=s.record.numbered("window", ".png", image.data))

    # --- what the panel shows -------------------------------------------------------------------

    def prompting(self):
        """The person is about to say something. An answer that is only shown makes way for a question."""
        return bool(self.prompt) and (self.prompt["phase"] == "prompt" or self.prompt.get("secret", False) or not self.cards)

    def render(self):
        with self.changed:
            own = self.main if self.main and not self.main.resting else None
            card, focused = None, False
            for c in self.cards:
                c.shown = c.shown and c is self.cards[0] and not self.prompting()
            if self.prompting():
                card = dict(self.prompt, kind=self.prompt["phase"])
            elif self.cards:
                c = self.cards[0]
                if not c.shown:
                    c.shown, c.since = True, time.monotonic()
                focused = c.focused
                card = dict(c.fields, kind=c.kind, id=c.id, session=c.session.id, waiting=len(self.cards) - 1)
            rows = []
            stage = self.stage()
            for s in self.sessions.values():
                if s.phase and not (self.prompt and s is own) and not (card and card.get("session") == s.id):
                    rows.append(dict(id=s.id, phase=s.phase, say=s.say[:400], step=s.step, total=s.total, where=s.where,
                                     aside=s.aside, own=s.prompted, trail=list(s.trail)[-8:]))
            rows.sort(key=lambda r: (r["where"] != "watch", not r["own"]))
            state = {}
            if card or rows:
                recorded = [s.record for s in self.sessions.values() if s.phase] + [self.record if self.prompt else None]
                state = dict(card=card, focused=focused, sessions=rows, screen=self.screen(card, stage),
                             debug=any(recorded) and debug.enabled(),
                             mic=bool(own and self.prompt is None and own.working and self.mic),
                             shield=bool(stage and stage.shield and not card),
                             glow=bool(stage and stage.phase in ("working", "thinking") and not self.prompt))
            self.panel.show(state)

    mic = False  # listening for a spoken "stop" during the work

    def stage(self):
        return next((s for s in self.sessions.values() if s.on_stage), None)

    def screen(self, card, stage):
        """The output that the person is looking at, or the one where the work is."""
        wid = stage.current if stage and not card else None
        space = self.niri.windows.get(wid, {}).get("workspace_id")
        if space is None:
            return next((w["output"] for w in self.niri.workspaces.values() if w["is_focused"]), None)
        return self.niri.workspaces.get(space, {}).get("output")

    def tell(self, s, phase=None, say=None, **fields):
        with self.changed:
            if s.ended or s.resting:
                return
            if phase is not None:
                if phase != s.phase:
                    self.note(s, "state", now=phase, say=say, where=s.where)
                s.phase = phase
            if say is not None and say != s.say:
                s.say = say
            for name, value in fields.items():
                setattr(s, name, value)
            self.render()

    def lost(self):
        """The panel is gone, and with it Stop."""
        with self.changed:
            sessions = list(self.sessions.values())
            self.close_prompt()
            self.changed.notify_all()
        for s in sessions:
            self.finish(s, "", "")

    def prepare(self):
        """The panel, ready to be shown. Starting it takes most of a second."""
        with self.changed:
            if not self.panel.alive():
                self.panel.start()

    def close_prompt(self):
        """Whatever ends the prompt also ends listening."""
        early, self.early = self.early, None
        if early:
            early.over = True
            threading.Thread(target=self.put_away, args=(early,), daemon=True).start()
        if self.prompt and self.helper:
            self.helper.send(listen=False)
        self.prompt = None

    # --- the person's own request ---------------------------------------------------------------

    def ask(self, text=None, instead=False):
        """The hotkey. Opens the prompt, also over a running session. Pressed again, it starts or ends listening."""
        self.niri.check_window(None)
        with self.changed:
            if text is None and not instead and not self.prompting() and self.cards and not self.cards[0].focused:
                # A question is on screen. The hotkey is how to answer it without the mouse. A panel that is
                # still starting would take the keyboard later, when the person no longer expects it.
                self.cards[0].focused = self.panel.conn is not None
                self.render()
                return {"answering": self.cards[0].kind}
            if self.prompt and self.prompt.pop("unasked", False) and text is None:
                if self.prompt.pop("left", False):
                    self.look_around()
                self.render()  # now with the keyboard
                return {"listening": self.prompt.get("listening", False)}
            if self.prompt and self.prompt["phase"] == "prompt" and text is None:
                listening = self.prompt.get("listening", False)
                self.helper.send(listen=not listening, keep=True)
                return {"listening": not listening}
            s = self.main
            if s and s.working and not s.resting:
                self.interrupted = s.paused, s.phase
                self.hold(s)
                s.used_at = time.monotonic()
            if s and s.typed and s.typed_at[1] - s.typed_at[0] < .3 and time.monotonic() - s.typed_at[1] < 2:
                s.typed = None  # that was the hotkey
            if not self.helper:
                self.apps = catalog()
                self.helper = Helper(self.directory, self.heard)
            self.record = self.recording(self.record)
            self.note(None, "hotkey", front=(self.niri.windows.get(self.niri.focused) or {}).get("app_id"), text=text)
            for c in self.cards:
                c.focused = False
            self.prompt = dict(phase="prompt", error="", reply="", listening=False, hearing=False, partial="", heard_id=0,
                               resume=s.goal[:200] if s and s.resting else "", spoken=False)
            self.look_around()
            self.follow()
            if text is not None:
                self.submit(text, False)
                return {"started": True}
            self.helper.send(listen=not instead, context=self.context, debug=self.record and self.record.path)
            self.render()
            return {"listening": not instead}

    def look_around(self):
        """What the request can be about."""
        self.asked_at = time.monotonic()
        self.origin = self.niri.focused if self.niri.focused in self.niri.windows else None
        window = self.niri.windows.get(self.origin, {})
        attached = self.main and self.origin in self.main.windows or self.owner(self.origin)
        self.prompt["window"] = "" if attached else window.get("title") or window.get("app_id") or ""
        self.context = dict(apps=[a["name"] for a in self.apps][:120], open=self.overview())

    def overview(self):
        """Which applications are open, without the titles of their windows."""
        names = collections.Counter(self.name(w) for w in self.niri.list_windows())
        text = ", ".join(f"{name} ({n} windows)" if n > 1 else name for name, n in sorted(names.items()))
        front = self.niri.windows.get(self.origin)
        return f"{text}. In front: {self.name(front)}" if front else text

    def submit(self, text, attach, fresh=False, spoken=False):
        text = text.replace("\0", "").strip()[:8000]
        with self.changed:
            if not text or not self.helper or not self.prompt:
                return
            s = self.main
            if s and fresh:
                self.drop(s)
                s = None
            if s is None:
                s = self.main = Session(text, self.apps)
                s.prompted = True
                self.sessions[s.id] = s
            if s.grant is None or not s.working or s.resting:
                # Every request gets the full time, also a late follow-up.
                old = s.grant
                reply = self.daemon.dispatch("/", ["grant", "create", "--ttl", str(OWN_TTL_S), "--scope",
                                                   json.dumps({"allow": ["observe", "act"]})])
                fresh_grant = self.daemon.grants[reply["grant_id"]]
                if s.running.locked():
                    if s.next_grant:
                        self.retire(s.next_grant)
                    s.next_grant = fresh_grant
                else:
                    s.grant = fresh_grant
                if old:
                    self.retire(old)
            s.resting = s.paused = s.hushed = s.allowed = s.trusted = False
            self.cards = [c for c in self.cards if c.session is not s]  # they were about the old plan
            self.changed.notify_all()
            taken = {w for other in self.sessions.values() if other is not s and not other.ended for w in other.windows}
            s.windows -= taken  # meanwhile
            if s.current in taken:
                s.current = None
            s.goal, s.said = text, f"{s.said}\n{text}"[-4000:]
            s.record = self.record = self.recording(self.record)
            self.note(s, "request", text=text, spoken=spoken, attached=attach, fresh=fresh, context=self.context.get("open"))
            s.trail.clear()
            self.take_stage(s)
            attach = attach and self.origin in self.niri.windows and self.owner(self.origin) in (None, s)
            if attach:
                s.windows.add(self.origin)
                s.borrowed.add(self.origin)
                s.named.add(self.origin)
                s.current = self.origin
            if points_here(text) and self.origin in self.niri.windows:
                s.named.add(self.origin)
            if s.early:
                threading.Thread(target=self.put_away, args=(s.early,), daemon=True).start()
            s.early, self.early = self.early, None
            s.working = True
            s.used_at = time.monotonic()
            context = self.context
            if s.typed:
                context = dict(context, open=f"{context['open']}. I typed in window {s.typed} since you last looked")
            s.human_at, s.typed = 0, None
            s.interrupt = s.running.locked()
            self.excused = time.monotonic() + .4
            self.helper.send(message=text, session=s.id, attached=attach, fresh=fresh, spoken=spoken, context=context,
                             debug=self.record and self.record.path)
            self.prompt = None
            self.tell(s, "thinking", "Thinking", step=0, total=0)

    def retire(self, grant):
        """Ends it now. Only the wait for what is under way happens elsewhere."""
        with grant.idle:
            grant.revoked = True
            grant.audit.stop(grant._cancel_fd)
        threading.Thread(target=self.daemon.revoke, args=(grant,), daemon=True).start()

    def take_stage(self, s):
        for other in self.sessions.values():
            if other is not s and other.on_stage:
                self.step_aside(other)
        s.where, s.aside, s.front = "watch", False, None

    def cancel(self):
        """Escape in the prompt. A running session continues."""
        with self.changed:
            s = self.main
            if self.helper:
                self.helper.send(listen=False)
            self.prompt = None
            if s and s.working and not s.resting:
                s.paused, phase = self.interrupted
                self.excused = time.monotonic() + .4
                keep = phase if phase in ("paused", "hand") else "working" if s.running.locked() else "thinking"
                self.tell(s, keep)
            else:
                self.leave()

    def leave(self):
        """Closes the panel right away, with no closing message. The conversation can be continued."""
        with self.changed:
            if self.helper:
                self.helper.send(hush=True)
            self.close_prompt()
            if self.main and not self.main.resting:
                self.rest(self.main)
            elif self.helper and not self.main:
                self.helper.close()
                self.helper = self.record = None
            self.render()

    def rest(self, s, say=""):
        with self.changed:
            if s.resting or s.ended:
                return
            if say:
                s.phase, s.say = "stopped", say
                threading.Timer(5, self.fade, (s,)).start()
            else:
                s.phase = ""
            s.working = s.shield = s.paused = s.allowed = False
            s.resting = True
            s.used_at = time.monotonic()
            if self.helper:
                self.helper.send(stop=True)
            self.cards = [c for c in self.cards if c.session is not s]
            if s.early:
                threading.Thread(target=self.put_away, args=(s.early,), daemon=True).start()
                s.early = None
            for grant in filter(None, (s.grant, s.next_grant)):
                self.retire(grant)
            s.next_grant = None
            self.changed.notify_all()
            self.render()
        threading.Thread(target=self.clear_marks, args=(s,), daemon=True).start()

    def fade(self, s):
        with self.changed:
            if s.resting and s.phase == "stopped":
                s.phase = ""
                self.render()

    def drop(self, s):
        """The person's session is over, and so is its conversation."""
        with self.changed:
            s.ended = True
            if s.early:
                threading.Thread(target=self.put_away, args=(s.early,), daemon=True).start()
                s.early = None
            if s.grant:
                self.retire(s.grant)
            self.sessions.pop(s.id, None)
            if self.main is s:
                self.main = None

    def heard(self, helper, event):
        """Something from agent.py."""
        with self.changed:
            if helper is not self.helper:
                return
            s = self.main
            live = s if s and not s.resting else None
            if event is None or event.get("final") or "error" in event or event.keys() & {"command", "steer"}:
                self.note(None, "answer" if event else "agent ended", **(event or {"error": "its process stopped"}))
            if event is None:
                self.helper = self.record = None
                event = {"error": "The agent process stopped. Press the hotkey to start again."}
                if live:
                    self.reply(live, event)
                    self.drop(live)  # its conversation is gone
                elif self.prompt:
                    self.prompt.update(event, listening=False)
                    self.render()
                return
            prompting = self.prompt and self.prompt["phase"] == "prompt"
            if "command" in event:
                self.command(live, event["command"])
            elif event.get("listen") and "reply" not in event:
                self.converse()
            elif "mic" in event:
                self.mic = event["mic"]
                self.render()
            elif "steer" in event:
                # Said during the work. Show it like any other request, with the moment to hold it back.
                if live and live.working and not self.prompt:
                    self.ask()
                    self.helper.send(listen=False)
                    self.prompt.update(heard=event["steer"], heard_id=1, spoken=True, listening=False)
                    self.render()
            elif "reply" in event or "error" in event and (not prompting or event.get("final")):
                if live and (event.get("final", True)):
                    live.used_at = time.monotonic()
                    live.working = False
                    self.reply(live, event)
                elif live and not prompting:
                    self.tell(live, "thinking", event["reply"][:300])
                elif not live and self.prompt and "error" in event:
                    self.prompt.update(event)
                    self.render()
            elif event.get("thinking"):
                if live and not live.paused:
                    live.used_at = time.monotonic()
                    self.tell(live, "thinking", event.get("say", "Thinking"))
            elif prompting:
                if "heard" in event:
                    event = dict(event, hearing=False, partial="", spoken=True, heard_id=self.prompt["heard_id"] + 1)
                self.prompt.update(event)
                self.render()
                if event.get("partial") and not self.early and not self.prompt.get("unasked") and not (s and s.working and not s.resting):
                    if app := named_early(self.apps, event["partial"]):
                        self.early = Early(app)
                        threading.Thread(target=self.head_start, args=(self.early,), daemon=True).start()

    def head_start(self, early):
        """Opens what the person is asking for while they are still talking. It becomes a window of their request."""
        reply = self.daemon.dispatch("/", ["grant", "create", "--ttl", "60", "--scope", json.dumps({"allow": ["observe", "act"]})])
        grant = self.daemon.grants[reply["grant_id"]]
        try:
            with grant:
                argv, early.control = self.start_command(early.app)
                with self.launches:
                    opened = self.daemon.launch(grant, os.path.expanduser("~"), {
                        "grant": grant.id, "wait-window-ms": 15000, "workspace": "current"}, argv,
                        {w for other in self.sessions.values() for w in other.windows}, early.app["ids"])
            early.window = opened["window_id"]
            with self.changed:
                held = self.prompt and self.prompt["phase"] == "prompt" and not self.prompt.get("unasked")
                if held and not early.over:
                    self.focus(early.window)  # the prompt keeps the keyboard. Later it is up to `present`
        except (NiriError, OSError):
            pass
        finally:
            early.ready.set()
            self.daemon.revoke(grant)
            if early.over:
                self.put_away(early)

    def put_away(self, early):
        """The request turned out to need something else."""
        early.over = True
        # One that the person has begun to use is theirs.
        if early.window in self.niri.windows and not self.owner(early.window) and self.typed_at[1] != early.window:
            try:
                self.niri.control.request({"Action": {"CloseWindow": {"id": early.window}}})
            except NiriError:
                pass

    def start_command(self, app, args=()):
        """How to start it. Kitty also gets a socket on which it tells its text."""
        argv = [*app["argv"], *args]
        if not os.path.isabs(argv[0]):
            argv[0] = shutil.which(argv[0]) or argv[0]
        control = None
        if os.path.basename(argv[0]) == "kitty":
            control = os.path.join(self.directory, f"kitty-{os.urandom(6).hex()}")
            argv[1:1] = ["-o", "allow_remote_control=socket-only", "--listen-on", "unix:" + control]
        elif chromium_inside(argv[0]) and "--force-renderer-accessibility" not in argv:
            argv.insert(1, "--force-renderer-accessibility")  # otherwise it tells nothing about its contents
        return argv, control

    def reply(self, s, event):
        """The answer, open for a follow-up. A prompt that the person has opened meanwhile stays."""
        with self.changed:
            s.phase, s.shield, s.step, s.total = "", False, 0, 0
            if s.early:
                self.put_away(s.early)
                s.early = None
            fields = dict(reply=event.get("reply", ""), error=event.get("error", ""), secret=event.get("secret", False),
                          trail=list(s.trail), aside=s.aside, opened=len((s.windows - s.borrowed) & self.niri.windows.keys()))
            if self.prompt and self.prompt["phase"] == "prompt":
                self.prompt.update(fields)
            else:
                self.prompt = dict(fields, phase="reply", heard_id=0, window="", resume="")
                if event.get("listen"):
                    self.converse()
            self.render()

    def converse(self):
        """It asked something, and the person was speaking. Listen for the answer."""
        if self.prompt and self.prompt["phase"] == "reply" and self.main and not self.main.aside:
            self.prompt.update(phase="prompt", unasked=True, listening=False, hearing=False, partial="", spoken=True)
            self.helper.send(listen=True, context=self.context)
            self.render()

    def command(self, s, word):
        """A spoken word during the work."""
        if not s or not s.working or self.prompt:
            return
        if word == "stop":
            self.rest(s, "Stopped.")
        elif word == "wait" and not s.paused:
            s.hushed = True
            self.pressed({"press": "pause", "session": s.id})
        elif word == "continue" and s.paused and s.hushed:
            self.pressed({"press": "resume", "session": s.id})

    # --- what the person does on the panel ------------------------------------------------------

    def pressed(self, event):
        if "submit" in event:
            return self.submit(event["submit"], *(event.get(k) is True for k in ("attach", "fresh", "spoken")))
        if "secret" in event:
            with self.changed:
                s = self.main
                if self.helper and s and not s.resting and event["secret"].strip():
                    self.prompt, s.working = None, True
                    self.tell(s, "thinking", "Thinking")
                    self.helper.send(secret=event["secret"])
            return
        if "listen" in event:
            if self.helper:
                self.helper.send(listen=event["listen"] is True, context=self.context)
            return
        button = event.get("press")
        if button not in ("hold", "touch"):
            self.note(self.sessions.get(event.get("session")), "pressed", button=button)
        if button == "hold":
            # Reading the answer, or not finished writing. Do not close it meanwhile.
            self.asked_at = time.monotonic()
            if self.main:
                self.main.used_at = time.monotonic()
            return
        if button == "mic":
            if self.helper:
                self.helper.send(commands=not self.mic)
            return
        if button == "return":
            return self.ask() if self.prompt and self.prompt.get("unasked") else None
        if button == "instead":  # typing on a question
            return None if self.prompting() else self.ask(instead=True)
        if button == "tidy":
            with self.changed:
                opened = self.main.windows - self.main.borrowed if self.main else ()
                self.leave()
            for wid in opened:
                try:
                    self.niri.control.request({"Action": {"CloseWindow": {"id": wid}}})
                except NiriError:
                    pass
            return
        if button in ("cancel", "close"):
            return self.cancel() if button == "cancel" else self.leave()
        with self.changed:
            s = self.sessions.get(event.get("session"))
            if button in ("watch", "background", "allow", "always", "deny"):
                card = self.cards[0] if self.cards else None
                # A card can come up under a click that was meant for what is below it.
                if card and card.id == event.get("card") and card.shown and (
                        button != "always" or card.fields.get("general")) and (
                        button == "deny" or time.monotonic() - card.since > .45):
                    card.answer = button
                    self.excused = time.monotonic() + .4
            elif button == "touch":
                # Mouse or key on the shield. Drop it at once and withdraw input that is under way.
                if s := self.stage():
                    s.touched += 1
                    s.human_at = time.monotonic()
                    self.tell(s, shield=False)
                    self.withdraw(s)
            elif button == "stop" and s is None:
                s = self.stage()  # Escape on the shield
            elif s and s.grant and not s.ended and not s.resting:
                if button == "pause":
                    self.hold(s)
                    self.tell(s, "paused", "Paused", shield=False)
                elif button == "resume":
                    s.paused = s.hushed = False
                    self.tell(s, "working" if s.running.locked() else "thinking", "Picking up again")
                elif button == "done":
                    s.done = True
                elif button == "show":
                    self.take_stage(s)
                    self.tell(s)
            self.changed.notify_all()
        if button == "show" and s and s.current in self.niri.windows:
            self.focus(s.current)
        elif button == "stop" and s and s.grant:
            self.finish(s, "stopped", "Stopped." if s.prompted else "Stopped. The agent no longer has access.")

    def hold(self, s):
        """Pause, also for a click that is on its way."""
        s.paused = True
        if s.pointing:
            s.touched += 1
            self.withdraw(s)

    def withdraw(self, s):
        if guard := s.guard:
            try:
                guard.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def question(self, card, client, timeout, grant=None):
        """Waits for a button, unless the caller goes away or the panel does."""
        deadline = time.monotonic() + timeout
        poll = select.poll()
        poll.register(client, 0)
        with self.changed:
            self.cards.append(card)
            try:
                self.render()
                while card.answer is None:
                    if poll.poll(0):
                        raise NiriError("caller_disconnected")
                    if card not in self.cards or grant and (error := grant.error("act")):
                        raise NiriError(error if card in self.cards else "revoked" if card.session.resting or card.session.ended
                                        else "interrupted: the person has something to add")
                    if not self.panel.alive():
                        raise NiriError("panel_unavailable")
                    if time.monotonic() >= deadline:
                        raise NiriError("no_answer" if card.shown else
                                        "busy: the person is answering another question. Try again in a minute.")
                    self.changed.wait(.1)
                return card.answer
            finally:
                self.note(card.session, "question", **{k: v for k, v in card.fields.items() if k != "apps"},
                          answer=card.answer, waited=round(time.monotonic() - deadline + timeout, 2))
                if card in self.cards:
                    self.cards.remove(card)
                self.render()

    # --- sessions of other agents ---------------------------------------------------------------

    def start(self, goal, names, open_windows, client):
        goal = overlay.text(goal)
        if not isinstance(names, list) or not 1 <= len(names) <= 6 or not all(isinstance(n, str) for n in names):
            raise ValueError("invalid_apps")
        self.niri.check_window(None)
        known = catalog()
        apps = []
        for name in names:
            app = dict(find_app(known, name), asked=name.strip().casefold())
            if app["name"] not in [a["name"] for a in apps]:
                apps.append(app)
        with self.changed:
            if sum(not s.prompted and not s.ended for s in self.sessions.values()) >= MAX_SESSIONS:
                raise NiriError("busy: too many sessions are open")
            s = Session(goal, apps)
            s.record = self.recording(None)
            self.note(s, "session", text=goal, apps=[a["name"] for a in apps])
            self.sessions[s.id] = s
            self.follow()
        try:
            card = Card(s, "ask", goal=goal, open_windows=open_windows, minutes=TTL_S // 60,
                        apps=[dict(name=a["name"], icon=a["icon"]) for a in apps])
            answer = self.question(card, client, ASK_S)
            if answer not in ("watch", "background"):
                with self.changed:
                    del self.sessions[s.id]
                    self.render()
                return {"approved": False, "hint": "The person said no. Do not ask again unless they tell you to."}
            scope = {"app_ids": sorted({i for a in apps for i in a["ids"]}), "allow": ["observe", "act"]}
            reply = self.daemon.dispatch("/", ["grant", "create", "--ttl", str(TTL_S), "--scope", json.dumps(scope)])
            with self.changed:
                s.grant = self.daemon.grants[reply["grant_id"]]
                if answer == "watch":
                    self.take_stage(s)
                else:
                    s.where = "background"
                s.used_at = time.monotonic()
                if open_windows:
                    s.borrowed = {w["id"] for w in self.niri.list_windows()
                                  if w["app_id"] in scope["app_ids"] and self.owner(w["id"]) is None}
                    s.windows |= s.borrowed
                self.tell(s, "thinking", "Getting started")
            return {"approved": True, "session": s.id, "where": s.where, "apps": [a["name"] for a in apps],
                    "windows": self.windows(s)}
        except BaseException:
            with self.changed:
                s.ended = True
                self.sessions.pop(s.id, None)
                self.render()
            if s.grant:
                self.daemon.revoke(s.grant)
            raise

    def owner(self, wid):
        return next((s for s in self.sessions.values() if wid in s.windows and not s.ended and not s.resting), None)

    def find(self, session_id):
        s = self.sessions.get(session_id)
        if not s or not s.grant or s.ended or s.resting:
            raise NiriError("session_ended")
        return s

    def end(self, session_id, summary):
        s = self.find(session_id)
        self.finish(s, "done", overlay.text(summary) if summary else "Done")
        return {"ended": True}

    def stop(self):
        """Everything, at once. For a key binding."""
        with self.changed:
            active = [s for s in self.sessions.values() if s.grant and not s.ended and not s.resting]
            self.close_prompt()
        for s in active:
            self.finish(s, "stopped", "Stopped.")
        with self.changed:
            for c in self.cards:
                c.answer = "deny"
            self.changed.notify_all()
            if self.helper and not self.main:
                self.leave()
            self.render()
        return {"stopped": len(active)}

    def finish(self, s, phase, say):
        self.note(s, "ends", how=phase, say=say)
        if s.prompted:
            return self.rest(s, say)
        with self.changed:
            if s.ended:
                return
            s.ended = True
            s.phase, s.say, s.shield = phase, say, False
            self.cards = [c for c in self.cards if c.session is not s or c.answer]
            self.changed.notify_all()
            self.render()
        if s.grant:
            self.retire(s.grant)
        threading.Thread(target=self.clear_marks, args=(s,), daemon=True).start()

        def dismiss():
            with self.changed:
                self.sessions.pop(s.id, None)
                self.render()
        threading.Timer(6 if phase else 0, dismiss).start()

    def clear_marks(self, s):
        for wid in s.windows & self.niri.windows.keys():
            try:
                overlay.send(self.niri, wid, None, 0, None)
            except NiriError:
                pass  # closed or locked, which also clears it

    def status(self):
        with self.changed:
            answer = self.prompt["reply"] or self.prompt["error"] if self.prompt and self.prompt["phase"] == "reply" else None
            return [dict(id=s.id[:8], goal=s.goal, phase=s.phase, say=s.say, where=s.where, own=s.prompted,
                         **({"answer": answer} if answer and s is self.main else {}),
                         windows=sorted(s.windows & self.niri.windows.keys()))
                    for s in self.sessions.values() if not s.ended and not s.resting]

    # --- the person next to the agents ----------------------------------------------------------

    def heed(self, kind, wid, app_id):
        """On the compositor's event thread, which must not wait for anything."""
        if self.following:
            self.events.append((time.monotonic(), kind, wid, app_id))
            try:
                os.write(self.waker, b"x")
            except BlockingIOError:
                pass

    def follow(self):
        with self.changed:
            if not self.following:
                self.following = True
                self.events.clear()
                threading.Thread(target=self.attend, daemon=True).start()

    def attend(self):
        """Follows physical input, focus and new windows, and ends sessions nobody is using."""
        channel = None
        judge_at = fronted = None
        buffer = b""
        try:
            while True:
                if channel is None:
                    channel = Connection(self.niri.control.path)
                    try:
                        channel.request("AgentWatchUnlock")  # closes this channel when the screen locks
                        channel.request("AgentWatchHuman")
                    except NiriError as e:
                        channel.close()
                        channel = None
                        self.halt("Stopped because the screen locked." if str(e) == "locked" else "Stopped.")
                        time.sleep(1)
                        if self.expire() or not self.sessions:
                            return
                        continue
                    channel.sock.settimeout(None)
                ready = select.select([channel.sock, self.wake], [], [], .06 if fronted else .1 if judge_at else .25)[0]
                if channel.sock in ready:
                    data = channel.sock.recv(4096)
                    if not data:
                        # Locked, or this reader fell behind. Asking again tells which.
                        channel.close()
                        channel = None
                        continue
                    *lines, buffer = (buffer + data).split(b"\n")
                    for line in lines:
                        self.touched(*json.loads(line))
                if self.wake in ready:
                    os.read(self.wake, 4096)
                while self.events:
                    at, kind, wid, app_id = self.events.popleft()
                    if kind == "window_opened":
                        self.opened = wid, at
                        self.adopt(wid)
                    elif kind == "window_closed":
                        self.closed_at = at
                        if s := self.owner(wid):
                            self.note(s, "window closed", window=wid, app=app_id)
                        self.forget(wid)
                    elif kind == "window_fronted":
                        fronted = at, wid
                    elif kind == "workspace_focused":  # `wid` is the workspace here
                        fronted = at, self.niri.workspaces.get(wid, {}).get("active_window_id")
                    else:
                        judge_at = at + .35
                        if kind == "focus_changed":
                            for s in list(self.sessions.values()):
                                if s.phase and not s.resting:
                                    self.note(s, "focus", window=wid, app=app_id, whose="session" if wid in s.windows else "other")
                        if kind == "focus_changed" and not self.intrudes(at, wid):
                            self.follow_person(at, wid)
                            self.protect(wid)
                if fronted and time.monotonic() >= fronted[0] + .06:  # it is told before the window that opened or closed
                    self.chosen(*fronted)
                    fronted = None
                if judge_at and time.monotonic() >= judge_at:
                    judge_at = None if self.judge() else time.monotonic() + .2
                if self.expire():
                    return
        except OSError:
            self.halt("Stopped.")
        finally:
            if channel:
                channel.close()
            with self.changed:
                self.following = False
                if any(not s.ended and not s.resting for s in self.sessions.values()):
                    self.follow()

    def halt(self, say):
        with self.changed:
            sessions = list(self.sessions.values())
            if self.prompt:
                self.leave()
        for s in sessions:
            self.finish(s, "stopped", say)

    def touched(self, wid, device):
        now = time.monotonic()
        with self.changed:
            self.hand = (now, wid, device)
            s = self.owner(wid)
            if s is None:
                if device == "keyboard":
                    self.typed_at = (now, wid)
                return
            s.human_at = now
            if now - s.noted_at > 2:
                s.noted_at = now
                self.note(s, "person used the window", window=wid, device=device)
            if device == "pointer" and not s.running.locked():
                s.visited = wid
            if device == "keyboard":
                # It came to the front a moment ago, so these keys were for the window that was there before. One
                # key alone can be the start of a shortcut that is about to take the person somewhere else.
                began, where = self.stray
                second = where == wid and began > s.fronted_at and now - began < 1.5
                if not second:
                    self.stray = now, wid
                if second and began - s.fronted_at < 1.5 and self.left in self.niri.windows and not self.owner(self.left):
                    # At least one has arrived here, so this is not a shortcut to ignore.
                    s.typed_at, s.typed = (now - 1, now), wid
                    self.step_aside(s, self.left)
                else:
                    s.typed_at = (s.typed_at[0] if s.typed == wid else now), now
                    s.typed = wid

    def chosen(self, at, wid):
        """Another window has come to the front while the prompt is open. If the person went there, the next keys are
        for that window. Also a window that opens or closes changes what is in front, and so does an agent."""
        with self.changed:
            newest, came = self.opened
            if (wid in self.niri.windows and not (newest == wid and abs(at - came) < 1) and abs(at - self.closed_at) > .3
                    and abs(at - self.travelled) > 1
                    and not any(asked == wid and abs(at - asked_at) < 1 for asked_at, asked in self.requests)):
                self.set_aside(at, wid)

    def set_aside(self, at, wid):
        """The prompt keeps what is in it, and the hotkey returns to it."""
        if (self.prompt and self.prompt["phase"] == "prompt" and at > self.asked_at and wid != self.origin
                and not self.prompt.get("unasked")):
            self.prompt.update(unasked=True, left=True)
            self.asked_at = time.monotonic()
            self.render()

    def asked_for(self, window):
        """Whether the person has just clicked in the program that opened this window. Then it is theirs."""
        with self.changed:
            at, where, device = self.hand
            newest, came = self.opened
            return (device == "pointer" and newest == window["id"] and 0 <= came - at < 1 and not self.owner(where)
                    and self.niri.windows.get(where, {}).get("pid") == window["pid"])

    def intrudes(self, at, wid):
        """A program that is running already opens its windows in front, also those of an agent. What the person is
        typing is not for them. On stage, `present` brings the window forward when the person can take it."""
        with self.changed:
            newest, came = self.opened
            back, window = self.focused, self.niri.windows.get(wid)
            if wid != newest or at - came > 2 or back == wid or back not in self.niri.windows or not window:
                return False
            if any(asked == wid and at - asked_at < 1.5 for asked_at, asked in self.requests):
                return False  # `present` has asked for it
            hand_at, where, device = self.hand
            if device == "pointer" and at - hand_at < 1 and (
                    where == wid or self.niri.windows.get(where, {}).get("pid") == window["pid"]):
                return False  # the person has clicked in it, or on what opened it
            s = self.owner(wid) or next((s for s in self.sessions.values()
                                         if s.launching and window["app_id"] in s.starting), None)
            if s is None or back in s.windows:
                return False
            self.focused = back
        threading.Thread(target=self.return_to, args=(back, wid), daemon=True).start()
        return True

    def return_to(self, back, intruder):
        """Unless the person has gone on by themselves."""
        if self.niri.focused in (None, intruder):
            self.focus(back)

    def follow_person(self, at, wid):
        """Remembers when the person goes to a window of their own."""
        with self.changed:
            before, self.focused = self.focused, wid
            if wid is None or wid == before or self.owner(wid):
                return
            asked_at, asked = self.requested
            if (wid == asked and at - asked_at < .5 and before is not None and before != wid
                    and before == self.moved[1] and at - self.moved[0] < .3):
                # Our request to go back crossed with the person's own way to somewhere else, which counts.
                self.requested = 0, None
                threading.Thread(target=self.focus, args=(before,), daemon=True).start()
                return
            # Coming back after the panel had the keyboard is not going anywhere.
            if not (before is None and wid == self.home) and at - self.closed_at > .3:
                self.moved = at, wid
                if wid != asked:
                    self.set_aside(at, wid)  # the prompt was not there yet
            self.home = wid

    def protect(self, wid):
        """A window that opens in front must not catch what the person is typing."""
        with self.changed:
            s = self.owner(wid) or next((s for s in self.sessions.values() if s.launching and s.on_stage), None)
            if s is None or not s.on_stage:
                return
            now = time.monotonic()
            at, there = self.moved
            if wid is not None and now - at < .8 and there in self.niri.windows and there != wid and not self.owner(there):
                # They went there while this window was already on its way to the front.
                return self.step_aside(s, there)
            at, typing = self.typed_at
            if wid is not None and now - at < 1 and typing != wid and typing in self.niri.windows:
                self.step_aside(s, typing)

    def step_aside(self, s, back=None):
        """The person is doing something else. Continue without taking their screen."""
        s.where, s.aside, s.shield = "background", True, False
        s.aside_at = time.monotonic()
        self.note(s, "steps aside", back_to=(self.niri.windows.get(back) or {}).get("app_id"))
        if back is not None:
            threading.Thread(target=self.give_back, args=(s, back), daemon=True).start()
        self.withdraw(s) if s.shared else None
        self.changed.notify_all()
        self.render()

    def give_back(self, s, wid):
        """Unless the person has gone on by themselves."""
        if self.niri.focused is None or self.niri.focused in s.windows:
            self.focus(wid)

    def judge(self):
        """After a change of focus has settled: did the person turn to something else, or back? False to look again."""
        with self.changed:
            wid = self.niri.focused
            s = self.owner(wid)
            if s and s.aside and not s.ended and not s.resting:
                self.take_stage(s)
                self.render()
                return True
            s = self.stage()
            if not s or self.prompt or s.front is None:
                return True
            if s.launching:
                return False
            if self.gone(s):
                self.step_aside(s)
            return True

    def gone(self, s):
        """Whether the focus is where neither the agent nor its windows have put it."""
        wid = self.niri.focused
        if s.front not in s.windows or wid in s.windows or self.prompt or time.monotonic() - self.closed_at < 1:
            return False
        if wid is None:
            # The panel and other shell surfaces take the keyboard without the person going anywhere.
            space = next((w["id"] for w in self.niri.workspaces.values() if w["is_focused"]), None)
            return all(self.niri.windows.get(w, {}).get("workspace_id") != space for w in s.windows)
        return True

    def adopt(self, wid):
        """A dialog or window that a step has opened belongs to the session of that step."""
        window = self.niri.windows.get(wid)
        if not window or not window["pid"]:
            return
        now = time.monotonic()
        try:
            idle, _ = self.niri.physical()
        except NiriError:
            return
        with self.changed:
            if self.owner(wid):
                return
            if any(s.launching and window["app_id"] in s.starting for s in self.sessions.values()):
                return  # `open_step` takes it
            pressed = now - idle / 1000 if idle is not None else 0
            at, where, _ = self.hand
            theirs = self.niri.windows.get(where, {}).get("pid") if where and not self.owner(where) else None
            # The person has just used a window of the same application, or a launcher.
            if at > now - 5 and theirs and (theirs == window["pid"] or from_portal(window)):
                return
            if pressed > max(now - 5, self.excused) and pressed - at > .3:
                return
            for s in self.sessions.values():
                if s.ended or s.resting or s.launching:
                    continue
                source = self.niri.windows.get(s.current)
                first, leader, until = s.launched
                gone, pid, when = s.gone
                splash = (first == s.current and now < until and s.sent_at < s.fresh_at and (not source or source["is_floating"])
                          and started_by(window["pid"], leader))
                # A dialog that comes before the document, in a program that was running already.
                after = not source and gone == s.current and now - when < 4 and pid == window["pid"] and s.human_at <= s.acted_at
                if splash or after:
                    self.include(s, wid)
                    s.current, s.launched, s.acted_at = wid, (wid, leader, until), now
                    self.changed.notify_all()
                    return
                elif not s.acted_at or now - s.acted_at > 5 or s.human_at > s.acted_at:
                    continue
                if source and (window["pid"] == source["pid"] or descends(window["pid"], source["pid"])
                               or from_portal(window)):
                    self.include(s, wid)
                    s.news.append(wid)
                    s.behind[wid] = s.current
                    s.current = wid
                    self.changed.notify_all()
                    return

    def include(self, s, wid):
        s.windows.add(wid)
        window = self.niri.windows.get(wid) or {}
        self.note(s, "window", window=wid, app=window.get("app_id"), title=window.get("title"), floating=window.get("is_floating"))
        s.pids[wid] = (self.niri.windows.get(wid) or {}).get("pid")
        self.saw(s, self.niri.windows.get(wid) or {"app_id": None})  # its title is already the page's
        allowed = s.grant.scope.get("app_ids")
        app_id = self.niri.windows.get(wid, {}).get("app_id") or ""
        if allowed is not None and app_id not in allowed:
            # The session itself keeps to its own windows. The grant never leaves this process.
            allowed.append(app_id)

    def forget(self, wid):
        with self.changed:
            for s in self.sessions.values():
                s.windows.discard(wid)
                s.borrowed.discard(wid)
                if path := s.sockets.pop(wid, None):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                if s.current == wid:
                    s.gone = wid, s.pids.get(wid), time.monotonic()
                back = s.behind.pop(wid, None)
                if s.current == wid and back in s.windows:
                    s.current = back  # a dialog closed
            self.changed.notify_all()

    def expire(self):
        """Ends what is over. True when there is nothing left to follow."""
        now = time.monotonic()
        with self.changed:
            sessions = list(self.sessions.values())
            s = self.main
            if s and s.resting and now - s.used_at > KEEP_S and not self.prompt:
                self.drop(s)
                if self.helper:
                    self.helper.close()
                    self.helper = self.record = None
            elif (s and not s.resting and not s.working and self.prompt
                    and (self.prompt["phase"] == "reply" or self.prompt.get("unasked") and not self.prompt["listening"])
                    and now - s.used_at > max(REPLY_S, len(self.prompt["reply"]) * .08) and not self.prompt["error"]):
                self.leave()
            elif self.prompt and self.prompt.get("left") and not self.prompt["listening"] and now - self.asked_at > REPLY_S:
                self.cancel()
            idle = not self.sessions and not self.prompt
        for s in sessions:
            if s.ended or s.resting or not s.grant or s.next_grant:
                continue
            if s.shield and not s.running.locked() and now - s.used_at > SHIELD_S:
                self.tell(s, shield=False)
            if s.grant.revoked:
                self.finish(s, "stopped", "Stopped. The agent no longer has access.")
            elif s.grant.error("act") and not (s.prompted and not s.working):
                self.finish(s, "stopped", "The session timed out.")
            elif not s.prompted and now - s.used_at > IDLE_S and not s.running.locked():
                self.finish(s, "stopped", "The session timed out.")
        return idle

    # --- what an agent does ---------------------------------------------------------------------

    def windows(self, s):
        return [dict(window=w["id"], app=w["app_id"], title=w["title"], focused=w["is_focused"])
                for w in self.niri.list_windows() if w["id"] in s.windows]

    def run(self, session_id, steps, client, partial=False):
        """A partial run is one piece of a longer list. An empty one only looks at the result."""
        s = self.find(session_id)
        if not isinstance(steps, list) or not (0 if partial else 1) <= len(steps) <= 40:
            raise ValueError("invalid_steps")
        plan = [parse(step) for step in steps]
        if not s.running.acquire(timeout=5 if s.prompted else 0):
            raise NiriError("busy: another call is still running")
        extra, look, completed, error, result = {}, False, 0, None, {}
        with self.changed:
            if s.next_grant:
                s.grant, s.next_grant = s.next_grant, None
        grant = s.grant
        poll = s.caller = select.poll()
        poll.register(client, 0)
        try:
            # Guidance with an owner gets its own Pause and Stop in each window. The panel has them.
            self.niri.delivery.unowned = True
            with grant:
                for i, (verb, step) in enumerate(plan):
                    if poll.poll(0):
                        raise NiriError("caller_disconnected")
                    s.used_at = time.monotonic()
                    try:
                        self.gate(s, grant)
                        say = step.get("say") or describe(verb, step)
                        if not s.trail or s.trail[-1] != say:
                            s.trail.append(say)
                        self.tell(s, "working", say, step=i + 1, total=0 if partial else len(plan))
                        s.consented = None
                        since = time.monotonic()
                        found = self.attempt(s, verb, step, client)
                        self.note(s, "step", ok=True, step=step, seconds=round(time.monotonic() - since, 2), window=s.current)
                        look = verb == "look"
                        if found:
                            for key, value in found.items():
                                extra.setdefault(key, []).append(value)
                    except (NiriError, ValueError, KeyError, semantic.a11y.dbus.DBusException) as e:
                        error = "not_responding: the application did not answer. Try again, or look" if isinstance(
                            e, semantic.a11y.dbus.DBusException) else str(e)
                        self.note(s, "step", ok=False, step=step, error=error, seconds=round(time.monotonic() - s.used_at, 2),
                                  window=s.current, inputs=s.sent, trace=None if isinstance(e, NiriError) else traceback.format_exc())
                        s.allowed = False
                        break
                    if verb not in ("ask", None):
                        s.allowed = False
                    completed = i + 1
                result = {"completed": completed, "of": len(plan)}
                if error is not None:
                    stopped = s.ended or s.resting or grant is not s.grant or error == "revoked"
                    result.update(ok=False, error="stopped_by_user" if stopped else error,
                                  failed_step=plan[completed][1], inputs_sent=s.sent)
                    if stopped:
                        return result
                result.update(extra)
                result["windows"] = self.windows(s)
                for _ in range(3 if not partial or look or error is not None or not plan else 0):
                    with self.changed:  # one that has just closed can have another behind it
                        if not self.changed.wait_for(lambda: s.current in self.niri.windows and s.current in s.windows,
                                                     1 if s.current else 0):
                            break
                    reads = extra.get("reads")
                    try:
                        self.ready(s, least=.35)  # a dialog takes a moment to appear
                        if s.current not in s.windows:
                            continue
                        result["windows"] = self.windows(s)
                        if not reads or reads[-1]["window"] != s.current:
                            result["screen"] = self.read(s, controls=True)
                        wid, listed = s.listed
                        s.left_as = {s.current: self.condition(s, s.current, listed if wid == s.current else None)}
                        if look or error is not None:
                            return self.picture(s, self.tidings(s, result))
                        break
                    except NiriError as e:
                        if not str(e).startswith(("stale_window", "window_closed")):
                            result.setdefault("screen_error", str(e))
                            break
                    except semantic.a11y.dbus.DBusException:
                        result.setdefault("screen_error", "not_responding")
                        break
                return self.tidings(s, result)
        except Exception as e:
            self.note(s, "failed", error=str(e), trace=None if isinstance(e, NiriError) else traceback.format_exc())
            raise
        finally:
            self.niri.delivery.unowned = False
            if s.record and (not partial or not plan):  # a failed piece is followed by an empty one
                self.snapshot(s, s.current, "afterwards")
                self.note(s, "result", **{k: v for k, v in result.items() if k not in ("ok", "error", "failed_step")})
            s.used_at = time.monotonic()
            s.interrupt, s.caller = False, None
            s.running.release()
            with self.changed:
                if grant is s.grant and not partial:
                    if not s.ended and not s.paused:
                        self.tell(s, "thinking", "Thinking", step=0, total=0)
                    self.render()

    def tidings(self, s, result):
        if news := [w for w in s.news if w in self.niri.windows]:
            result["new_windows"] = news
            if s.current in news and self.file_dialog(s.current):
                result["hint"] = 'This is a file dialog. The step {"file": "/path/to/it"} answers it, to open or to save.'
        s.news.clear()
        return result

    def factor(self, s, wid):
        """Positions are in the pixels of a picture, which is the window itself unless that is very large."""
        w, h = self.niri.windows[wid]["layout"]["window_size"]
        return min(1, PICTURE / max(w, h, 1))

    def picture(self, s, result):
        wid = s.current
        self.saw(s, self.niri.windows[wid])
        w, h = self.niri.windows[wid]["layout"]["window_size"]
        try:
            image = self.daemon.observe("/", "capture", {"include-image": True,
                                                         "max-width": str(max(1, round(w * self.factor(s, wid))))}, wid, s.grant)
        except NiriError:
            return result
        if not hasattr(image, "metadata"):
            return result
        image.metadata = dict(result, image=dict(window=wid, width=image.metadata["width"], height=image.metadata["height"]))
        return image

    def elements(self, wid):
        """Named controls from the application itself, where it has them."""
        try:
            found = [dict(e, node=node) for node, e in semantic.snapshot(self.niri, wid)[0]]
            if entries := [e["node"] for e in found if e["role"] == "list item"]:
                there = set(page.unfolded(entries))  # Qt also tells of those in a list that is not open
                found = [e for e in found if e["role"] != "list item" or e["node"] in there]
            return found
        except semantic.a11y.dbus.DBusException:
            pass
        except NiriError as e:
            if str(e) in ("locked", "stale_window", "compositor_disconnected"):
                raise
        # Too much to list in time, as with the front page of a newspaper. The page alone is less.
        try:
            found = page.read(self.niri, wid)
            return page.elements(self.niri, wid, found) if found else []
        except (semantic.a11y.dbus.DBusException, RecursionError, NiriError):
            return []

    def seen_at(self, s, wid, element):
        """Where a menu item really is, or None if it is not on screen. Some browsers count from the edge of the menu."""
        x, y, w, h = element["bounds"]
        name = element["name"].split("  ")[0]
        spots = self.visible(s, wid, name) or self.visible(s, wid, " ".join(name.split()[:3]))
        if not spots:
            return None
        inside = [b for _, b in spots if x <= center(b)[0] <= x + w and y <= center(b)[1] <= y + h]
        return element["bounds"] if inside else spots[0][1]

    def exact(self, s, wid):
        if path := s.sockets.get(wid):
            try:
                self.niri.check_window(wid, s.grant)
                return kitty_text(path)
            except (OSError, ValueError):
                pass
        return None

    def document(self, s, wid, least=40):
        """The page in the window of a browser or an application that is made of one, such as Slack. None if there
        is too little of it, as with a page that draws itself."""
        window = self.target(s, wid)
        if not self.kind(s, window["app_id"], "WebBrowser") and not web_based(window["pid"]):
            return None
        try:
            found = page.read(self.niri, wid)
        except (semantic.a11y.dbus.DBusException, RecursionError):
            return None
        if found and sum(len(text) for text, _, _ in found.lines) < least and (found.drawn or not found.controls):
            return None
        return found

    def read(self, s, controls=False):
        wid = s.current
        window = self.target(s, wid)
        self.daemon.authorize(s.grant, "observe", window["app_id"])
        self.saw(s, window)
        terminal = self.kind(s, window["app_id"], "TerminalEmulator")
        elements = [] if terminal else self.elements(wid)
        s.listed = wid, elements
        names = [" ".join(e["name"].split()) for e in elements if e["name"]]
        text = self.exact(s, wid)
        below, document, found_in_front, seen_text = "", None, "", ""
        if text is None:
            document = self.document(s, wid)
            # Some pages never finish loading. Wait for each only once.
            loading = time.monotonic() + (2.5 if s.waited.get(wid) != window["title"] else 0)
            while document and document.busy and time.monotonic() < loading:
                self.gate(s)
                s.grant.wait(.15)
                document = self.document(s, wid)
            s.waited[wid] = window["title"]
        if document:
            text, below = document.split()
            # The list of controls can be a moment behind the page.
            behind = time.monotonic() + .9
            while controls and time.monotonic() < behind:
                known = {" ".join(e["name"].split()) for e in elements}
                if all(name in known for _, name, visible, *_ in document.controls if visible):
                    break
                s.grant.wait(.12)
                elements = self.elements(wid)
                s.listed = wid, elements
            # A menu is not part of the page. Its entries can come a moment after the menu itself, and a
            # browser can go on listing one that has closed.
            # A site's own navigation can be called a menu too. That is in the page already.
            own = {name for _, name, *_ in document.controls}
            for attempt in range(3):
                menu = [e for e in elements if e["role"] in MENU and e["name"] and " ".join(e["name"].split()) not in own][:40]
                if menu and all("node" in e for e in menu):
                    unfolded = page.unfolded([e["node"] for e in menu])
                    elements = [e for e in elements if e not in menu or e["node"] in unfolded]
                    menu = [e for e in menu if e["node"] in unfolded]
                seen = {}
                for i, e in enumerate(menu):
                    if i == 8 and not seen:
                        break  # it is not open any more
                    if spot := self.seen_at(s, wid, e):
                        seen[e["role"], e["name"]] = spot
                if seen or attempt == 2 or not any(e["role"] == "menu" and not e["name"] for e in elements):
                    break
                s.grant.wait(.2)
                elements = self.elements(wid)
                s.listed = wid, elements
            if menu:
                elements = [dict(e, bounds=seen.get((e["role"], e["name"]), e["bounds"])) for e in elements
                            if e["role"] not in MENU or (e["role"], e["name"]) in seen or " ".join(e["name"].split()) in own]
                if seen:
                    text += "\n\nOpen menu:\n" + "\n".join(dict.fromkeys(name for _, name in seen))
            if controls:
                near = [e for e in elements if e["name"] and e["role"] in ("link", "button")
                        and " ".join(e["name"].split()) in own]
                some = near[::max(1, len(near) // 6)][:7]
                covers = [c for c in self.blocked(s, wid, some) if c is not None]
                most = max(set(filter(None, covers)), key=covers.count, default="")
                if most and covers.count(most) >= max(2, len(covers) / 3):
                    # The page is behind something. What a person sees is what counts then.
                    found_in_front = most
                    seen_text = "\n".join(rows(self.seen(s, wid) or []))[:3000]
        if text is None:
            blocks = self.daemon.read_text("ocr", wid, None, False)["blocks"]
            text = "\n".join(rows([dict(b, text=corrected(b["text"], names)) for b in blocks]))
        if document:
            try:
                if said := page.messages(self.niri, wid):
                    text = f"In front of the page:\n{said[:1500]}\n\nThe page:\n{text}"
            except (semantic.a11y.dbus.DBusException, RecursionError):
                pass
        found = dict(window=wid, title=window["title"], text=text[:6000])
        if found_in_front:
            found.update(covered_by=found_in_front, really_on_screen=seen_text)
        if len(text) > 6000:
            found["truncated"] = True
        if below and not found.get("truncated"):
            room = max(1500, 5000 - len(text))
            found["further_down"] = below[:room]
            if len(below) > room:
                found["more_after_that"] = True
        if document and document.partial:
            found["only_visible_part"] = True  # a very long page. Scroll for the rest
        if shell_state(window["pid"]) is False:
            found["still_running"] = True
        if controls and elements:
            k = self.factor(s, wid)
            listed = []
            for e in elements:
                if document and (e["role"] in ("table cell", "list item") or not e["name"] and e["role"] not in page.FIELDS):
                    continue  # layout, and what the text already tells
                if e["role"] in semantic.CONTROLS and "sensitive" in e["states"]:
                    x, y = center(e["bounds"])
                    value = f' = "{e["value"][:60]}"' if e["role"] == "text" and e["value"] else ""
                    state = "".join(f" ({n})" for n in ("focused", "checked", "selected") if n in e["states"])
                    listed.append(f'{e["role"]} "{e["name"][:60]}"{value}{state} [{x * k:.0f}, {y * k:.0f}]')
            found["controls"] = list(dict.fromkeys(listed))[:60]
        return found

    def kind(self, s, app_id, category):
        return any(app_id in a["ids"] and category in a["categories"] for a in s.apps)

    def saw(self, s, window):
        s.web = s.web or self.kind(s, window["app_id"], "WebBrowser") or bool(window.get("pid")) and web_based(window["pid"])

    def vouch(self, s, client, wid=None):
        """A page can hold text that is written to steer an agent. Ask before that can reach a shell."""
        if not s.prompted or not s.web or s.vouched or wid in s.named or wants_shell(s.goal):
            return  # a page cannot put words into the person's request
        self.confirm(s, "Use a terminal, after reading a web page?", client)
        s.vouched = True

    def confirm(self, s, text, client, general=False):
        self.tell(s, shield=False)
        answer = self.question(Card(s, "confirm", say=text, general=general), client, OWN_ASK_S if s.prompted else ASK_S, s.grant)
        if answer not in ("allow", "always"):
            raise NiriError("declined: the person said no to this step")
        s.trusted = s.trusted or answer == "always"
        s.used_at = time.monotonic()
        self.tell(s, "working")

    def commit(self, s, text, client, exact=False, general=False):
        """Asks, unless an ask step just did. Something `exact` has to be seen to be allowed."""
        if s.consented != text and (not s.allowed or exact):
            self.confirm(s, text, client, general)
        s.allowed, s.consented = False, text  # also for another try of the same step

    def target(self, s, wid):
        window = self.niri.windows.get(wid)
        if wid is None:
            raise NiriError("no_window: open an application first")
        if window is None:
            raise NiriError("window_closed: it is no longer there. Open it again if you still need it")
        if wid not in s.windows:
            raise NiriError("not_in_session")
        return window

    def gate(self, s, grant=None):
        """Waits out a pause. Raises once access has ended."""
        grant = grant or s.grant
        while True:
            if s.ended or s.resting or grant is not s.grant or grant.error("act"):
                raise NiriError(grant.error("act") or "revoked")
            if s.interrupt:
                s.interrupt = False
                raise NiriError("interrupted: the person has something to add")
            if s.caller and s.caller.poll(0):
                raise NiriError("caller_disconnected")
            if not s.paused:
                return
            s.used_at = time.monotonic()
            grant.wait(.1)

    def quiet(self, s, seconds, limit=60):
        """Gives way until the person has let go of the keyboard and mouse for a moment."""
        deadline = time.monotonic() + limit
        waiting = False
        while (left := s.human_at + seconds - time.monotonic()) > 0:
            if time.monotonic() > deadline:
                raise NiriError("human_takeover: the person is still using this window")
            if not waiting and not s.paused:
                waiting = True
                before = s.say
                self.tell(s, "yours", "You have control. I'll continue when you stop.")
            s.grant.wait(min(left, .1))
            self.gate(s)
        if waiting:
            self.tell(s, "working", before)

    def approach(self, s):
        """Before taking the focus. False if the person is busy elsewhere, and the session left the stage."""
        begin = time.monotonic()
        with self.changed:
            # A swipe to another workspace is no key and no click. It still counts.
            if s.on_stage and self.gone(s):
                self.step_aside(s)
        while s.on_stage:
            now = time.monotonic()
            if self.events and now - begin < .5:
                s.grant.wait(.005)  # there is news. The person can have just gone somewhere
                continue
            at, wid, device = self.hand
            keys_ms, _ = self.niri.physical()
            pressed = now - keys_ms / 1000 if keys_ms is not None else 0
            calm = 0
            if self.niri.focused == self.moved[1]:
                calm = self.moved[0] + 1.2 - now  # they went there to do something
            if at:
                calm = max(calm, at + (1.2 if device == "keyboard" else .5) - now)
            if pressed > self.excused and wid not in s.windows:
                calm = max(calm, pressed + 1.2 - now)
            if calm <= 0:
                return True
            if now - begin > 3 and wid not in s.windows:
                with self.changed:
                    self.step_aside(s)
                break
            s.grant.wait(min(calm, .1))
            self.gate(s)
        return False

    def seen(self, s, wid):
        try:
            return self.daemon.read_text("ocr", wid, None, False)["blocks"]
        except (NiriError, ValueError):
            return None

    def condition(self, s, wid, listed=None):
        """What a person could have changed: the state of the controls, or the text of a window without any."""
        window = self.niri.windows.get(wid)
        if not window:
            return None
        if not self.kind(s, window["app_id"], "TerminalEmulator"):
            try:
                if elements := [e for e in listed or self.elements(wid) if e["role"] in semantic.CONTROLS]:
                    return window["title"], [(e["role"], e["name"], e["value"], "focused" in e["states"], "checked" in e["states"])
                                             for e in elements]
            except NiriError:
                return None
        return self.exact(s, wid) or [b["text"] for b in self.seen(s, wid) or []]

    def attempt(self, s, verb, step, client):
        if verb and verb != "use" and "use" in step:
            self.attempt(s, "use", {"use": step["use"]}, client)
            step = {k: v for k, v in step.items() if k != "use"}
        busy = time.monotonic() + 8
        patience = None
        fallbacks = 2
        if s.typed and s.typed == step.get("window", s.current) and verb in (
                "type", "key", "click", "drag", "scroll", "scroll_to", "arrange"):
            self.quiet(s, 1.5)
            used, s.typed = not self.shortcut(s), None
            if used:
                raise NiriError(USED)
        if s.visited and s.visited == step.get("window", s.current) and verb in ("type", "key", "click", "drag"):
            wid, s.visited = s.visited, None
            if s.left_as.get(wid) not in (None, self.condition(s, wid)):
                raise NiriError(USED)
        while True:
            s.sent = 0
            s.began = time.monotonic()
            self.gate(s)
            touched = s.touched
            try:
                return self.perform(s, verb, step, client)
            except Moved:
                if s.current not in s.windows:
                    raise NiriError("window_closed: it is no longer there. Open it again if you still need it") from None
                if "window" in step:
                    raise NiriError(f"dialog_opened: it is window {s.current}") from None
            except NiriError as e:
                error = str(e)
                if error.startswith(("window_closed", "stale_window")) and "window" not in step and not s.sent and fallbacks:
                    # A dialog closed just as this step began. It was meant for the window behind it.
                    fallbacks -= 1
                    with self.changed:
                        first, _, until = s.launched
                        patient = min(10, until - time.monotonic()) if first == s.current else .5
                        self.changed.wait_for(lambda: s.current in s.windows and s.current in self.niri.windows
                                              or s.ended or s.resting or s.interrupt or s.grant.revoked, max(.5, patient))
                        if s.current in s.windows and s.current in self.niri.windows:
                            continue
                if error == "stale_window" and s.sent and verb in ("key", "click") and not isinstance(step[verb], list):
                    return None  # it closed because of this, such as a dialog after its last button
                if error == "stale_window":
                    raise NiriError("window_closed: it closed during this step. Look at what is there now") from None
                window = self.niri.windows.get(s.current)
                if error == "human_active" and not s.sent and window:
                    # Kitty, Chromium and Electron only listen to the person's seat, and
                    # Niri will not type into the window they are using. On stage, take their
                    # focus off it for as long as they leave the mouse and keyboard alone.
                    if s.on_stage and window["app_id"] not in s.shared:
                        s.shared.add(window["app_id"])
                        continue
                    if not s.on_stage:
                        patience = patience or time.monotonic() + (OWN_ASK_S if s.prompted else 40)
                        self.elsewhere(s, window, patience)
                        continue
                if error == "busy" and not s.sent and time.monotonic() < busy:
                    # Another agent holds the window or a mouse button.
                    s.grant.wait(.1)
                    continue
                # A takeover is refused before delivery. Retry only when
                # nothing from this step has reached the application.
                if error != "human_takeover" and touched == s.touched:
                    raise
                s.human_at = max(s.human_at, time.monotonic() - .1)
                before = self.condition(s, s.current) if not s.sent else None
                self.quiet(s, 1.5)
                if s.sent:
                    raise NiriError("human_takeover: the person took over in the middle of this step. "
                                    "Part of it arrived, so look before you continue") from None
                if s.typed and not self.shortcut(s) or self.condition(s, s.current) != before:
                    s.typed = None
                    raise NiriError(USED) from None
                s.typed = None

    def shortcut(self, s):
        """One quick chord, after which the person was gone: a key binding of the desktop, not input for this window."""
        first, last = s.typed_at
        return s.aside and last - first < .5 and -.2 < s.aside_at - last < 1.2

    def elsewhere(self, s, window, deadline):
        """The person is in the same application, which cannot tell the two of us apart."""
        before = s.say
        while True:
            if time.monotonic() > deadline:
                raise NiriError("human_active: the person is using this application. Try again later")
            self.tell(s, "yours", f"Waiting. I need {self.name(window)}, which you are using.")
            s.grant.wait(.25)
            self.gate(s)
            focused = self.niri.windows.get(self.niri.focused)
            if s.on_stage or not focused or focused["pid"] != window["pid"]:
                break  # their pointer can still rest on it, which the next try finds out
        self.tell(s, "working", before)

    def name(self, window):
        app_id = window["app_id"] or "this application"
        return next((a["name"] for a in self.apps or catalog() if app_id in a["ids"]), app_id)

    @contextmanager
    def hands(self, s, wid, kind):
        """One writer for the window, interrupted by physical input to it."""
        app_id = self.target(s, wid)["app_id"]
        if not self.daemon.writers.claim("window", wid, s.grant, False):
            raise NiriError("busy")
        ok = False
        try:
            with overlay.gesture(self.niri, [wid]):
                s.guard, s.pointing = self.niri.delivery.guard, kind != "type"
                self.gate(s)
                if s.human_at > s.began:  # while this step was looking for its target
                    raise NiriError("human_takeover")
                yield
                ok = True
        finally:
            s.guard, s.pointing = None, False
            s.acted_at = s.sent_at = time.monotonic()
            self.daemon.writers.release("window", wid)
            s.grant.audit.record(kind, ok, wid, app_id)

    def focus(self, wid):
        self.requested = time.monotonic(), wid
        self.requests.append(self.requested)
        try:
            self.niri.control.request({"Action": {"FocusWindow": {"id": wid}}})
        except NiriError:
            pass  # closed meanwhile

    def present(self, s, wid):
        """On stage, bring the window forward."""
        app = self.target(s, wid)["app_id"]
        if not s.on_stage:
            return
        if self.niri.focused != wid and not (s.shield and s.front == wid):
            self.quiet(s, .8)
            if not self.approach(s):
                return
            with self.changed:
                if not s.on_stage:
                    return
                before = self.niri.focused
                self.left = before
                s.front, s.fronted_at = wid, time.monotonic()
            if self.niri.focused != before or before != self.focused and before in self.niri.windows and self.events:
                return self.present(s, wid)  # they went somewhere this very moment
            self.focus(wid)
            with self.niri.changed:
                self.niri.changed.wait_for(lambda: self.niri.focused == wid, .5)
            s.grant.wait(.22)  # the scroll to the column
        s.front = wid
        if s.on_stage and s.shield != (app in s.shared):
            self.tell(s, shield=app in s.shared)
            if s.shield:
                # It works once the shield has the keyboard, which takes longer on a busy computer.
                with self.niri.changed:
                    self.niri.changed.wait_for(lambda: self.niri.focused != wid or not s.shield, 2)
            s.grant.wait(.05)

    def settle(self, s, wid, stable=140, timeout=1500, shell=0):
        """What to wait for before the next look at this window. The next step may not need one."""
        s.unsettled = wid, stable, timeout, shell, time.monotonic()

    def ready(self, s, timeout=1500, least=0, target=None):
        """Until the window stops changing. In a terminal, first until the command is done, unless the next step
        is for another window or waits for something itself."""
        if not s.unsettled:
            return
        if target is not None and target != s.unsettled[0]:
            if target:
                return
            s.unsettled = (*s.unsettled[:3], 0, s.unsettled[4])
        s.grant.wait(max(0, s.unsettled[4] + least - time.monotonic()))
        (wid, stable, limit, shell, since), s.unsettled = s.unsettled, None
        window = self.niri.windows.get(wid)
        if window is None:
            return
        if shell and shell_state(window["pid"]) is not None and not in_dialogue(window["pid"]):
            deadline = since + shell
            waiting = None
            while waiting is None or time.monotonic() - waiting < .2:
                now = time.monotonic()
                if now >= deadline:
                    break
                waiting = (waiting or now) if shell_state(window["pid"]) else None
                if waiting is None and in_dialogue(window["pid"]):
                    break
                self.gate(s)
                s.grant.wait(.02)
            since = time.monotonic()
        left = since + min(timeout, limit) / 1000 - time.monotonic()
        if left > 0:
            try:
                self.niri.still(wid, stable, left * 1000, s.grant)
            except NiriError as e:
                if str(e) != "stale_window":
                    raise

    def glide(self, s):
        """The pointer moves for the person who watches. In the background nobody waits for it."""
        return GLIDE_MS if s.on_stage else 0

    def perform(self, s, verb, step, client):
        """One step. Returns what it found out, by the name it has in the result."""
        grant = s.grant
        picked, s.picked = s.picked, None
        if verb in ("open", "use", "ask", "run", "list"):
            return getattr(self, verb + "_step")(s, step, client)
        wid = step.get("window", s.current)
        if verb is None and wid is None:
            return grant.wait(1) and None
        self.follow_back(s, wid, step)
        window = self.target(s, wid)
        terminal = self.kind(s, window["app_id"], "TerminalEmulator")
        if verb in ("type", "key", "click", "drag") and terminal:
            self.vouch(s, client, wid)
        self.present(s, wid)
        with self.changed:
            if wid not in s.windows and "window" not in step:
                raise Moved()  # it closed just now
            s.current = wid
        # How long this step can wait for the previous one to finish on screen.
        looking = verb in ("read", "look")
        self.ready(s, 600 if verb in ("type", "key") or isinstance(step.get(verb), str) else 1500,
                   .35 if looking else 0, "" if verb == "wait_for" else wid)
        self.follow_back(s, wid, step)
        if verb:
            self.snapshot(s, wid, f"before {verb}")
            opened, s.list = s.list, None
            if picked == wid and verb == "key" and step["key"] in ("Return", "Enter") and step.get("times", 1) == 1:
                return None  # it is chosen already. This would only open the list again
            if (opened and opened[0] == wid and verb in ("type", "click") and isinstance(step[verb], str) and "into" not in step
                    and self.pick(s, wid, opened[1], step[verb], True, verb == "type")):
                return None
        if verb is None:
            # Narration needs time to be read.
            grant.wait(min(4, max(1, len(step.get("say", "")) * .04)) if s.on_stage else .1)
        elif verb in ("read", "look"):
            if verb == "read":
                return {"reads": self.read(s)}
        elif verb == "type":
            self.type(s, wid, step, terminal, client)
        elif verb == "key":
            self.press(s, wid, step, terminal, client)
        elif verb in ("click", "hover"):
            self.click(s, wid, step, verb, client)
        elif verb == "file":
            self.choose_file(s, step["file"], client)
        elif verb == "drag":
            start, end = step["drag"]
            there = step.get("to_window", wid)
            self.target(s, there)
            (x1, y1), (x2, y2) = self.spot(s, wid, start), self.spot(s, there, end)
            with self.hands(s, wid, "drag"):
                self.daemon.act(grant, dict(window_id=wid, target_window_id=there, type="drag", x1=x1, y1=y1, x2=x2, y2=y2, steps=24,
                                            visual=True, animate_ms=700 if s.on_stage else 120))
                s.sent += 1
            self.settle(s, wid)
        elif verb == "scroll":
            value = step["scroll"]
            dx, dy = value if isinstance(value, list) else (0, value)
            self.wheel(s, wid, dx, dy, step.get("at"))
        elif verb == "scroll_to":
            self.scroll_to(s, wid, step["scroll_to"], step.get("up", False))
        elif verb == "point":
            note = step.get("note", step["point"])
            bounds = self.appear(s, self.locate, s, wid, step["point"])["bounds"]
            overlay.send(self.niri, wid, {"PointOut": dict(bounds=bounds, neighbors=[], text=note, revision=None,
                                                           animate_ms=self.glide(s), spotlight=True)}, 6000, grant)
            grant.wait(min(4, 1.2 + len(note) * .035) if s.on_stage else .1)
        elif verb == "wait_for":
            deadline = time.monotonic() + step.get("timeout_s", 10)
            while self.shows(s, wid, step["wait_for"]) == step.get("gone", False):
                if time.monotonic() >= deadline:
                    raise NiriError(f"{'still' if step.get('gone') else 'not'}_visible: {step['wait_for']}")
                self.gate(s)
                grant.wait(.15)
                if "window" not in step and s.behind.get(s.current) == wid:
                    wid = s.current  # it opened in a dialog
        elif verb == "arrange":
            self.arrange(s, wid, step["arrange"], client)
        elif verb == "hand_over":
            self.hand_over(s, step["hand_over"], client)
            self.settle(s, wid)

    def follow_back(self, s, wid, step):
        """When the step before has closed a dialog, the window behind it is next."""
        if "window" in step or wid is None or wid in self.niri.windows:
            return
        with self.changed:
            self.changed.wait_for(lambda: s.current != wid, 1)
        if s.current != wid and s.current in self.niri.windows:
            raise Moved()

    def ask_step(self, s, step, client):
        self.confirm(s, step["ask"], client)
        s.allowed = True

    def open_step(self, s, step, client):
        name = step["open"].strip().casefold()
        app = find_app(s.apps, name) if s.prompted else next(
            (a for a in s.apps if name in (a["asked"], a["name"].casefold(), *map(str.casefold, a["ids"]))), None)
        if app is None:
            raise NiriError(f"not_in_session: {step['open']}. This session has {', '.join(a['name'] for a in s.apps)}")
        args = step.get("args", [])
        plain = all(re.match(r"(https?|file)://|[\w.-]+\.[a-z]{2,}(/|$)", a) for a in args)
        if "TerminalEmulator" in app["categories"]:
            self.vouch(s, client)
            plain = not args
        if not plain and (destroys(" ".join(args)) or s.prompted and s.web):
            self.allow_command(s, shlex.join([app["name"], *args]), client, "Start this?")
        if "WebBrowser" in app["categories"] and args and not any(a.startswith("-") for a in args):
            args = ["--new-window", *args]  # not a tab in a window of the person
        early, s.early = s.early, None
        if early and early.app["name"] == app["name"] and not args:
            try:
                while not early.ready.wait(.05):
                    self.gate(s)
            except NiriError:
                self.put_away(early)
                raise
            if early.window in self.niri.windows and self.owner(early.window) is None and self.typed_at[1] != early.window:
                with self.changed:
                    self.left = self.origin
                    self.include(s, early.window)
                    s.current = early.window
                    if early.control:
                        s.sockets[early.window] = early.control
                    if s.on_stage and self.niri.focused == early.window:
                        s.front, s.fronted_at = early.window, time.monotonic()
                self.settle(s, early.window, 300, 5000, shell=10)
                self.ready(s, 5000)
                return self.present(s, early.window)
        elif early:
            self.put_away(early)
        argv, control = self.start_command(app, args)
        flags = {"grant": s.grant.id, "wait-window-ms": 30000}
        s.launching, s.starting = True, app["ids"]
        try:
            if self.approach(s) and s.on_stage:
                # Next to the window in front, but not in front itself. `present` does that once the person can take it.
                flags["workspace"] = "current"
            # Two launches of one application could not tell their windows apart.
            while not self.launches.acquire(timeout=.1):
                self.gate(s)
            try:
                self.gate(s)
                try:
                    opened = self.daemon.launch(s.grant, os.path.expanduser("~"), flags, argv,
                                                {w for other in self.sessions.values() for w in other.windows}, app["ids"],
                                                theirs=self.asked_for)
                except NiriError as e:
                    if str(e) != "no_new_window":
                        raise
                    opened = None
            finally:
                self.launches.release()
            if opened is None:  # it only has the one window, which is already open
                s.launching = False
                rows = [w["id"] for w in self.niri.list_windows() if w["app_id"] in app["ids"]]
                if len(rows) != 1:
                    raise NiriError(f"no_new_window: {app['name']} is already open. Pick one of its windows with use")
                return self.use_step(s, {"use": rows[0]}, client)
            s.sent += 1
            wid = opened["window_id"]
            s.grant.audit.record("spawn", True, wid, opened["app_id"])
            with self.changed:
                self.include(s, wid)
                s.current, s.acted_at = wid, time.monotonic()
                s.launched, s.fresh_at = (wid, opened["pid"], s.acted_at + 30), s.acted_at
                if control:
                    s.sockets[wid] = control
        finally:
            s.launching = False
        try:
            self.present(s, wid)
            # A shell or page that is still starting would lose the first keys.
            self.settle(s, wid, 300, 5000, shell=10)
            if "WebBrowser" in app["categories"] or web_based(self.target(s, wid)["pid"]):
                # Browsers describe a page only once somebody has asked for it.
                begin = time.monotonic()
                while not self.document(s, wid, 1 if args else 0) and time.monotonic() < begin + (8 if args else 3):
                    # A Chromium that was started without the option for it never tells of any page.
                    if time.monotonic() > begin + 2 and not page.tells(self.niri, wid):
                        break
                    self.gate(s)
                    s.grant.wait(.06)
            self.ready(s, 5000)
        except NiriError as e:
            if not str(e).startswith(("stale_window", "window_closed")):
                raise
        # The first can be just a picture to look at while the application starts.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            window = self.niri.windows.get(s.current)
            try:
                if window and (not window["is_floating"] or time.monotonic() > deadline - 7 or self.elements(s.current)):
                    if s.current == wid:
                        break
                    wid = s.current
                    self.present(s, wid)
                    self.settle(s, wid, 300, 5000)
                    self.ready(s, 5000)
            except NiriError as e:
                if not str(e).startswith(("stale_window", "window_closed")):
                    raise
            self.gate(s)
            s.grant.wait(.1)
        if s.current not in self.niri.windows:
            raise NiriError(f"window_closed: {app['name']} opened a window and closed it again")

    def use_step(self, s, step, client):
        """One of the windows the person already has open."""
        wanted = step["use"]
        if isinstance(wanted, str) and (space := re.fullmatch(r"workspace (.+)", wanted.strip(), re.I)):
            if not self.approach(s):
                raise NiriError("human_active: the person is busy in another window")
            self.travelled = time.monotonic()
            self.niri.control.request({"Action": {"FocusWorkspace": {"reference": self.workspace(space[1], None)["reference"]}}})
            return
        rows = [w for w in self.niri.list_windows() if self.owner(w["id"]) in (None, s)]
        if isinstance(wanted, str) and (number := re.fullmatch(r"(?:window\s*)?#?(\d+)", wanted.strip(), re.I)):
            wanted = int(number[1])
        if isinstance(wanted, int):
            found = [w for w in rows if w["id"] == wanted]
        else:
            q = " ".join(wanted.split()).casefold()
            category = {"terminal": "TerminalEmulator", "browser": "WebBrowser"}.get(q)
            names = {w["id"]: [n.casefold() for n in (self.name(w), w["app_id"] or "", w["title"] or "")] for w in rows}
            found = (category and [w for w in rows if self.kind(s, w["app_id"], category)]
                     or [w for w in rows if q in names[w["id"]]] or [w for w in rows if any(q in n for n in names[w["id"]])]
                     or [w for w in rows if all(any(word in n for n in names[w["id"]]) for word in q.split())])
        if not found:
            raise NiriError(f"window_not_found: {wanted}. Open windows: "
                            + (", ".join(sorted({self.name(w) for w in rows})) or "none"))
        if len(found) > 1:
            raise NiriError(f"ambiguous_window: {wanted}. Use one of these numbers instead: "
                            + ", ".join(f'{w["id"]} ({self.name(w)}: {(w["title"] or "")[:60]})' for w in found[:12]))
        window, wid = found[0], found[0]["id"]
        if wid not in s.windows:
            # The person asked for this in their own words, unless a page could have.
            alone = sum(w["app_id"] == window["app_id"] for w in rows) == 1
            if (names_it(s.said, window["title"]) or alone and claims(s.said, self.name(window))
                    or alone and points_at_page(s.goal) and self.kind(s, window["app_id"], "WebBrowser")):
                s.named.add(wid)
            if not s.prompted or s.web and wid not in s.named:
                self.confirm(s, f'Let me use your window "{(window["title"] or self.name(window))[:80]}"?', client)
            with self.changed:
                if self.owner(wid) not in (None, s) or wid not in self.niri.windows:
                    raise NiriError("busy: another agent has this window")
                self.include(s, wid)
                s.borrowed.add(wid)
        s.current = wid
        self.present(s, wid)

    def list_step(self, s, step, client):
        """Titles can be private. After a web page has been read, only those of the session's own windows are told."""
        rows = []
        for w in self.niri.list_windows():
            space = self.niri.workspaces.get(w["workspace_id"], {})
            row = dict(window=w["id"], app=self.name(w), workspace=space.get("name") or space.get("idx"))
            if w["id"] in s.windows or s.prompted and not s.web:
                row["title"] = (w["title"] or "")[:120]
            if w["is_focused"]:
                row["focused"] = True
            if other := self.owner(w["id"]):
                row["used_by"] = "you" if other is s else "another agent"
            rows.append(row)
        return {"open_windows": rows}

    def run_step(self, s, step, client):
        """A command without a terminal, with its exact output. Only for the person's own requests."""
        if not s.prompted:
            raise NiriError("not_in_session: type commands in a terminal window")
        argv = [os.path.expanduser(a) if a.startswith("~/") else a for a in step["run"]]
        if s.web or not quiet_command(argv):
            self.allow_command(s, shlex.join(argv), client, general=routine(argv, s.web))
        try:
            proc = subprocess.Popen(argv, cwd=os.path.expanduser("~"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            raise NiriError(f"command_failed: {e.strerror}") from None
        s.sent += 1
        output = bytearray()
        deadline = time.monotonic() + step.get("timeout_s", 20)
        fd = proc.stdout.fileno()
        try:
            while True:
                if select.select([fd, s.grant.cancel_fd], [], [], .1)[0]:
                    if s.grant.revoked:
                        raise NiriError("revoked")
                    if not (chunk := os.read(fd, 65536)):
                        break
                    output += chunk[:max(0, 200000 - len(output))]
                if s.interrupt:
                    s.interrupt = False
                    raise NiriError("interrupted: the person has something to add. The command was stopped")
                elif proc.poll() is not None:
                    break  # something it started keeps the pipe open
                if time.monotonic() > deadline:
                    raise NiriError("command_timeout: it was stopped")
            code = proc.wait(5)
        except (NiriError, subprocess.TimeoutExpired) as e:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise e if isinstance(e, NiriError) else NiriError("command_timeout: it was stopped")
        finally:
            proc.stdout.close()
            s.grant.audit.record("run", proc.returncode == 0, None, os.path.basename(argv[0]))
        text = output.decode(errors="replace").strip()
        return {"outputs": dict(exit_code=code, output=text[:6000], **({"truncated": True} if len(text) > 6000 else {}))}

    def workspace(self, wanted, output):
        wanted = wanted.strip()
        for space in self.niri.workspaces.values():
            if (space["name"] or "").casefold() == wanted.casefold():
                return dict(space, reference={"Id": space["id"]})
        if output is None:
            output = next((w["output"] for w in self.niri.workspaces.values() if w["is_focused"]), None)
        spaces = sorted((w for w in self.niri.workspaces.values() if w["output"] == output), key=lambda w: w["idx"])
        if wanted.isdigit() and int(wanted) <= len(spaces) and int(wanted):
            return dict(spaces[int(wanted) - 1], reference={"Id": spaces[int(wanted) - 1]["id"]})
        if wanted.casefold() in ("new", "empty") and spaces:
            return dict(spaces[-1], reference={"Id": spaces[-1]["id"]})
        raise NiriError(f"workspace_not_found: {wanted}. There are {', '.join(str(w['name'] or w['idx']) for w in spaces)}")

    def arrange(self, s, wid, how, client):
        def act(name, **fields):
            self.niri.control.request({"Action": {name: fields}})
        if how == "close":
            if wid in s.borrowed and not self.closing(s, wid):
                self.commit(s, f'Close your window "{(self.niri.windows[wid]["title"] or "")[:80]}"?', client)
            act("CloseWindow", id=wid)
            with self.niri.changed:
                closed = self.niri.changed.wait_for(lambda: wid not in self.niri.windows, 2)
            if not closed:
                raise NiriError("still_open: it may be asking to save something")
            s.current = next(iter(sorted(s.windows - {wid}, reverse=True)), None)
            return
        if how.startswith("workspace "):
            space = self.workspace(how[10:], self.niri.workspaces.get(self.niri.windows[wid]["workspace_id"], {}).get("output"))
            act("MoveWindowToWorkspace", window_id=wid, reference=space["reference"], focus=s.on_stage)
        elif how in SIZES:
            size = SIZES[how]
            change = ({"AdjustProportion": float(size[:-1])} if size[0] in "+-" else {"SetProportion": float(size[:-1])})
            act("SetWindowWidth", id=wid, change=change)
        elif how in ("left", "right"):
            if self.niri.focused != wid:
                raise NiriError("not_in_front: this window can only be moved while the person watches")
            act("MoveColumnLeft" if how == "left" else "MoveColumnRight")
        else:
            act({"fullscreen": "FullscreenWindow", "center": "CenterWindow", "float": "MoveWindowToFloating",
                 "tile": "MoveWindowToTiling", "stack": "ConsumeOrExpelWindowLeft",
                 "unstack": "ConsumeOrExpelWindowRight"}[how], id=wid)
        self.settle(s, wid, 200, 1500)

    def hand_over(self, s, text, client):
        """Something only the person can do, such as signing in."""
        poll = select.poll()
        poll.register(client, 0)
        deadline = time.monotonic() + (OWN_ASK_S * 3 if s.prompted else ASK_S)
        s.done = False
        self.tell(s, "hand", text, shield=False)
        while not s.done:
            if poll.poll(0):
                raise NiriError("caller_disconnected")
            if time.monotonic() > deadline:
                raise NiriError("still_waiting: the person has not finished. Repeat this step to keep waiting")
            s.used_at = time.monotonic()
            s.grant.wait(.1)
            self.gate(s)
        s.human_at, s.typed = 0, None
        self.excused = time.monotonic() + .4
        self.tell(s, "working", "Thanks. Continuing")

    def untouched(self, s, wid, field):
        """Whether a field still holds what it held before the typing."""
        deadline = time.monotonic() + .5
        while time.monotonic() < deadline:
            now = [e for e in self.elements(wid) if e["name"] == field["name"] and e["role"] == "text"]
            if len(now) != 1 or now[0]["value"] != field["value"] or "\ufffc" in (field["value"] or "\ufffc"):
                return False  # arrived, or a rich editor that does not tell
            s.grant.wait(.04)
        return True

    def type(self, s, wid, step, terminal, client, again=True):
        text, enter = step["type"], step.get("enter", False)
        field = None
        if "into" in step and self.fill_date(s, wid, step["into"], text):
            return
        if "into" in step:
            field = self.appear(s, self.locate, s, wid, step["into"], True)
            self.reachable(s, wid, step["into"], field)
            if field["role"] == "combo box" and "node" in field and self.pick(s, wid, field, text):
                return
            if field["role"] == "password text":
                raise NiriError("password_field: use hand_over, so that the person can type it")
            x, y = center(field["bounds"])
            with self.hands(s, wid, "click"):
                self.daemon.act(s.grant, dict(window_id=wid, type="click", x=x, y=y, visual=True, animate_ms=self.glide(s)))
                s.sent += 1
            # The first keys would be lost, or go to another field.
            deadline = time.monotonic() + 1.5
            while field["role"] and not self.holds_focus(wid, field):
                if time.monotonic() >= deadline:
                    raise NiriError(f"no_focus: I clicked {step['into']}, but it did not take the keyboard"
                                    + (". It may be a list: click it, and then what you want" if field["role"] == "combo box" else ""))
                s.grant.wait(.03)
            if not field["role"]:
                self.settle(s, wid, 100, 500)
                self.ready(s)
            s.fields[wid] = field["name"] if field["role"] else None
        elif not terminal and not self.keep_field(s, wid) and any("focused" in e["states"] and e["role"] == "password text" for e in self.elements(wid)):
            raise NiriError("password_field: use hand_over, so that the person can type it")
        if not terminal and (re.search(r"\t\s", text) or enter and text.endswith("\t")):
            raise NiriError("invalid_step: after a Tab, press space or Enter with a key step, because it can press a button")
        if not terminal and "into" not in step and (text[:1] in (" ", "\n") or enter and not text):
            self.before_return(s, wid, terminal, client, fields=False)
        if not terminal and enter:
            label = step.get("into") or next((e["name"] for e in self.elements(wid) if "focused" in e["states"]
                                              and e["role"] in ("text", "combo box")), "")
            if sends(label):
                self.commit(s, f'Send this?\n{text[:300]}' if text else "Send this message?", client)
                self.present(s, wid)
        whole = s.typing.get(wid, "") + text
        if terminal and (enter or "\n" in text) and self.risky(s, whole):
            self.allow_command(s, whole, client)
            self.present(s, wid)
        # Quick, but slow enough to follow. Long text does not take longer.
        if terminal:
            s.typing[wid] = "" if enter or text.endswith("\n") else (s.typing.get(wid, "") + text)[-4000:]
        # Something that is running already, such as an editor or a prompt of its own, does not end with this.
        shell = 10 if enter and shell_state(self.target(s, wid)["pid"]) else 0
        beats = max(1, min(48, len(text)))
        pause = min(.6, .08 + len(text) * .01) / beats if s.on_stage else 0
        size = max(1, -(-len(text) // beats))
        # Everything as separate batches, so that an interruption can pick up at the right one.
        batches = [keys.text_events(text[i:i + size]) for i in range(0, len(text), size)]
        if "\n" in text and (web_based(self.target(s, wid)["pid"]) or any(
                self.kind(s, self.target(s, wid)["app_id"], c) for c in ("WebBrowser", "InstantMessaging", "Chat"))):
            # A new line, not the end of the message.
            batches = []
            for i, line in enumerate(text.split("\n")):
                batches += [keys.combo_events("Shift+Return")] * bool(i) + [keys.text_events(line[j:j + size])
                                                                          for j in range(0, len(line), size)]
        if step.get("clear"):
            events = keys.combo_events("Ctrl+U" if terminal else "Ctrl+A")
            batches.insert(0, events if terminal or text else events + keys.tap(14))
        if enter:
            batches.append(keys.combo_events("Return"))
        empty = self.exact(s, wid) if again and terminal and enter and wid not in s.begun else None
        s.begun.add(wid)
        at = 0
        while at < len(batches):
            try:
                with self.hands(s, wid, "type"):
                    while at < len(batches):
                        if s.paused:
                            self.gate(s)
                        self.daemon.send(s.grant, wid, batches[at])
                        s.sent += 1
                        at += 1
                        if s.grant.wait(pause):
                            raise NiriError("revoked")
            except NiriError as e:
                if str(e) != "human_takeover" or not s.sent:
                    raise
                # A key for a shortcut also counts, such as the one to another workspace. When the person
                # has left and nothing here changed, the rest still fits.
                s.human_at = max(s.human_at, time.monotonic() - .1)
                s.grant.wait(.12)
                before = self.condition(s, wid)
                self.quiet(s, 1.5)
                if s.typed and not self.shortcut(s) or self.condition(s, wid) != before:
                    s.typed = None
                    raise
                s.typed = None
                s.began = time.monotonic()
                self.present(s, wid)
        if terminal and wid in s.sockets and (tail := "".join(text.split())[-24:]):
            # A busy Kitty can take a moment for the keys. Without them the shell only seems to be done.
            until = time.monotonic() + 1.2
            try:
                while tail not in "".join((self.exact(s, wid) or "").split()):
                    if time.monotonic() >= until:
                        break
                    s.grant.wait(.04)
                else:
                    empty = None  # it has arrived
            except NiriError as e:
                if str(e) != "stale_window":
                    raise
                return  # such as after `exit`
        self.settle(s, wid, 200 if enter else 60, shell=shell)
        if enter:
            s.fields.pop(wid, None)
        if empty is not None:
            until = time.monotonic() + 1
            while (now := self.exact(s, wid)) == empty and time.monotonic() < until:
                s.grant.wait(.05)
            if now == empty:
                # Even an empty line would show. Kitty had just opened, and took no keys yet.
                self.type(s, wid, step, terminal, client, again=False)
        if again and field and field["role"] == "text" and text and not enter and self.untouched(s, wid, field):
            # The window was still starting and nothing arrived. Once more, now that it is ready.
            self.type(s, wid, step, terminal, client, again=False)

    def keep_field(self, s, wid):
        """A window that has just opened can take the focus away from a field again. Go back to it, as a person would."""
        name = s.fields.get(wid)
        if not name:
            return
        elements = self.elements(wid)
        field = [e for e in elements if e["name"] == name and e["role"] in ("text", "combo box")]
        if len(field) != 1 or any("focused" in e["states"] and e["role"] in semantic.CONTROLS for e in elements):
            return
        x, y = center(field[0]["bounds"])
        with self.hands(s, wid, "click"):
            self.daemon.act(s.grant, dict(window_id=wid, type="click", x=x, y=y, visual=True, animate_ms=0))
        deadline = time.monotonic() + 1
        while not self.holds_focus(wid, field[0]) and time.monotonic() < deadline:
            s.grant.wait(.03)
        with self.hands(s, wid, "key"):  # where the text ends, not where the click was
            self.daemon.send(s.grant, wid, keys.combo_events("Ctrl+End"))

    def holds_focus(self, wid, field):
        """The field itself, or a part of it such as the entry of a combo box. Unknown counts as yes."""
        elements = self.elements(wid)
        focused = [e for e in elements if "focused" in e["states"]]
        x, y, w, h = field["bounds"]
        near = [e for e in focused if x - 4 <= center(e["bounds"])[0] <= x + w + 4 and y - 4 <= center(e["bounds"])[1] <= y + h + 4]
        return bool(near) or not elements

    def press(self, s, wid, step, terminal, client):
        combos = step["key"] if isinstance(step["key"], list) else [step["key"]]
        combos = (combos * step.get("times", 1))[:200]
        plain = [chord(c).replace(" ", "").casefold() for c in combos]
        if wid in s.borrowed and not terminal and {"ctrl+w", "ctrl+q", "ctrl+shift+w", "alt+f4"} & set(plain) and not self.closing(s, wid):
            self.commit(s, "Close something in your window?", client)
            self.present(s, wid)
        if not terminal:
            self.keep_field(s, wid)
        at = 0
        while at < len(combos):
            # Enter runs, sends or presses what is there by then, which can come from the keys before it.
            if RETURN.fullmatch(plain[at]) or plain[at] == "space" and not terminal:
                if at:
                    self.settle(s, wid, 60, 400)
                    self.ready(s, 400)
                self.before_return(s, wid, terminal, client)
            end = next((i for i in range(at + 1, len(combos)) if RETURN.fullmatch(plain[i])
                        or plain[i] == "space" and not terminal), len(combos))
            try:
                with self.hands(s, wid, "key"):
                    for i in range(at, end):
                        if i > at:
                            if s.grant.wait(.03):
                                raise NiriError("revoked")
                            if s.paused:
                                self.gate(s)
                        self.strike(s, wid, combos[i], plain[i])
                        at = i + 1
            except NothingPasted:
                source, combo = s.copied or (None, None)
                if source not in s.windows or source not in self.niri.windows or combo.casefold().endswith("x"):
                    raise
                # A busy application can be too late with what it copied. Its selection is still there.
                s.copied = None
                with self.hands(s, source, "key"):
                    self.daemon.send(s.grant, source, keys.combo_events(chord(combo)))
                s.grant.wait(.6)
        if not terminal and any(p.split("+")[-1] in ("tab", "return", "enter", "escape", "esc") or "+" in p for p in plain):
            s.fields.pop(wid, None)  # this may lead elsewhere on purpose
        self.settle(s, wid, 100)

    def strike(self, s, wid, combo, plain):
        # The clipboard goes from one application to the other by itself, and the next key must not overtake it.
        pasting = plain in ("ctrl+v", "ctrl+shift+v", "shift+insert")
        terminal = self.kind(s, self.target(s, wid)["app_id"], "TerminalEmulator")

        def content():
            # What the focused field holds. Its picture also changes with a blinking caret.
            held = [e["value"] for e in self.elements(wid) if "focused" in e["states"] and e["role"] in ("text", "combo box")]
            if held and not any("\ufffc" in (value or "") for value in held):  # rich editors do not tell
                return held
            return self.exact(s, wid) or self.niri.frame_hash(wid)
        before = content() if pasting else None
        focused_by = time.monotonic() + .5
        while pasting and not terminal and not isinstance(before, list) and time.monotonic() < focused_by:
            s.grant.wait(.05)  # a click just before can still be giving the field its focus
            before = content()
        self.daemon.send(s.grant, wid, keys.combo_events(chord(combo)))
        s.sent += 1
        if plain in ("ctrl+c", "ctrl+x", "ctrl+shift+c", "ctrl+insert") and not (terminal and plain == "ctrl+c"):
            s.copied = wid, combo
        elif s.copied and s.copied[0] == wid:
            s.copied = None  # its selection may be gone
        if pasting and terminal:
            s.pasted.add(wid)
        deadline = time.monotonic() + 1.5
        while pasting and content() == before:
            if time.monotonic() > deadline:
                if isinstance(before, list) and not any(before):  # over something else it can be the same text
                    raise NothingPasted("nothing_pasted: the field did not change. The clipboard may be empty")
                break
            s.grant.wait(.03)
        if pasting or plain in ("ctrl+c", "ctrl+x", "ctrl+shift+c"):
            s.grant.wait(.1 if pasting else .3)

    def before_return(self, s, wid, terminal, client, fields=True):
        """Asks when Enter would run, send or press something that needs a yes."""
        if terminal:
            shown = self.exact(s, wid)
            lines = shown.split("\n") if shown is not None else [b["text"] for b in self.seen(s, wid) or []]
            # A long command goes over several lines.
            line = " ".join([text for text in lines if text.strip()][-3:])
            if wid in s.pasted:
                s.pasted.discard(wid)
                if self.risky(s, "\n".join(lines)):
                    raise NiriError("pasted_command: type it instead, so that the person can see what will run")
            for command in (s.typing.pop(wid, ""), line):
                if self.risky(s, command):
                    self.allow_command(s, command, client)
                    self.present(s, wid)
                    return
            return
        for e in self.elements(wid):
            if "focused" in e["states"] and e["name"]:
                if fields and e["role"] in ("text", "combo box") and sends(e["name"]):
                    self.commit(s, f'Send this?\n{(e["value"] or "").strip()[:300]}'.strip(), client)
                    return self.present(s, wid)
                if e["role"] not in ("text", "combo box") and commits(e["name"]):
                    self.commit(s, f'Press "{e["name"][:80]}"?', client)
                    return self.present(s, wid)

    def closing(self, s, wid):
        """Whether the person asked in so many words to close this window."""
        window = self.niri.windows.get(wid, {})
        meant = (names_it(s.goal, window.get("title")) or claims(s.goal, self.name(window)) if window else False) or (
            points_here(s.goal) and wid == self.origin)
        return meant and bool(re.search(r"\b(close|quit|exit|shut|dismiss)\b", s.goal, re.I))

    def risky(self, s, command):
        return destroys(command) or s.prompted and s.web and reaches(command)

    def allow_command(self, s, command, client, title="Run this command?", general=False):
        """The whole command, or no command. What a person cannot read they cannot allow."""
        command = command.strip()
        if len(command) > 380 or command.count("\n") > 4:
            raise NiriError("command_too_long: the person has to see all of it. Write it to a file first, or split it up")
        if not (general and s.trusted):
            self.commit(s, f"{title}\n{command}", client, s.web, general)

    def spot(self, s, wid, at):
        """A position in the window, from a name or from a picture."""
        if isinstance(at, str):
            return center(self.appear(s, self.locate, s, wid, at)["bounds"])
        k = self.factor(s, wid)
        w, h = self.target(s, wid)["layout"]["window_size"]
        x, y = at[0] / k, at[1] / k
        if not (0 <= x < w and 0 <= y < h):
            raise NiriError(f"outside_window: positions go up to [{w * k:.0f}, {h * k:.0f}]")
        return x, y

    def wheel(self, s, wid, dx, dy, at=None, animate=None):
        w, h = self.target(s, wid)["layout"]["window_size"]
        x, y = self.spot(s, wid, at) if at is not None else (w / 2, h / 2)
        with self.hands(s, wid, "scroll"):
            self.daemon.act(s.grant, dict(window_id=wid, type="scroll", x=x, y=y, dx=dx, dy=dy,
                                          visual=True, animate_ms=self.glide(s) if animate is None else animate))
            s.sent += 1
        self.settle(s, wid)

    def scroll_to(self, s, wid, text, up):
        h = self.target(s, wid)["layout"]["window_size"][1]
        before, look = None, False
        deadline = time.monotonic() + 25
        for _ in range(60):
            document = self.document(s, wid, 0)
            known = document.find(text) if document else None
            if known and (known[2] or self.seek(s, wid, text)):
                return
            here = document.split()[0] if document else ""
            if len(here) > 200 and not look:
                now = here  # a PDF only tells of the pages near by, so go on until it comes up
            else:
                found = self.visible(s, wid, text)
                now = [b["text"] for b in self.seen(s, wid) or []]
                # Leave room below, where a footer or the edge may cover it.
                if found and (found[0][1][1] + found[0][1][3] < h * .93 or now == before):
                    return
            if now == before:
                if look or len(here) <= 200:
                    break
                # Not among its words. It can be in a picture, so go back and look.
                look, before = True, None
                self.wheel(s, wid, 0, 20000 if up else -20000, animate=0)
                self.ready(s)
                continue
            if time.monotonic() > deadline:
                raise NiriError(f"not_visible: {text}. I looked for it for a while, and stopped scrolling here")
            self.wheel(s, wid, 0, -h * .7 if up else h * .7, animate=0 if before else None)
            self.ready(s)
            before = now
            self.gate(s)
        raise NiriError(f"not_visible: {text}. I scrolled to the end")

    def appear(self, s, find, *args):
        """Content can arrive a moment after the window looks settled."""
        begin, sought = time.monotonic(), False
        deadline = begin + 2.5
        while True:
            try:
                return find(*args)
            except NiriError as e:
                if not str(e).startswith("element_not_found") or time.monotonic() >= deadline:
                    raise
            if s.behind.get(s.current) == args[1]:
                raise Moved()
            if time.monotonic() - begin > .3 and not sought and find == self.locate:
                sought = True
                self.seek(s, *args[1:])
                deadline = time.monotonic() + 1.5
            self.gate(s)
            s.grant.wait(.1)

    def seek(self, s, wid, name, field=False):
        """Scrolls a page to a control or text that it has, but not entirely on screen."""
        deadline = time.monotonic() + 12
        for i in range(12):
            document = self.document(s, wid, 0)
            found = document.find(name, field) if document else None
            if not found or time.monotonic() > deadline:
                return False
            node, way, there = found
            if there:
                return True  # the browser knows better than a look at small print
            self.present(s, wid)
            h = self.target(s, wid)["layout"]["window_size"][1]
            if i or not page.scroll_to(node, h):
                self.wheel(s, wid, 0, way * h * .45, animate=0)
            else:
                self.settle(s, wid)
            self.ready(s, 700)
            # The browser tells of the new positions a moment after it has scrolled.
            for _ in range(6):
                self.gate(s)
                if (document := self.document(s, wid, 0)) and (known := document.find(name, field)) and known[2]:
                    return True
                try:
                    return bool(self.locate(s, wid, name, field))
                except NiriError as e:
                    if not str(e).startswith("element_not_found"):
                        return True
                s.grant.wait(.1)
        return False

    def shows(self, s, wid, text):
        exact = self.exact(s, wid)
        if exact is not None:
            return " ".join(text.split()).casefold() in " ".join(exact.split()).casefold()
        if document := self.document(s, wid):
            # The page knows its text. Pixels only count for what is not part of it, and then to the letter.
            return (" ".join(text.split()).casefold() in " ".join(document.split()[0].split()).casefold()
                    or bool(ocr.search(self.niri.read_text(wid, watch=False)[0], text)))
        wanted = " ".join(text.split()).casefold()
        if (wanted in (self.niri.windows[wid]["title"] or "").casefold()
                or any(wanted == " ".join(e["name"].split()).casefold() for e in self.elements(wid))):
            return True
        if self.visible(s, wid, text):
            return True
        # Recognized in several pieces, which only together are what a person reads.
        return "".join(text.split()).casefold() in "".join("".join(rows(self.seen(s, wid) or [])).split()).casefold()

    def visible(self, s, wid, needle):
        """Where this text is on screen, allowing for a few misread characters."""
        window = self.target(s, wid)
        self.daemon.authorize(s.grant, "observe", window["app_id"])
        self.saw(s, window)
        lines, scale, _, _ = self.niri.read_text(wid, watch=False)
        found = [(text, box) for text, box, _ in ocr.search(lines, needle)] or resembling(lines, needle)
        # A line with nothing else on it is more likely to be the control than a mention of it.
        rows = [ocr.bounds(boxes) for _, boxes, _ in lines if any(boxes)]
        alone = [f for f in found if any(all(abs(a - b) <= 2 for a, b in zip(f[1], row)) for row in rows)]
        return [(text, [v * scale for v in (x0, y0, x1 - x0, y1 - y0)]) for text, (x0, y0, x1, y1) in alone or found]

    def fill_date(self, s, wid, name, text):
        """A date or time in a page is several fields, in the order of the person's language."""
        found = DATE.fullmatch(text.strip()) if len(text.strip()) >= 5 else None
        document = found and self.document(s, wid, 0)
        wanted = " ".join(name.split()).casefold()
        places = [f for n, f in document.dates if " ".join(n.split()).casefold() == wanted] if document else []
        if not places:
            return False
        if len(places) > 1:
            raise NiriError(f"ambiguous_element: {name}. There are {len(places)} dates with this name. Click the first field of the "
                            "right one, and type the numbers")
        fields = places[0]
        values = {k: v for k, v in found.groupdict().items() if v}
        if any(n.casefold().startswith(("am", "pm")) for n, _ in fields) and "hour" in values:
            hour = int(values["hour"])
            values.update(hour=f"{hour % 12 or 12:02}", half="pm" if hour >= 12 else "am")
        todo = [(values[part], node) for n, node in fields for part, names in PARTS.items()
                if part in values and n.casefold().startswith(names)]
        if len(todo) < len(values):
            raise NiriError(f"wrong_fields: {name} has {', '.join(n for n, _ in fields)}. Fill in each of them")
        def fill(value, node):
            field = next((e for e in self.elements(wid) if e.get("node") == node), None)
            if not field:
                raise NiriError(f"element_not_found: {name}")
            self.reachable(s, wid, name, field)
            x, y = center(field["bounds"])
            with self.hands(s, wid, "type"):
                self.daemon.act(s.grant, dict(window_id=wid, type="click", x=x, y=y, visual=True, animate_ms=self.glide(s) // 2))
                s.sent += 1
                s.grant.wait(.08)
                self.daemon.send(s.grant, wid, keys.text_events(value))

        def wrong():
            until = time.monotonic() + 1  # the browser tells a moment later
            while True:
                found = [(v, n) for (v, n), text in zip(todo, page.shown_values([n for _, n in todo]))
                         if text is not None and v.isdigit() and (not text.isdigit() or int(text) != int(v))]
                if not found or time.monotonic() > until:
                    return found
                s.grant.wait(.1)
        for value, node in todo:
            fill(value, node)
        # A list that was still open takes the first click for itself.
        for value, node in wrong():
            fill(value, node)
        self.settle(s, wid)
        self.ready(s, 1000)
        if wrong():
            raise NiriError(f"wrong_date: {name} did not take all of it. Look at it")
        return True

    def pick(self, s, wid, field, text, opened=False, sure=True):
        """Chooses from a drop-down list of a page, whose choices the browser knows without opening it."""
        choices = [c for c in page.options(field["node"]) if c[3]]
        if not choices:
            return False
        names = [" ".join(n.split()).casefold() for n, *_ in choices]
        wanted = " ".join(text.split()).casefold()
        for fits in (lambda n: n == wanted, lambda n: sure and n.startswith(wanted), lambda n: sure and wanted in n):
            found = [i for i, n in enumerate(names) if wanted and fits(n)]
            if found:
                break
        if len(found) != 1 and not sure:
            return False
        if len(found) != 1:
            raise NiriError(f"no_such_choice: {field['name']} has " + ", ".join(n for n, *_ in choices[:40])
                            + (f" and {len(choices) - 40} more" if len(choices) > 40 else ""))
        self.reachable(s, wid, field["name"], field)
        x, y = center(field["bounds"])
        root = page.root_of(self.niri, self.niri.windows[wid])
        direct = bool(root) and page.chromium(root)
        if opened and direct:
            if page.is_open(choices):
                self.daemon.send(s.grant, wid, keys.tap(1))
                s.grant.wait(.1)
            opened = False

        def chosen():
            return next((i for i, c in enumerate(c for c in page.options(field["node"]) if c[3]) if c[2]), None)
        for _ in range(3):
            at = chosen()
            if at == found[0] and not opened:
                s.picked = wid
                return True
            with self.hands(s, wid, "key"):
                if not opened:
                    self.daemon.act(s.grant, dict(window_id=wid, type="move" if direct else "click", x=x, y=y, visual=True,
                                                  animate_ms=self.glide(s)))
                s.sent += 1
                if direct:
                    # The agent's first key would close the list again, because its keyboard only arrives with that key.
                    page.select(choices[found[0]][1])
                else:
                    s.grant.wait(.25)  # until the list is open
                    way = (["Home"] + ["Down"] * found[0] if at is None  # what it shows cannot be chosen
                           else ["Down" if found[0] > at else "Up"] * abs(found[0] - at))
                    for key in way + ["Return"]:
                        self.daemon.send(s.grant, wid, keys.combo_events(key))
                        s.grant.wait(.015)
            opened = False
            self.settle(s, wid)
            self.ready(s, 1500)
            until = time.monotonic() + 1
            while time.monotonic() < until and chosen() != found[0]:  # the browser tells a moment later
                s.grant.wait(.05)
        raise NiriError(f"not_chosen: {field['name']} did not change to {choices[found[0]][0]}")

    def saves(self, wid):
        """Whether a file dialog is for saving, so that the file need not exist. Also when that is not clear."""
        words = [e["name"] for e in self.elements(wid) if e["role"] == "button"] or [self.niri.windows[wid]["title"] or ""]
        return not re.search(r"\b(open|select|upload|åbn|vælg|öffnen|ouvrir|abrir)\b", " ".join(words), re.I) or bool(
            re.search(r"\b(save|gem|speichern|enregistrer|guardar)\b", " ".join(words), re.I))

    def file_dialog(self, wid):
        window = self.niri.windows.get(wid)
        if not window:
            return False
        try:
            root = page.root_of(self.niri, window)
            if root and semantic.a11y.role(root) == "file chooser" or answer_file(window) or PORTALS.search(window["app_id"] or ""):
                return True
            # One of another toolkit: a place for a name, and buttons for yes and no.
            elements = self.elements(wid)
            if not elements:  # Chromium's says nothing about itself
                return bool(FILES.search(window["title"] or ""))
            buttons = " ".join(e["name"] for e in elements if e["role"] == "button")
            return bool(CHOOSES.search(buttons) and any(e["role"] in ("text", "combo box") for e in elements)
                        and not any(e["role"] == "text" and "multi-line" in e["states"] for e in elements))
        except (semantic.a11y.dbus.DBusException, OSError, NiriError):
            return False

    def choose_file(self, s, path, client):
        """Answers the file dialog that is open, to open or to save, whichever kind this desktop has."""
        path = os.path.join(os.path.expanduser("~"), os.path.expanduser(path))
        if not os.path.isdir(os.path.dirname(path)):
            raise NiriError(f"no_such_folder: {os.path.dirname(path)}")
        deadline = time.monotonic() + 4
        while s.current not in s.behind or not self.file_dialog(s.current):
            if time.monotonic() >= deadline:
                raise NiriError("no_file_dialog: first click what opens it")
            self.gate(s)
            s.grant.wait(.05)
        wid = s.current
        window = self.target(s, wid)
        chooser = answer_file(window)
        if not os.path.exists(path) and not (chooser[2] if chooser else self.saves(wid)):
            near = [p for depth in ("", "*/", "*/*/") for p in glob.glob(f"{os.path.expanduser('~')}/{depth}{glob.escape(os.path.basename(path))}")]
            raise NiriError(f"no_such_file: {path}" + (f". There is {', '.join(near[:3])}" if near else ""))
        hidden = any(part.startswith(".") for part in path.split("/"))  # keys and settings live there
        if chooser and chooser[2] and os.path.exists(path):
            self.commit(s, f"Replace this file?\n{path}", client, exact=True)
        elif hidden or os.path.exists(path) and not names_it(f"{s.said} {s.goal}", os.path.splitext(os.path.basename(path))[0]):
            self.commit(s, f"Use this file?\n{path}", client, exact=True)
        self.present(s, wid)
        self.ready(s, 1500, 0, wid)
        origin = s.behind[wid]
        if chooser:
            with self.hands(s, wid, "file"):
                pid, answer, _ = chooser
                with open(answer, "w") as f:
                    f.write(path)
                os.kill(pid, signal.SIGTERM)
        else:
            with self.hands(s, wid, "key"):  # for a new file only the name before the dot is selected
                self.daemon.send(s.grant, wid, keys.combo_events("Ctrl+a"))
            self.type(s, wid, {"type": path}, False, client)
            s.grant.wait(.25)
            with self.hands(s, wid, "key"):
                # What the dialog has added by itself, as for another file whose name begins the same.
                self.daemon.send(s.grant, wid, keys.combo_events("Delete") + keys.combo_events("Return"))
                s.sent += 1
        deadline = time.monotonic() + 4
        while wid in self.niri.windows and s.current == wid:
            if time.monotonic() >= deadline:
                raise NiriError("file_not_chosen: the dialog is still open. Look at what it says")
            self.gate(s)
            s.grant.wait(.05)
        deadline = time.monotonic() + .4
        while s.current == origin and time.monotonic() < deadline:
            s.grant.wait(.05)
        if s.current != origin and s.current in s.behind:
            raise NiriError("file_not_chosen: there is a question or a message about it. Look at what it says")
        if s.current in self.niri.windows:
            self.settle(s, s.current)

    def locate(self, s, wid, name, field=False):
        """One control or text with this name. Otherwise says where the candidates are, so the caller can pick."""
        self.daemon.authorize(s.grant, "observe", self.target(s, wid)["app_id"])
        elements = self.elements(wid)
        wanted = " ".join(name.split()).casefold()
        fields = [e for e in elements if e["role"] in ("text", "password text", "combo box", "spin button")]
        named = [(e, " ".join(e["name"].split()).casefold()) for e in (fields if field else elements)]
        found = [e for e, n in named if n == wanted] or [e for e, n in named if n and field and wanted in n]
        found = [e for e in found if e["role"] in semantic.CONTROLS] or found
        # A page and its browser tab often share a name, and the page can be missing from the tree.
        tabs = [e for e in found if e["role"] == "page tab"]
        found = [e for e in found if e["role"] != "page tab"]
        if not found and (document := self.document(s, wid, 0)) and document.has(name, field):
            # The page has it, out of view or not listed yet. Text that looks the same is something else.
            raise NiriError(f"element_not_found: {name}")
        if not found:
            def on_tab(at):
                return any(x <= at[0] <= x + w and y <= at[1] <= y + h for x, y, w, h in (t["bounds"] for t in tabs))
            found = [dict(role=None, name=text, bounds=bounds) for text, bounds in self.visible(s, wid, name)
                     if not on_tab(center(bounds))] or tabs
        if not found:
            # Names such as "Close tab (Ctrl+W)" or "Search products".
            found = [e for e in elements if e["role"] in semantic.CONTROLS and len(wanted) > 2
                     and wanted in " ".join(e["name"].split()).casefold()]
        if found and found[0]["role"] in MENU and self.kind(s, self.niri.windows[wid]["app_id"], "WebBrowser"):
            found = [dict(e, role=None, bounds=spot) for e in found if (spot := self.seen_at(s, wid, e))]
        # The same control twice, as a link around a button, is one place to click.
        places = {tuple(round(v / 12) for v in center(e["bounds"])): e for e in found}
        found = list(places.values())
        if not found:
            raise NiriError(f"element_not_found: {name}"
                            + (f". Fields here: {', '.join(repr(e['name']) for e in fields[:12] if e['name'])}" if field else ""))
        if len(found) > 1 and (seen := [center(box) for _, box in self.visible(s, wid, name)]):
            # LibreOffice has a second menu bar that nobody sees. What can be read there counts.
            shown = [e for e in found if any(e["bounds"][0] <= x <= e["bounds"][0] + e["bounds"][2]
                                             and e["bounds"][1] <= y <= e["bounds"][1] + e["bounds"][3] for x, y in seen)]
            found = shown if len(shown) == 1 else found
        if len(found) > 1:
            k = self.factor(s, wid)
            spots = [(e["role"] or "text", *center(e["bounds"])) for e in found[:8]]
            raise NiriError(f"ambiguous_element: {name}. Use one of these positions instead: "
                            + ", ".join(f"{role} at [{x * k:.0f}, {y * k:.0f}]" for role, x, y in spots))
        return found[0]

    def under(self, s, wid, x, y):
        """What a position stands for: the smallest named control there, or the text."""
        def covers(bounds):
            return bounds[0] <= x <= bounds[0] + bounds[2] and bounds[1] <= y <= bounds[1] + bounds[3]
        names = [e for e in self.elements(wid) if e["name"] and e["role"] in semantic.CONTROLS and covers(e["bounds"])]
        if names:
            return min(names, key=lambda e: e["bounds"][2] * e["bounds"][3])["name"]
        for block in self.seen(s, wid) or []:
            bx, by, bw, bh = block["bounds"]
            if covers((bx - 6, by - 6, bw + 12, bh + 12)):
                return block["text"]
        return ""

    def blocked(self, s, wid, controls):
        """What is in front of each of these, as far as the browser tells."""
        try:
            if self.kind(s, self.niri.windows[wid]["app_id"], "WebBrowser"):
                return page.in_front(self.niri, wid, [e["node"] for e in controls])
        except (semantic.a11y.dbus.DBusException, OSError, NiriError, LookupError, TypeError, StopIteration):
            pass
        return [None] * len(controls)

    def reachable(self, s, wid, name, found):
        until = time.monotonic() + .6
        while found and "node" in found:
            cover = self.blocked(s, wid, [found])[0]
            # Just after a page has loaded, the browser does not know yet where everything is.
            if cover is not None or time.monotonic() > until or not self.kind(s, self.niri.windows[wid]["app_id"], "WebBrowser"):
                break
            s.grant.wait(.08)
        else:
            return
        if cover:
            raise NiriError(f'covered: {name} is behind "{cover[:80]}". Deal with that first, or scroll')

    def click(self, s, wid, step, verb, client):
        at = step[verb]
        s.fields.pop(wid, None)
        found = self.appear(s, self.locate, s, wid, at) if isinstance(at, str) else None
        self.reachable(s, wid, at, found)
        x, y = center(found["bounds"]) if found else self.spot(s, wid, at)
        button, count, hold = step.get("button", "left"), step.get("count", 1), step.get("hold")
        self.note(s, "aim", at=[round(x), round(y)], window=wid, found=found and {k: found[k] for k in ("role", "name", "bounds")})
        action = dict(window_id=wid, visual=True, animate_ms=self.glide(s))
        if verb == "click" and button == "left":
            name = found["name"] if found else self.under(s, wid, x, y)
            if commits(name) and not self.kind(s, self.niri.windows[wid]["app_id"], "TerminalEmulator"):
                self.commit(s, f'Click "{" ".join(name.split())[:80]}"?', client)
                self.present(s, wid)
        if verb == "hover":
            action.update(type="move", x=x, y=y)
        elif found and found["role"] and found["name"] and (button, count, hold) == ("left", 1, None):
            action.update(type="click_element", name=found["name"], role=found["role"])
        else:
            action.update(type="click", x=x, y=y, button=button, count=1 if count == 2 else count)
        with self.hands(s, wid, verb):
            held = keys.modifiers(hold) if hold else []
            if held or count == 3:
                # The glide first, so that the modifiers are down only for the click itself.
                overlay.animate(self.niri, s.grant, wid, action, x, y, ripple=True)
                self.daemon.send(s.grant, wid, [keys.key(k, True) for k in held] + keys.click_events(x, y, button, count)
                                 + [keys.key(k, False) for k in reversed(held)])
            else:
                try:
                    self.daemon.act(s.grant, action)
                except (NiriError, semantic.a11y.dbus.DBusException) as e:
                    if isinstance(e, NiriError) and str(e) not in ("ambiguous_element", "element_not_found"):
                        raise
                    # The name was unique by its place, or matched only in part.
                    action.update(type="click", x=x, y=y)
                    self.daemon.act(s.grant, action)
                if count == 2:
                    s.sent += 1
                    s.grant.wait(.07)  # Dolphin takes no notice of a second click in the same instant
                    if wid not in self.niri.windows:
                        return  # one was enough
                    self.daemon.send(s.grant, wid, keys.click_events(x, y, button))
            s.sent += 1
        if found and found["role"] == "combo box" and "node" in found and (button, count, hold) == ("left", 1, None):
            s.list = wid, found
        self.settle(s, wid)
