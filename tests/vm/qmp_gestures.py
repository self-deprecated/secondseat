"""Supply the edge suite's physical gestures over one host-side QMP connection."""
import sys

# test-vm holds this VM's lock. Only fixed gestures may be requested by
# guest output. Keep the QMP client's normal key and button hold times.
sys.path.insert(0, sys.argv[1])
from qmp import Q

moves = {
    "test-hover-pause": (978, 222),
    "test-hover-allow": (765, 436),
    "test-hover-deny": (977, 436),
    "test-place-15-allow": (517, 454),
    "test-place-15-deny": (833, 454),
    "test-place-20-allow": (690, 492),
    "test-place-20-deny": (1110, 492),
    "test-place-away": (420, 340),
}
clicks = {
    "test-view-right-pause": (1140, 65),
    "test-view-right-resume": (1140, 65),
    "test-view-right-allow": (874, 333),
    "test-view-right-deny": (1138, 333),
    "test-view-left-allow": (142, 421),
    "test-view-left-deny": (406, 421),
    "test-view-left-stop": (554, 153),
    "test-split-allow": (790, 475),
    "test-split-pause": (486, 65),
    "test-split-stop": (569, 65),
    "test-click-stop": (1044, 222),
    "test-click-outside": (450, 370),
    "test-click-allow": moves["test-hover-allow"],
    "test-click-deny": moves["test-hover-deny"],
}
keys = {"test-input-" + key: key for key in ("y", "n", "z", "ret", "esc")}
keys["test-input-keyboard"] = "h"

q = Q()
try:
    for line in sys.stdin:
        name = line.rstrip("\n")
        if name in moves:
            q.move(*moves[name])
        elif name in clicks:
            q.move(*clicks[name])
            q.click()
        elif name == "test-input-human":
            q.type("human")
        elif name in keys:
            q.key(keys[name])
        elif name in ("test-press-here", "test-deny-here"):
            q.click()
        elif name == "test-approve-here":
            q.click()
            q.move(660, 459)
        elif name == "test-input-pointer":
            q.move(595, 385)
            q.move(615, 405)
        else:
            print(line, end="", flush=True)
finally:
    q.close()
