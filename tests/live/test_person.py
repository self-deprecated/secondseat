"""The person uses the computer while agents do."""
from lab import *
from lab import _keys

LONG = " and ".join(f"word{i}" for i in range(24))

def typing_elsewhere():
    """The agent opens and uses windows while the person types in theirs. Every key arrives, no focus is taken."""
    mine = notes(); m = MCP(); m.start("watch"); niri("FocusWindow", id=mine); time.sleep(.2)
    text = "the quick brown fox jumps over the lazy dog " * 6
    person = threading.Thread(target=lambda: keyboard(text + "\n", 45)); person.start(); time.sleep(.5)
    r = m.do({"open": "terminal"}, {"type": "echo agent-was-here", "enter": True}, {"read": True}); person.join()
    check("agent worked meanwhile", r.get("ok") and "agent-was-here" in r["reads"][0]["text"], brief(r))
    time.sleep(.3); check("every key arrived", written().strip() == text.strip(), (len(written()), len(text), written()))
    check("still my window", focused() == mine); check("moved to the background", session().get("where") == "background", session()); shot("typing"); m.end()

def leaving():
    """The person clicks on their own window during the work, and it stays in front. Going back resumes watching."""
    mine = notes(); m = MCP(); m.start("watch"); m.do({"open": "terminal"}); wid = next(w["id"] for w in windows() if w["id"] != mine)
    t = m.begin(*[{"type": f"echo step{i}", "enter": True, "say": f"Step {i}"} for i in range(9)], {"read": True})
    time.sleep(1); niri("FocusWindow", id=mine); time.sleep(1); check("stepped aside", session().get("where") == "background", session()); shot("aside")
    keyboard("my own words\n", 30); r = t.wait(); check("finished", r.get("ok") and "step8" in r["reads"][0]["text"], brief(r)); check("not disturbed", written() == "my own words\n" and focused() == mine, (written(), focused()))
    niri("FocusWindow", id=wid); check("watching again", until(lambda: session().get("where") == "watch", 2), session()); m.end()

def workspace():
    """Switching to an empty workspace is leaving as well."""
    m = MCP(); m.start("watch"); m.do({"open": "terminal"}); t = m.begin(*[{"type": f"echo s{i}", "enter": True} for i in range(9)], {"read": True}); time.sleep(.8)
    chord("alt", "2"); r = t.wait(); check("finished", r.get("ok"), brief(r)); check("left alone", focused() is None and session().get("where") == "background", (focused(), session())); m.end()

def same_window_mouse():
    """Movement in the agent's window: it waits and then goes on."""
    m = MCP(); m.start("watch"); m.do({"open": "terminal"}); mouse(300, 300)
    time.sleep(1.8); t = m.begin(*[{"say": "Reading", "type": f"echo n{i}", "enter": True} for i in range(6)], {"read": True}); time.sleep(.7)
    for i in range(8): nudge(9 if i % 2 else -9); time.sleep(.1)
    seen = until(lambda: "control" in session().get("say", ""), 2); shot("yours"); r = t.wait()
    check("gave way", seen); ok = r.get("ok") or "human_takeover" in r.get("error", ""); check("then finished or said so", ok, brief(r)); m.end()

def same_window_keys():
    """Typing into the agent's window ends its plan, because its plan no longer fits."""
    m = MCP(); m.start("watch"); m.do({"open": "terminal"}); time.sleep(.3)
    t = m.begin({"say": "Thinking about it for a moment, slowly and with care"}, {"type": "echo from-agent", "enter": True}, {"read": True}); time.sleep(.5); keyboard("ls folder", 20)
    r = t.wait(); check("stopped", r.get("error", "").split(":")[0] in ("person_used_window", "human_takeover"), brief(r)); check("shows what is there", "ls fold" in r.get("screen", {}).get("text", ""), brief(r)); m.end()

def slow_app():
    """An application that maps late must not catch what the person has begun to type meanwhile."""
    open(HOME + "/.local/share/applications/slow.desktop", "w").write("[Desktop Entry]\nType=Application\nName=Slow\nExec=sh -c 'sleep 1.5; exec foot --app-id slow'\nStartupWMClass=slow\nCategories=Utility;\n")
    mine = notes(); time.sleep(.5); m = MCP(); m.start("watch", apps=["Slow"]); time.sleep(1.3); t = m.begin({"open": "Slow"}); time.sleep(.8)
    text = "typing along happily " * 6; keyboard(text + "\n", 25); r = t.wait(); time.sleep(.3)
    lost = len(text.strip()) - len(written().strip()); check("keys kept", lost <= 3, (lost, written())); check("focus kept", focused() == mine); check("opened", r.get("ok"), brief(r)); log("lost keys", lost); m.end()

def same_app():
    """The person works in Kitty while the agent has a Kitty window of its own in the background."""
    subprocess.Popen(["kitty", "--title", "mine", "-o", "confirm_os_window_close=0", "sh", "-c", f"cat > {HOME}/k.txt"], stderr=-3, stdout=-3); w = until(lambda: window("kitty")); time.sleep(.5)
    m = MCP(); m.start("background", apps=["kitty"]); t = m.begin({"open": "kitty"}, {"type": "echo in-kitty", "enter": True}, {"read": True}); keyboard("my kitty words " * 5 + "\n", 25); r = t.wait()
    check("both work", r.get("ok") and "in-kitty" in r["reads"][0]["text"], brief(r)); check("my words", open(HOME + "/k.txt").read().strip() == ("my kitty words " * 5).strip(), open(HOME + "/k.txt").read()); m.end()

def watched_kitty():
    """On stage, Kitty shares the person's seat. Their first key or movement gets it back."""
    m = MCP(); m.start("watch", apps=["kitty"]); r = m.do({"open": "kitty"}, {"type": "echo shielded", "enter": True}, {"read": True}); check("works", r.get("ok") and "shielded" in r["reads"][0]["text"], brief(r))
    t = m.begin(*[{"type": f"echo k{i}", "enter": True} for i in range(7)]); time.sleep(.9); mouse(300, 300); [(nudge(9), time.sleep(.05)) for _ in range(6)]; seen = until(lambda: "control" in session().get("say", ""), 2); check("gave way", seen, session()); r = t.wait(); log(brief(r)[:200])
    t = m.begin(*[{"type": f"echo k{i}", "enter": True} for i in range(9)]); time.sleep(.9); keyboard("\x1b"); r = t.wait(); check("escape stops", r.get("error") == "stopped_by_user", brief(r))

def screen_lock():
    """Locking ends every session. Afterwards the person is noticed as before."""
    provider(); m = MCP(); m.start("watch"); m.do({"open": "terminal"}); t = m.begin(*[{"type": f"echo l{i}", "enter": True} for i in range(20)]); time.sleep(1); chat.brain = steps_then([{"open": "terminal"}]); lock = subprocess.Popen(["swaylock", "-c", "000000"], stderr=-3); time.sleep(1.5)
    r = t.wait(4); check("stopped by the lock", r.get("error") in ("stopped_by_user", "locked"), brief(r)); lock.send_signal(10); lock.wait(3); time.sleep(.6); check("session is over", "session_ended" in m.do({"read": True}).get("error", ""), sessions()); w = windows()[0]["id"]; before = screen_text(w); time.sleep(1); check("nothing goes on", screen_text(w) == before)
    mine = notes(); m.start("watch"); time.sleep(.3); text = "typing after the lock " * 5; p = threading.Thread(target=lambda: keyboard(text + "\n", 45)); p.start(); time.sleep(.5); r = m.do({"open": "terminal"}); p.join(); time.sleep(.3); check("typing is protected again", len(text) - len(written()) <= 2, written()); m.end()

def pausing():
    """Pause holds a click that is already gliding. Escape in the prompt leaves a pause as it was."""
    provider(); logf = HOME + "/sample.log"; done = lambda: open(logf).read().count("clicked Archive") if os.path.exists(logf) else 0
    m = MCP(); m.start("watch", apps=["Sample App"]); m.do({"open": "Sample App"}); t = m.begin(*[{"click": "Archive"} for _ in range(12)]); until(lambda: done() >= 2, 8); x, y, _ = max(until(lambda: find(ROSE, 4, bottom=60), 5)); mouse(x - 78, y, True); shot("pausing"); until(lambda: session().get("phase") == "paused", 2); time.sleep(.1); n = done(); time.sleep(1.5); check("no click while paused", session().get("phase") == "paused" and done() == n, (session(), n, done()))
    ask(); time.sleep(.4); keyboard("\x1b"); time.sleep(.5); check("still paused", session().get("phase") == "paused" and done() == n, (session(), done())); x, y, _ = max(find(ROSE, 4, bottom=60)); mouse(x - 78, y, True); r = t.wait(); check("goes on", done() >= 10, (done(), brief(r))); m.end()

def half_a_command():
    """The person leaves an unfinished command in the agent's window. The agent must not finish it."""
    m = MCP(); m.start("background"); m.do({"open": "terminal"}); w = windows()[0]["id"]; niri("FocusWindow", id=w); time.sleep(.5); keyboard("rm precious", 40); time.sleep(.2); chord("alt", "1"); time.sleep(2.5)
    r = m.do({"type": " file", "enter": True}); check("is told first", "person_used_window" in r.get("error", "") and "rm precious" in r["screen"]["text"] and "file" not in r["screen"]["text"], brief(r)); m.end()

def own_new_window():
    """A window the person opens next to a working agent stays theirs."""
    m = MCP(); m.start("background"); m.do({"open": "terminal"}); t = m.begin(*[{"type": f"echo w{i}", "enter": True} for i in range(12)], {"read": True}); time.sleep(.6); _keys("-k", "F6"); mine = notes("mine"); r = t.wait(); check("not taken", [w["window"] for w in r["windows"]] != [] and mine not in [w["window"] for w in r["windows"]] and written("mine") == "", brief(r)); m.end()

def answer_elsewhere():
    """An answer that comes while the person works in another window is one line. Pointing at it opens it."""
    provider(); mine = notes(); chat.brain = steps_then([{"open": "terminal"}, *[{"type": f"echo {i}", "enter": True} for i in range(4)]], "It is done.\nThis is the second line of a longer answer.\nAnd a third."); tell("count"); until(lambda: len(windows()) > 1, 6); time.sleep(.4); _keys("-k", "F6"); niri("FocusWindow", id=mine); until(lambda: not session(True).get("phase"), 12); time.sleep(.6); shot("slim"); slim = find((19, 15, 34), 7, top=80, bottom=130); check("one line", len(slim) == 0, slim); keyboard("still mine\n"); time.sleep(.2); check("keyboard is mine", written() == "still mine\n", written()); mouse(760, 25); nudge(); time.sleep(.6); shot("opened"); check("opens", find(VIOLET, 60, top=40, bottom=200))

def dialog_meanwhile():
    """The agent's own dialog joins its session, also while the person types in another window. After it has closed, the plan goes on behind it."""
    mine = notes(); m = MCP(); m.start("background", apps=["Sample App"]); m.do({"open": "Sample App"}); logf = HOME + "/sample.log"; text = "typing all the while " * 14; p = threading.Thread(target=lambda: keyboard(text + "\n", 45)); p.start(); time.sleep(.6)
    r = m.do({"click": "Open dialog"}, {"wait_for": "A second window"}, {"click": "Apply details"}, {"click": "Archive"}); p.join(); time.sleep(.2); done = open(logf).read(); check("used the dialog and went on", r.get("ok") and "applied" in done and "clicked Archive" in done, (brief(r), done)); check("my typing is whole", written().strip() == text.strip(), written()); m.end()

def looked_between():
    """The person clicks something in the agent's window between two calls. The next step hears about it first."""
    m = MCP(); m.start("watch", apps=["Sample App"]); r = m.do({"open": "Sample App"}); e = next(x for x in cli("a11y", "--window-id", str(focused()))["elements"] if x["name"] == "Your name" and x["role"] == "text"); g = windows()[0]["geometry"]; mouse(g[0] + e["bounds"][0] + 40, g[1] + e["bounds"][1] + 12, True); time.sleep(.3); keyboard("mine"); time.sleep(2)
    r = m.do({"type": "agent", "into": "Your name"}); check("told first", "person_used_window" in r.get("error", ""), brief(r)); r = m.do({"type": " agent", "into": "Your name"}); check("then goes on", r.get("ok"), brief(r)); m.end()

def first_key():
    """After a quiet moment the person begins to type just as the agent's window comes to the front. They get their window back."""
    mine = notes(); time.sleep(.3); m = MCP(); m.start("watch"); m.do({"open": "terminal"}); wid = next(w["id"] for w in windows() if w["id"] != mine); time.sleep(.3); niri("FocusWindow", id=mine); time.sleep(6); m.end(); time.sleep(.5)
    m.start("watch"); time.sleep(1.6); t = m.begin({"open": "terminal"}, {"type": "echo later", "enter": True}, {"read": True}); until(lambda: focused() not in (mine, None), 6, .005); keyboard("these words are mine and mine alone\n", 60); time.sleep(.2); w = written(); check("nearly all of it is mine", len(w) >= 32 and focused() == mine, (w, focused())); log("lost", 36 - len(w)); r = t.wait(); check("no half command runs", "command not found" not in json.dumps(r) and "person_used_window" in r.get("error", ""), brief(r)[:300]); m.end()

def crossing():
    """The person goes to their window at the very moment the agent brings one forward, again and again."""
    import random
    rng = random.Random(5); mine = notes(); m = MCP(); m.start("watch"); a = m.do({"open": "terminal"})["windows"][0]["window"]; b = [w["window"] for w in m.do({"open": "terminal"})["windows"] if w["window"] != a][0]; lines = []; lost = 0
    for i in range(7):
        niri("FocusWindow", id=a); until(lambda: session().get("where") == "watch", 3); time.sleep(1.3); t = m.begin(*[{"window": w, "type": f"echo {i}", "enter": True} for w in (b, a, b, a, b, a)]); time.sleep(.3 + rng.random() * 1.2)
        _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(rng.random() * .25); line = f"line {i} belongs to me alone"; keyboard(line + "\n", 45); time.sleep(.25); got = written().split("\n")[-2] if "\n" in written() else ""; lost += len(line) - len(got); lines.append(got); t.wait(30)
    log("keys lost in", len(lines), "crossings:", lost, lines); check("the words are mine", lost <= 3 and all("belongs to me alone" in l for l in lines), lines); check("the focus as well", focused() == mine); m.end()

def shortcuts():
    """Leaving with a key binding of the desktop, right after the agent's window came forward. The binding decides where to."""
    mine = notes(); m = MCP(); m.start("watch"); a = m.do({"open": "terminal"})["windows"][0]["window"]; m.do({"open": "terminal"}); b = next(w["window"] for w in m.do({"list": True})["open_windows"][0] if w.get("used_by") == "you" and w["window"] != a); wrong = []
    for i in range(6):
        niri("FocusWindow", id=a); until(lambda: session().get("where") == "watch", 3); time.sleep(1.4); t = m.begin(*[{"window": w, "type": f"echo {i}", "enter": True} for w in (b, a, b, a)]); time.sleep(.35 + i * .11); chord("alt", "2"); time.sleep(.45); f = focused(); time.sleep(.3)
        if f is not None or focused() is not None: wrong.append((i, f, focused()))
        t.wait(30); chord("alt", "1"); time.sleep(.3)
    check("an empty workspace stays empty and in front", not wrong, wrong); m.end()

def running_browser():
    """The person's browser is open already, so it is the one that opens the agent's window, in front of what they are typing."""
    mine = notes(); U = "file:///tmp/tests/pad.html"; total = 0
    for app, argv in (("firefox", ["firefox", "--profile", HOME + "/ff"]), ("chromium", ["chromium", "--no-sandbox", f"--user-data-dir={HOME}/cr", "--no-first-run", "--ozone-platform=wayland"])):
        subprocess.Popen([*argv, U + "#mine"], stderr=-3, stdout=-3); w = until(lambda: next((w["id"] for w in windows() if w["title"].startswith("mine")), None), 25); time.sleep(1.5); _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(.6)
        for where in ("background", "watch"):
            before = len(written()); text = f"{app} {where} " + "typing on and on " * 7; m = MCP(); m.start(where, apps=[app]); time.sleep(.4); t = m.begin({"open": app, "args": [U + "#agent"]}); keyboard(text + "\n", 40); r = t.wait(); time.sleep(.3); got = written()[before:].strip(); agent = [x["title"] for x in windows() if x["id"] in [y["window"] for y in r.get("windows", [])]]; lost = len(text.strip()) - len(got); total += lost
            check(f"{app} {where}: opens", r.get("ok") and len(agent) == 1, brief(r)); log(app, where, "lost", lost, "took", r["_s"]); check(f"{app} {where}: my keys are mine", lost <= 3 and focused() == mine and not re.search(r"typing|and", agent[0] if agent else ""), (lost, got, agent, focused())); c = m.do({"arrange": "close"}); log("close", brief(c)[:260]); m.end(); until(lambda: not any(x["title"].startswith("agent") for x in windows()), 5); time.sleep(.6)
        niri("CloseWindow", id=w); time.sleep(.5)
    log("keys lost", total)

tests(running_browser, shortcuts, crossing, first_key, dialog_meanwhile, looked_between, answer_elsewhere, screen_lock, pausing, half_a_command, own_new_window, typing_elsewhere, leaving, workspace, same_window_mouse, same_window_keys, slow_app, same_app, watched_kitty)
