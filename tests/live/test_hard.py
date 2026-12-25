"""A page of awkward things: lists, dates, frames, the browser's own dialogs, small windows, zoom, windows with the same title."""
from lab import *

def hard(app):
    m = MCP(); m.start("watch", apps=[app]); U = "file:///tmp/tests/hard.html"
    def go(name, *steps, want=None):
        r = m.do(*steps, {"read": True}); text = (r.get("reads") or [{}])[-1].get("text", "") or r.get("screen", {}).get("text", ""); check(name, r.get("ok") and (want is None or want in text), (r.get("error"), text[-300:], [(w["id"], w["title"]) for w in windows()])); return r
    go("open", {"open": app, "args": [U]}, want="Nothing yet")
    go("select by typing", {"click": "Country"}, {"type": "Norway", "enter": True}, want="Result: Norway, change 1")
    go("select by clicking", {"click": "Country"}, {"click": "Sweden"}, want="Result: Sweden, change 2")
    go("select into", {"type": "Denmark", "into": "Country"}, {"key": "Return"}, want="Result: Denmark")
    go("date", {"type": "2026-12-31", "into": "Day"}, want="Result: 2026-12-31"); go("tells the date and the slider", want="Volume: 2]")
    go("slider", {"click": "Volume"}, {"key": "Right", "times": 2}, want="Result: volume")
    go("frame", {"type": "4111", "into": "Card"}, {"click": "Use card"}, want="Result: card 4111")
    go("editable", {"type": "some words", "into": "Notes"}, want="Result: notes some words")
    go("alert", {"click": "Save draft"}, want="Saved it")
    go("alert away", {"click": "OK"}, want="Result: alerted")
    go("confirm", {"click": "Continue"}, {"click": "OK"}, want="Result: confirmed")
    go("prompt", {"click": "Rename"}, {"type": "Ada", "enter": True}, want="Result: prompted Ada")
    go("popup", {"click": "Pop up"}, {"wait_for": "Shut it"}, want="Little window")
    go("popup shut", {"click": "Shut it"}, want="Hard page")
    go("zoom", {"key": ["Ctrl+plus", "Ctrl+plus", "Ctrl+plus"]}, {"type": " more", "into": "Notes"}, want="more")
    go("zoom back", {"key": "Ctrl+0"}, {"click": "Country"}, {"click": "Austria"}, want="Result: Austria")
    go("twin", {"open": app, "args": ["--new-window", U]}, want="Nothing yet")
    go("twin click", {"click": "Country"}, {"click": "Norway"}, want="Result: Norway, change 1")
    go("twin type", {"type": "twin", "into": "Notes"}, want="Result: notes twin")
    go("nothing chosen yet", {"type": "Small", "into": "Size"}, want="Result: size Small"); r = m.do({"type": "2027-01-02", "into": "When"}); check("which of two dates", "ambiguous" in r.get("error", ""), brief(r))
    r = m.do({"type": "Atlantis", "into": "Country"}); check("says what there is", "no_such_choice" in r.get("error", "") and "Austria, Denmark, Norway, Sweden" in r["error"], brief(r)); m.end()

def firefox(): hard("firefox")

def chromium(): hard("chromium")

tests(firefox, chromium)
