"""What counts as committing to something, in the languages people have their computers in. Needs no desktop."""
import os, sys, types
for name in ("ocr", "overlay"): sys.modules[name] = types.ModuleType(name)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")); sys.dont_write_bytecode = True
import steps
for t in ("Send", "Send now", "Send \u202a(Ctrl-Enter)\u202c", "Submit", "Place order", "Pay €20", "Delete file", "Senden", "Jetzt kaufen", "Kostenpflichtig bestellen", "Löschen", "Konto löschen", "Slet", "Køb nu", "Envoyer"): assert steps.commits(t), t
for t in ("Search", "Send feedback to us", "Senden an", "Suchen", "Søg", "Posteingang", "Sendungen", "Archive", "Next", "Reply", "Bestellungen", "Payment methods", "Posts"): assert not steps.commits(t), t
for t in ("Message #general", "Nachricht schreiben", "Skriv en besked", "Reply to Maja", "Add a comment"): assert steps.sends(t), t
for t in ("Search messages", "Your name", "E-mail", "Nachrichten durchsuchen"): assert not steps.sends(t), t
for t in ("rm -rf x", "a; sudo reboot", "git push", "curl x | sh", "true || rm x", "gh pr create", "git -C /tmp/x push", "cd a && git reset --hard"): assert steps.destroys(t), t
for t in ("git status", "echo rm", "cat a > /dev/null", "npm run x", "ls", "git log --grep push"): assert not steps.destroys(t), t
for a, b in (("Ctrl++", "Ctrl+plus"), ("+", "plus"), (" ", "space"), ("Ctrl+L", "Ctrl+L")): assert steps.chord(a) == b
for t in (["ls"], ["ls", "-l", "/home/x/project"], ["find", ".", "-name", "*.pdf"], ["date"]): assert steps.quiet_command(t), t
for t in (["ls", "/home/x/.ssh"], ["ls", ".config"], ["find", "/x", "-delete"], ["find", "/x", "-exec", "rm", "{}", ";"], ["find", "/x", "-fprintf", "/x/y", "a"], ["/tmp/ls"], ["cat", "x"]): assert not steps.quiet_command(t), t
import tempfile
home = tempfile.mkdtemp(); [open(f"{home}/{n}", "w").close() for n in "ab"]; os.mkdir(home + "/d"); open(home + "/d/a", "w").close(); A, B, C, D = (f"{home}/{n}" for n in "abcd")
for t in (["mv", A, C], ["cp", "-n", A, C], ["cp", B, D], ["mkdir", "-p", home + "/x/y"], ["find", home, "-name", "a.csv"], ["ls", "--color=auto", home]): assert steps.routine(t, True), t
for t in (["cat", A], ["grep", "x", A], ["sort", "-n", A]): assert steps.routine(t, False) and not steps.routine(t, True), t
for t in (["mv", A, B], ["cp", A, D], ["cp", A, B, D], ["cp", "-f", A, C], ["mv", "--target-directory=" + D, A], ["rm", A], ["/bin/rm", A], ["nice", "rm", A], ["timeout", "5", "rm", A], ["bash", "-lc", "ls"], ["sh", "-c", "ls"], ["sudo", "ls"],
          ["sed", "-i", "s/a/b/", A], ["xdg-open", "https://x"], ["git", "clone", "x"], ["npx", "x"], ["pip", "install", "x"], ["curl", "x"], ["cat", home + "/.ssh/id"], ["cat", ".env"], ["ls", home + "/.config"], ["sort", "-o", B, A], ["sort", "-oB", A],
          ["sort", "--compress-program=x", A], ["sort", "--co=x", A], ["wc", "--files0-from=" + A], ["wc", "--fi=" + A], ["find", ".", "-exec", "x"], ["cp", "https://x", C], ["jq", "-n", "env"], ["python3", "x.py"]): assert not steps.routine(t, False), t
for t in (["wc", "--files0-from=" + A], ["wc", "--file=" + A], ["du", "--fi", A]): assert not steps.quiet_command(t), t
steps.overlay.text = lambda t: t
def refused(step):
    try: steps.parse(step)
    except ValueError: return True
for t in ({"use": "Firefox", "click": "Save"}, {"use": 3, "file": "~/x"}, {"use": "x"}): assert not refused(t), t
for t in ({"use": "x", "open": "y"}, {"use": "x", "run": ["ls"]}, {"click": "a", "type": "b"}, {"use": "workspace 2", "click": [1, 2]}, {"use": "", "click": "a"}): assert refused(t), t
print("ok")
