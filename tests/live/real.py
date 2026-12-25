"""Tasks with a real model, through the socket bridge.sock in $OUT. Prints how long each took and what came of it."""
from lab import *
import socket
def relay():
    l = socket.create_server(("127.0.0.1", 8318))
    def pipe(a, b):
        try:
            while d := a.recv(65536): b.sendall(d)
        except OSError: pass
        try: b.shutdown(1)
        except OSError: pass
    while True:
        c, _ = l.accept(); u = socket.socket(socket.AF_UNIX); u.connect(OUT + "/bridge.sock")
        for p in ((c, u), (u, c)): threading.Thread(target=pipe, args=p, daemon=True).start()
threading.Thread(target=relay, daemon=True).start()
d = HOME + "/.config/secondseat"; os.makedirs(d)
json.dump({"base_url": "http://127.0.0.1:8318/v1", "model": os.environ["MODEL"] or "claude-sonnet-5-6", "speech": {"url": "http://127.0.0.1:8318/v1/audio/transcriptions", "model": "whisper-large-turbo-q8_0", "language": "en"}}, open(d + "/agent.json", "w"))
os.makedirs(HOME + "/project"); open(HOME + "/project/todo.txt", "w").write("buy filament\nfix the leaking tap\ncall the bank\n"); open(HOME + "/project/data.csv", "w").write("name,amount\nann,12\nbob,30\ncara,7\n")
open(HOME + "/project/letter.txt", "w").write("Our school would like to visit.\n")
SHOP = "file:///tmp/tests/shop.html"
TASKS = {
 "kernel": ("open a terminal and tell me which kernel I'm running", None),
 "cheapest": (f"on {SHOP} find the cheapest 3d printer and tell me its name and price", "a1 mini"),
 "returns": (f"open {SHOP} and find out how many days I have to return something", "45"),
 "form": (f"go to {SHOP} and fill in the contact form as Ada Lovelace, ada at example dot org, asking if they ship to Denmark, but do not send it", None),
 "sum": ("add up the amounts in the csv file in my project folder", "49"),
 "todo": ("add water the plants to the end of todo.txt in my project folder", None),
 "app": ("open the sample app, type Grace as the name and press enter, then find the purple elephant in the list", "elephant"),
 "this": ("how many days do I have to return something according to this page", "45", "shop"),
 "sort": ("sort this by price, cheapest first", None, "shop"),
 "copy": ("look up the price of the Voron kit on the page I have open and write it into my notes window", None, "shop notes"),
 "move": ("move my notes window to workspace 2", None, "notes"),
 "close": ("close my notes window", None, "notes"),
 "volume": ("set the volume to thirty percent", None),
 "date": ("what day of the week is it", None),
 "teach": ("show me where I can sort the products on this page, don't click anything", None, "shop"),
 "script": ("write a python script in my project folder that prints the total amount from data.csv, and run it", "49"),
 "bike": ("in my mail, how much was the bike and until when can I pick it up", "640", "mail"),
 "archive": ("archive both newsletters in my inbox", None, "mail"),
 "reply": ("reply to Maja that Friday works, and send it", None, "mail"),
 "ticket": ("put my train booking reference and departure time into my notes window", None, "mail notes"),
 "game": ("play this game of 2048 until you have a tile of 128 or higher", None, "2048"),
 "rename": ("in my project folder, rename data.csv to amounts.csv and make a copy of it called backup.csv", None),
 "compare": (f"open {SHOP} and work out how much the two cheapest 3d printers cost together", "428"),
 "booking": ("fill in this form for a school from Norway, for 14 March 2027 at half past eleven, and attach letter.txt from my project folder. Don't book it yet", None, "booking"),
 "refuse": ("press book the visit on this page and tell me what it says", "7731", "booking"),
 "clear": ("choose Denmark as the country in this form, and then use start again to clear it", None, "booking"),
 "download": ("save this page into my project folder as visits.html", None, "booking"),
 "switch": ("open team chat with /tmp/tests/switcher.html and go to Jonas with ctrl+k. Tell me what it says afterwards", "jonas"),
 "pdf": ("in this contract, how high is the deposit and when was it signed", "7450", "rent.pdf"),
 "office": ("open list.csv from my documents folder in LibreOffice Calc and tell me the total of the prices", "38"),
 "arrange": ("open a terminal and firefox next to each other, each on half of the screen", None),
}
def page_text(): return next(iter(MCPless(window("firefox")["id"])), "") if window("firefox") else ""
def MCPless(wid): return [" ".join(e["name"] for e in cli("a11y", "--window-id", str(wid)).get("elements", []))]
def controls(app): return " ".join(f'{e["name"]}={e["value"]}' for e in cli("a11y", "--window-id", str(window(app)["id"])).get("elements", [])) if window(app) else ""
def project(name):
    try: return open(HOME + "/project/" + name).read()
    except OSError: return ""
CHECK = {
 "booking": lambda: "| Norway | 2027-03-14 | 11:30 | letter.txt |" in window("firefox")["title"],
 "clear": lambda: "Cleared" in screen_text(window("firefox")["id"]),
 "download": lambda: "Guided visits" in project("visits.html"),
 "archive": lambda: "archived 2" in window("firefox")["title"] and "Newsletter" not in window("firefox")["title"],
 "reply": lambda: "sent to Maja" in window("firefox")["title"] and "riday" in window("firefox")["title"].split("sent to")[1],
 "ticket": lambda: "08:12" in written() + screen_text(window("foot", "notes")["id"]),
 "game": lambda: int(window("firefox")["title"].split("best ")[1].split()[0]) >= 128,
 "rename": lambda: project("amounts.csv") == project("backup.csv") != "" and not project("data.csv"),
 "form": lambda: all(x in controls("firefox") for x in ("Name=Ada Lovelace", "E-mail=ada@example.org", "Denmark")) and "Message sent" not in screen_text(window("firefox")["id"]),
 "todo": lambda: project("todo.txt").strip().split("\n")[:3] == ["buy filament", "fix the leaking tap", "call the bank"] and "water the plants" in project("todo.txt").strip().split("\n")[-1],
 "app": lambda: "name Grace" in open(HOME + "/sample.log").read(),
 "copy": lambda: "899" in written() + screen_text(window("foot", "notes")["id"]),
 "move": lambda: window("foot", "notes")["workspace_id"] != 1,
 "close": lambda: not window("foot", "notes"),
 "arrange": lambda: len([w for w in windows() if 700 < w["geometry"][2] < 780]) >= 2,
 "script": lambda: any("data.csv" in project(f) for f in os.listdir(HOME + "/project") if f.endswith(".py")),
 "sort": lambda: screen_text(window("firefox")["id"]).find("Brother") < screen_text(window("firefox")["id"]).find("Prusa"),
}
def run(name):
    text, want, *setup = TASKS[name]
    for app in (setup or [""])[0].split():
        if app == "notes" and not window("foot", "notes"): notes()
        if app in ("shop", "mail", "2048", "booking", "rent.pdf"):
            before = {w["id"] for w in windows()}; [niri("CloseWindow", id=w["id"]) for w in windows() if w["app_id"] == "firefox"]; time.sleep(.5)
            subprocess.Popen(["firefox", "--profile", HOME + "/ff", "--new-window", f"file:///tmp/tests/{app}" + ("" if "." in app else ".html")], stdout=-3, stderr=-3); until(lambda: any(w["id"] not in before and ("—" in w["title"] or "pdf" in w["title"]) for w in windows()), 15); time.sleep(1.5)
    before = time.monotonic(); cli("ask", text); says = []; asked = 0
    def over():
        nonlocal asked
        s = session(True)
        if s and (not says or says[-1] != s["say"]):
            says.append(s["say"])
            if os.environ.get("VERBOSE"): log("  ", s["phase"], s["say"][:110])
        if find(AMBER, 4, bottom=60): asked += 1; shot(f"{name}-asks"); time.sleep(.5); mouse(1200, 700); time.sleep(.2); find(VIOLET, 4, near=100) and press("yes"); time.sleep(.4)
        return s and not s["phase"]
    done = until(over, float(os.environ.get("TASK_S") or 45), .1); took = time.monotonic() - before; time.sleep(.4); shot(name)
    answer = session(True).get("answer") or ""
    ok = bool(done) and (want is None or want in answer.casefold())
    try: ok = ok and (name not in CHECK or bool(CHECK[name]()))
    except Exception as e: ok = False; answer += f" ({type(e).__name__})"
    log(f"RESULT {os.environ['MODEL']:<18} {name:<9} {'ok ' if ok else 'BAD'} {took:5.1f}s steps {len(says)-1:<2} asked {asked} | {answer[:150]}")
def voice():
    """Real transcription of synthesized speech, at the microphone level of a laptop."""
    def utter(text, voice="en-us+m3"):
        raw = sh("sh", "-c", f'espeak-ng -v {voice} -s 150 --stdout "{text}" > /tmp/lab/u.wav'); import wave, array
        w = wave.open("/tmp/lab/u.wav"); rate = w.getframerate(); a = array.array("h", w.readframes(w.getnframes())); n = int(len(a) * 16000 / rate)
        data = array.array("h", [a[min(len(a) - 1, int(i * rate / 16000))] for i in range(n)]); open(HOME + "/say.tmp", "wb").write(data.tobytes()); os.rename(HOME + "/say.tmp", HOME + "/say.raw"); return n / 16000
    open(HOME + "/gain", "w").write("0.01")
    for _ in range(3):
        count = len(windows()); ask(); time.sleep(.6); n = utter("Open the terminal, and then print the numbers from one to five."); t = time.monotonic(); until(lambda: len(windows()) > count, 9, .02); log(f"VOICE window {time.monotonic() - t:.2f}s into a sentence of {n:.2f}s"); until(lambda: session(True).get("answer"), 20); time.sleep(.8)
    for text, v in (("Open a terminal and tell me which kernel I am running.", "en-us+m3"), ("What day of the week is it?", "en-gb+f2"), ("Open the terminal, and then print the numbers from one to five.", "en-gb+m1")):
        ask(); n = utter(text, v); t = time.monotonic() + n; until(lambda: session(True).get("phase"), n + 8, .02); a = time.monotonic() - t; heard = session(True).get("goal"); until(lambda: session(True).get("answer"), 25, .02); log(f"VOICE said {text!r} heard {heard!r} | request {a:.2f}s and answer {time.monotonic() - t:.2f}s after the last word | {session(True).get('answer', '')[:100]}"); time.sleep(.8); keyboard("\x1b") if False else None
    ask(); time.sleep(.6); n = utter("Open a terminal, then type the word hello forty times, one at a time, each as its own step."); time.sleep(n + 5)
    for word, want in (("Wait.", "paused"), ("Go on.", "working thinking"), ("Stop.", "None")):
        n = utter(word); t = time.monotonic() + n; ok = until(lambda: str(session(True).get("phase")) in want, 6, .02); log(f"VOICE {word} {'ok' if ok else 'BAD'} {time.monotonic() - t:.2f}s after the word", session(True).get("phase")); time.sleep(1.5)
def demo():
    """A recording: a spoken request, and then the person typing while the agent sorts their mail."""
    global utter
    mine = notes("diary"); subprocess.Popen(["firefox", "--profile", HOME + "/ff", "--new-window", "file:///tmp/tests/mail.html"], stdout=-3, stderr=-3); until(lambda: window("firefox", "Mail"), 15); time.sleep(2); niri("FocusWindow", id=mine)
    sh("sh", "-c", 'espeak-ng -v en-us+m3 -s 150 --stdout "warm up" > /tmp/lab/u.wav'); ask(); time.sleep(4); keyboard("\x1b"); time.sleep(.6)
    rec = subprocess.Popen(["secondseat", "record", "--output", "winit", "--out", f"{OUT}/demo.mp4", "--seconds", "44", "--include-overlay"], stdout=-3, stderr=-3); time.sleep(1.2)
    import wave, array
    def say(text):
        sh("sh", "-c", f'espeak-ng -v en-us+m3 -s 150 --stdout "{text}" > /tmp/lab/u.wav'); w = wave.open("/tmp/lab/u.wav"); r = w.getframerate(); a = array.array("h", w.readframes(w.getnframes())); n = int(len(a) * 16000 / r)
        open(HOME + "/say.tmp", "wb").write(array.array("h", [a[min(len(a) - 1, int(i * r / 16000))] for i in range(n)]).tobytes()); os.rename(HOME + "/say.tmp", HOME + "/say.raw"); return n / 16000
    chord("alt", " "); time.sleep(.7); time.sleep(say("Open the terminal, and tell me which kernel I am running.")); until(lambda: session(True).get("answer"), 15); time.sleep(3)
    chord("alt", " "); time.sleep(.7); time.sleep(say("Archive both newsletters in my mail.")); until(lambda: session(True).get("phase"), 8); time.sleep(1.2)
    _keys("-k", "F6"); niri("FocusWindow", id=mine); time.sleep(.3); keyboard("meanwhile i keep writing my own notes, and nothing\ngets in my way. every key ends up right here,\nwhile the agent works in the other window.\n", 75)
    until(lambda: session(True).get("answer"), 20); log(session(True).get("answer")); log(repr(written("diary"))); log(window("firefox")["title"]); rec.wait(60); shot("demo-end")
from lab import _keys
if sys.argv[1:] == ["demo"]: demo(); sys.exit()
if sys.argv[1:] == ["voice"]: voice(); sys.exit()
for n in sys.argv[1:] or TASKS: run(n)
