"""Recordings are removed when they are old or too large, and nothing else is. Needs no desktop."""
import os, sys, tempfile, time
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")); sys.dont_write_bytecode = True
import debug
r = debug.Recording(); r.log("x"); assert not debug.recordings() and r.save("a", b"a") is None  # off
debug.switch(True); made = []
for i in range(4): r = debug.Recording(f"{debug.folder()}/2026-12-2{i}_10-00-00_ab"); os.makedirs(r.path); r.log("request", text=f"n{i}", odd="\udc80"); r.save("a.png", b"x" * 1000); made.append(r.path)
other = debug.folder() + "/2026-notes"; os.makedirs(other); old = time.time() - 15 * 86400; os.utime(made[0], (old, old)); os.utime(other, (old, old))
debug.prune(made[3]); assert debug.recordings() == made[:0:-1] and os.path.isdir(other), debug.recordings()
debug.KEEP_BYTES = 1500; debug.prune(made[3]); assert debug.recordings() == [made[3]], debug.recordings()
debug.KEEP_BYTES = 0; debug.prune(made[3]); assert debug.recordings() == [made[3]]  # never the present one
open(made[3] + "/log.jsonl", "a").write('{"cut'); assert "n3" in open(debug.pages()).read(); debug.switch(False); r.log("late"); assert "late" not in open(made[3] + "/log.jsonl").read() and debug.status()["debug"] is False
print("ok")
