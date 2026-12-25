"""What the live tests share: a person at a keyboard and mouse, MCP clients, and a model that follows a script."""
import http.server, json, os, re, socketserver, string, subprocess, sys, threading, time, traceback

HOME, OUT = "/tmp/lab", "/tmp/out"
WIDE = tuple(map(int, os.environ.get("MODE", "1920x1080").split("x")))  # of the screen, in pixels
T0 = time.monotonic()
ROSE, MINT, AMBER, VIOLET = (255, 119, 152), (95, 243, 193), (255, 190, 81), (143, 123, 255)
fails = []


def log(*a): print(f"{time.monotonic() - T0:6.2f}", *a, flush=True)


def check(name, ok, detail=""):
    log("ok  " if ok else "FAIL", name, "" if ok else detail)
    if not ok:
        fails.append(name)
        shot("fail-" + re.sub(r"\W+", "-", name)[:40])
    return ok


def until(f, seconds=8, every=.05):
    end = time.monotonic() + seconds
    while True:
        if (v := f()) or time.monotonic() > end:
            return v
        time.sleep(every)


def sh(*a, env=None):
    return subprocess.run(a, capture_output=True, text=True, env={**os.environ, **(env or {})})


def cli(*a):
    return json.loads(sh("secondseat", *a).stdout or "{}")


def tests(*functions):
    """Runs those named on the command line, or all."""
    wanted = sys.argv[1:]
    for f in functions:
        if wanted and f.__name__ not in wanted:
            continue
        log("---", f.__name__)
        try:
            f()
        except Exception:
            check(f.__name__, False, traceback.format_exc())
        cli("stop"); until(lambda: not sessions(), 3)
        for w in windows():
            niri("CloseWindow", id=w["id"])
        until(lambda: not windows(), 3); time.sleep(.2)
        chat.brain = None; chat.requests.clear()
    log("FAILED: " + ", ".join(fails) if fails else "ALL OK")
    sys.exit(bool(fails))


# --- the desktop ---------------------------------------------------------------------------------

def niri(action, **fields):
    import socket
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(os.environ["NIRI_SOCKET"]); s.sendall(json.dumps({"Action": {action: fields}}).encode() + b"\n")
        return s.makefile().readline()


def windows(): return cli("windows").get("windows", [])
def focused(): return next((w["id"] for w in windows() if w["is_focused"]), None)
def window(app, title=""): return next((w for w in windows() if w["app_id"] == app and title in w["title"]), None)
def sessions(): return cli("status").get("sessions", [])
def session(own=False): return next((s for s in sessions() if s["own"] == own), {})
def screen_text(wid): return "\n".join(b["text"] for b in cli("ocr", "--window-id", str(wid)).get("blocks", []))
def shot(name): sh("grim", f"{OUT}/{name}.png")


def notes(name="notes"):
    """A window of the person, that writes down every line it gets."""
    before = {w["id"] for w in windows()}
    subprocess.Popen(["foot", "--title", name, "sh", "-c", f"cat > {HOME}/{name}.txt"], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    w = until(lambda: next((w for w in windows() if w["id"] not in before), None))
    time.sleep(.3)
    return w["id"]


def written(name="notes"):
    try: return open(f"{HOME}/{name}.txt").read()
    except FileNotFoundError: return ""


# --- the person ----------------------------------------------------------------------------------

_CODES = dict(zip("1234567890-=", range(2, 14)))
_CODES.update(zip("qwertyuiop[]", range(16, 28))); _CODES.update(zip("asdfghjkl;'", range(30, 41)))
_CODES.update(zip("zxcvbnm,./", range(44, 54)))
_CODES.update({" ": 57, "\n": 28, "\t": 15, "\x1b": 1, "\b": 14, "alt": 56, "ctrl": 29, "shift": 42, "left": 105, "right": 106})
_NAMES = [*string.ascii_lowercase, *string.digits, *[f"F{i}" for i in range(1, 25)]]


def _keys(*args):
    """Physical US key codes through wtype, whose nth distinct key gets the nth code. It types into the host compositor."""
    warm = [a for d in _NAMES for a in ("-p", d)]
    r = sh("wtype", *warm, "-s", "120", *args, "-s", "30", env={"WAYLAND_DISPLAY": os.environ["HOST_DISPLAY"]})
    if r.returncode or r.stderr: log("wtype", r.stderr)


def keyboard(text, delay=0):
    _keys(*(["-d", str(delay)] if delay else []), *[a for c in text for a in ("-k", _NAMES[_CODES[c] - 1])])


def chord(mod, key):
    m, k = _NAMES[_CODES[mod] - 1], _NAMES[_CODES[key] - 1]
    _keys("-P", m, "-k", k, "-p", m)


class Mouse:
    """A mouse that stays plugged in to the host compositor, spoken to in the Wayland wire protocol."""
    def __init__(s):
        import socket, struct
        s.pack = struct.pack
        s.sock = socket.socket(socket.AF_UNIX); s.sock.connect(os.environ["XDG_RUNTIME_DIR"] + "/" + os.environ["HOST_DISPLAY"])
        s.send(1, 1, s.pack("I", 2)); s.send(1, 0, s.pack("I", 3))  # get_registry, sync
        data, manager = b"", None
        while manager is None:
            data += s.sock.recv(65536)
            while len(data) >= 8:
                who, size = struct.unpack("II", data[:8])
                if len(data) < size >> 16: break
                body, data = data[8:size >> 16], data[size >> 16:]
                if who == 2:
                    name, n = struct.unpack("II", body[:8])
                    if body[8:8 + n - 1] == b"zwlr_virtual_pointer_manager_v1": manager = name
        title = b"zwlr_virtual_pointer_manager_v1\0"
        s.send(2, 0, s.pack("II", manager, len(title)) + title.ljust(-(-len(title) // 4) * 4, b"\0") + s.pack("II", 1, 4))
        s.send(4, 0, s.pack("II", 0, 5)); time.sleep(.2)
    def send(s, who, op, body=b""): s.sock.sendall(s.pack("II", who, (len(body) + 8) << 16 | op) + body)
    def now(s): return int(time.monotonic() * 1000) & 0xffffffff
    def to(s, x, y): s.send(5, 1, s.pack("IIIII", s.now(), int(x), int(y), *WIDE)); s.send(5, 4)
    def by(s, dx, dy): s.send(5, 0, s.pack("Iii", s.now(), int(dx * 256), int(dy * 256))); s.send(5, 4)
    def button(s, code, down): s.send(5, 2, s.pack("III", s.now(), code, int(down))); s.send(5, 4)


def mouse(x, y, click=False, button=0x110):
    """In logical units of the desktop."""
    global _mouse
    if "_mouse" not in globals(): _mouse = Mouse()
    _mouse.to(x * 1.25 - 3, y * 1.25); time.sleep(.03); _mouse.to(x * 1.25, y * 1.25)
    if click:
        time.sleep(.06); _mouse.button(button, True); time.sleep(.03); _mouse.button(button, False)


def nudge(dx=12, dy=0): _mouse.by(dx, dy)


def find(rgb, tol=6, top=0, bottom=500, near=45):
    """Groups of pixels with this color near the panel, as centers in logical units, left to right."""
    raw = subprocess.run(["grim", "-t", "ppm", "-"], capture_output=True).stdout
    _, size, _, px = raw.split(b"\n", 3); w, h = map(int, size.split())
    spots = []
    for y in range(int(top * 1.25), min(h, int(bottom * 1.25)), 2):
        row = px[y * w * 3:(y + 1) * w * 3]
        for x in range(WIDE[0] // 2 - 420, WIDE[0] // 2 + 420):
            if abs(row[x * 3] - rgb[0]) <= tol and abs(row[x * 3 + 1] - rgb[1]) <= tol and abs(row[x * 3 + 2] - rgb[2]) <= tol:
                for s in spots:
                    if abs(s[0] / s[2] - x) < near and abs(s[1] / s[2] - y) < 16:
                        s[0] += x; s[1] += y; s[2] += 1
                        break
                else:
                    spots.append([x, y, 1])
    return sorted((s[0] / s[2] / 1.25, s[1] / s[2] / 1.25, s[2]) for s in spots if s[2] > 6)


def press(label, index=0):
    """A button of the panel, by its color and place. A card takes no answer in its first moments."""
    time.sleep(.45)
    color, pick = {"stop": (ROSE, -1), "deny": (ROSE, -1), "yes": (VIOLET, 0)}[label]
    spots = until(lambda: find(color, 4, near=100 if label == "yes" else 45), 4)
    if not spots: raise AssertionError(f"no {label} button")
    if label == "yes": spots = [max(spots, key=lambda s: s[2])]  # the filled pill, not the dot
    spots = [s[:2] for s in spots]
    mouse(*spots[pick], True)


def ask(): return cli("ask")


def recorders(): return len(sh("pgrep", "-f", "bin/pw-record").stdout.split())


# --- agents --------------------------------------------------------------------------------------

class MCP:
    def __init__(s):
        s.p = subprocess.Popen(["secondseat", "mcp-stdio"], stdin=-1, stdout=-1, text=True); s.n = 0
        s.rpc("initialize", {})

    def rpc(s, method, params):
        s.n += 1
        s.p.stdin.write(json.dumps(dict(jsonrpc="2.0", id=s.n, method=method, params=params)) + "\n"); s.p.stdin.flush()
        return json.loads(s.p.stdout.readline() or '{"error": "gone"}')

    def call(s, name, **a):
        t = time.monotonic(); r = s.rpc("tools/call", dict(name=name, arguments=a))
        if "error" in r: return r
        c = r["result"]["content"]; d = json.loads(c[0]["text"]); d["_s"] = round(time.monotonic() - t, 2)
        if len(c) > 1: d["_png"] = c[1]["data"]
        return d

    def start(s, answer="watch", apps=("terminal",), goal="Look something up", **k):
        """Asks for a session, and has the person answer it."""
        t = Call(s, "session_start", goal=goal, apps=list(apps), **k)
        if not until(lambda: find(AMBER, 4), 6): raise AssertionError("no card")
        time.sleep(.5)
        if answer is None: return t
        ask()  # the hotkey gives the card the keyboard
        time.sleep(.15)
        keyboard({"watch": "\n", "background": "\t\n", "deny": "\x1b"}[answer])
        r = t.wait(5); s.session = r.get("session")
        return r

    def do(s, *steps): return s.call("session_do", session=s.session, steps=list(steps))
    def begin(s, *steps): return Call(s, "session_do", session=s.session, steps=list(steps))
    def end(s): return s.call("session_end", session=s.session, summary="All done")


class Call(threading.Thread):
    def __init__(s, m, name, **a):
        super().__init__(daemon=True); s.run = lambda: s.keep(m.call(name, **a)); s.result = None; s.start()
    def keep(s, r): s.result = r
    def wait(s, seconds=30):
        s.join(seconds)
        if s.is_alive(): raise AssertionError("call did not return")
        return s.result


def brief(r): return json.dumps({k: v for k, v in r.items() if k != "_png"}, ensure_ascii=False)[:900]


# --- the model and the speech service ------------------------------------------------------------

class Chat:
    """`brain(messages)` returns text, a list of steps, or an int for an HTTP error. `words` is what speech says."""
    brain = None
    words = ""
    pace = .004  # seconds for each few characters
    delay = .15  # before the first of them
    def __init__(s): s.requests, s.transcribed, s.voiced = [], 0, []


chat = Chat()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(s, *a): pass

    def do_POST(s):
        body = s.rfile.read(int(s.headers["Content-Length"]))
        if s.path.endswith("transcriptions"):
            chat.transcribed += 1
            words = chat.words(chat.transcribed) if callable(chat.words) else chat.words
            time.sleep(.2); return s.answer(200, json.dumps({"text": words}).encode(), "application/json")
        if s.path.endswith("speech"):
            chat.voiced.append(json.loads(body)["input"]); return s.answer(200, b"RIFFsound", "audio/wav")
        if s.headers.get("Authorization") != "Bearer goodkey": return s.answer(401, b'{"error":"bad key"}')
        request = json.loads(body); chat.requests.append(request)
        out = chat.brain(request["messages"]) if chat.brain else "Nothing to do."
        if isinstance(out, int): return s.answer(out, b'{"error":{"message":"overloaded"}}')
        s.send_response(200); s.send_header("Content-Type", "text/event-stream"); s.end_headers()
        time.sleep(chat.delay)
        def send(delta): s.wfile.write(b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode() + b"\n\n"); s.wfile.flush()
        try:
            if isinstance(out, dict) and "twice" in out:
                for k, step in enumerate(out["twice"]): send({"tool_calls": [{"index": 0, "id": f"d{len(chat.requests)}{k}", "function": {"name": "do", "arguments": json.dumps({"steps": [step]})}}]})
                s.wfile.write(b"data: [DONE]\n\n"); return
            text = out if isinstance(out, str) else out["raw"] if isinstance(out, dict) else json.dumps({"steps": out})
            for i in range(0, len(text), 9):
                piece = text[i:i + 9]
                send({"content": piece} if isinstance(out, str) else
                     {"tool_calls": [{"index": 0, **({"id": "c%d" % len(chat.requests)} if not i else {}), "function": {"name": "do", "arguments": piece}}]})
                time.sleep(chat.pace)
            s.wfile.write(b"data: [DONE]\n\n")
        except OSError: pass

    def answer(s, code, data, kind="application/json"):
        s.send_response(code); s.send_header("Content-Type", kind); s.end_headers(); s.wfile.write(data)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True


def provider(key="goodkey", **config):
    """Starts the fake services once, and points the agent at them."""
    global _server
    if "_server" not in globals():
        _server = Server(("127.0.0.1", 8317), Handler); threading.Thread(target=_server.serve_forever, daemon=True).start()
    d = HOME + "/.config/secondseat"; os.makedirs(d, exist_ok=True)
    base = {"base_url": "http://127.0.0.1:8317/v1", "model": "scripted", "key_file": d + "/key",
            "speech": {"url": "http://127.0.0.1:8317/v1/audio/transcriptions", "model": "w"}}
    json.dump({**base, **config}, open(d + "/agent.json", "w"))
    if key: open(d + "/key", "w").write(key)
    elif os.path.exists(d + "/key"): os.unlink(d + "/key")


def tell(text, tab=False):
    """Hotkey, type, Enter."""
    r = ask(); until(lambda: focused() is None and (find(MINT, 40, bottom=60) or find(VIOLET, 10, bottom=60)), 4); time.sleep(.2)  # as soon as it shows
    if tab: keyboard("\t")
    keyboard(text + "\n")
    if not until(lambda: session(True).get("goal") == text, 2):
        log("the request did not arrive. Typing it again", session(True)); shot("tell"); keyboard(text + "\n")
    return r


def speak(words, seconds=1.2):
    """Something that sounds like speech for as long, and that the speech service hears as these words."""
    import array, math, random
    chat.words = words
    n = int(16000 * seconds)
    data = array.array("h", [int(9000 * math.sin(i * .09) * random.random() * (.25 + abs(math.sin(i / 2400)))) for i in range(n)])
    open(HOME + "/say.tmp", "wb").write(data.tobytes()); os.rename(HOME + "/say.tmp", HOME + "/say.raw")


def last_user(messages): return next(m["content"] for m in reversed(messages) if m["role"] == "user" and isinstance(m["content"], str))
def steps_then(steps, answer="All done."):
    """A model that does these steps for each request, and then answers."""
    return lambda messages: answer if messages[-1]["role"] == "tool" else steps
def tool_results(messages): return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
