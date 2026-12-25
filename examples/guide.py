#!/usr/bin/env python3
"""Record a guided look at a real window. Yield on physical input, lock or close."""
import argparse
import json
import math
from pathlib import Path
import select
import shutil
import subprocess

CLI = shutil.which("secondseat") or "/opt/secondseat/bin/secondseat"


def receive(pipe):
    line = pipe.readline()
    if not line:
        raise RuntimeError("secondseat disconnected")
    result = json.loads(line)
    if not result["ok"]:
        raise RuntimeError(result["error"])
    return result


def call(*args):
    with subprocess.Popen([CLI, *args], stdout=subprocess.PIPE) as proc:
        return receive(proc.stdout)


def guide(args, grant, ttl):
    target = ["--window-id", str(args.window_id), "--grant", grant]
    x, y, w, h = args.bounds
    duration = ["--ttl-ms", str(ttl * 1000)]
    with subprocess.Popen([CLI, "watch", *target], stdout=subprocess.PIPE, bufsize=0) as watch:
        stream = None
        try:
            if receive(watch.stdout)["kind"] != "ready":
                raise RuntimeError("watch unavailable")
            call("overlay", "status", *target, "--text", "Agent active · Reviewing", *duration)
            call("overlay", "spotlight", *target, "--bounds", json.dumps(args.bounds),
                 "--note", args.note, "--color", "#936bff", *duration)
            call("overlay", "cursor", *target, "--x", "0", "--y", "0", "--animate-ms", "0")
            call("overlay", "cursor", *target, "--x", str(x + w / 2), "--y", str(y + h / 2),
                 "--animate-ms", "900", "--ripple", *duration)
            stream = subprocess.Popen([CLI, "stream", *target, "--include-overlay", "--frames", str(args.frames),
                                       "--out-dir", str(args.out_dir)], stdout=subprocess.PIPE)
            while True:
                ready, _, _ = select.select([watch.stdout, stream.stdout], [], [])
                if watch.stdout in ready:
                    event = receive(watch.stdout)
                    if event["kind"] in {"human_takeover", "session_locked", "window_closed",
                                         "grant_revoked", "grant_expired"}:
                        return event
                if stream.stdout in ready:
                    return receive(stream.stdout)
        finally:
            watch.terminate()
            if stream is not None:
                stream.terminate()
                stream.wait()
                stream.stdout.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window-id", required=True, type=int)
    parser.add_argument("--bounds", required=True, type=json.loads, help="logical [x,y,width,height]")
    parser.add_argument("--note", required=True)
    parser.add_argument("--out-dir", required=True, type=Path, help="new directory for numbered PNGs")
    parser.add_argument("--frames", type=int, default=120)
    args = parser.parse_args()
    if not (isinstance(args.bounds, list) and len(args.bounds) == 4 and
            all(type(n) in (float, int) and math.isfinite(n) for n in args.bounds)):
        parser.error("--bounds requires four numbers")
    if not 1 <= args.frames <= 10000:
        parser.error("--frames must be between 1 and 10000")
    window = next((w for w in call("windows")["windows"] if w["id"] == args.window_id), None)
    if not window or not window["app_id"]:
        parser.error("choose a live window with an app ID")
    args.out_dir.mkdir(mode=0o700)
    scope = {"allow": ["observe"], "app_ids": [window["app_id"]]}
    ttl = 10 + math.ceil(args.frames / 30)
    grant = call("grant", "create", "--ttl", str(ttl), "--scope", json.dumps(scope))["grant_id"]
    try:
        result = guide(args, grant, ttl)
    finally:
        call("grant", "revoke", "--id", grant)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
