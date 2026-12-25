"""What it costs while nobody uses it, in CPU time and wakeups."""
from lab import *

def ticks():
    out = {}
    for pid in sh("pgrep", "-f", "serve.py|shell.qml|agent.py").stdout.split():
        try: f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split(); name = open(f"/proc/{pid}/cmdline").read().replace("\0", " ")
        except OSError: continue
        kind = "panel" if "shell.qml" in name else "agent" if "agent.py" in name else "broker"; w = sum(int(re.search(r"\nvoluntary_ctxt_switches:\s+(\d+)", open(f"/proc/{pid}/task/{t}/status").read())[1]) for t in os.listdir(f"/proc/{pid}/task")); a = out.get(kind, (0, 0, 0)); rss = int(re.search(r"VmRSS:\s+(\d+)", open(f"/proc/{pid}/status").read())[1]) // 1024
        out[kind] = a[0] + int(f[11]) + int(f[12]), a[1] + w, a[2] + rss
    return out

def measure(name, seconds=10):
    a = ticks(); time.sleep(seconds); b = ticks()
    for k in b: cpu = (b[k][0] - a.get(k, (0, 0, 0))[0]) / seconds; wake = (b[k][1] - a.get(k, (0, 0, 0))[1]) / seconds; log(f"{name}: {k} {cpu:.2f}% CPU, {wake:.0f} wakeups/s, {b[k][2]} MB"); check(f"{name}: {k} is quiet", cpu < (12 if "screen" in name else 1.5), cpu)

def idle():
    provider(); os.kill(cli("health")["daemon_pid"], 9); time.sleep(5); measure("before any use"); chat.brain = steps_then([{"open": "terminal"}]); tell("hello"); until(lambda: session(True).get("answer"), 6); time.sleep(2); measure("answer on screen", 8); keyboard("\x1b"); cli("stop"); time.sleep(1); measure("closed")

tests(idle)
