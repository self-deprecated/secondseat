"""Pages in real browsers."""
from lab import *
SHOP = "file:///tmp/tests/shop.html"

def form(app="firefox"):
    m = MCP(); m.start("watch", apps=[app]); r = m.do({"open": app, "args": [SHOP]}, {"scroll_to": "Send message"}); check("opens and scrolls", r.get("ok") and "Send message" in r["screen"]["text"], brief(r)); log("open and scroll", r["_s"])
    r = m.do({"type": "Ada Lovelace", "into": "Name"}, {"type": "ada@example.org", "into": "E-mail"}, {"type": "Do you ship to Denmark?", "into": "Message"}, {"read": True}); log("three fields", r["_s"]); shot(f"form-{app}")
    want = ['"Name" = "Ada Lovelace"', '"E-mail" = "ada@example.org"', '"Message" = "Do you ship to Denmark?"']; got = "\n".join(m.do({"say": "Checking"}).get("screen", {}).get("controls", [])); check("each in its field", all(w in got for w in want), (got[:700], brief(r)[:300]))
    t = m.begin({"click": "Send message"}); check("asks before sending", until(lambda: find(AMBER, 4, bottom=60), 5)); press("deny"); t.wait(); m.end()

def chromium_form(): form("chromium")

def shopping():
    m = MCP(); m.start("watch", apps=["firefox"]); r = m.do({"open": "firefox", "args": [SHOP]}, {"type": "3d", "into": "Search products", "enter": True}, {"read": True}); check("search", r.get("ok") and "Voron" in r["reads"][0]["text"] and "Epson" not in r["reads"][0]["text"], brief(r))
    r = m.do({"click": "Add to cart"}); check("many of the same", "ambiguous_element" in r.get("error", "") and "[" in r["error"], brief(r))
    r = m.do({"click": json.loads(re.search(r"\[\d+, \d+\]", r["error"])[0])}, {"read": True}); check("picks one", r.get("ok") and "In cart" in r["reads"][0]["text"], brief(r)); m.end()

tests(form, chromium_form, shopping)
