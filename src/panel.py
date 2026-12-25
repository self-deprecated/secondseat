"""The two processes next to the broker: the panel that a person sees, and the agent behind the hotkey."""
import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading

from niri import NiriError


def program(name):
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", name)


def lineage(pid):
    """This process and the ones that started it."""
    for _ in range(12):
        yield pid
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return


def arguments(pid):
    try:
        with open(f"/proc/{pid}/cmdline") as f:
            return f.read().split("\0")
    except (OSError, ValueError):
        return []


def descends(pid, ancestor):
    return ancestor in lineage(pid)


class Panel:
    """Draws the last state it was given, and reports what the person pressed.

    An agent can only address application windows, so it cannot reach the panel's buttons. The
    connection is checked against the process we started.
    """

    def __init__(self, directory, receive, lost):
        self.path = os.path.join(directory, "panel.sock")
        self.receive, self.lost = receive, lost
        self.lock = threading.RLock()
        self.proc = self.conn = self.server = None
        self.state = {}
        self.sent = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def show(self, state):
        with self.lock:
            self.state = state
            if not self.alive():
                if state:
                    self.start()
            elif self.conn:
                self.push()

    def push(self):
        data = json.dumps(self.state).encode() + b"\n"
        if data == self.sent:
            return
        try:
            self.conn.sendall(data)
            self.sent = data
        except OSError:  # gone, or it has not read anything for a while
            self.close()
            threading.Thread(target=self.lost, daemon=True).start()

    def start(self):
        self.close()
        command = program("secondseat-panel")
        if not os.path.exists(command):
            raise NiriError("panel_unavailable")
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.path)
        os.chmod(self.path, 0o600)
        self.server.listen(2)
        self.proc = subprocess.Popen([command], env={**os.environ, "SECONDSEAT_PANEL": self.path},
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        threading.Thread(target=self.accept, args=(self.server, self.proc), daemon=True).start()

    def accept(self, server, proc):
        conn = None
        try:
            while conn is None:
                # A panel that ends before it connects must not leave this thread behind.
                if not select.select([server], [], [], .5)[0]:
                    if proc.poll() is not None:
                        break
                    continue
                conn, _ = server.accept()
                pid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
                if not descends(pid, proc.pid):
                    conn.close()
                    conn = None
        except (OSError, ValueError):
            conn = None
        with self.lock:
            if self.proc is not proc:
                if conn:
                    conn.close()
                return
            if conn:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 2, 0))
                self.conn = conn
                self.push()
        if conn:
            try:
                for line in conn.makefile("rb"):
                    try:
                        self.receive(json.loads(line))
                    except Exception as e:  # one bad message must not take Stop away
                        print(f"panel: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        with self.lock:
            current = self.proc is proc
            if current:
                self.close()
        if current:
            self.lost()

    def close(self):
        with self.lock:
            for sock in (self.conn, self.server):
                if sock:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    sock.close()
            proc, self.proc = self.proc, None
            self.conn = self.server = self.sent = None
            if proc:
                end(proc)


class Helper:
    """agent.py, for as long as there is a conversation."""

    def __init__(self, directory, receive):
        env = {**os.environ, "SECONDSEAT_BROKER": os.path.join(directory, "broker.sock")}
        self.proc = subprocess.Popen([program("secondseat-agent")], env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, start_new_session=True)
        self.lock = threading.Lock()
        threading.Thread(target=self.read, args=(receive,), daemon=True).start()

    def read(self, receive):
        for line in self.proc.stdout:
            try:
                receive(self, json.loads(line))
            except Exception as e:
                print(f"agent: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        self.proc.wait()
        receive(self, None)

    def send(self, **message):
        with self.lock:
            try:
                self.proc.stdin.write(json.dumps(message).encode() + b"\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                pass  # its exit is reported by the reader

    def close(self):
        end(self.proc)


def end(proc):
    """The process and its children, such as a recorder, which are a process group of their own."""
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)

    def reap():
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    threading.Thread(target=reap, daemon=True).start()
