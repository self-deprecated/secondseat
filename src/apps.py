"""Installed applications, by the name a person would use."""
import configparser
import glob
import os
import re
import shlex

from niri import NiriError


def catalog():
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    apps = {}
    for base in [home, *os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")]:
        root = os.path.join(base, "applications")
        for path in sorted(glob.glob(root + "/**/*.desktop", recursive=True)):
            key = os.path.relpath(path, root).removesuffix(".desktop").replace("/", "-")
            if key in apps:
                continue
            parser = configparser.ConfigParser(interpolation=None, strict=False, delimiters="=")
            parser.optionxform = str
            try:
                parser.read(path, encoding="utf-8")
                entry = parser["Desktop Entry"]
                argv = [a for a in shlex.split(entry["Exec"]) if not (len(a) == 2 and a[0] == "%")]
            except (OSError, ValueError, KeyError, configparser.Error):
                continue
            # The first entry with an ID wins, also when it hides a later one.
            hidden = any(entry.get(k) == "true" for k in ("NoDisplay", "Hidden", "Terminal"))
            apps[key] = None if hidden or not argv else dict(
                key=key, name=entry.get("Name", key), icon=entry.get("Icon", ""), argv=argv,
                categories=entry.get("Categories", "").split(";"),
                ids=list(dict.fromkeys([entry.get("StartupWMClass") or key, key, os.path.basename(argv[0])])))
    return [a for a in apps.values() if a]


# What people call a kind of application: its category, and a type of file or link that has a default application.
KINDS = {
    "file manager": ("FileManager", "inode/directory"), "files": ("FileManager", "inode/directory"),
    "text editor": ("TextEditor", "text/plain"), "editor": ("TextEditor", "text/plain"),
    "pdf viewer": ("Viewer", "application/pdf"), "document viewer": ("Viewer", "application/pdf"),
    "mail": ("Email", "x-scheme-handler/mailto"), "email": ("Email", "x-scheme-handler/mailto"),
    "calendar": ("Calendar", "text/calendar"), "image viewer": ("Viewer", "image/png"),
    "video player": ("Player", "video/mp4"), "music player": ("Music", "audio/mpeg"),
    "calculator": ("Calculator", None), "spreadsheet": ("Spreadsheet", "text/csv"),
    "word processor": ("WordProcessor", "application/vnd.oasis.opendocument.text")}


def usual(apps, kind):
    """The application that this desktop uses for it, or else the only one there is."""
    category, mime = KINDS[kind]
    config = [os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
              *os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(":")]
    data = [os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
            *os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")]
    for path in [os.path.join(d, "mimeapps.list") for d in config] + [os.path.join(d, "applications/mimeapps.list") for d in data]:
        parser = configparser.ConfigParser(interpolation=None, strict=False, delimiters="=")
        try:
            parser.read(path, encoding="utf-8")
            keys = parser["Default Applications"][mime].split(";") if mime else []
        except (OSError, ValueError, KeyError, configparser.Error):
            continue
        if found := [a for key in keys for a in apps if a["key"] == key.strip().removesuffix(".desktop")]:
            return found[0]
    found = [a for a in apps if category in a["categories"]]
    return found[0] if len(found) == 1 else None


def find_app(apps, query):
    """An application by the name a person would use for it."""
    q = re.sub(r"^(my|the|a) ", "", " ".join(query.split()).casefold())
    q = {"web browser": "browser", "internet browser": "browser", "console": "terminal", "terminal emulator": "terminal"}.get(q, q)
    if not q:
        raise ValueError("invalid_app")
    generic = {"terminal": ("TerminalEmulator", [os.environ.get("TERMINAL"), "kitty", "foot"]),
               "browser": ("WebBrowser", [os.environ.get("BROWSER"), "firefox", "chromium"])}
    if q in generic:
        category, preferred = generic[q]
        for name in filter(None, preferred):
            try:
                return find_app(apps, os.path.basename(name))
            except NiriError:
                pass
        found = [a for a in apps if category in a["categories"]]
        if found:
            return found[0]
    ranked = ([], [], [], [])
    for app in apps:
        names = [n.casefold() for n in (app["name"], *app["ids"])]
        if q in (names[0], app["key"].casefold()):
            ranked[0].append(app)
        elif q in names:
            ranked[1].append(app)
        elif any(n.startswith(q) for n in names):
            ranked[2].append(app)
        elif any(q in n for n in names):
            ranked[3].append(app)
    if q in KINDS and not ranked[0] and not ranked[1] and (app := usual(apps, q)):
        return app
    best = next(filter(None, ranked), [])
    names = list(dict.fromkeys(a["name"] for a in best))
    if len(names) != 1:
        raise NiriError(f"ambiguous_app: {query} could be {', '.join(names[:8])}" if names
                        else f"unknown_app: {query}")
    return best[0]


# "Open the terminal and ...", with something after the name, so that the name is complete.
_OPENS = re.compile(r"\b(?:open|start|launch|bring up)\s+(?:up\s+)?(?:(?:a|an|the|my|new|another)\s+)*"
                    r"([\w.-]+(?: [\w.-]+){0,2}?)(?=\s+(?:and|then|to|so|with|in|for|where|app|application|window)\b|\s*[,.;?!])", re.I)


def named_early(apps, text):
    """The application that a sentence, which is still being spoken, begins by opening. None if that is not clear."""
    match = _OPENS.search(text)
    # Anything but politeness before it could still change what it means, such as "don't".
    if not match or not re.fullmatch(r"\W*((please|can you|could you|would you|hey|ok|okay|so|and|then|now|just|first)\W+)*",
                                     text[:match.start()], re.I):
        return None
    try:
        app = find_app(apps, match[1])
    except (NiriError, ValueError):
        return None
    # A browser usually gets an address with it.
    return None if "WebBrowser" in app["categories"] else app
