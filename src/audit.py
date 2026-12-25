"""The native side of a grant (act.c), with its in-memory audit chain.

Do not retain arguments, titles, paths or errors.
"""
import ctypes
import hashlib
import json
import os

_lib = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libsecondseat.so"))
# Keeps the interpreter lock, for calls that never wait. Handing it over in the middle of a revoke
# would let the task run that is being stopped.
_quick = ctypes.PyDLL(_lib._name)
_quick.grant_stop.argtypes = [ctypes.c_void_p, ctypes.c_int]
_lib.grant_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_double, ctypes.c_int,
                           ctypes.c_int, ctypes.c_uint64, ctypes.c_char_p]
_lib.grant_new.restype = ctypes.c_void_p
_quick.grant_marked.argtypes = [ctypes.c_void_p]
_quick.grant_retire.argtypes = [ctypes.c_void_p]
_quick.grant_retire.restype = None
for _name in ("grant_drain", "grant_free", "audit_dump", "audit_free"):
    getattr(_lib, _name).argtypes = [ctypes.c_void_p]
_lib.audit_dump.restype = ctypes.c_void_p
_lib.grant_extended.argtypes = [ctypes.c_void_p, ctypes.c_int]
_quick.audit_record.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int64, ctypes.c_char_p]


class Audit:
    def __init__(self, grant_id, app_ids=None, expires_at=0, allow=()):
        self.key = os.urandom(32)
        self.owner = int.from_bytes(os.urandom(8))
        self.native = _lib.grant_new(grant_id.encode(), json.dumps(app_ids).encode(), expires_at * 1000,
                                      "act" in allow, "observe" in allow, self.owner, self.key)

    def retire(self):
        _quick.grant_retire(self.native)

    def has_overlays(self):
        return bool(_quick.grant_marked(self.native))

    def __del__(self):
        _lib.grant_free(self.native)

    def stop(self, cancel_fd):
        """Refuses native actions from now on. Whether none is under way."""
        return bool(_quick.grant_stop(self.native, cancel_fd if cancel_fd is not None else -1))

    def drain(self):
        """Waits for native actions under way. Whether they ended."""
        return bool(_lib.grant_drain(self.native))

    def extended(self, yes):
        """Leaves actions to Python while a task may use windows beyond the scope."""
        _lib.grant_extended(self.native, yes)

    def record(self, kind, ok, wid=None, app_id=None):
        window = wid if type(wid) is int and 0 <= wid < 1 << 63 else -1
        _quick.audit_record(self.native, kind.encode(), ok, window, json.dumps(app_id).encode())

    def lines(self):
        text = _lib.audit_dump(self.native)
        try:
            return ctypes.string_at(text).decode().splitlines()
        finally:
            _lib.audit_free(text)

    def snapshot(self):
        """The events, after checking the whole chain apart from the code that wrote it."""
        anchor, *rows, head = self.lines()
        previous, events = anchor, []
        for fields, digest in zip(rows[::2], rows[1::2]):
            if hashlib.blake2s((previous + fields).encode(), key=self.key).hexdigest() != digest:
                raise ValueError("invalid_audit_chain")
            events.append(dict(json.loads(fields), hash=digest))
            previous = digest
        if previous != head:
            raise ValueError("invalid_audit_chain")
        return {"events": events, "anchor": anchor, "head": head}
