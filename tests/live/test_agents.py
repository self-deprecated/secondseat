"""Several agents at once, and agents that misbehave."""
from lab import *

def together():
    """Two MCP clients and the person's own request work at the same time, each in windows of its own."""
    provider(); a, b = MCP(), MCP(); a.start("watch", goal="First task"); b.start("background", goal="Second task")
    chat.brain = steps_then([{"open": "terminal"}, {"type": "echo mine-$((5*5))", "enter": True}, {"read": True}], "I got it.")
    calls = [m.begin({"open": "terminal"}, *[{"type": f"echo {n}{i}", "enter": True, "say": f"{n} {i}"} for i in range(5)], {"read": True}) for m, n in ((a, "alpha"), (b, "beta"))]
    time.sleep(.5); tell("do the sum"); time.sleep(1.2); shot("three"); check("three sessions", len(sessions()) == 3, sessions())
    ra, rb = calls[0].wait(), calls[1].wait()
    check("first", ra.get("ok") and "alpha4" in ra["reads"][0]["text"] and "beta" not in ra["reads"][0]["text"], brief(ra)); check("second", rb.get("ok") and "beta4" in rb["reads"][0]["text"] and "alpha" not in rb["reads"][0]["text"], brief(rb))
    done = until(lambda: len(chat.requests) >= 2, 10); check("own", done and "mine-25" in json.dumps(tool_results(chat.requests[-1]["messages"])), chat.requests[-1:] and brief(chat.requests[-1]["messages"][-1]))
    check("one on stage", sum(s["where"] == "watch" for s in sessions()) <= 1, sessions()); own = [set(s["windows"]) for s in sessions()]; check("own windows", all(not x & y for i, x in enumerate(own) for y in own[:i]), own)
    wa = ra["windows"][0]["window"]; r = b.do({"window": wa, "type": "x"}); check("not each other's windows", r.get("error") == "not_in_session", brief(r)); r = b.do({"use": wa}); check("cannot take it", "window_not_found" in r.get("error", ""), brief(r)); a.end(); b.end()

def cards_queue():
    """Two approvals at the same moment are asked one after the other."""
    a, b = MCP(), MCP(); ta = Call(a, "session_start", goal="First", apps=["terminal"]); time.sleep(.15); tb = Call(b, "session_start", goal="Second", apps=["terminal"])
    until(lambda: find(AMBER, 4), 5); time.sleep(.4); shot("queue"); ask(); time.sleep(.15); keyboard("\n"); time.sleep(.6); check("first", ta.result and ta.result.get("approved"), ta.result); check("second still open", tb.result is None and find(AMBER, 4))
    ask(); time.sleep(.45); keyboard("\t\n"); r = tb.wait(3); check("second", r.get("where") == "background", r); check("first keeps its place", next(s for s in sessions() if s["goal"] == "First")["where"] == "watch")

def browser_race():
    """Two agents open the same browser at the same moment. Each gets its own window."""
    page = "file:///tmp/tests/site/index.html"; a, b = MCP(), MCP(); a.start("background", apps=["firefox"]); b.start("background", apps=["firefox"])
    a.do({"open": "firefox", "args": [page]}); c = a.begin({"open": "firefox", "args": [page + "?a"]}); r = b.do({"open": "firefox", "args": [page + "?b"]}); q = c.wait()
    check("both opened", r.get("ok") and q.get("ok"), (brief(r), brief(q))); check("separate", {w["window"] for w in r["windows"]}.isdisjoint({w["window"] for w in q["windows"]}) and len(q["windows"]) == 2, (r["windows"], q["windows"]))

def client_dies():
    """An agent that disappears in the middle leaves the desktop usable, and its session can be stopped."""
    m = MCP(); m.start("watch"); m.do({"open": "terminal"}); m.begin(*[{"type": f"echo z{i}", "enter": True} for i in range(20)]); time.sleep(1); m.p.kill(); time.sleep(1.2); before = screen_text(focused()); time.sleep(1); check("stops acting", screen_text(focused()) == before)
    n = MCP(); r = n.start("watch"); check("another can start", r.get("approved"), r); r = n.do({"open": "terminal"}, {"type": "echo fine", "enter": True}, {"read": True}); check("and works", r.get("ok") and "fine" in r["reads"][0]["text"], brief(r))

def parallel_calls():
    """One agent, two calls at once."""
    m = MCP(); m.start("background"); m.do({"open": "terminal"}); t = m.begin({"type": "sleep 1; echo first", "enter": True}, {"read": True}); time.sleep(.3)
    x = subprocess.run(["secondseat", "live-do", "--session", m.session, "--steps", '[{"type":"zzz"}]'], capture_output=True, text=True).stdout; check("second is refused", "busy" in x or "unknown" in x or "usage" in x.lower(), x); r = t.wait(); check("first unharmed", r.get("ok") and "zzz" not in r["reads"][0]["text"], brief(r))

def stop_everything():
    a, b = MCP(), MCP(); a.start("watch"); b.start("background"); t = [m.begin({"open": "terminal"}, *[{"type": f"echo q{i}", "enter": True} for i in range(20)]) for m in (a, b)]; time.sleep(1.5); t0 = time.monotonic(); chord("alt", "\x1b"); r = [c.wait(4) for c in t]; log("stopped after", round(time.monotonic() - t0, 2))
    check("both stopped", all(x.get("error") == "stopped_by_user" for x in r), [brief(x) for x in r]); check("no sessions", until(lambda: not sessions(), 2) is not None)

def broker_dies():
    """The standby takes over. Nothing is left on screen, and a new session works."""
    m = MCP(); m.start("watch"); m.do({"open": "terminal"}); pid = cli("health")["daemon_pid"]; m.begin(*[{"type": f"echo z{i}", "enter": True} for i in range(20)]); time.sleep(.7); os.kill(pid, 9); time.sleep(1.5)
    check("another broker", cli("health").get("daemon_pid") not in (pid, None)); check("nothing left on screen", not find(ROSE)); check("at most one panel", len(sh("pgrep", "-f", "quickshell.*shell.qml").stdout.split()) <= 1, sh("pgrep", "-af", "shell.qml").stdout)
    n = MCP(); r = n.start("watch"); r = n.do({"open": "terminal"}, {"type": "echo again", "enter": True}, {"read": True}); check("works again", r.get("ok") and "again" in r["reads"][0]["text"], brief(r))

def over_an_answer():
    """A question of another agent does not wait behind an answer that is only being shown."""
    provider(); chat.brain = lambda m: "Here is your answer."; tell("something"); until(lambda: chat.requests and not session(True).get("phase"), 5); time.sleep(.4); m = MCP(); r = m.start("background"); check("asked at once", r.get("approved"), r); time.sleep(.4); shot("answer-back"); check("the answer is back", find(VIOLET, 4) and session(True).get("answer") == "Here is your answer.", session(True)); m.end()

def falls_behind():
    """The computer is so busy that the broker does not get to the events of the compositor, which then drops it. The session goes on."""
    m = MCP(); m.start("watch"); r = m.do({"open": "terminal"}, {"type": "echo before", "enter": True}); check("works", r.get("ok"), brief(r))
    pids = [int(p) for p in sh("pgrep", "-f", "secondseat.*serve.py").stdout.split()]; [os.kill(p, 19) for p in pids]
    mine = subprocess.Popen(["foot", "sh", "-c", "for i in $(seq 400); do printf '\\033]0;title %d\\007' $i; sleep .008; done; sleep 60"], stderr=-3); time.sleep(4.5); [os.kill(p, 18) for p in pids]; time.sleep(1)
    r = m.do({"type": "echo after", "enter": True}, {"read": True}); check("the session goes on", r.get("ok") and "after" in r["reads"][0]["text"], brief(r)); check("knows the new window", any("title" in w["title"] for w in cli("windows").get("windows", [])), cli("windows")); m.end(); mine.kill()

tests(falls_behind, over_an_answer, together, cards_queue, browser_race, client_dies, parallel_calls, stop_everything, broker_dies)
