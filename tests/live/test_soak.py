"""Many sessions and requests, one after the other. Nothing piles up."""
from lab import *

def soak():
    provider(); chat.brain = steps_then([{"open": "kitty"}, {"type": "echo hi", "enter": True}, {"read": True}, {"arrange": "close"}]); m = MCP(); marks = []; end = time.monotonic() + float(os.environ.get("CHAOS_S") or 40); n = 0
    def usage():
        pid = cli("health")["daemon_pid"]; st = open(f"/proc/{pid}/status").read(); return dict(fds=len(os.listdir(f"/proc/{pid}/fd")), threads=int(re.search(r"Threads:\s+(\d+)", st)[1]), mb=int(re.search(r"VmRSS:\s+(\d+)", st)[1]) // 1024, files=len(os.listdir(os.environ["XDG_RUNTIME_DIR"] + "/secondseat")), procs=len(sh("pgrep", "-f", "agent.py|shell.qml|pw-record").stdout.split()))
    while time.monotonic() < end:
        k = len(chat.requests); tell(f"round {n}"); until(lambda: len(chat.requests) >= k + 2, 8); time.sleep(.15)
        m.start("background"); m.do({"open": "terminal"}, {"type": "echo x", "enter": True}, {"arrange": "close"}); m.end(); n += 1; marks.append(usage()); log(n, marks[-1])
    time.sleep(6.5); marks.append(usage()); log("after", marks[-1]); a, b = marks[1], marks[-1]
    check("descriptors stay", b["fds"] <= a["fds"] + 6, (a, b)); check("threads stay", b["threads"] <= a["threads"] + 5, (a, b)); check("memory stays", b["mb"] <= a["mb"] + 25, (a, b)); check("no files left", b["files"] <= a["files"] + 1, (a, b)); check("rounds", n >= 3, n)

tests(soak)
