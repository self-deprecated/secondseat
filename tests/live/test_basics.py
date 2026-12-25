"""Sessions of MCP clients: approval, steps, results."""
from lab import *

def approval():
    m = MCP(); r = m.start("deny"); check("declined", r.get("approved") is False, r)
    check("nothing left", not sessions(), sessions())
    r = m.start("background"); check("in background", r.get("where") == "background", r); m.end()
    check("ended", until(lambda: not sessions(), 2) is not None and "error" in m.do({"read": True}))
    r = m.start("watch"); check("watch", r.get("where") == "watch", r)
    r = m.do({"open": "terminal", "say": "Opening a terminal"}, {"type": "echo $((6*7))x", "enter": True, "say": "Doing the sum"}, {"read": True})
    check("reads the result", r.get("ok") and "42x" in r["reads"][0]["text"], brief(r)); log("three steps took", r["_s"])
    shot("basics-panel"); m.end(); time.sleep(.3); shot("basics-done")

def actions():
    m = MCP(); r = m.start("watch", apps=["Sample App"]); logf = HOME + "/sample.log"
    def last(): return open(logf).read().strip().split("\n")[-1] if os.path.exists(logf) else ""
    r = m.do({"open": "Sample App"}); check("opens", r.get("ok"), brief(r)); log("open took", r["_s"]); shot("sample")
    check("lists controls", any('"Archive"' in c for c in r["screen"].get("controls", [])), brief(r))
    r = m.do({"click": "Archive"}); check("click", last() == "clicked Archive", brief(r)); log("click took", r["_s"])
    r = m.do({"click": "Drop zone and gesture area", "button": "right"}); check("right click", last().startswith("right"), (last(), brief(r)))
    r = m.do({"click": "Drop zone and gesture area", "count": 2}); check("double click", "left x2" in last(), (last(), brief(r)))
    r = m.do({"click": "Drop zone and gesture area", "hold": "Ctrl"}); check("ctrl click", "ctrl" in last(), (last(), brief(r)))
    at = next(b for b in cli("a11y", "--window-id", str(focused()))["elements"] if "Drop zone" in b["name"])["bounds"]; y = at[1] + at[3] / 2
    r = m.do({"drag": [[at[0] + 40, y], [at[0] + 240, y + 5]]}); check("drag", "dragged 2" in open(logf).read(), (last(), brief(r)))
    r = m.do({"hover": "Drop zone and gesture area"}); check("hover", r.get("ok") and "hover" in open(logf).read(), brief(r))
    r = m.do({"type": "Ada", "into": "Your name", "enter": True}); check("into a field", last() == "name Ada", (last(), brief(r)))
    r = m.do({"type": "Grace", "into": "Your name", "clear": True, "enter": True}); check("replaces", last() == "name Grace", (last(), brief(r)))
    r = m.do({"type": "secret", "into": "Password"}); check("no passwords", "password_field" in r.get("error", ""), brief(r))
    r = m.do({"scroll_to": "The purple elephant"}); check("scrolls to", r.get("ok") and "purple" in r["screen"]["text"], brief(r)); log("scroll took", r["_s"])
    r = m.do({"scroll_to": "No such thing anywhere"}); check("scroll ends", "not_visible" in r.get("error", ""), brief(r)); log("scroll to the end took", r["_s"])
    t = m.begin({"click": "Send"}); check("asks before sending", until(lambda: find(AMBER, 4), 4)); shot("sample-send"); press("deny")
    r = t.wait(); check("not sent", "declined" in r.get("error", "") and "clicked Send" not in open(logf).read(), brief(r))
    t = m.begin({"ask": "Send it?"}, {"click": "Send"}); until(lambda: find(AMBER, 4), 4); press("yes"); r = t.wait(); check("asked once", r.get("ok") and last() == "clicked Send", (last(), brief(r)))
    r = m.do({"click": "Open dialog"}, {"wait_for": "A second window"}); check("dialog joins", len(r.get("windows", [])) == 2 and r.get("new_windows"), brief(r))
    r = m.do({"click": "Apply details"}); check("dialog used", last() == "applied", (last(), brief(r)))
    r = m.do({"click": [5000, 10]}); check("outside", "outside_window" in r.get("error", ""), brief(r))
    m.end()

def arranging():
    mine = notes(); m = MCP(); m.start("watch"); m.do({"open": "terminal"}); wid = window("foot", "foot")["id"] if window("foot", "foot") else focused()
    g = lambda: next(w for w in windows() if w["id"] == wid)
    r = m.do({"arrange": "maximize"}); check("maximize", r.get("ok") and g()["geometry"][2] > 1450, (brief(r), g()["geometry"]))
    r = m.do({"arrange": "half"}); check("half", r.get("ok") and g()["geometry"][2] < 800, (brief(r), g()["geometry"]))
    r = m.do({"arrange": "workspace 2"}); check("workspace", r.get("ok") and g()["workspace_id"] != next(w for w in windows() if w["id"] == mine)["workspace_id"], brief(r))
    r = m.do({"arrange": "float"}); check("float", g()["is_floating"], brief(r)); m.do({"arrange": "tile"})
    r = m.do({"list": True}); check("list", any(w.get("used_by") == "you" for w in r["open_windows"][0]) and not any("title" in w for w in r["open_windows"][0] if w["window"] == mine), brief(r))
    t = m.begin({"use": "notes"}); until(lambda: find(AMBER, 4), 4); shot("use"); press("deny"); r = t.wait(); check("use needs a yes", "declined" in r.get("error", ""), brief(r))
    t = m.begin({"use": "notes"}, {"type": "from the agent", "enter": True}); until(lambda: find(AMBER, 4), 4); press("yes"); r = t.wait(); check("uses my window", r.get("ok") and until(lambda: "from the agent" in written(), 2), brief(r))
    t = m.begin({"arrange": "close"}); until(lambda: find(AMBER, 4), 4); press("deny"); r = t.wait(); check("does not close mine", "declined" in r.get("error", "") and any(w["id"] == mine for w in windows()), brief(r))
    r = m.do({"window": wid, "arrange": "close"}); check("closes its own", r.get("ok") and not any(w["id"] == wid for w in windows()), brief(r)); m.end()

tests(approval, actions, arranging)
