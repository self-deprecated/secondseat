"""File dialogs: of the toolkit, and of a desktop that uses a file manager in a terminal for them."""
from lab import *
FORM = "file:///tmp/tests/files.html"

def upload(app, button):
    open(HOME + "/invoice.txt", "w").write("the invoice\n"); open(HOME + "/invoice.txt.old", "w").write("an old one\n"); m = MCP(); m.start("watch", apps=[app], goal="Send in the invoice")
    r = m.do({"open": app, "args": [FORM]}, {"click": button}, {"file": "~/invoice.txt"}, {"wait_for": "Got invoice"}, {"read": True}); check(f"{app}: the right file", r.get("ok") and "Got invoice.txt with the invoice" in r["reads"][0]["text"], brief(r)); log("took", r["_s"]); shot("file-" + app); return m

def firefox():
    m = upload("firefox", "Document"); r = m.do({"file": "~/invoice.txt"}); check("needs a dialog", "no_file_dialog" in r.get("error", ""), brief(r))
    r = m.do({"key": "Ctrl+S"}, {"say": "Looking at the dialog"}); check("tells how to answer", '"file"' in r.get("hint", ""), brief(r)); w = windows()[-1]["id"]; r = m.do({"wait_for": "Save As"}, {"wait_for": "Save"}, {"use": f"window {w}", "click": "Cancel"}, {"wait_for": "Upload form"}); time.sleep(.5); check("clicks in a floating dialog", len(windows()) == 1, brief(r))
    r = m.do({"click": "Document"}, {"file": "~/nothing.txt"}); check("says when it does not exist", "no_such_file" in r.get("error", ""), brief(r)); os.makedirs(HOME + "/deep", exist_ok=True); open(HOME + "/deep/plan.txt", "w").write("x"); r = m.do({"file": "~/plan.txt"}); check("and where one like it is", "/deep/plan.txt" in r.get("error", ""), brief(r)); r = m.do({"key": "Escape"}); r = m.do({"read": True}); check("back on the page", "Got invoice" in r["reads"][0]["text"], brief(r))
    os.makedirs(HOME + "/.secret", exist_ok=True); open(HOME + "/.secret/key", "w").write("private\n"); t = m.begin({"click": "Document"}, {"file": "~/.secret/key"}); check("asks for a hidden one", until(lambda: find(AMBER, 4, bottom=60), 6)); shot("file-hidden"); press("deny"); r = t.wait(); check("not chosen", not r.get("ok") and "private" not in json.dumps(r), brief(r)); m.end()

def other_windows():
    """Only a file dialog gets the path, and only a file that was asked for goes without a question."""
    open(HOME + "/taxes.txt", "w").write("private\n"); m = MCP(); m.start("watch", apps=["firefox"], goal="Send in the invoice"); r = m.do({"open": "firefox", "args": ["file:///tmp/tests/hard.html"]}, {"click": "Pop up"}, {"wait_for": "Shut it"}, {"file": "~/taxes.txt"}); check("not into a window that is no file dialog", "no_file_dialog" in r.get("error", "") and len(windows()) == 2, brief(r))
    m.do({"arrange": "close"}); r = m.do({"open": "firefox", "args": [FORM]}); t = m.begin({"click": "Document"}, {"file": "~/taxes.txt"}); check("asks for one that nobody mentioned", until(lambda: find(AMBER, 4, bottom=60), 8)); shot("file-other"); press("deny"); r = t.wait(); check("nor chosen", not r.get("ok"), brief(r)); m.end()

def chromium(): upload("chromium", "Document").end()

def saving():
    """Save a page under a name and in a folder that the agent chooses."""
    os.makedirs(HOME + "/papers", exist_ok=True); m = MCP(); m.start("watch", apps=["firefox"], goal="Save the form"); r = m.do({"open": "firefox", "args": [FORM]}, {"key": "Ctrl+S"}, {"file": "~/papers/form.html"}); check("saves", r.get("ok") and until(lambda: os.path.exists(HOME + "/papers/form.html"), 4), (sh("find", HOME, "-newer", HOME + "/ff/user.js", "-name", "*.html*").stdout, brief(r))); shot("saved")
    r = m.do({"key": "Ctrl+S"}, {"file": "~/papers/form.html"}); check("tells that it exists", "file_not_chosen" in r.get("error", "") and "form.html" in r["screen"]["text"], brief(r)); shot("exists"); m.end()

def portal():
    """The desktop opens a terminal with a file manager in it, and that is the file dialog."""
    c = HOME + "/.config"; os.makedirs(c + "/xdg-desktop-portal", exist_ok=True); os.makedirs(c + "/xdg-desktop-portal-termfilechooser", exist_ok=True)
    open(c + "/xdg-desktop-portal/portals.conf", "w").write("[preferred]\ndefault=none\norg.freedesktop.impl.portal.FileChooser=termfilechooser\n")
    w = HOME + "/chooser.sh"; open(w, "w").write(f"#!{os.environ['LAB']}/bin/bash\nset -euo pipefail\nkitty --title termfilechooser -e yazi --chooser-file=\"$5\" \"$4\"\n"); os.chmod(w, 0o755)
    open(c + "/xdg-desktop-portal-termfilechooser/config", "w").write(f"[filechooser]\ncmd={w}\ndefault_dir={HOME}\nopen_mode=suggested\nsave_mode=suggested\n")
    env = {**os.environ, "XDG_DESKTOP_PORTAL_DIR": os.environ["LAB"] + "/share/portals"}; out = open("/tmp/out/portal.log", "w")
    for p in ("xdg-desktop-portal-termfilechooser", "xdg-desktop-portal"): subprocess.Popen([p, "-r"] if p.endswith("chooser") else [p, "-r", "-v"], env=env, stdout=out, stderr=out); time.sleep(1)
    open(HOME + "/ff/user.js", "a").write('user_pref("widget.use-xdg-desktop-portal.file-picker", 1);\n'); upload("firefox", "Document").end(); check("the terminal is gone", len([w for w in windows() if w["app_id"] == "kitty"]) == 0, windows())

tests(other_windows, firefox, chromium, saving, portal)
