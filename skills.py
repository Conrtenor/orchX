"""The shelf of skills layer 2 can hand to a worker. Nothing else gives an agent a skill.

A skill on the shelf is a folder, or a shortcut to one, with a SKILL.md in it:
~/.orchx/skills/<name>/SKILL.md
"""

import re
import shutil
from pathlib import Path

BRIEF = 200      # characters of a skill's description the planner is shown
WHOLE = 20_000   # a longer SKILL.md is not pasted in: the worker is told to read it


def shelf(folder):
    """{name: (its folder, what it is for)}"""
    entries = sorted(Path(folder).iterdir()) if Path(folder).is_dir() else []
    return {entry.name: (entry, about((entry / "SKILL.md").read_text(errors="replace")))
            for entry in entries if (entry / "SKILL.md").is_file()}


def about(text):
    """The description in a SKILL.md's front matter, cut short."""
    front = re.match(r"---[ \t]*\n(.*?)\n---", text, re.S)
    found = front and re.search(r"^description:[ \t]*(.*(?:\n[ \t]+.*)*)", front[1], re.M)
    value = " ".join(found[1].split()).lstrip(">|-").strip().strip("\"'") if found else ""
    if len(value) > BRIEF:
        value = value[:BRIEF].rsplit(" ", 1)[0] + " ..."
    return value or "no description"


def hand(names, found, into):
    """Copy the chosen skills to where a worker may read them: (its text, folders to read)."""
    parts, reads = [], []
    for name in names:
        if name not in found:  # taken off the shelf since the plan was made
            continue
        copy = Path(into) / name
        if not copy.exists():
            shutil.copytree(found[name][0], copy, symlinks=True)
        text = (copy / "SKILL.md").read_text(errors="replace")
        if len(text) > WHOLE:
            text = f"It is long: read {copy / 'SKILL.md'} before you start."
        parts.append(f"## Skill: {name}\n{text}\n(Its other files are in {copy}.)")
        reads.append(copy)
    words = "\nSkills handed to you for this task:\n" + "\n\n".join(parts) if parts else ""
    return words, reads
