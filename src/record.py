"""Compositor-paced window and output recordings. Publish only complete, authorized frames."""
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import tempfile
import time

from niri import Frame, NiriError


class Guard:
    """A session boundary is terminal even if unlock happens during a readback."""

    def __init__(self, stack, niri, wid, grant, client, takeover):
        self.wid, self.grant = wid, grant
        self.poll = select.poll()
        self.poll.register(client, 0)  # full disconnect, not the CLI's normal half-close

        def subscribe(name):
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.settimeout(2)
            sock.connect(niri.control.path)
            sock.sendall(json.dumps(name).encode() + b"\n")
            with sock.makefile("rb", buffering=0) as response:
                if response.readline(4096) != b'{"Ok":"Handled"}\n':
                    raise NiriError("locked")
            self.poll.register(sock, select.POLLIN)
            return sock

        self.lock = subscribe("AgentWatchUnlock")
        self.human = subscribe("AgentWatchHuman") if takeover else None
        self.pending = b""
        if grant:
            self.poll.register(grant.cancel_fd, select.POLLIN)

    def check(self, timeout=0):
        events = dict(self.poll.poll(timeout))
        if self.grant and (error := self.grant.error("observe")):
            raise NiriError(error)
        if self.lock.fileno() in events:
            raise NiriError("locked")
        if self.human and self.human.fileno() in events:
            data = self.human.recv(4096)
            if not data:
                raise NiriError("compositor_disconnected")
            *lines, self.pending = (self.pending + data).split(b"\n")
            if any(json.loads(line)[0] == self.wid for line in lines):
                raise NiriError("human_takeover")
        if any(mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for mask in events.values()):
            raise NiriError("disconnected")


def feed(pipe, png, guard):
    # A slow encoder must never hold up a revoke. Poll for backpressure
    # only when the pipe is full, leaving the ordinary frame path short.
    data = memoryview(png.read_bytes())
    while data:
        try:
            data = data[os.write(pipe.fileno(), data):]
        except BlockingIOError:
            guard.poll.register(pipe, select.POLLOUT)
            try:
                guard.check(100)
            finally:
                guard.poll.unregister(pipe)


def run(niri, wid, cwd, flags, grant, client):
    if flags.keys() - {"window-id", "output", "grant", "out", "frames", "seconds", "include-overlay", "stop-on-takeover"}:
        raise ValueError("invalid_record_option")
    if "frames" in flags and "seconds" in flags:
        raise ValueError("conflicting_limits")
    frames = int(flags["frames"]) if "frames" in flags else None
    seconds = float(flags.get("seconds", 5))
    if frames is not None and not 1 <= frames <= 10000:
        raise ValueError("invalid_frame_count")
    if not 0 < seconds <= 600:
        raise ValueError("invalid_duration")
    if not flags["out"]:
        raise ValueError("invalid_output")
    out = Path(cwd) / flags["out"]
    movie = out.suffix.lower() == ".mp4"
    encoder = shutil.which("ffmpeg") if movie else None
    if movie and not encoder:
        out = Path(str(out) + ".frames")
    overlay = flags.get("include-overlay", False)
    takeover = flags.get("stop-on-takeover", False)
    apps = grant.scope.get("app_ids") if grant else None
    with ExitStack() as stack:
        guard = Guard(stack, niri, wid, grant, client, takeover)
        output = isinstance(wid, str)
        if not output:
            niri.check_window(wid)
        elif takeover:
            raise ValueError("takeover_requires_window")
        period = niri.refresh_period(wid) if encoder or output else None
        directory = out.parent if encoder else out
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (out.exists() if encoder else any(directory.iterdir())):
            raise ValueError("output_exists")
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=directory)))
        # For MP4 the PNG lives only in memory. A directory recording uses
        # the same filesystem as its destination for atomic frame publication.
        png = work / "next.png"
        if encoder:
            fd = os.memfd_create("niri-record-png", os.MFD_CLOEXEC)
            stack.callback(os.close, fd)
            png = Path(f"/proc/self/fd/{fd}")
        frame = Frame(niri.control.path, niri.running, overlay, recording=True, app_ids=apps)
        stack.callback(frame.close_recording)
        frame.reset(wid)
        times = []
        reason = "completed"
        process = None
        encoder_failed, written = False, 0
        start = prev = time.monotonic()
        try:
            while frames is None or len(times) < frames:
                guard.check()
                if frames is None and times and time.monotonic() - start >= seconds:
                    break
                width, height = frame.update(bool(times), png)
                guard.check()
                if encoder:
                    if process is None:
                        process = subprocess.Popen([
                            encoder, "-nostdin", "-v", "error", "-f", "image2pipe", "-framerate",
                            str(1 / period), "-c:v", "png", "-i", "pipe:0", "-an",
                            "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
                            "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                            "-movflags", "+faststart", str(work / "movie.mp4")],
                            stdin=subprocess.PIPE, bufsize=0)
                        os.set_blocking(process.stdin.fileno(), False)
                    # A busy computer delivers fewer frames. A second of it still has to last a second.
                    due = int((time.monotonic() - start) / period) + 1
                    for _ in range(max(1, min(due - written, 120))):
                        feed(process.stdin, png, guard)
                        written += 1
                else:
                    os.link(png, directory / f"frame_{len(times):03d}.png")
                    png.unlink()
                now = time.monotonic()
                times.append((now - prev) * 1000)
                prev = now
        except NiriError as exc:
            reason = str(exc)
        except BrokenPipeError:
            reason = "encoder_failed"
        finally:
            if process is not None:
                process.stdin.close()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                if process.returncode:
                    encoder_failed = True
                    if reason == "completed":
                        reason = "encoder_failed"
                elif times:
                    os.link(work / "movie.mp4", out)
        elapsed = time.monotonic() - start
        result = dict(window_id=None if output else wid, output=wid if output else None,
                      out=str(out), format="mp4" if encoder else "png",
                      frames=len(times), elapsed_ms=round(elapsed * 1000, 2),
                      fps=round(len(times) / elapsed, 2), reason=reason, include_overlay=overlay,
                      p95_frame_ms=round(sorted(times)[math.ceil(len(times) * .95) - 1], 2) if times else 0)
        if times:
            result.update(width=width, height=height)
        if movie and not encoder:
            result["fallback"] = "ffmpeg_unavailable"
        if reason not in ("completed", "human_takeover"):
            result.update(ok=False, error=reason)
        if encoder_failed:
            result.update(ok=False, encoder_failed=True)
            result.setdefault("error", "encoder_failed")
        if not encoder:
            with (directory / "meta.json").open("x") as meta:
                json.dump(result, meta, indent=2)
                meta.write("\n")
        return result
