"""Recordings for debugging: off by default, complete when on, and never more than was asked for."""
from lab import *
D = HOME + "/.local/state/secondseat/debug"
def folders(): return sorted(p for p in (os.listdir(D) if os.path.exists(D) else []) if p[0] == "2")
def log(folder): return [json.loads(l) for l in open(f"{D}/{folder}/log.jsonl")]
def answered(): return until(lambda: session(True).get("answer"), 15)

def off():
    """Nothing is written before it is turned on."""
    provider(); chat.brain = steps_then([{"open": "terminal"}, {"type": "echo quiet", "enter": True}]); tell("say it"); answered(); check("nothing kept", not folders(), folders()); keyboard("\x1b"); cli("stop"); [niri("CloseWindow", id=w["id"]) for w in windows()]; time.sleep(.6)

def spoken():
    """A spoken request, with everything that belongs to it."""
    provider(); r = cli("debug", "on"); check("turned on", r.get("ok") and r["debug"], r); plan = steps_then([{"open": "terminal"}, {"type": "echo recorded", "enter": True}, {"click": "Nowhere to be found"}]); chat.brain = lambda m: "I could not find it." if any(x["role"] == "tool" for x in m[max(i for i, x in enumerate(m) if "for the record" in str(x["content"])):]) else plan(m); ask(); time.sleep(.5); shot("recorded-prompt"); speak("say something for the record", 1.2); until(lambda: session(True).get("phase"), 9); time.sleep(.6); shot("recorded-work"); answered(); time.sleep(.5)
    f = folders(); check("one folder", len(f) == 1, f); found = log(f[0]); kinds = [e["event"] for e in found]; print(kinds); files = os.listdir(D + "/" + f[0]); print(files)
    voice = next((e for e in found if e["event"] == "voice"), {}); check("the voice", voice.get("heard") == "say something for the record" and voice.get("audio") in files, voice); import wave; w = wave.open(f"{D}/{f[0]}/{voice['audio']}"); check("can be played", w.getnframes() > 16000, w.getparams())
    pics = [e["picture"] for e in found if e.get("picture")]; check("pictures", len(pics) >= 2 and all(open(f"{D}/{f[0]}/{p}", "rb").read(4) == b"\x89PNG" for p in pics), pics); check("what failed", any(e["event"] == "step" and e["ok"] is False and "Nowhere" in e["error"] for e in found), kinds)
    text = open(f"{D}/{f[0]}/conversation.json").read(); check("what the model was sent", "say something for the record" in text and "base64" not in text); check("request, model and answer", {"request", "model", "answer", "result", "window"} <= set(kinds), kinds)
    check("only for this person", all(os.stat(f"{D}/{f[0]}/{x}").st_mode & 0o77 == 0 for x in files) and os.stat(f"{D}/{f[0]}").st_mode & 0o77 == 0 and os.stat(D).st_mode & 0o77 == 0); check("no key in it", all(b"goodkey" not in open(f"{D}/{f[0]}/{x}", "rb").read() for x in files)); shot("recorded-answer"); cli("debug", "open"); time.sleep(3); subprocess.Popen(["firefox", "--profile", HOME + "/ff", f"file://{D}/{f[0]}/index.html"], stderr=-3, stdout=-3); keyboard("\x1b"); time.sleep(3); w = window("firefox"); niri("MaximizeColumn"); time.sleep(1); shot("recorded-list"); cli("stop")

def agents():
    """The session of another agent gets a folder of its own. What the person types elsewhere is in none, and off means off at once."""
    cli("debug", "on"); before = folders(); mine = notes(); m = MCP(); m.start("watch"); r = m.do({"open": "terminal"}, {"type": "echo one", "enter": True}, {"read": True}); check("works", r.get("ok"), brief(r)); new = [f for f in folders() if f not in before]; check("its own", len(new) == 1, new); niri("FocusWindow", id=mine); time.sleep(.4); keyboard("my private words\n"); time.sleep(1.5); m.do({"read": True}); every = b"".join(open(f"{D}/{new[0]}/{x}", "rb").read() for x in os.listdir(f"{D}/{new[0]}") if not x.endswith(".png")); check("not what I type", b"private words" not in every); took = [e["seconds"] for e in log(new[0]) if e["event"] == "step"]; print("steps took", took)
    n = len(log(new[0])); check("off", cli("debug", "off")["debug"] is False); r = m.do({"type": "echo two", "enter": True}); check("goes on", r.get("ok"), brief(r)); check("and nothing more is kept", len(log(new[0])) == n and folders() == sorted(before + new), len(log(new[0]))); m.end(); [niri("CloseWindow", id=w["id"]) for w in windows()]; time.sleep(.5)

def page():
    """`debug open` shows them in the browser, and text from a window stays text."""
    cli("debug", "on"); m = MCP(); m.start("watch", goal="Look at <img src=x onerror=alert(1)>"); m.do({"open": "terminal"}, {"type": "echo '<script>document.title=1</script>'", "enter": True}, {"read": True}); m.end(); r = cli("debug", "open"); check("opens", r.get("ok") and until(lambda: any("Recorded sessions" in w["title"] for w in windows()), 20), windows()); newest = f"{D}/{folders()[-1]}/index.html"; h = open(newest).read(); check("escaped", "<script>" not in h and "<img src=x" not in h and "&lt;img src=x" in h); subprocess.Popen(["firefox", "--profile", HOME + "/ff", "file://" + newest], stderr=-3, stdout=-3); time.sleep(4); shot("recorded-page"); check("wrong word", cli("debug", "maybe").get("ok") is False)

tests(off, spoken, agents, page)
