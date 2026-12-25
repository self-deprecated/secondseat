"""Bounded in-memory history for opt-in incremental captures."""
import ctypes
import os
import threading
import time
import zlib

from niri import NiriError, _png

_rect = ctypes.c_uint32 * 4
_png.frame_diff.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_char_p,
                            ctypes.c_uint32, ctypes.c_uint32, _rect]
_png.png_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p,
                           *([ctypes.c_uint32] * 4)]
_history = {}
_lock = threading.Lock()
_LIMIT = 8 << 20


def retain(key, pixels):
    with _lock:
        if key in _history:
            return
    packed = zlib.compress(pixels, 1)
    if len(packed) <= _LIMIT:
        with _lock:
            _history[key] = packed
            while len(_history) > 24 or sum(map(len, _history.values())) > _LIMIT:
                del _history[next(iter(_history))]


def capture(niri, target, path, annotated, since):
    start = time.monotonic()
    if since is not None:
        since = since.lower()
        if len(since) != 64 or any(c not in "0123456789abcdef" for c in since):
            raise ValueError("invalid_hash")
    if annotated:
        frame = niri.annotated
        frame.lock.acquire()
    else:
        frame = niri._frame(target)
    try:
        if frame.target != target:
            frame.reset(target)
        w, h = frame.update(encode=False)
        digest = frame.pixel_hash()
        key = (target, annotated, w, h)
        with _lock:
            base = _history.get((*key, since))
        if digest == since:
            changed, bounds = 0, None
        elif base is None:
            # Unknown or evicted hash, different target or resized surface.
            # Write this exact snapshot, never a second compositor read.
            slot = frame.slot
            if _png.png_write(slot.png, os.fsencode(path), slot.rgba, w, h, slot.size[2],
                              slot.size[3] - slot.size[2]):
                raise NiriError("write_failed")
            slot.size[2], slot.size[3] = 0, 0
            changed, bounds = w*h, [0, 0, w, h]
        else:
            box = _rect()
            changed = _png.frame_diff(os.fsencode(path), frame.slot.rgba, zlib.decompress(base), w, h, box)
            if changed < 0:
                raise NiriError("write_failed")
            bounds = list(box) if changed else None
        retain((*key, digest), memoryview(frame.shm)[:w*h*4])
        return dict(path=path if changed else None, frame_hash=digest, changed=bool(changed),
                    changed_ratio=changed/(w*h), diff_bounds=bounds, width=w, height=h,
                    window_id=target if isinstance(target, int) else None,
                    output=target if isinstance(target, str) else None,
                    capture_ms=round((time.monotonic() - start) * 1000, 2))
    finally:
        frame.lock.release()
