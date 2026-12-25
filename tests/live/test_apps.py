"""What people do in applications: menus, the clipboard, other alphabets, chats, dragging between windows."""
from lab import *
from lab import _keys
CHAT = "file:///tmp/tests/chat.html"

def chatting():
    m = MCP(); m.start("watch", apps=["firefox"]); m.do({"open": "firefox", "args": [CHAT]})
    r = m.do({"type": "first line\nsecond line", "into": "Message #general"}, {"read": True}); check("a new line does not send", r.get("ok") and "SENT" not in r["reads"][0]["text"] and "second line" in json.dumps(r["screen"] if "screen" in r else r), brief(r))
    t = m.begin({"key": "End"}, {"type": " and more", "enter": True}); check("Enter in a chat asks", until(lambda: find(AMBER, 4, bottom=60), 5)); shot("chat"); press("yes"); r = t.wait(); r = m.do({"read": True}); check("then sends all of it", "second line and more>" in r["reads"][0]["text"], brief(r)); m.end()

def alphabets():
    text = "Grüße, ÆØÅ — 日本語 👋 €5 “quoted”"; m = MCP(); m.start("watch", apps=["firefox", "Sample App", "kitty"]); m.do({"open": "firefox", "args": [CHAT]})
    r = m.do({"type": text, "into": "Notes"}, {"say": "Checking"}); check("in Firefox", text in json.dumps(r["screen"], ensure_ascii=False).replace("\ufeff", ""), brief(r)[-500:])
    r = m.do({"open": "Sample App"}, {"type": text, "into": "Your name", "enter": True}); check("in GTK", text in open(HOME + "/sample.log").read(), open(HOME + "/sample.log").read())
    r = m.do({"open": "kitty"}, {"type": "echo '" + text.replace("“quoted”", "x") + "'", "enter": True}, {"read": True}); check("in Kitty", "日本語 👋 €5" in r["reads"][0]["text"], brief(r)); m.end()

def clipboard():
    """Copy in one application, paste in another. What the person had copied is still theirs."""
    subprocess.run(["wl-copy", "the person's own words"]); m = MCP(); m.start("watch", apps=["firefox", "Sample App"]); m.do({"open": "firefox", "args": [CHAT]}, {"type": "carried over", "into": "Notes"}, {"key": ["Ctrl+A", "Ctrl+C"]}); r = m.do({"open": "Sample App"}, {"click": "Your name"}, {"key": ["Ctrl+V", "Return"]}); time.sleep(.3)
    done = open(HOME + "/sample.log").read() if os.path.exists(HOME + "/sample.log") else ""; check("pasted", "name carried over" in done, (done, brief(r))); m.end(); mine = subprocess.run(["wl-paste", "-n"], capture_output=True, text=True).stdout; log("clipboard of the person now:", repr(mine))

def menus():
    m = MCP(); m.start("watch", apps=["firefox"]); m.do({"open": "firefox", "args": [CHAT]}); r = m.do({"click": "Right-click me", "button": "right"}, {"look": True}); import base64; open(OUT + "/menu.png", "wb").write(base64.b64decode(r.get("_png", ""))); check("sees the menu", "Save Page As" in json.dumps(r["screen"]), brief(r)); r = m.do({"click": "Select All"}, {"read": True}); check("uses the menu", r.get("ok") and "Open menu" not in r["reads"][0]["text"], brief(r))
    r = m.do({"click": "Firefox"}, {"say": "x"}); shot("menu"); check("application menu", "New private window" in json.dumps(r["screen"]) or "Settings" in json.dumps(r["screen"]), brief(r)); m.do({"key": "Escape"}); m.end()

def recall_and_tidy():
    provider(); chat.brain = steps_then([{"open": "terminal"}], "Opened."); tell("open a terminal for me"); until(lambda: windows(), 6); until(lambda: not session(True).get("phase"), 5); time.sleep(.5); shot("tidy")
    ask(); time.sleep(.4); chat.requests.clear(); lab.arrow(); time.sleep(.2); shot("recall"); keyboard("\n"); check("the arrow brings back the last request", until(lambda: chat.requests and "open a terminal for me" in last_user(chat.requests[-1]["messages"]), 4), chat.requests and last_user(chat.requests[-1]["messages"]))

import lab
def arrow():
    """Up is evdev 103, beyond the letters, so this keymap has it further on."""
    names = [*lab._NAMES, *[f"KP_{i}" for i in range(10)], "Left", "Right", "Home", "End", "Prior", "Next", "Insert", "Delete", "Menu", "Pause", "Print", "minus", "equal", "comma", "period", "slash", "semicolon", "apostrophe", "grave", "backslash", "bracketleft", "bracketright", "plus", "asterisk", "underscore", "colon", "question", "exclam", "at", "numbersign", "dollar", "percent", "Up"]
    sh("wtype", *[a for d in names[:103] for a in ("-p", d)], "-s", "120", "-k", names[102], "-s", "30", env={"WAYLAND_DISPLAY": os.environ["HOST_DISPLAY"]})
lab.arrow = arrow
def chromium_menu():
    m = MCP(); m.start("watch", apps=["chromium"]); m.do({"open": "chromium", "args": [CHAT]}); r = m.do({"click": "Right-click me", "button": "right"}); check("sees the menu", "View page source" in r["screen"]["text"], brief(r)); shot("cmenu"); r = m.do({"click": "View page source"}, {"say": "Looking"}); time.sleep(.5); shot("csource"); check("uses the menu", r.get("ok") and until(lambda: "chat.html" in window("chromium-browser")["title"] or len([w for w in windows() if "chrom" in w["app_id"]]) > 1, 4), (brief(r), [w["title"] for w in windows()])); m.end()

def electron():
    """An application made of a web page, as Slack is: reads it exactly, fills it in, and asks before it sends."""
    m = MCP(); m.start("watch", apps=["Team Chat"]); r = m.do({"open": "Team Chat"}); log(windows()); shot("electron"); check("opens", r.get("ok"), brief(r)); check("reads it exactly", "Right-click me" in r["screen"]["text"] and any("Message #general" in c for c in r["screen"].get("controls", [])), brief(r))
    r = m.do({"type": "hello team\nsecond line", "into": "Message #general"}, {"read": True}); check("types", "second line" in json.dumps(r) and "SENT" not in json.dumps(r), brief(r)); t = m.begin({"key": "Return"}); check("asks before Enter sends", until(lambda: find(AMBER, 4, bottom=60), 6)); press("yes"); r = t.wait(); r = m.do({"read": True}); check("sent whole", "second line>" in r["reads"][0]["text"], brief(r)); m.end()

def electron_background():
    """The same in the background, while the person types elsewhere."""
    mine = notes(); m = MCP(); m.start("background", apps=["Team Chat"]); text = "my own words " * 16; p = threading.Thread(target=lambda: keyboard(text + "\n", 45)); p.start(); r = m.do({"open": "Team Chat"}, {"type": "from the agent", "into": "Notes"}, {"read": True}); p.join(); time.sleep(.2); check("types there", r.get("ok") and "from the agent" in r["reads"][0]["text"], brief(r)); check("and I type here", written().strip() == text.strip() and focused() == mine, written()); m.end()

def switcher():
    """A box that closes as soon as the window loses the focus. The keyboard stays with the window from one step to the next."""
    m = MCP(); m.start("watch", apps=["Team Chat"]); r = m.do({"open": "Team Chat", "args": ["/tmp/tests/switcher.html"]}, {"key": "Ctrl+K"}, {"say": "Thinking about who"}, {"type": "Maja", "enter": True}, {"say": "Looking"}); check("goes to the person", r.get("ok") and "Went to Maja" in r["screen"]["text"], brief(r)); shot("switcher")
    r = m.do({"key": "Ctrl+K"}); time.sleep(3); r = m.do({"type": "Jonas"}, {"key": "Return"}, {"say": "Looking"}); check("also in two calls", "Went to Jonas" in r["screen"]["text"] and "Jonas]" not in r["screen"]["text"], brief(r)); r = m.do({"key": "Ctrl+K"}); w = windows()[0]["id"]; time.sleep(2); open_ = "Closed by itself" not in screen_text(w); cli("stop"); check("Stop takes the keyboard back at once", open_ and until(lambda: "Closed by itself" in screen_text(w), 3), screen_text(w)); m.end()

def same_program():
    """The agent has typed in a window of Chromium. The person goes to theirs, of the same program, and types at once."""
    mine = notes(); U = "file:///tmp/tests/pad.html"; C = ["chromium", "--no-sandbox", f"--user-data-dir={HOME}/cr", "--no-first-run", "--ozone-platform=wayland", "--force-renderer-accessibility"]; subprocess.Popen([*C, U + "#mine"], stderr=-3, stdout=-3); w = until(lambda: next((w["id"] for w in windows() if w["title"].startswith("mine")), None), 25); time.sleep(1); niri("FocusWindow", id=mine); time.sleep(.4)
    m = MCP(); m.start("background", apps=["chromium"]); r = m.do({"open": "chromium", "args": [U + "#agent"]}, {"type": "from the agent", "into": "Pad"}); check("types in the background", r.get("ok"), brief(r))
    for i in range(3):
        _keys("-k", "F6"); niri("FocusWindow", id=w); time.sleep(.3); keyboard(f"mine {i} ", 30); time.sleep(.3); _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(.5); r = m.do({"type": f" and {i}"}); check(f"agent {i}", r.get("ok"), brief(r))
    time.sleep(.6); titles = sorted(x["title"].replace(" - Chromium", "") for x in windows() if x["app_id"].startswith("chromium")); check("each in its own window", titles == ["agent: from the agent and 0 and 1 and 2", "mine: mine 0 mine 1 mine 2"], titles); m.end()

def symbols():
    """Every symbol of the keyboard arrives as itself, whatever layout the person uses."""
    text = "a@b.dk {x} [y] ~/z \\\\ | $5 'q' \"r\" <s> #1 %2 ^3 &4 *5 `t` +6 =7 _8 -9 ? ! ; : æøå ÆØÅ ß é".replace("\\\\", chr(92)); m = MCP(); m.start("watch", apps=["kitty", "chromium", "firefox", "terminal"])
    for app in ("firefox", "chromium"):
        r = m.do({"open": app, "args": [CHAT]}, {"type": text, "into": "Notes"}, {"say": "Checking"}); got = next((c for c in r.get("screen", {}).get("controls", []) if '"Notes"' in c), ""); check(app, text[:58] in got, (got, text))
    for app in ("kitty", "terminal"):
        r = m.do({"open": app}, {"type": "cat > /tmp/lab/typed.txt", "enter": True}, {"type": text, "enter": True}, {"key": "Ctrl+D"}); got = open("/tmp/lab/typed.txt").read().rstrip("\n") if os.path.exists("/tmp/lab/typed.txt") else ""; check(app, got == text, (got, text, brief(r)[:200])); os.path.exists("/tmp/lab/typed.txt") and os.unlink("/tmp/lab/typed.txt")
    m.end()

tests(switcher, same_program, symbols, electron, electron_background, chromium_menu, chatting, alphabets, clipboard, menus, recall_and_tidy)
