"""Lends this desktop to a real MCP client over stdin and stdout, for a test with a real agent. A simulated person
presses Watch and allows what is asked, and types in a window of their own meanwhile."""
import sys
real, sys.stdout = sys.stdout, open("/tmp/out/serve.log", "w", buffering=1)
from lab import *
mine = notes(); text = "i keep on writing while the agent works. " * 6
def person():
    typed = False
    while True:
        if find(AMBER, 4, bottom=60): time.sleep(.7); shot("card"); ask(); time.sleep(.3); keyboard("\n"); log("allowed"); time.sleep(.5)
        elif sessions() and len(windows()) > 1 and not typed: typed = True; time.sleep(2); niri("FocusWindow", id=mine); keyboard(text + "\n", 60); time.sleep(.2); log("person typed", "complete" if written().strip() == text.strip() else repr(written()))
        time.sleep(.3)
threading.Thread(target=person, daemon=True).start()
def pictures():
    i = 0
    while True: shot(f"serve-{i:02}"); i += 1; time.sleep(3)
threading.Thread(target=pictures, daemon=True).start()
p = subprocess.Popen(["secondseat", "mcp-stdio"], stdin=-1, stdout=-1, text=True); rpc = open("/tmp/out/rpc.jsonl", "w", buffering=1)
def back():
    for l in p.stdout: rpc.write(json.dumps([round(time.monotonic() - T0, 1), "<", l[:2500]]) + "\n"); real.write(l); real.flush()
threading.Thread(target=back, daemon=True).start()
for l in sys.stdin: rpc.write(json.dumps([round(time.monotonic() - T0, 1), ">", l[:3000]]) + "\n"); p.stdin.write(l); p.stdin.flush()
