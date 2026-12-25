"""Real Ozone and Gecko regression check for a disposable nested Niri session."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import time

from test_mcp_workflow import MCP, track, wait

# A long run crosses several XKB maps. A normal Chromium tab also catches
# keys that open a tab or navigate instead of reaching the focused field.
TEXT = "é-grüße-åø " + "".join(chr(i) for i in range(0xc0, 0xc0 + 44))
LABELS = ("Type note here", "Approve Build", "Inspect Logs")
PAGE = """<!doctype html><meta charset="utf-8"><title>Review</title>
<style>
body {background:#f5f7fb;margin:32px;font:16px 'DejaVu Sans'}
button,input {display:block;color:#162338;background:white;border:1px solid #ccd3de;
border-radius:8px;margin:20px 0;padding:12px;width:280px;font:inherit;box-sizing:border-box}
pre {white-space:pre-wrap;overflow-wrap:anywhere}
button:first-of-type {background:#584ac8;color:white}
</style>
<input id="note" aria-label="Type note here" placeholder="Type note here">
<button onclick="approved++">Approve Build</button><button>Inspect Logs</button><pre id="result"></pre>
<script>
let pointers=0, keys=[], approved=0, frames=0;
function tick() {
    if (performance.now() > 5600) return;
    document.title = 'Review ' + (++frames) + ' ' + document.visibilityState;
    result.textContent = frames;
    requestAnimationFrame(tick);
}
requestAnimationFrame(tick);
function update() {
    result.textContent = document.title = JSON.stringify([pointers,keys.join(''),note.value,approved]);
}
onpointerdown = () => {pointers++; setTimeout(update,0)};
onkeydown = event => {keys.push(event.key); setTimeout(update,0)};
onclick = oninput = update;
</script>"""


def check(call, browser, directory):
    page = directory / "review.html"
    page.write_text(PAGE, encoding="utf-8")
    if browser == "chromium":
        argv = ["chromium", "--ozone-platform=wayland", "--force-renderer-accessibility",
                "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                "--user-data-dir=" + str(directory/"chromium")]
        apps = ["chromium-browser", "chromium", "Chromium"]
    else:
        profile = directory / "firefox"
        profile.mkdir()
        (profile/"user.js").write_text('user_pref("browser.shell.checkDefaultBrowser",false);\n'
                                       'user_pref("datareporting.policy.dataSubmissionEnabled",false);\n'
                                       'user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification",true);\n'
                                       'user_pref("browser.startup.homepage_override.mstone","ignore");\n')
        argv = ["env", "MOZ_ENABLE_WAYLAND=1", "firefox", "--no-remote", "--profile", str(profile)]
        apps = ["firefox", "firefox-beta", "firefox-esr"]
    with ExitStack() as stack:
        scope = dict(app_ids=apps, allow=["act", "observe"])
        grant = call("grant_create", scope=scope, ttl=90)["grant_id"]
        stack.callback(call, "grant_revoke", grant_id=grant)
        launched = call("spawn", grant_id=grant, argv=[*argv, page.as_uri()], wait_window_ms=20000)
        track(stack, launched["pid"])
        wid = launched["window_id"]
        target = dict(grant_id=grant, window_id=wid)

        def title():
            window = next(w for w in call("windows")["windows"] if w["id"] == wid)
            assert not window["is_focused"], window
            return window["title"] or ""

        def act(kind, **args):
            r = call("act", grant_id=grant, action=dict(type=kind, window_id=wid, background=True, **args))
            if browser == "chromium":
                assert r["delivery"] == "seat0-fallback", r

        wait(lambda: " visible" in title(), timeout=12)
        time.sleep(2.5)
        first = int(title().split()[1])
        time.sleep(1)
        second = int(title().split()[1])
        assert second > first, (first, second)
        # Finish the frame-counter animation before asking for stable marks.
        time.sleep(2.5)

        def ready():
            controls = call("a11y", fresh=True, **target)["elements"]
            if set(LABELS) <= {e["name"] for e in controls}:
                return controls
            time.sleep(.2)

        controls = wait(ready)
        ocr = [block["text"] for block in call("ocr", **target)["blocks"]]
        assert set(LABELS) <= set(ocr), ocr

        def click(label):
            call("wait", mode="stable", stable_ms=100, **target)
            som = call("som", include_image=True, max_width=1024, **target)
            marks = {m["name"]: m for m in som["marks"] if m["source"] == "a11y"}
            assert set(LABELS) <= set(marks), marks
            act("click_mark", som_id=som["som_id"], mark=marks[label]["id"])

        click(LABELS[0])
        wait(lambda: title().startswith("[1,"))
        act("type", text=TEXT)
        wait(lambda: TEXT in title())
        click(LABELS[1])
        expected = json.dumps([2, TEXT, TEXT, 1], ensure_ascii=False, separators=(",", ":"))
        wait(lambda: title().startswith(expected))
        print(browser, "AT-SPI", len(controls), "offscreen frames", second-first, "DOM", title(), flush=True)


if __name__ == "__main__":
    with ExitStack() as stack:
        call = MCP(stack, cli="secondseat").call
        checks = call("doctor")["checks"]
        assert checks["outputs"]["active"] == [{"name": "winit", "scale": 1.25}]
        assert checks["at_spi"]["toolkit_enabled"] and not call("windows")["windows"]
        for browser in ("chromium", "firefox"):
            with tempfile.TemporaryDirectory() as temp:
                check(call, browser, Path(temp))
