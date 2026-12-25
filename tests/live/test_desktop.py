"""Real applications of three toolkits: splash screens, programs that are running already, menus, and their file dialogs."""
from lab import *
import glob
APPS = sys.argv.pop(1)
for f in glob.glob(APPS + "/share/applications/*.desktop"):
    with open(HOME + "/.local/share/applications/" + os.path.basename(f), "w") as out: out.write(re.sub(r"^(Try)?Exec=(?!/)", lambda m: f"{m[1] or ''}Exec={APPS}/bin/", open(f).read(), flags=re.M))
DOCS = HOME + "/Documents"; os.makedirs(DOCS, exist_ok=True); open(DOCS + "/list.csv", "w").write("Item,Price\nPaper,4\nInk,31\nTape,3\n"); open(DOCS + "/letter.txt", "w").write("Dear reader,\nthis is a letter.\n")
def titles(): return [w["title"] for w in windows()]

def office():
    """A splash screen, a restart, tips on top, and a second document in the program that is running already."""
    m = MCP(); m.start("watch", apps=["Writer", "Calc"]); r = m.do({"open": "Writer"}, {"say": "Waiting for it to be ready"}); check("past the splash screen", r.get("ok") and "Untitled 1" in str(titles()), brief(r)); log(titles(), r["_s"])
    for w in windows()[::-1]: niri("CloseWindow", id=w["id"]); time.sleep(.6)
    time.sleep(1.5); r = m.do({"open": "Writer", "args": [DOCS + "/letter.txt"]}, {"say": "Waiting for it to be ready"}); 
    if until(lambda: any("Tip of the Day" in t for t in titles()), 4): r = m.do({"use": "Tip of the Day", "click": "OK"}, {"say": "Waiting"})
    r = m.do({"key": "Ctrl+End"}, {"type": "Yours, Ada"}, {"say": "Waiting"}); check("types in the document", "Yours, Ada" in r["screen"]["text"], brief(r)); r = m.do({"click": "File"}, {"say": "Looking"}); check("one of two menus", r.get("ok") and "Recent" in r["screen"]["text"], brief(r)); m.do({"key": "Escape"})
    r = m.do({"open": "Calc", "args": [DOCS + "/list.csv"]}, {"click": "OK"}, {"wait_for": "Paper"}); check("a table, in the running program", r.get("ok") and "list.csv" in r["screen"]["title"], brief(r)); log(r["_s"])
    r = m.do({"click": [150, 300]}, {"type": "=SUM(B2:B4)", "enter": True}, {"say": "Looking"}); check("adds it up", "38" in r["screen"]["text"], brief(r)); shot("office"); m.end()

def kate():
    m = MCP(); m.start("watch", apps=["Kate"]); r = m.do({"open": "Kate"}, {"click": "New File"}, {"say": "Waiting"}, {"type": "Hello from here"}, {"key": "Ctrl+S"}, {"file": "~/Documents/kate.txt"}, {"say": "Waiting"}); check("written and saved", r.get("ok") and os.path.exists(DOCS + "/kate.txt") and open(DOCS + "/kate.txt").read().strip() == "Hello from here", brief(r)); m.end()

def files():
    """Three file managers. A folder is opened by its name, and a menu used."""
    for app in ("thunar", "org.gnome.Nautilus", "Dolphin"):
        m = MCP(); m.start("watch", apps=[app]); r = m.do({"open": app}, {"say": "Looking"}); r = m.do({"click": "Documents", "count": 2}, {"wait_for": "letter.txt"})
        if "ambiguous" in r.get("error", ""): at = re.search(r"\[(\d+), (\d+)\]", r["error"]); r = m.do({"click": [int(at[1]), int(at[2])], "count": 2}, {"wait_for": "letter.txt"})
        check(f"{app}: opens the folder", r.get("ok") and "Documents" in str(titles()), brief(r)); r = m.do({"click": "letter.txt", "button": "right"}, {"wait_for": "Rename"}); check(f"{app}: menu", r.get("ok"), brief(r)); r = m.do({"key": "Escape"}, {"arrange": "close"}); m.end(); time.sleep(.5)

tests(office, kate, files)
