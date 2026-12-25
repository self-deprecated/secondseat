"""Real pages, read by the page and by the clock. Run with NET=1. Prints what an agent would get."""
from lab import *
app = sys.argv[1]; m = MCP(); m.start("watch", apps=[app])
for url in sys.argv[2:]:
    r = m.do({"open": app, "args": [url]}); s = r.get("screen", {}); t = r["_s"]; r2 = m.do({"read": True}); s2 = r2.get("reads", [{}])[0]; shot("web-" + re.sub(r"\W+", "-", url)[-30:]); print(f"## {url} open {t}s read {r2['_s']}s err {r.get('error')} text {len(s2.get('text',''))} further {len(s2.get('further_down',''))} controls {len(s.get('controls', []))} flags {[k for k in s2 if k in ('truncated','only_visible_part','more_after_that')]}"); print(repr(s2.get("text", "")[:420])); print("covered by", s.get("covered_by"), "|", s.get("really_on_screen", "")[:200].replace("\n", " / ")); print(s.get("controls", [])[14:20]);
    if os.environ.get("CLICK"): c = m.do({"click": os.environ["CLICK"]}); print("click", c.get("ok"), c.get("error"), c["_s"], windows()[0]["title"]); time.sleep(3); print(windows()[0]["title"])
    m.do({"arrange": "close"})
