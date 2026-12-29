"""The map of a project: what is where, so a worker that starts fresh need not search for it.

Workers write it, because they are the ones who read the code. It is words only, so layer 2
reads it too. It is kept in orchX's folder for the project, not in the project itself.
"""

import json
from pathlib import Path

from agents import shape, strip_code

TEXT = {"type": "string"}
LINES = {"type": "array", "items": shape(path=TEXT, what=TEXT)}
MAP = shape(map=LINES)
UNMAPPED = 8    # more files than this without a line, and a worker maps them before planning
ASKED = 600     # most files one mapping is asked about
SHOWN = 300     # most lines of the map an agent is shown


def load(home):
    """{"lines": {path: what}, "asked": files a mapping was already asked about}"""
    try:
        return json.loads((Path(home) / "map.json").read_text())
    except (OSError, ValueError):
        return {"lines": {}, "asked": []}


def entries(answer):
    """An agent's lines, made fit to keep. A path ending in "/" speaks for its folder."""
    found = {}
    for line in answer or []:
        path = line["path"].strip().removeprefix("./")
        what = " ".join(strip_code(line["what"], 160).split())
        if path and what and len(path) <= 200:
            found[path] = what
    return found


def present(lines, files):
    """The lines that still point at something in the project."""
    return {path: what for path, what in lines.items()
            if path in files or (path.endswith("/") and any(f.startswith(path) for f in files))}


def unmapped(lines, files):
    folders = tuple(path for path in lines if path.endswith("/"))
    return [f for f in files if f not in lines and not f.startswith(folders)]


def save(home, lines, files, asked=()):
    kept = {"lines": present(lines, set(files)),
            "asked": sorted((set(load(home)["asked"]) | set(asked)) & set(files))}
    (Path(home) / "map.json").write_text(json.dumps(kept, indent=1, sort_keys=True))


def render(lines, files):
    """The map as text: what is described, then the names of the files that are not yet."""
    lines = present(lines, set(files))
    shown = [f"{path} - {lines[path]}" for path in sorted(lines)] + unmapped(lines, files)
    if len(shown) > SHOWN:
        shown = shown[:SHOWN] + [f"[{len(shown) - SHOWN} more not shown]"]
    return "\n".join(shown)
