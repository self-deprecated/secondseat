"""The video in the README: a real model and real transcription in the private desktop, with a simulated person.
Speech comes as 16 kHz WAV files in $OUT/say. Writes $OUT/raw.mp4, and $OUT/marks.json with what happens when."""
import wave
from lab import *
from lab import _CODES, _NAMES, _keys
src = open("/tmp/tests/real.py").read(); exec(compile(src[:src.index("SHOP =")], "real", "exec"))  # the way to the provider
DEMO = os.environ["DEMO"]; marks = []
def mark(kind, **more): marks.append(dict(t=round(time.monotonic() - BEGIN, 2), kind=kind, **more)); print(marks[-1], flush=True)
def say(name):
    w = wave.open(f"{OUT}/say/{name}.wav"); mark("say", name=name); open(HOME + "/say.tmp", "wb").write(w.readframes(w.getnframes())); os.rename(HOME + "/say.tmp", HOME + "/say.raw"); return w.getnframes() / w.getframerate()
def hotkey(): chord("alt", " "); time.sleep(.55)
def answered(seconds=40):
    before = session(True).get("answer"); return until(lambda: session(True).get("answer") and not session(True).get("phase"), seconds, .05)
def write(text):
    """At the pace of a person."""
    args = ["-d", "58"]
    for c in text:
        key = ("-k", _NAMES[_CODES[c.lower()] - 1]); args += ["-P", _NAMES[_CODES["shift"] - 1], *key, "-p", _NAMES[_CODES["shift"] - 1]] if c.isupper() else key
    _keys(*args)
def warm_up():
    """The speech model can be unloaded. The first transcription takes long then."""
    import urllib.request
    data = open(OUT + "/say/photos.wav", "rb").read(); head = b'--x\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-large-turbo-q8_0\r\n--x\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
    for _ in range(2): urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8318/v1/audio/transcriptions", head + data + b"\r\n--x--\r\n", {"Content-Type": "multipart/form-data; boundary=x"}), timeout=60).read()

open(HOME + "/.config/foot/foot.ini", "w").write(f"[main]\nshell={os.environ['LAB']}/bin/bash --norc\nfont=JetBrains Mono:size=11\npad=14x12\n[colors-dark]\nbackground=1d1930\nforeground=e9e5ff\n[cursor]\nblink=no\n")
os.makedirs(HOME + "/Pictures"); [open(f"{HOME}/Pictures/harbour-{i:03}.jpg", "w").close() for i in range(148)]
open(HOME + "/Saturday.md", "w").write("# Saturday\n\nBake bread in the morning, then pick up the bike.\n\n")
editor = subprocess.Popen([DEMO + "/bin/gnome-text-editor", "--standalone", HOME + "/Saturday.md"], stdout=-3, stderr=-3); until(lambda: window("org.gnome.TextEditor"), 20); time.sleep(1); mine = window("org.gnome.TextEditor")["id"]
subprocess.Popen(["firefox", "--profile", HOME + "/ff", "--new-window", "file:///tmp/tests/demo/mail.html"], stdout=-3, stderr=-3); until(lambda: window("firefox", "Post"), 25); time.sleep(2)
for wid, part in ((window("firefox")["id"], 56.), (mine, 44.)): niri("SetWindowWidth", id=wid, change={"SetProportion": part}); time.sleep(.4)
print([w["geometry"] for w in windows()], flush=True)
niri("FocusWindow", id=mine); ask(); time.sleep(2); keyboard("\x1b"); time.sleep(1); warm_up(); mouse(400, 700, True); time.sleep(.5)
rec = subprocess.Popen(["secondseat", "record", "--output", "winit", "--out", f"{OUT}/raw.mp4", "--seconds", os.environ.get("TASK_S") or "62", "--include-overlay"], stdout=open(f"{OUT}/rec.json", "w")); BEGIN = time.monotonic(); time.sleep(1.6)

mark("scene", text="Say what you want. The app opens before you finish."); hotkey(); say("photos"); until(lambda: window("foot"), 9, .02); mark("terminal"); answered(); mark("answer", text=session(True).get("answer")); time.sleep(3)
keyboard("\x1b"); time.sleep(.4); [niri("CloseWindow", id=w["id"]) for w in windows() if w["app_id"] == "foot"]; time.sleep(1.2); niri("FocusWindow", id=mine); time.sleep(.6)

mark("scene", text="Keep typing. The agent works in the other window."); hotkey(); say("newsletters"); until(lambda: session(True).get("phase"), 12, .02); time.sleep(.5); _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(.3)
write("Dinner with Anna at seven, so be home by six.\n\n- flour, salt and yeast\n- lights for the bike\n- something nice for Anna\n"); answered(); mark("answer", text=session(True).get("answer"), title=window("firefox")["title"]); time.sleep(2.2); ask(); time.sleep(.4); keyboard("\x1b"); time.sleep(.8)

mark("scene", text="Nothing is sent without your yes."); hotkey(); say("anna"); card = until(lambda: find(AMBER, 4, bottom=60), 40, .1); mark("card", seen=bool(card)); time.sleep(2.2); press("yes"); mark("allowed"); answered(); mark("answer", text=session(True).get("answer"), title=window("firefox")["title"]); time.sleep(3); mark("end")
json.dump(marks, open(f"{OUT}/marks.json", "w")); rec.wait(70); shot("demo-end")
