"""Standalone VM integration check. Run with test-mcp-vm on an idle VM."""
import base64
import concurrent.futures
import contextlib
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import time

CLI = "/opt/secondseat/bin/secondseat"
ROOT = Path.cwd()
NOTE = "grüße-åøé"
TOKEN = "NS-1842-" + NOTE
RECORD = "--record" in sys.argv


def wait(fn, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := fn():
            return result
        time.sleep(.025)
    raise TimeoutError(fn)


class MCP:
    def __init__(self, stack, cli=CLI):
        self.proc = stack.enter_context(subprocess.Popen(
            [cli, "mcp-stdio", "--allow-grants"], text=True, stdin=-1, stdout=-1))
        self.seq = 0
        self.rpc("initialize")
        self.rpc("notifications/initialized", notify=True)

    def rpc(self, method, notify=False, **params):
        self.seq += 1
        request = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            request["id"] = self.seq
        print(json.dumps(request), file=self.proc.stdin, flush=True)
        if not notify:
            r = json.loads(self.proc.stdout.readline())
            assert r["id"] == self.seq and "result" in r, r
            return r["result"]

    def call(self, tool, **args):
        reply = self.rpc("tools/call", name=tool, arguments=args)
        content = reply["content"]
        result = json.loads(content[0]["text"])
        assert result["ok"] and not reply.get("isError"), (tool, result)
        if args.get("include_image"):
            assert content[1]["mimeType"] == "image/png"
            png = base64.b64decode(content[1]["data"], validate=True)
            assert png[:8] == b"\x89PNG\r\n\x1a\n"
            assert struct.unpack(">I", png[16:20])[0] == result["width"] <= args["max_width"]
        return result


def pause(seconds):
    if RECORD:
        time.sleep(seconds)


def physical(x, y):
    # Only the host QMP driver plays the operator. MCP cannot approve itself.
    print("operator", round(x), round(y), flush=True)


def workflow(stack):
    session, observer = MCP(stack), MCP(stack)
    pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(2))
    call = session.call
    names = {t["name"] for t in session.rpc("tools/list")["tools"]}
    assert {"spawn", "status", "grant_create", "grant_revoke", "som", "act", "confirm"} <= names
    def windows():
        return {w["id"]: w for w in observer.call("windows")["windows"]}

    def snapshot():
        return observer.call("screenshot", out=str(ROOT/"desktop.png"), include_overlay=True,
                             frame_hash=True)["frame_hash"]

    if RECORD:
        recorder = MCP(stack)
        recording = pool.submit(recorder.call, "record", output="Virtual-1", include_overlay=True,
                                seconds=20, out=str(ROOT/"frames"))
        wait(lambda: (ROOT/"frames/frame_010.png").exists())
        pause(1.7)
    original = windows()
    baseline = snapshot()
    scope = dict(app_ids=["org.gnome.Epiphany", "t-mcp-kitty"], allow=["observe", "act"])
    gid = call("grant_create", ttl=90, scope=scope)["grant_id"]
    stack.callback(call, "grant_revoke", grant_id=gid)

    def spawn(argv):
        r = call("spawn", grant_id=gid, argv=argv, workspace="agent", wait_window_ms=10000)
        track(stack, r["pid"])
        assert not r["foreground"] and r["workspace"] == "agent", r
        return r["window_id"]

    def launch():
        web = spawn(["env", "GSK_RENDERER=cairo", "WEBKIT_DISABLE_DMABUF_RENDERER=1",
                     "XDG_CONFIG_HOME=/opt/secondseat/lib/browser-config",
                     "epiphany-browser", "--private-instance", (ROOT/"workflow.html").as_uri()])
        term = spawn(["kitty", "--class", "t-mcp-kitty", "--config", "NONE",
                      "-o", "linux_display_server=wayland", "-o", "confirm_os_window_close=0",
                      "-o", "background=#10192e", "-o", "foreground=#d2dbf3", "-o", "font_size=14",
                      "-o", "window_padding_width=19", "-o", "cursor_blink_interval=0",
                      "env", "ROOT="+str(ROOT), "ENV="+str(ROOT/"shellrc"), "sh", "-i"])
        return web, term

    (ROOT/"shellrc").write_text(r"""
cd "$ROOT" || exit
PS1='  $ '
printf '\n  \033[1;38;5;117mNORTHSTAR   /   release ops\033[0m\n\n'
printf '  \033[38;5;109mBuild     1842     •     staging\033[0m\n\n'
printf '  \033[38;5;79m✓\033[0m   Workspace connected\n'
printf '  \033[38;5;79m✓\033[0m   Private clipboard ready\n\n'
accept() {
    printf '\n  Release note    %s\n\n  Build token     ' "$1"
    IFS= read -r token
    printf '%s\n' "$token" > "$ROOT/receipt"
    printf '\n  \033[1;38;5;79m✓   Receipt saved\033[0m\n\n'
}
""")
    pending = pool.submit(launch)
    samples = 0
    while not pending.done():
        assert snapshot() == baseline, "Desktop pixels changed during background launch"
        assert {k for k, v in windows().items() if v["is_focused"]} == {
            k for k, v in original.items() if v["is_focused"]}
        samples += 1
        time.sleep(.005)
    w, k = pending.result()
    assert samples and snapshot() == baseline
    assert not any(windows()[wid]["is_focused"] for wid in (w, k))
    print("Unchanged desktop samples", samples, flush=True)
    wait(lambda: windows()[w]["title"].startswith("Aurora"))
    print("Launched", windows(), flush=True)

    def act(wid, action, **args):
        return call("act", grant_id=gid, action=dict(type=action, window_id=wid, **args))

    def status():
        return next((g for g in observer.call("status")["grants"] if g["id"] == gid[:8]), None)

    state = status()
    assert {(win["window_id"], win["workspace"]) for win in state["windows"]} == {(k, "agent"), (w, "agent")}
    print("Status", state, flush=True)
    act(w, "focus")
    wait(lambda: windows()[w]["is_focused"])
    time.sleep(.35)
    scoped = dict(window_id=w, grant_id=gid)
    def marks():
        som = call("som", **scoped, include_image=True, max_width=1024, ttl_ms=20000)
        labels = {m["name"]: m for m in som["marks"]}
        if "Release note" in labels and "Approve Build" in labels:
            return som, labels
        print("Waiting for form", list(labels)[:15], flush=True)
        time.sleep(.2)

    som, labels = wait(marks)
    print("SOM", labels, flush=True)
    pause(1.1)

    def click(name):
        act(w, "click_mark", som_id=som["som_id"], mark=labels[name]["id"],
            visual=True, animate_ms=720 if RECORD else 40, label=name)

    click("Release note")
    def note():
        return next((e for e in call("a11y", **scoped, fresh=True)["elements"]
                     if e["name"] == "Release note"), {})
    wait(lambda: "focused" in note().get("states", []))
    act(w, "type", text=NOTE)
    wait(lambda: note().get("value") == NOTE)
    pause(.75)
    click("Approve Build")
    try:
        wait(lambda: windows()[w]["title"] == TOKEN)
    except TimeoutError:
        print("Browser", windows()[w], note(), flush=True)
        raise
    act(w, "key", combo="ctrl+c")
    pause(.8)
    call("overlay_clear", **scoped)
    call("overlay_status", window_id=k, grant_id=gid, text="Saving receipt", state="running")
    assert act(k, "type", text="accept " + NOTE + "\n")["delivery"] == "seat0-fallback"
    pause(.7)
    assert act(k, "key", combo="ctrl+shift+v")["delivery"] == "seat0-fallback"
    pause(.6)
    act(k, "key", combo="Return")
    receipt = ROOT/"receipt"
    wait(lambda: receipt.exists() and receipt.stat().st_size)
    assert receipt.read_bytes() == (TOKEN+"\n").encode(), receipt.read_bytes()
    print("Kitty receipt", receipt.read_text().strip(), flush=True)
    pause(1.2)
    call("overlay_clear", window_id=k, grant_id=gid)
    call("overlay_status", **scoped, state="running", text="Review receipt")
    request = pool.submit(call, "confirm", **scoped, target="Approve Build",
                          prompt="Keep this staging receipt?", timeout_s=6)
    wait(lambda: request.done() or status()["state"] == "waiting")
    if request.done():
        request.result()
    time.sleep(1.6 if RECORD else .35)
    x, y, width, height = windows()[w]["geometry"]
    left, top, bw, bh = labels["Approve Build"]["bounds"]
    cx = max(12, min(width-434, left + bw/2 - 211)) + 105
    cy = top + bh + 124 if height-top-bh >= 163 else top - 54
    physical(x+cx, y+cy)
    result = request.result(timeout=8)
    assert result["approved"] and result["by"] == "click", result
    print("Confirmed", result, flush=True)
    call("overlay_status", **scoped, state="running", text="Receipt saved")
    time.sleep(1.5 if RECORD else .25)
    physical(x+width-46, y+32)
    wait(lambda: status() is None)
    def stopped():
        events = call("audit", grant_id=gid)["events"]
        return any(e["kind"] == "revoke" and e["ok"] for e in events)
    wait(stopped)
    print("Stop revoked the grant", flush=True)
    if RECORD:
        print("Recorded", recording.result(timeout=28), flush=True)


def track(stack, pid):
    """Wait for the launched process to release its files before fixture cleanup."""
    fd = os.pidfd_open(pid)
    stack.callback(os.close, fd)

    def stop():
        try:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        except ProcessLookupError:
            return
        if not select.select([fd], [], [], 5)[0]:
            raise TimeoutError(f"fixture process {pid} did not exit")
    stack.callback(stop)


if __name__ == "__main__":
    with contextlib.ExitStack() as stack:
        workflow(stack)
