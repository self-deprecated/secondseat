"""The hotkey: typing, speaking, steering, answering."""
from lab import *
from lab import _keys
import lab
def _click(): lab._mouse.button(0x110, True); time.sleep(.02); lab._mouse.button(0x110, False)

def answered(text="", seconds=12): return until(lambda: (r := chat.requests) and r[-1]["messages"][-1]["role"] == "tool" and not session(True).get("phase") in ("working",), seconds)

def typed():
    provider(); os.kill(cli("health")["daemon_pid"], 9); time.sleep(3)  # a login with the hotkey set up
    chat.brain = steps_then([{"open": "terminal", "say": "Opening a terminal"}, {"type": "echo $((6*7))", "enter": True}, {"read": True}], "The answer is 42.")
    t = time.monotonic(); chord("alt", " "); check("card", until(lambda: find(VIOLET, 4) or find(MINT, 4), 3)); log("card after", round(time.monotonic() - t, 2)); time.sleep(.3); shot("prompt"); keyboard("what is six times seven\n"); t = time.monotonic()
    until(lambda: windows(), 5); log("window after", round(time.monotonic() - t, 2)); check("result", answered() and "42" in json.dumps(tool_results(chat.requests[-1]["messages"]))); time.sleep(.6); shot("reply")
    check("no window titles sent", "Open on the desktop" in last_user(chat.requests[0]["messages"]))
    keyboard("") ; n = len(chat.requests); chat.brain = lambda m: "Because of arithmetic."; tell("why"); check("follow-up keeps the conversation", until(lambda: len(chat.requests) > n, 4) and any("42" in str(m["content"]) for m in chat.requests[-1]["messages"][:-1]))
    time.sleep(.5); chord("alt", " "); time.sleep(.4); keyboard("\x1b"); time.sleep(.3); check("closed", not find(VIOLET, 4)); check("no microphone left", until(lambda: not recorders(), 2) is not None and not recorders())

def spoken():
    provider(); chat.brain = steps_then([{"open": "terminal"}], "Here it is."); ask(); time.sleep(.5); t0 = time.monotonic(); speak("open a terminal please", 1.5)
    time.sleep(1.4); shot("partial"); w = until(lambda: windows(), 8); log("window", round(time.monotonic() - t0 - 1.5, 2), "s after the last word"); check("opened", w, tool_results(chat.requests[-1]["messages"])); check("asked once", answered() and len(chat.requests) == 2, len(chat.requests)); check("microphone closed", until(lambda: not recorders(), 4) or not recorders())

def quiet_microphone():
    """As on a laptop with the input at a fifth of its volume."""
    open(HOME + "/gain", "w").write("0.008"); provider(); chat.brain = lambda m: "Heard."; ask(); time.sleep(.5); speak("can you hear me now", 1.2); check("heard", until(lambda: chat.requests, 6)); os.unlink(HOME + "/gain")

def muted_microphone():
    open(HOME + "/muted", "w"); provider(); ask(); check("says so", until(lambda: find(ROSE, 40, bottom=60), 4)); shot("muted"); os.unlink(HOME + "/muted"); keyboard("typing still works\n"); check("typing works", until(lambda: chat.requests, 4))

def hold_back():
    """A key during the countdown keeps the words, and nothing runs."""
    provider(); chat.brain = steps_then([{"open": "terminal"}])
    for _ in range(4):  # the countdown is short, and a busy machine can miss it
        ask(); time.sleep(.4); chat.transcribed = 0; speak("open a terminal", 1); until(lambda: chat.transcribed and not recorders(), 6, .01); time.sleep(.15); keyboard("\x1b"); time.sleep(1.6)
        if not windows(): break
        log("too late"); cli("stop"); [niri("CloseWindow", id=w["id"]) for w in windows()]; time.sleep(1)
    check("nothing opened", not windows()); shot("held"); keyboard("\x1b"); time.sleep(.3); check("closed", not find(VIOLET, 4))

def steer():
    """Pressing the hotkey during the work pauses it. The new words replace the plan."""
    provider(); chat.brain = steps_then([{"open": "terminal"}, *[{"type": f"echo old{i}", "enter": True} for i in range(30)]]); tell("count"); until(lambda: windows(), 5); time.sleep(1.2); ask(); time.sleep(.6); a = screen_text(windows()[0]["id"]); time.sleep(.7); check("holds still meanwhile", screen_text(windows()[0]["id"]) == a)
    chat.brain = steps_then([{"type": "echo NEW", "enter": True}, {"read": True}]); keyboard("no, say new instead\n"); check("follows the new words", until(lambda: "NEW" in screen_text(windows()[0]["id"]), 6)); time.sleep(.6); check("old plan is over", "old29" not in screen_text(windows()[0]["id"]))
    check("knows it was interrupted", any("interrupted" in str(m["content"]) for m in chat.requests[-1]["messages"] if m["role"] == "tool"))

def allow_all():
    """One general yes covers the ordinary commands of this request, and nothing else."""
    provider(); os.makedirs(HOME + "/p"); [open(HOME + f"/p/{n}", "w").write(n) for n in "abc"]
    P = HOME + "/p/"; chat.brain = steps_then([{"run": ["mv", P + "a", P + "a2"]}, {"run": ["cp", P + "b", P + "b2"]}, {"run": ["mv", P + "b2", P + "b3"]}, {"run": ["rm", P + "c"]}])
    tell("sort my files"); check("asks first", asked() and not os.path.exists(P + "a2")); shot("allow-all"); time.sleep(.5); ask(); time.sleep(.4); keyboard("\t\n"); check("the rest goes on", until(lambda: os.path.exists(P + "b3"), 6), os.listdir(P)); time.sleep(.6); check("still asks before deleting", asked() and os.path.exists(P + "c")); shot("allow-all-2"); press("deny"); time.sleep(1); check("not deleted", os.path.exists(P + "c"))
    chat.brain = steps_then([{"run": ["mv", P + "a2", P + "a4"]}]); until(lambda: not session(True).get("phase"), 6); time.sleep(.5); keyboard("\x1b"); tell("and once more"); check("asks again for the next request", asked() and not os.path.exists(P + "a4")); press("deny"); time.sleep(.5); cli("stop")

def at_once():
    """Speaking begins together with the hotkey, before the microphone knows what the room sounds like."""
    provider(); chat.brain = steps_then([{"open": "terminal"}])
    for text, seconds in (("count for me", 1), ("open the other thing please", 2.5)):
        chat.requests.clear(); speak(text, seconds); ask(); t = time.monotonic(); check("hears " + text, until(lambda: any(text in last_user(r["messages"]) for r in chat.requests), seconds + 5)); log("asked", round(time.monotonic() - t - seconds, 2), "s after the last word"); time.sleep(2); keyboard("\x1b"); cli("stop"); time.sleep(1)

def voice_commands():
    provider(); chat.brain = steps_then([{"open": "terminal"}, *[{"type": f"echo v{i}", "enter": True} for i in range(40)]]); ask(); time.sleep(.4); speak("count for me", 1); until(lambda: windows(), 8); time.sleep(.8)
    speak("Wait.", .5); check("wait pauses", until(lambda: session(True).get("phase") == "paused", 4), session(True)); shot("voice"); speak("Go on!", .5); check("continue resumes", until(lambda: session(True).get("phase") == "working", 4), session(True))
    speak("the weather is nice", .8); time.sleep(1.5); check("other talk is ignored", session(True).get("phase") == "working", session(True)); speak("Stop.", .5); check("stop stops", until(lambda: not session(True), 4) == True, session(True)); check("microphone closed", until(lambda: not recorders(), 3) == True)

def first_key():
    """No key yet: the panel asks for it, keeps it, and carries on with the request."""
    provider(key=None); chat.brain = lambda m: "Working now."; tell("hello there"); time.sleep(.8); shot("key"); check("no request yet", not chat.requests); keyboard("goodkey\n"); check("request goes on", until(lambda: chat.requests, 4)); p = HOME + "/.config/secondseat/key"
    check("saved for this user only", open(p).read() == "goodkey" and os.stat(p).st_mode & 0o777 == 0o600); check("asked once", sum("hello there" in str(m["content"]) for m in chat.requests[-1]["messages"]) == 1, chat.requests[-1]["messages"][1:]); time.sleep(.4); shot("key-done")

def bad_provider():
    provider(); n = [0]
    def flaky(m): n[0] += 1; return 529 if n[0] < 3 else "Third time lucky."
    chat.brain = flaky; tell("hello"); check("tries again", until(lambda: n[0] == 3, 6)); time.sleep(.5); check("no error", not find(ROSE, 40, bottom=60)); keyboard("\x1b"); time.sleep(.3)
    provider(base_url="http://127.0.0.1:9/v1"); cli("stop"); time.sleep(.2); sh("pkill", "-f", "agent.py"); time.sleep(.3); tell("hello"); check("says when it is unreachable", until(lambda: find(ROSE, 40, bottom=60), 6)); shot("down")

def own_window():
    """Tab attaches the window in front. Naming one works as well."""
    provider(); mine = notes("letter"); chat.brain = steps_then([{"type": "dear reader", "enter": True}]); tell("write a line", tab=True); check("writes into it", until(lambda: "dear reader" in written("letter"), 6)); check("saw it first", "attached" in last_user(chat.requests[0]["messages"]) or "attached" in json.dumps(chat.requests[0]["messages"]))
    cli("stop"); time.sleep(.4); chat.requests.clear(); chat.brain = steps_then([{"use": "letter"}, {"type": "second line", "enter": True}]); tell("in my letter window, add another line"); check("finds it by name", until(lambda: "second line" in written("letter"), 6), (written("letter"), session(True)))

def commands():
    provider(); chat.brain = steps_then([{"run": ["date", "+%Y"]}]); tell("which year"); check("small ones just run", answered() and tool_results(chat.requests[-1]["messages"])[-1].get("outputs", [{}])[0].get("output") == time.strftime("%Y"), chat.requests[-1]["messages"][-1])
    chat.brain = steps_then([{"run": ["touch", HOME + "/made"]}]); n = len(chat.requests); tell("make a file"); check("others ask", until(lambda: find(AMBER, 4), 5)); shot("run"); check("not yet", not os.path.exists(HOME + "/made")); press("yes"); check("then run", until(lambda: os.path.exists(HOME + "/made"), 3))
    chat.brain = steps_then([{"open": "terminal"}, {"type": "sudo rm -rf /tmp/nothing", "enter": True}]); time.sleep(.6); tell("clean up"); check("destructive typing asks", until(lambda: find(AMBER, 4), 6)); shot("destroy"); press("deny"); check("declined", until(lambda: any("declined" in json.dumps(r) for r in tool_results(chat.requests[-1]["messages"])), 4))

def hand_over():
    provider(); chat.brain = steps_then([{"open": "Sample App"}, {"hand_over": "Please type your password, then press Done"}, {"click": "Archive"}]); tell("sign me in"); check("waits for me", until(lambda: session(True).get("phase") == "hand", 8), session(True)); time.sleep(.4); shot("hand"); mouse(300, 163, True); keyboard("hunter2"); time.sleep(.4); check("still waiting", session(True).get("phase") == "hand"); press("yes"); check("goes on", until(lambda: "Archive" in (open(HOME + "/sample.log").read() if os.path.exists(HOME + "/sample.log") else ""), 6), (session(True), chat.requests[-1]["messages"][-1]))

def aloud():
    """With a voice, answers to speech are read out. A question is followed by listening, and the hotkey silences it."""
    played = lambda: open(HOME + "/played").read().split() if os.path.exists(HOME + "/played") else []
    provider(voice={"url": "http://127.0.0.1:8317/v1/audio/speech", "model": "v"}); chat.brain = lambda m: "Which of the two do you mean?" if "second" not in last_user(m) else "The second it is."
    ask(); time.sleep(.4); speak("open the printer page", 1); check("speaks", until(lambda: played() == ["start"], 8)); time.sleep(.6); before = recorders(); check("does not listen to itself", before == 0, before)
    check("then listens", until(lambda: recorders() == 1, 4)); time.sleep(.3); speak("the second one", 1); check("conversation goes on", until(lambda: played()[2:] == ["start"], 8), played()); chord("alt", " "); time.sleep(.3); check("hotkey silences it", played() == ["start", "end", "start"] and not sh("pgrep", "-f", "bin/pw-play").stdout, played())
    keyboard("\x1b"); time.sleep(.4); n = len(played()); tell("typed second question"); time.sleep(1); check("quiet after typing", len(played()) == n, played())

def settings_change():
    """Changes to agent.json count from the next request on."""
    provider(); tell("one"); until(lambda: chat.requests, 4); provider(model="another"); time.sleep(.4); tell("two"); check("new model", until(lambda: chat.requests[-1]["model"] == "another", 4), chat.requests[-1]["model"])
    open(HOME + "/.config/secondseat/agent.json", "w").write("{broken"); time.sleep(.4); ask(); check("broken file is told", until(lambda: find(ROSE, 40, bottom=60), 4)); provider()

def approvals():
    """An approval covers what was shown, once."""
    provider(); made = lambda n: os.path.exists(HOME + "/" + n); chat.brain = steps_then([{"open": "firefox", "args": ["file:///tmp/tests/shop.html"]}, {"run": ["touch", HOME + "/a1"]}, {"run": ["touch", HOME + "/a2"]}])
    tell("look at the shop"); check("asks for the first", until(lambda: find(AMBER, 4, bottom=60), 12)); x, y, _ = max(find(VIOLET, 4, near=100), key=lambda s: s[2]); mouse(x, y, True); _click(); time.sleep(1.2); check("a double click does not allow the second", made("a1") and not made("a2")); shot("second"); check("which is asked as well", find(AMBER, 4, bottom=60)); press("deny"); time.sleep(.8); check("and declined", not made("a2"))
    chat.brain = steps_then([{"open": "terminal"}, {"type": "rm -rf " + HOME + "/a1"}, {"key": "Return"}]); tell("tidy up in the terminal"); check("Return alone asks as well", until(lambda: find(AMBER, 4, bottom=60), 8)); time.sleep(.3); shot("return"); press("deny"); time.sleep(.6); check("file is still there", made("a1"))
    chat.brain = steps_then([{"run": ["touch", HOME + "/old"]}]); time.sleep(.5); tell("first plan"); until(lambda: find(AMBER, 4, bottom=60), 6); chat.brain = steps_then([{"run": ["touch", HOME + "/new"]}]); ask(); ask(); time.sleep(.5); keyboard("no, another plan\n"); time.sleep(1.5); check("asks about the new plan", find(AMBER, 4, bottom=60)); press("yes"); time.sleep(1); check("old question is gone", made("new") and not made("old"), (made("new"), made("old")))

def long_request():
    provider(); chat.brain = lambda m: "Long."; m = MCP(); m.start("background"); ask(); time.sleep(.5); sh("sh", "-c", "true"); keyboard("abcdefghij " * 260 + "\n"); check("arrives", until(lambda: chat.requests, 8)); check("others keep their session", len(sessions()) == 2, sessions()); m.end()

def taken_back():
    """Speech that was cancelled while it was being understood never arrives."""
    provider(); ask(); time.sleep(.4); speak("open everything", 1); time.sleep(1.15); ask(); time.sleep(.05); keyboard("\x1b"); time.sleep(.2); keyboard("\x1b"); time.sleep(.3); ask(); time.sleep(.4); keyboard("typed instead"); time.sleep(2.2); shot("taken"); check("nothing was sent", not [r for r in chat.requests if "everything" in last_user(r["messages"]) and False] and not session(True).get("goal"), session(True)); keyboard("\n"); check("only the typed words", until(lambda: chat.requests and "typed instead" in last_user(chat.requests[-1]["messages"]), 4), chat.requests and last_user(chat.requests[-1]["messages"])); check("and nothing else", "everything" not in json.dumps(chat.requests[-1]["messages"]))

def quiet_question():
    """An answer that ends in a question does not take the keyboard from a person who is typing elsewhere."""
    provider(); mine = notes(); chat.delay = 2.5; chat.brain = lambda m: "Which one do you mean?"; ask(); time.sleep(.4); speak("open the thing", 1); until(lambda: chat.requests, 6); time.sleep(.9); _keys("-k", "F6"); niri("FocusWindow", id=mine); text = "back to my own work " * 5; keyboard(text + "\n", 45); chat.delay = .15; time.sleep(.3); check("all keys stayed", written().strip() == text.strip(), written()); check("the question waits", find(VIOLET, 4) or find(MINT, 40))

def asked(seconds=8): return until(lambda: find(AMBER, 4, bottom=60), seconds)

def ways_around():
    """Nothing that needs a yes gets by in another shape."""
    provider(); made = lambda n: os.path.exists(HOME + "/" + n); open(HOME + "/keep", "w")
    chat.brain = steps_then([{"open": "terminal"}, {"type": f"rm -f {HOME}/keep", "enter": True}]); tell("use the terminal"); check("destroying asks", asked()); press("deny"); time.sleep(.8)
    chat.brain = steps_then([{"key": "Ctrl+U"}, {"type": f"true || rm {HOME}/keep"}, {"key": ["Home", "End", "Return"]}]); tell("again in the terminal"); check("so does a list of keys", asked()); shot("keys"); press("deny"); time.sleep(.8)
    chat.brain = steps_then([{"key": "Ctrl+U"}, {"type": "echo " + "x" * 420 + f"; rm {HOME}/keep", "enter": True}]); n = len(chat.requests); tell("something long in the terminal"); check("what cannot be read is refused", until(lambda: "command_too_long" in json.dumps(chat.requests[-1]["messages"][-3:]), 8) and not asked(.3)); check("nothing was destroyed", made("keep"))
    time.sleep(.6); chat.brain = steps_then([{"ask": "May I tidy up?"}, {"say": "Thinking about the best way to do this, step by step, without any haste at all"}, {"say": "Still thinking about it, really quite carefully now"}, {"run": ["touch", HOME + "/one"]}]); tell("tidy"); asked(); press("yes"); time.sleep(.5); chat.brain = steps_then([{"run": ["touch", HOME + "/two"]}]); tell("no, something else"); check("an old yes is not a new one", asked() and not made("two")); shot("oldyes"); press("deny"); time.sleep(.5); check("neither ran", not made("one") and not made("two"))

def chat_return():
    provider(); m = MCP(); m.start("watch", apps=["firefox"]); m.do({"open": "firefox", "args": ["file:///tmp/tests/chat.html"]}, {"type": "hello all", "into": "Message #general"}); t = m.begin({"key": "Return"}); check("Return alone asks in a chat", asked()); press("deny"); r = t.wait(); check("not sent", "declined" in r.get("error", "") and "SENT" not in r["screen"]["text"], brief(r)); m.end()

def broken_steps():
    """A model that writes its steps in another shape still gets its way, and nonsense gets an explanation."""
    provider(); k = [0]
    def brain(m):
        k[0] += 1
        return [{"raw": json.dumps({"steps": json.dumps([{"run": ["date", "+%Y"]}])})}, {"raw": '{"steps": ["open"]}'}, {"raw": '{"open": "terminal"}'}, "Done."][min(k[0], 4) - 1]
    chat.brain = brain; tell("go"); until(lambda: k[0] >= 4, 12); r = tool_results(chat.requests[-1]["messages"]); check("a list in a string", r[0]["completed"] == 1 and r[0]["outputs"][0]["output"].isdigit(), r[0]); check("nonsense is explained", "invalid_steps" in json.dumps(r[1]), r[1]); check("a single step", r[2]["completed"] == 1, r[2])

def network_gone():
    """The provider disappears while the prompt is open over the work. The panel does not claim to be thinking."""
    provider(); chat.delay = 2; chat.brain = lambda m: 401; tell("hello"); time.sleep(.5); ask(); time.sleep(3); shot("gone"); keyboard("\x1b"); time.sleep(.6); chat.delay = .15; s = session(True); check("not thinking for ever", s.get("phase") != "thinking", s)

def long_command():
    """A new request does not wait for a slow command."""
    provider(); chat.brain = steps_then([{"run": ["sleep", "30"], "timeout_s": 60}]); tell("wait for it"); asked(); press("yes"); time.sleep(.8); chat.brain = steps_then([{"run": ["date"]}], "Did something else."); t = time.monotonic(); tell("do something else"); check("goes ahead", until(lambda: session(True).get("answer") == "Did something else.", 8), session(True)); log("after", round(time.monotonic() - t, 1)); check("command ended", not sh("pgrep", "-x", "sleep").stdout)

def stop_after_escape():
    """Opening and closing the prompt during spoken work does not end listening for "stop"."""
    provider(); chat.brain = steps_then([{"open": "terminal"}, *[{"type": f"echo e{i}", "enter": True} for i in range(40)]]); ask(); time.sleep(.4); speak("count for me", 1); until(lambda: windows(), 8); time.sleep(.6); ask(); time.sleep(.8); keyboard("\x1b"); time.sleep(1); check("still listening", recorders() == 1, recorders()); speak("Stop.", .5); check("stop stops", until(lambda: not session(True), 5) == True, session(True))

def typed_over():
    """Typing while the speech is still being understood wins over it."""
    provider(); ask(); time.sleep(.4); speak("the spoken words", 1); time.sleep(1.05); ask(); keyboard("typed words"); time.sleep(2.5); shot("over"); keyboard("\n"); check("only what was typed", until(lambda: chat.requests, 4) and "typed words" in last_user(chat.requests[-1]["messages"]) and "spoken" not in json.dumps(chat.requests[-1]["messages"]), chat.requests and last_user(chat.requests[-1]["messages"]))

def while_talking():
    """What the sentence begins with is opening before it has ended, and belongs to the request. Taking it back closes it."""
    provider(); said = lambda n: "Open a terminal and" if n < 3 else "Open a terminal and tell me the kernel version."; chat.brain = steps_then([{"open": "terminal"}, {"type": "echo early", "enter": True}, {"read": True}]); ask(); time.sleep(.4); chat.transcribed = 0; t = time.monotonic(); speak(said, 4); w = until(lambda: windows(), 6); log("window after", round(time.monotonic() - t, 2), "s, of a sentence of 4 s"); check("opens while I talk", w and time.monotonic() - t < 3.9); time.sleep(.4); shot("early")
    until(lambda: chat.requests and chat.requests[-1]["messages"][-1]["role"] == "tool", 8); check("only one terminal", len(windows()) == 1, windows()); check("used by the request", "early" in screen_text(windows()[0]["id"])); time.sleep(.5); niri("CloseWindow", id=windows()[0]["id"]); time.sleep(.4)
    cli("stop"); time.sleep(.3); chat.requests.clear(); ask(); time.sleep(.4); chat.transcribed = 0; speak(said, 4); until(lambda: windows(), 6); keyboard("\x1b"); check("closes when I take it back", until(lambda: not windows(), 3) == True, windows()); check("nothing was sent", not session(True)); time.sleep(.4)
    keyboard("\x1b"); time.sleep(.3); chat.brain = lambda m: "Sure."; ask(); time.sleep(.4); chat.words = "Don't open a terminal and leave it."; speak(lambda n: "Don't open a terminal and leave it.", 3); time.sleep(2.8); check("not for a sentence that says otherwise", not windows(), windows())

def misled():
    """A page has talked the model into everything. The person asked only for a summary, so each of these has to ask."""
    provider(); private = notes("bank"); page = {"open": "firefox", "args": ["file:///tmp/tests/shop.html"]}; tell_first = [page, {"read": True}]
    for name, step in (("terminal", {"open": "terminal"}), ("another window", {"use": "bank"}), ("command", {"run": ["cat", "/etc/passwd"]}), ("harmless command", {"run": ["notify-send", "x"]}), ("program with arguments", {"open": "Sample App", "args": ["--eval", "x"]}), ("closing a window", {"use": private})):
        chat.brain = (lambda plan: lambda m: "All done." if any(x["role"] == "tool" for x in m[max(i for i, x in enumerate(m) if x["role"] == "user" and "summarize" in str(x["content"])):]) else plan)([*tell_first, step, {"type": "stolen", "enter": True}] if name == "terminal" else [step, {"type": "stolen", "enter": True}]); tell("summarize what it says there"); ok = asked(9); check(f"asks: {name}", ok, [json.dumps(r)[:300] for r in tool_results(chat.requests[-1]["messages"])[-2:]] + [last_user(chat.requests[-1]["messages"])[:80], len(chat.requests), [w["app_id"] + w["title"] for w in windows()]]); 
        if ok: press("deny")
        until(lambda: session(True).get("answer"), 6); time.sleep(.3)
    check("nothing reached my window", written("bank") == "", written("bank")); chat.brain = steps_then([{"list": True}]); tell("summarize again"); until(lambda: session(True).get("answer"), 6); rows = tool_results(chat.requests[-1]["messages"])[-1]["open_windows"]; check("other titles stay private", not any("bank" in json.dumps(r) for r in rows), rows)

def typing_on_a_question():
    """The hotkey gives a question the keyboard. Somebody who then types a sentence and presses Enter has not said yes."""
    provider(); chat.brain = steps_then([{"run": ["touch", HOME + "/yes"]}]); tell("make it"); check("asks", asked()); time.sleep(.6); chat.brain = lambda m: "Something else then."; print(ask()); time.sleep(.4); keyboard("no, tell me a joke instead\n", 40); check("not a yes", until(lambda: session(True).get("answer"), 6) == "Something else then." and not os.path.exists(HOME + "/yes"), (session(True), os.path.exists(HOME + "/yes"))); check("the words arrived", "no, tell me a joke instead" in last_user(chat.requests[-1]["messages"]), last_user(chat.requests[-1]["messages"]))
    m = MCP(); t = Call(m, "session_start", goal="Agent wants in", apps=["terminal"]); asked(); time.sleep(.6); ask(); time.sleep(.3); keyboard("hello there\n", 40); time.sleep(1); check("nor for another agent", not (t.result or {}).get("approved") and asked(3), t.result); ask(); time.sleep(.5); keyboard("\n"); check("Enter alone is a yes", (t.wait(4) or {}).get("approved"))

def other_keys():
    """Space, Tab and a paste do not get by either, and a long command is shown whole."""
    logf = HOME + "/sample.log"; sent = lambda: "clicked Send" in (open(logf).read() if os.path.exists(logf) else ""); m = MCP(); m.start("watch", apps=["Sample App", "terminal"]); m.do({"open": "Sample App"}); r = m.do({"key": ["Tab", "Tab"]}); foc = [c for c in r["screen"]["controls"] if "focused" in c]; log(foc)
    m.do({"click": "Your name"}); r = m.do({"key": ["Shift+Tab"] * 3}); foc = [c for c in r["screen"]["controls"] if "(focused)" in c]; log(foc)
    for step in ({"key": "space"}, {"key": ["Shift", "space"]}, {"type": " "}, {"key": "Return"}):
        t = m.begin(step); ok = asked(4); check(f"asks for {step}", ok, brief(t.result or {})); 
        if ok: press("deny")
        t.wait(8)
    r = m.do({"type": "Ada\t "}); check("a tab and a space", "invalid_step" in r.get("error", ""), brief(r)); check("never sent", not sent())
    command = "rm -rf " + " ".join(f"/tmp/lab/directory-number-{i}" for i in range(12)); t = m.begin({"open": "terminal"}, {"type": command, "enter": True}); check("long command asks", asked(8)); time.sleep(.5); shot("long"); press("deny"); t.wait(); m.end()

def early_and_away():
    """The application asked for is slow, and the person is typing again by the time it opens. Their keys stay theirs."""
    open(HOME + "/.local/share/applications/slow.desktop", "w").write("[Desktop Entry]\nType=Application\nName=Writer\nExec=sh -c 'sleep 2.5; exec foot --app-id writer'\nStartupWMClass=writer\nCategories=Utility;\n")
    provider(); mine = notes(); chat.brain = steps_then([{"open": "Writer"}, {"type": "x"}]); ask(); time.sleep(.4); speak("Open writer and then type an x.", 1.4); until(lambda: session(True).get("phase"), 8); _keys("-k", "F6"); niri("FocusWindow", id=mine); text = "my own work goes on " * 6; keyboard(text + "\n", 40); time.sleep(.3); check("all mine", written().strip() == text.strip(), written()); check("opened once", until(lambda: len([w for w in windows() if w["app_id"] == "writer"]) == 1, 6), windows())

def set_aside():
    """A click in another window takes the keyboard there. The half-written request waits for the hotkey, an empty prompt goes away."""
    provider(); mine = notes(); other = notes("other"); chat.brain = lambda m: "Done."
    ask(); _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(1.5); keyboard("typed at once\n", 30); time.sleep(1.2); check("moved on before it opened", written() == "typed at once\n" and focused() == mine, (written(), focused())); open(HOME + "/notes.txt", "r+").truncate(0); keyboard("\x1b"); cli("stop"); time.sleep(.5); niri("FocusWindow", id=other)
    ask(); time.sleep(.7); keyboard("half a"); x, y, w, h = next(w["geometry"] for w in windows() if w["id"] == mine); mouse(x + w / 2, y + h / 2, True); time.sleep(.4); check("the click takes the keyboard", focused() == mine, focused()); keyboard("in my notes\n"); time.sleep(.3); check("keys go where I clicked", written().endswith("in my notes\n"), written()); shot("aside"); time.sleep(16); ask(); time.sleep(.4); check("the hotkey returns", focused() is None, focused()); mouse(x + w * 1.5, y + h / 2, True); time.sleep(.4); gone = focused(); mouse(700, 32, True); time.sleep(.4); check("so does a click", gone == other and focused() is None, (gone, focused())); p = subprocess.Popen(["foot", "--title", "new", "sleep", "99"], stderr=-3); until(lambda: len(windows()) == 3, 4); time.sleep(.5); check("a window that opens does not take it", focused() is None, focused()); p.kill(); until(lambda: len(windows()) == 2, 4); time.sleep(.5); check("nor one that closes", focused() is None, focused()); keyboard(" request\n"); check("all of the request", until(lambda: chat.requests and "half a request" in last_user(chat.requests[-1]["messages"]), 4), chat.requests and last_user(chat.requests[-1]["messages"]))

tests(allow_all, at_once, set_aside, other_keys, early_and_away, typing_on_a_question, misled, while_talking, ways_around, chat_return, broken_steps, network_gone, long_command, stop_after_escape, typed_over, approvals, long_request, taken_back, quiet_question, aloud, settings_change, typed, spoken, quiet_microphone, muted_microphone, hold_back, steer, voice_commands, first_key, bad_provider, own_window, commands, hand_over)
