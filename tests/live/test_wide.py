"""A screen so wide that pictures of a window have to be made smaller. Positions still fit. Run with MODE=5120x1440."""
from lab import *

def ultrawide():
    m = MCP(); m.start("watch", apps=["firefox", "Sample App"]); r = m.do({"open": "firefox", "args": ["file:///tmp/tests/shop.html"]}, {"arrange": "maximize"}, {"look": True}); g = windows()[0]["geometry"]; log("window", g, "picture", r.get("image")); check("maximized", g[2] > 3500, g); check("a picture of a useful size", r["image"]["width"] <= 1568, r["image"]); shot("wide")
    spot = next(c for c in r["screen"]["controls"] if '"Add to cart"' in c); at = json.loads(re.search(r"\[\d+, \d+\]", spot)[0]); log("first button", at); r = m.do({"click": at}, {"read": True}); check("a position from the list", "In cart" in r["reads"][0]["text"], brief(r))
    r = m.do({"type": "voron", "into": "Search products", "enter": True}, {"read": True}); check("by name", "Voron" in r["reads"][0]["text"] and "Prusa" not in r["reads"][0]["text"], brief(r)); r = m.do({"click": [r["windows"][0] and 5000, 20]}); check("outside is refused", "outside_window" in r.get("error", ""), brief(r))
    r = m.do({"open": "Sample App"}, {"arrange": "maximize"}, {"look": True}); at = json.loads(re.search(r"\[\d+, \d+\]", next(c for c in r["screen"]["controls"] if '"Archive"' in c))[0]); m.do({"click": at}); check("in another application", "clicked Archive" in open(HOME + "/sample.log").read(), at); m.end()

def panel_there():
    provider(); chat.brain = lambda m: "Fine."; ask(); time.sleep(1); shot("wide-prompt"); check("the prompt is in the middle", find(MINT, 40, bottom=60)); keyboard("hello\n"); check("and works", until(lambda: chat.requests, 4))

tests(ultrawide, panel_there)
