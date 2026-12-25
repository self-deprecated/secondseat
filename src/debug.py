"""Recordings of sessions, to find out afterwards what went wrong. Nothing is kept until `secondseat debug on`.

A folder per conversation: log.jsonl, a picture of the session's window before each step and after the last one, what
the person said as WAV files, and conversation.json with what the model was sent. Never keys, and never what the person
types in their own windows. The broker and the agent process both write here.
"""
import glob
import html
import json
import os
import shutil
import sys
import threading
import time

KEEP_DAYS, KEEP_BYTES = 14, 1 << 30


def folder():
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "secondseat", "debug")


def enabled():
    return os.path.exists(os.path.join(folder(), "on"))


def switch(on):
    os.makedirs(folder(), mode=0o700, exist_ok=True)
    path = os.path.join(folder(), "on")
    if on:
        private(path).close()
    elif os.path.exists(path):
        os.unlink(path)


def private(path, mode="w"):
    return open(path, mode, opener=lambda p, flags: os.open(p, flags, 0o600))


def recordings():
    """The newest first."""
    return sorted((os.path.dirname(p) for p in glob.glob(glob.escape(folder()) + "/2*/log.jsonl")), reverse=True)


def size(path):
    return sum(e.stat().st_size for e in os.scandir(path) if e.is_file())


def status():
    paths = recordings()
    return {"debug": enabled(), "folder": folder(), "recordings": len(paths), "megabytes": round(sum(map(size, paths)) / 1e6, 1)}


def prune(current):
    total = 0
    for path in recordings():
        total += size(path)
        if path != current and (total > KEEP_BYTES or time.time() - os.stat(path).st_mtime > KEEP_DAYS * 86400):
            shutil.rmtree(path, ignore_errors=True)


class Recording:
    """Writing never gets in the way of the work: a full disk loses the recording, not the session."""

    def __init__(self, path=None):
        self.path = path or os.path.join(folder(), time.strftime("%Y-%m-%d_%H-%M-%S_") + os.urandom(2).hex())
        if path is None:
            try:
                os.makedirs(self.path, mode=0o700)
            except OSError as e:
                print(f"debug: {e}", file=sys.stderr, flush=True)
            threading.Thread(target=prune, args=(self.path,), daemon=True).start()

    def log(self, event, **fields):
        if enabled():
            line = json.dumps(dict(at=round(time.time(), 3), event=event, **fields), ensure_ascii=False, default=str) + "\n"
            try:
                with private(os.path.join(self.path, "log.jsonl"), "ab") as f:
                    f.write(line.encode(errors="replace"))  # in one piece, since two processes write
            except OSError:
                pass

    def save(self, name, data):
        """The name under which it was kept, or None."""
        if not enabled():
            return None
        try:
            with private(os.path.join(self.path, name), "wb") as f:
                f.write(data)
            return name
        except OSError:
            return None

    def numbered(self, kind, suffix, data):
        return self.save(f"{time.time_ns() // 1000000 % 10**10:010}-{kind}{suffix}", data)


# --- to look at ----------------------------------------------------------------------------------

STYLE = """:root{color-scheme:light dark}body{font:15px/1.45 system-ui,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px}
h1{font-size:22px}a{color:#7a63ff}.e{display:grid;grid-template-columns:64px 130px 1fr;gap:10px;padding:7px 0;border-top:1px solid #8884}
.t{opacity:.6;font-variant-numeric:tabular-nums}.k{font-weight:600}.bad{color:#e0446c}.d{min-width:0;overflow-wrap:anywhere;white-space:pre-wrap}
img{max-width:min(100%,520px);display:block;margin-top:6px;border:1px solid #8886;border-radius:6px}img:focus{max-width:100%}
audio{display:block;margin-top:6px}pre{white-space:pre-wrap;font-size:12px;max-height:420px;overflow:auto}summary{cursor:pointer;opacity:.7}"""
POLICY = "default-src 'none'; img-src 'self' file:; media-src 'self' file:; style-src 'unsafe-inline'"


def document(title, body):
    return (f'<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{POLICY}">'
            f"<title>{html.escape(title)}</title><style>{STYLE}</style><h1>{html.escape(title)}</h1>{body}\n").encode(errors="replace")


def entries(path):
    found = []
    with open(os.path.join(path, "log.jsonl"), encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                found.append(json.loads(line))
            except ValueError:
                pass  # cut short
    return found


def row(entry, begin):
    entry = dict(entry)
    at, event = entry.pop("at"), entry.pop("event")
    media = "".join(f'<img loading="lazy" tabindex="0" src="{html.escape(entry.pop(k))}">' for k in ("picture",) if entry.get(k))
    if entry.get("audio"):
        media += f'<audio controls preload="none" src="{html.escape(entry.pop("audio"))}"></audio>'
    bad = entry.get("ok") is False or entry.get("error")
    short = {k: v for k, v in entry.items() if v not in (None, "") and len(json.dumps(v, default=str)) <= 300}
    text = "  ·  ".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in short.items())
    long = "".join(f"<details><summary>{html.escape(k)}</summary><pre>"
                   + html.escape(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1)) + "</pre></details>"
                   for k, v in entry.items() if k not in short and v not in (None, ""))
    return (f'<div class="e"><span class="t">{at - begin:.2f}</span><span class="k{" bad" if bad else ""}">{html.escape(event)}</span>'
            f'<div class="d">{html.escape(text)}{media}{long}</div></div>')


def pages():
    """Writes a page for each recording and a list of them. Returns the path of the list."""
    rows = []
    for path in recordings():
        found = entries(path)
        if not found:
            continue
        begin = found[0]["at"]
        when = time.strftime("%a %d %b %H:%M:%S", time.localtime(begin))
        asked = next((e["text"] for e in found if e["event"] in ("request", "session")), "(nothing was asked)")
        wrong = sum(e.get("ok") is False or bool(e.get("error")) for e in found)
        more = '<p><a href="../index.html">All recordings</a>'
        if os.path.exists(os.path.join(path, "conversation.json")):
            more += ' · <a href="conversation.json">What the model was sent</a>'
        with private(os.path.join(path, "index.html"), "wb") as f:
            f.write(document(f"{when}: {asked[:120]}", more + f"<p>{html.escape(path)}</p>" + "".join(row(e, begin) for e in found)))
        rows.append(f'<div class="e"><span class="t">{len(found)}</span><span class="{"bad" if wrong else ""}">'
                    f'{f"{wrong} problems" if wrong else "fine"}</span><div class="d">{when}  '
                    f'<a href="{os.path.basename(path)}/index.html">{html.escape(asked[:200])}</a></div></div>')
    os.makedirs(folder(), mode=0o700, exist_ok=True)
    with private(os.path.join(folder(), "index.html"), "wb") as f:
        f.write(document("Recorded sessions", "".join(rows) or "<p>None yet. <code>secondseat debug on</code> begins with the next one."))
    return os.path.join(folder(), "index.html")
