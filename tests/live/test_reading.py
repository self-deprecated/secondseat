"""What an agent is told about a window, and how long it waits for it."""
from lab import *
PAGE = "file:///tmp/tests/article.html"

def article():
    for app in ("firefox", "chromium"):
        m = MCP(); m.start("watch", apps=[app]); r = m.do({"open": app, "args": [PAGE]}); s = r["screen"]; t = s["text"]; log(app, repr(t[:330]), "|", s.get("further_down"))
        check(f"{app}: what is further down, behind a cookie bar", "persimmon" in s.get("further_down", "") and "this is the end" in s["further_down"] and "persimmon" not in t, s.get("further_down")); check(f"{app}: words around a link", "Water boils at 100 C and freezes at 0 C." in t, t); check(f"{app}: blocks in a link stay apart", "iPhone 15999" not in t and "iPhone 15" in t, t); check(f"{app}: an editor's paragraphs", "all is well" in t, t)
        r = m.do({"wait_for": "Section 4.2 Boiling", "timeout_s": 2}); check(f"{app}: another number is not the same", "not_visible" in r.get("error", ""), brief(r)); r = m.do({"scroll_to": "Section 4.2"}); check(f"{app}: nor when scrolling", "not_visible" in r.get("error", ""), brief(r)); r = m.do({"scroll_to": "persimmon"}); check(f"{app}: scrolls to it", r.get("ok") and "persimmon" in r["screen"]["text"], brief(r)); m.end()

def dialogue():
    """A program that waits for input does not hold up the next step. A command still does."""
    m = MCP(); m.start("background"); m.do({"open": "terminal"}); r = m.do({"type": "python3 -q", "enter": True}, {"type": "6*7", "enter": True}, {"type": "exit()", "enter": True}, {"read": True}); log("python took", r["_s"]); check("python answers quickly", r.get("ok") and "42" in r["reads"][0]["text"] and r["_s"] < 9, brief(r))
    r = m.do({"type": "sleep 2; echo do""ne-now", "enter": True}, {"read": True}); check("waits for a command", "\ndone-now" in r["reads"][0]["text"], brief(r)); r = m.do({"type": "sleep 3; echo ready-now; sleep 30", "enter": True}, {"wait_for": "echo ready-now; sleep 30"}, {"key": "Ctrl+C"}); check("waiting for a text does not wait for the command", r.get("ok") and r["_s"] < 6, brief(r)); m.end()

def generic_names():
    """"terminal" is the terminal, not a page about terminals."""
    provider(); mine = notes("plain"); subprocess.Popen(["firefox", "--profile", HOME + "/ff", PAGE], stdout=-3, stderr=-3); until(lambda: window("firefox", "Best"), 15); time.sleep(1); chat.brain = steps_then([{"use": "terminal"}, {"type": "hello there", "enter": True}]); tell("in my terminal, write hello there"); check("the terminal", until(lambda: "hello there" in written("plain"), 8), (written("plain"), session(True)))

def odd_models():
    """One that cannot see, and one that gives all its calls the same number."""
    provider(); seen = []
    def brain(m):
        pictures = any(isinstance(x["content"], list) for x in m); seen.append(pictures)
        if pictures: return 400
        return "I managed without." if any(x["role"] == "tool" for x in m) else [{"open": "terminal"}, {"look": True}]
    chat.brain = brain; tell("look around"); check("goes on without pictures", until(lambda: session(True).get("answer") == "I managed without.", 10), (session(True), seen))
    n = len(seen); tell("and again"); until(lambda: len(seen) > n and session(True).get("answer"), 8); check("and remembers", True not in seen[n:], seen)
    chat.brain = lambda m: "Both." if m[-1]["role"] in ("tool",) or any(x["role"] == "tool" and "2026" in str(x["content"]) for x in m[-4:]) else {"twice": [{"run": ["date", "+%Y"]}, {"run": ["uname"]}]}; tell("run both"); until(lambda: session(True).get("answer") == "Both.", 8); out = json.dumps(chat.requests[-1]["messages"][-4:]); check("both calls ran", "Linux" in out and time.strftime("%Y") in out, out[-600:])

def long_words():
    """Long instructions and many applications are shown whole, with the buttons in reach."""
    d = HOME + "/.local/share/applications/"; names = ["A Rather Long Application Name", "Visual Studio Something Code", "GNU Image Manipulation Program"]
    for i, n in enumerate(names): open(f"{d}long{i}.desktop", "w").write("\n".join(["[Desktop Entry]", "Type=Application", "Name=" + n, "Exec=foot", "Categories=Utility;", ""]))
    m = MCP(); t = m.start(None, apps=[*names, "terminal"], goal="Compare a few things"); time.sleep(.3); shot("apps"); ask(); time.sleep(.5); keyboard("\n"); r = t.wait(5); m.session = r.get("session"); check("approved", r.get("approved"), r)
    t = m.begin({"ask": "Send this mail?\n" + "\n".join(f"Line {i} of a long mail to somebody" for i in range(45))}); until(lambda: find(AMBER, 4, bottom=60), 5); time.sleep(.6); shot("longask"); press("yes"); r = t.wait(8); check("a long question can be answered", r.get("ok"), brief(r))
    m.do({"open": "terminal"}); t = m.begin({"hand_over": "Please sign in with the account you use at work, approve the request on your phone, wait until the page shows your name, and then press Done here"}); time.sleep(1); shot("longhand"); press("yes"); r = t.wait(8); check("long instructions", r.get("ok"), brief(r)); m.end()

def covered(app="firefox"):
    """A dialog over a page is what counts. Nothing behind it is clicked, and it says what is in front."""
    m = MCP(); m.start("watch", apps=[app]); r = m.do({"open": app, "args": ["file:///tmp/tests/covered.html"]}); s = r["screen"]; log(s.get("covered_by"), "|", s.get("really_on_screen", "")[:160].replace("\n", " / ")); check("tells what is in front", s.get("covered_by") == "Cookies" and "partners" in s.get("really_on_screen", ""), brief(r))
    r = m.do({"click": "Business"}); check("does not click behind it", "covered" in r.get("error", "") and "Cookies" in r["error"], brief(r))
    r = m.do({"type": "cheese", "into": "Search news"}); check("nor types behind it", "covered" in r.get("error", "") and r["inputs_sent"] == 0, brief(r))
    r = m.do({"click": "Reject all"}, {"click": "Business"}, {"wait_for": "cheese"}); check("goes on once it is gone", r.get("ok") and "Business" in windows()[0]["title"] and "covered_by" not in r["screen"], brief(r))
    r = m.do({"click": "Newsletter"}); check("a drawn check box is not covered", r.get("ok") and until(lambda: "Ticked" in windows()[0]["title"], 3), brief(r)); m.end()

def pdf():
    """A contract of four pages, in both browsers: read, and scrolled to a passage by its words."""
    for app in ("firefox", "chromium"):
        m = MCP(); m.start("watch", apps=[app]); r = m.do({"open": app, "args": ["file:///tmp/tests/rent.pdf"]}, {"say": "Looking"}); s = r["screen"]; check(f"{app}: reads it", "7450 kroner" in s["text"] + s.get("further_down", ""), brief(r)); r = m.do({"scroll_to": "Signed in Aarhus"}); check(f"{app}: goes to the end", r.get("ok") and "2 November 2026" in r["screen"]["text"], brief(r)); log("took", r["_s"]); m.do({"arrange": "close"}); m.end()

def covered_chromium(): covered("chromium")

tests(pdf, covered, covered_chromium, article, dialogue, generic_names, odd_models, long_words)
