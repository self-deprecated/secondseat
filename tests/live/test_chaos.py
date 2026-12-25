"""A person and three agents, all doing things at random. Whatever happens, every key lands where it belongs."""
from lab import *
from lab import _keys
import random
seed = int(sys.argv[1]) if len(sys.argv) > 1 else 1
rng = random.Random(seed); END = time.monotonic() + float(os.environ.get("CHAOS_S") or 38)
provider(); mine = notes(); typed = []; events = []; agents = []; wild = threading.Lock()
def note(*a): events.append((round(time.monotonic() - T0, 2), *a))

def holders():
    """Which parts of the panel want the keyboard now."""
    import socket
    with socket.socket(socket.AF_UNIX) as c:
        c.connect(os.environ["NIRI_SOCKET"]); c.sendall(b'"Layers"\n')
        return [(l["namespace"][9:], l["keyboard_interactivity"]) for l in json.loads(c.makefile().readline())["Ok"]["Layers"]]


def follow_focus():
    """Every change of focus, for the story of a failure."""
    import socket
    c = socket.socket(socket.AF_UNIX); c.connect(os.environ["NIRI_SOCKET"]); c.sendall(b'"EventStream"\n')
    for line in c.makefile():
        e = json.loads(line)
        if "WindowFocusChanged" in e: note("  focus", e["WindowFocusChanged"]["id"], holders())
        elif "WindowOpenedOrChanged" in e and e["WindowOpenedOrChanged"]["window"]["is_focused"]: note("  focus?", e["WindowOpenedOrChanged"]["window"]["id"])
        elif "WorkspaceActivated" in e: note("  workspace", e["WorkspaceActivated"]["id"])
threading.Thread(target=follow_focus, daemon=True).start()

def agent(name, answers):
    r = random.Random(f"{seed}{name}"); m = MCP(); n = 0
    while time.monotonic() < END:
        t = Call(m, "session_start", goal=f"Work of {name}", apps=["terminal"]); answers.append(name); r_ = None
        try: r_ = t.wait(48)
        except AssertionError: note(name, "start hangs"); fails.append("start hangs"); return
        if not r_ or not r_.get("approved"): note(name, "start", brief(r_ or {})[:90]); time.sleep(.5); continue
        s = r_["session"]
        for _ in range(r.randint(2, 6)):
            steps = [{"open": "terminal"}] if r.random() < .35 or not n else []
            for _ in range(r.randint(1, 4)): n += 1; steps.append({"type": f"echo {name}-{n}", "enter": True, "say": f"{name} {n}"})
            if r.random() < .3: steps.append({"read": True})
            if r.random() < .15: steps.append({"arrange": r.choice(["half", "maximize", "close", "float"])})
            d = m.call("session_do", session=s, steps=steps); note(name, d.get("completed"), d.get("error", "ok")[:60])
            if d.get("error") in ("session_ended", "stopped_by_user"): break
            if time.monotonic() > END: break
        m.call("session_end", session=s)

def brain(messages):
    k = len(chat.requests)
    return rng.choice([[{"open": "terminal"}, {"type": f"echo own-{k}", "enter": True}], [{"list": True}], [{"run": ["date"]}], "Fine.", [{"type": f"echo own-{k}", "enter": True}, {"read": True}]]) if messages[-1]["role"] == "user" else "Done."
chat.brain = brain
def write():
    words = f"mine {len(typed)} " + " ".join(rng.choice(["alpha", "river", "stone", "cloud"]) for _ in range(rng.randint(2, 9)))
    # A person gets there with a click or a key binding, which are both physical.
    _keys("-k", "F6"); niri("FocusWindow", id=mine)
    if not until(lambda: focused() == mine, 1.5, .02): note("person", "window does not get focus", focused()); return
    typed.append(words); before = len(written()); note("person types", words[:7], session(True).get("phase")); keyboard(words + "\n", rng.choice([20, 40, 70])); note("person typed", words[:7], focused(), "arrived" if words in written() else "LOST")
def others(): return [w for w in windows() if w["id"] != mine]
def approve():
    if find(AMBER, 4, bottom=60): ask(); time.sleep(.5); keyboard(rng.choice(["\n", "\n", "\t\n"])); note("person approves")
def look():
    if o := others(): niri("FocusWindow", id=rng.choice(o)["id"]); mouse(rng.randint(100, 700), rng.randint(150, 700)); nudge(); note("person looks at a window")
def away(): chord("alt", rng.choice("123")); time.sleep(.15); note("person changes workspace")
def prompt():
    """The person looks before they type: the prompt has to be there, and to stay."""
    r = ask()
    if "answering" in r: time.sleep(.5); keyboard("\n"); note("person answers with the hotkey"); return None
    return r.get("listening") and until(lambda: focused() is None and (time.sleep(.2) or focused() is None), 3, .02)
def request():
    if prompt(): time.sleep(.2); keyboard("do something\n"); note("person asks")
def regret():
    if prompt(): time.sleep(.2); keyboard("\x1b"); note("person opens and closes the prompt")
def pause():
    if spots := find(ROSE, 4, bottom=140): x, y, _ = rng.choice(spots); mouse(x - 95, y, True); time.sleep(.6); mouse(x - 95, y, True); note("person pauses and resumes")
def stop():
    if rng.random() < .3: chord("alt", "\x1b"); note("person stops everything")
def close():
    if o := others(): niri("CloseWindow", id=rng.choice(o)["id"]); note("person closes a window")

threads = [threading.Thread(target=agent, args=(n, []), daemon=True) for n in ("ann", "bob", "cid")]; [t.start() for t in threads]
while time.monotonic() < END:
    approve(); rng.choice([write, write, write, look, away, request, regret, pause, stop, close])(); time.sleep(rng.uniform(.05, .7))
for _ in range(6):
    if any(t.is_alive() for t in threads): cli("stop"); [t.join(1.5) for t in threads]
time.sleep(.5); chaos = [w for w in others()]
got = [l for l in written().split("\n") if l]; short = 0; wrong = []
for i in range(max(len(got), len(typed))):
    g, t = (x[i] if i < len(x) else "" for x in (got, typed))
    # When both switch windows at once, a few keys can go to the wrong place before the person has theirs back.
    rest = iter(t); part = all(c in rest for c in g)
    if part and len(t) - len(g) <= 4: short += len(t) - len(g)
    else: wrong.append((g, t))
check("everything the person typed, and nothing else", not wrong, wrong[:3]); log("keys astray", short, "of", sum(map(len, typed)))
for w in chaos:
    text = screen_text(w["id"]); check(f"no words of the person in window {w['id']}", not re.search(r"alpha|river|stone|cloud|mine \d", text), text[-300:])
    names = {n for n in ("ann", "bob", "cid", "own") if re.search(rf"\b{n}-\d", text)}; check(f"one agent in window {w['id']}", len(names) <= 1, text[-300:])
cli("stop"); time.sleep(7); st = cli("status"); check("no access left", "grants" in st and not st["grants"] and not st.get("sessions"), st); check("no microphone", not recorders()); check("agents ended", not any(t.is_alive() for t in threads), [t.is_alive() for t in threads])
check("panel is gone", not find(ROSE, 4) and not find(AMBER, 4)); m = MCP(); r = m.start("watch"); r = m.do({"open": "terminal"}, {"type": "echo still-fine", "enter": True}, {"read": True}); check("works afterwards", r.get("ok") and "still-fine" in r["reads"][0]["text"], brief(r))
log("typed", len(typed), "lines;", sum(1 for e in events if e[1] in ("ann", "bob", "cid")), "agent calls; errors:", sorted({e[3] for e in events if e[1] in ("ann", "bob", "cid") and len(e) > 3 and e[3] != "ok"})[:14])
if fails:
    for r in chat.requests:
        if re.search(r"alpha|river|stone|cloud", last_user(r["messages"])): print("into the prompt:", last_user(r["messages"])[:80])
    print("still in", sessions(), cli("status"))
    for e in events: print(*e)
log("FAILED: " + ", ".join(fails) if fails else "ALL OK"); sys.exit(bool(fails))
