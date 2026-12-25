"""Text from pixels, for windows without accessible text. The recognition itself is in ocr.c."""
import ctypes
from concurrent.futures import ThreadPoolExecutor
import os
import struct
import subprocess
import threading
from functools import lru_cache

_lib = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libvision.so"))
_lib.terminal_read.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_void_p,
                               ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_char_p, ctypes.c_size_t]
_lib.terminal_read.restype = ctypes.c_size_t
_lib.ocr_add_face.argtypes = [ctypes.c_char_p, ctypes.c_int]
_lib.ocr_mask.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p]
_lib.ocr_read.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_int]

ControlBox = ctypes.c_int * 4
_lib.ocr_control.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ControlBox]
_lib.ocr_control.restype = None

GLYPHS = "".join(chr(c) for c in range(33, 127))
MAX_GLYPHS = 20000
GLYPH = struct.Struct("5H2BI")  # struct glyph
# Load the executor only in the serving broker. One worker lets visual
# fallback overlap AT-SPI without competing for the shared font cache.
worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="point-out")
_faces_lock = threading.Lock()
_faces_ready = False


@lru_cache
def font_path(font="monospace"):
    out = subprocess.run(["fc-match", "-f", "%{file}", "--", font], capture_output=True, text=True, timeout=5)
    return out.stdout


@lru_cache
def installed():
    """(family, style, file, index, spacing) of the installed fonts that cover English."""
    listing = subprocess.run(["fc-list", ":lang=en:scalable=true", "-f",
                              "%{family[0]}\t%{style[0]}\t%{file}\t%{index}\t%{spacing}\n"],
                             capture_output=True, text=True, timeout=5)
    return sorted(set(tuple(line.split("\t")) for line in listing.stdout.splitlines() if line.count("\t") == 4))


@lru_cache
def mono_families():
    """The installed fixed-pitch families, without the default face."""
    families = sorted({family for family, _, _, _, spacing in installed() if spacing == "100"})
    return [family for family in families if font_path(family) != font_path()]


def _read(width, height, rgba, marker, size, fonts, quick):
    if len(rgba) != width * height * 4:
        raise ValueError("invalid_frame")
    paths = (ctypes.c_char_p * len(fonts))(*(os.fsencode(font_path(f)) for f in fonts))
    found, face, row = ctypes.c_double(size), ctypes.c_int(), ctypes.c_int()
    text = ctypes.create_string_buffer(4096)
    if _lib.terminal_read(rgba, width, height, marker.encode(), paths, len(fonts), quick, ctypes.byref(found),
                          ctypes.byref(face), ctypes.byref(row), text, len(text)):
        return text.value.decode(), (found.value, fonts[face.value]), row.value


def read_after_marker(width, height, rgba, marker, size_hint=None, font="monospace", quick=False):
    """Text following `marker` on the last matching line, (size, family), and row position.

    None if there is no such line, or if it can't be read with confidence.
    """
    if size_hint:
        return _read(width, height, rgba, marker, size_hint[0], [size_hint[1]], False)
    others = mono_families() if font == "monospace" and not quick else []
    return _read(width, height, rgba, marker, 0, [font, *others], quick)


def prepare():
    """Learn the shapes of the installed fonts, once."""
    global _faces_ready
    with _faces_lock:
        if _faces_ready:
            return
        first = {font_path(name) for name in ("sans", "monospace", "serif")}
        common = {font_path(name) for name in ("sans", "sans:bold", "monospace", "monospace:bold")}
        chosen = []
        for family, style, path, index, _ in installed():
            words = set(style.replace("-", " ").split())
            if "Condensed" not in family and words <= {"Book", "Regular", "Roman", "Medium", "Bold", "SemiBold"}:
                chosen.append((path not in first, "Bold" in words, family, path, int(index)))
        for *_, path, index in sorted(chosen):
            if _lib.ocr_add_face(os.fsencode(path), index & 0xffff) == 0 and path in common:
                _lib.ocr_warm_last_face()
        _faces_ready = True


def contrast(width, height, rgba):
    if len(rgba) != width * height * 4:
        raise ValueError("invalid_frame")
    if isinstance(rgba, memoryview):
        rgba = ctypes.c_char_p(ctypes.addressof(ctypes.c_char.from_buffer(rgba)))
    ink = ctypes.create_string_buffer(width * height)
    return width, _lib.ocr_mask(rgba, width, height, ink), ink


def read(mask):
    """Lines of text as [(text, [box of each character], [confidence of each])], boxes in pixels.

    Spaces have no ink. They get the gap between their neighbors.
    """
    width, rows, ink = mask
    prepare()
    buf = ctypes.create_string_buffer(GLYPH.size * MAX_GLYPHS)
    n = _lib.ocr_read(ink, width, rows, buf, MAX_GLYPHS)
    if n < 0:
        raise ValueError("ocr_failed")
    lines, current = [], None
    for x0, y0, x1, y1, code, score, space, line in GLYPH.iter_unpack(memoryview(buf)[:n * GLYPH.size]):
        if line != current:
            current = line
            lines.append(([], [], []))
        chars, boxes, scores = lines[-1]
        if space and chars:
            last = boxes[-1]
            chars.append(" ")
            boxes.append((last[2], min(y0, last[1]), x0, max(y1, last[3])))
            scores.append(1.0)
        chars.append(chr(code))
        boxes.append((x0, y0, x1, y1))
        scores.append(score / 255)
    return [("".join(chars), boxes, scores) for chars, boxes, scores in lines]


def bounds(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


# Shapes that are the same or nearly so in many fonts.
_ALIKE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "5": "s", "8": "b", "2": "z",
                        "—": "-", "–": "-", "…": "."})


def search(lines, needle):
    """[(text, box, confidence)] of every occurrence, whatever the case and spacing, best first.

    Exact occurrences win. Only without any do look-alike characters count, at half the confidence.
    """
    wanted = "".join(needle.split()).lower()
    if not wanted:
        raise ValueError("empty_text")
    for alike in (False, True):
        found = []
        key = wanted.translate(_ALIKE) if alike else wanted
        for text, boxes, scores in lines:
            ink = [i for i, c in enumerate(text) if c != " "]
            line = "".join(text[i].lower() for i in ink)
            if alike:
                line = line.translate(_ALIKE)
            at = line.find(key)
            while at >= 0:
                span = range(ink[at], ink[at + len(key) - 1] + 1)
                score = sum(scores[i] for i in span) / len(span) * (.5 if alike else 1)
                found.append((text[span.start:span.stop], bounds([boxes[i] for i in span]), score))
                at = line.find(key, at + 1)
        if found:
            return sorted(found, key=lambda f: -f[2])
    return []
