#!/usr/bin/env python3
"""Click one numbered target only after a physical approval of that exact location."""
import argparse
import json
import shutil
import subprocess

CLI = shutil.which("secondseat") or "/opt/secondseat/bin/secondseat"


def call(*args):
    reply = subprocess.run([CLI, *args], stdout=subprocess.PIPE, check=False)
    if not reply.stdout:
        raise SystemExit("Broker disconnected")
    result = json.loads(reply.stdout)
    if reply.returncode or not result.get("ok"):
        raise SystemExit(result.get("error", "Request failed"))
    return result


def review(args):
    window = ["--window-id", str(args.window_id), "--grant", args.grant]
    scene = call("som", *window, "--out", args.out, "--ttl-ms", "30000")
    choices = [m for m in scene["marks"] if m["name"] == args.target]
    if len(choices) != 1:
        raise SystemExit("Expected one exact label in the annotated image")
    mark = choices[0]
    decision = call("confirm", *window, "--target", args.target, "--prompt", args.prompt)
    if decision.get("allowed") is not True:
        return {"clicked": False, "decision": decision["decision"]}
    if any(decision[key] != mark[key] for key in ("source", "bounds")):
        raise SystemExit("The approved target differs from the original mark")
    action = dict(type="click_mark", window_id=args.window_id, mark=mark["id"],
                  som_id=scene["som_id"], visual=True)
    call("act", "--grant", args.grant, "--json", json.dumps(action))
    return {"clicked": True, "mark": mark["id"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window-id", required=True, type=int)
    parser.add_argument("--grant", required=True, help="existing grant with observe and act")
    parser.add_argument("--target", required=True, help="exact button label")
    parser.add_argument("--prompt", required=True, help="describe the effect of this click")
    parser.add_argument("--out", required=True, help="where to write the annotated PNG")
    print(json.dumps(review(parser.parse_args())))
