"""The libraries already installed in a project, lent to workers.

A worker's copy holds committed files only, so node_modules and Python environments are
not in it. node_modules is cloned into the copy (copy-on-write: quick, takes no room, and
a change to the clone does not touch yours). A Python environment is read where it is,
with a shortcut at its usual place in the copy for scripts that call it by path.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlparse

from agents import developer_tools


class Loan(NamedTuple):
    """What one copy of the project was lent."""

    modules: list  # node_modules folders cloned into the copy
    environments: list  # Python environments, read where they are
    reads: list  # further folders the sandbox may read
    extra: dict  # environment variables for the worker's commands
    pythonpath: list  # folders of the copy that Python should import from
    problems: list  # what could not be copied whole

    def note(self):
        """For the agents, so nobody asks for what is already there."""
        names = [*self.modules, *self.environments]
        if not names:
            return ""
        python = (f" The python of {self.environments[0]} is first on your PATH."
                  if self.environments else "")
        return (f"Already installed in this project and ready to use: {', '.join(names)}."
                f"{python} Do not ask for these libraries and do not install them.\n")


def found(project, ignored):
    """(node_modules folders, Python environments) among the folders git ignores."""
    modules, environments = [], []
    for entry in ignored:
        if not entry.endswith("/"):
            continue
        name = entry.rstrip("/")
        folder = Path(project) / name
        if folder.is_symlink():  # a shortcut could point anywhere
            continue
        if folder.name == "node_modules":
            modules.append(name)
        elif (folder / "pyvenv.cfg").is_file():
            environments.append(name)
    # The first one goes on the worker's PATH: nearest the top, .venv before others.
    environments.sort(key=lambda n: (n.count("/"), Path(n).name != ".venv", n))
    return sorted(modules), environments


def interpreter(environment):
    """Where the Python that made this environment is installed, or nothing.

    Only a folder that really holds a Python is given, and never one that holds your
    home folder.
    """
    lines = (environment / "pyvenv.cfg").read_text(errors="replace").splitlines()
    values = {k.strip(): v.strip() for k, _, v in (line.partition("=") for line in lines)}
    if not values.get("home"):
        return []
    home, folders = Path(values["home"]), []
    for base in {home.parent, home.resolve().parent}:
        if (base.is_absolute() and any(base.glob("lib/python*/os.py"))
                and not Path.home().resolve().is_relative_to(base.resolve())):
            folders.append(base)
    return sorted(folders)


def editable(environment, project):
    """Folders of the project that were installed into the environment as "editable"."""
    folders = []
    for record in environment.glob("lib/python*/site-packages/*.dist-info/direct_url.json"):
        try:
            data = json.loads(record.read_text())
            if not data["dir_info"]["editable"]:
                continue
            source = Path(unquote(urlparse(data["url"]).path)).resolve()
            folders.append(source.relative_to(Path(project).resolve()))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return folders


def clone(source, target):
    """Copy a folder into a worker's copy; returns what went wrong, if anything."""
    if target.exists() or target.is_symlink():
        return ""
    target.parent.mkdir(parents=True, exist_ok=True)
    for flags in ("-Rc", "-R"):  # not every disk can clone
        shutil.rmtree(target, ignore_errors=True)
        done = subprocess.run(["cp", flags, str(source), str(target)],
                              capture_output=True, text=True, errors="replace")
        if not done.returncode:
            return ""
    return done.stderr.strip()[-200:]


def lend(project, copy, ignored, sandboxed=True):
    """Give the copy of the project in copy the libraries that project has installed.

    Only an agent held by a sandbox gets the shortcut: it could write through it otherwise.
    """
    project, copy = Path(project), Path(copy)
    modules, environments = found(project, ignored)
    problems = []
    for name in modules:
        problem = clone(project / name, copy / name)
        if problem:
            problems.append(f"{name}: {problem}")
    reads, extra, pythonpath = [], {}, []
    for name in environments:
        folder, link = project / name, copy / name
        if sandboxed and not (link.exists() or link.is_symlink()):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(folder)
        reads += [folder, *interpreter(folder)]
        for source in editable(folder, project):  # import the copy's code, not yours
            pythonpath += [path for path in (copy / source / "src", copy / source)
                           if path.is_dir() and path not in pythonpath]
    if environments:
        main = project / environments[0]
        extra = {"VIRTUAL_ENV": str(main),
                 "PATH": os.pathsep.join([str(main / "bin"), developer_tools()[1]])}
    return Loan(modules, environments, reads, extra, pythonpath, problems)


def merge_into(source, target):
    """Copy source over target without ever writing through a shortcut in target.

    A worker can leave shortcuts in its own copy; orchX is not inside the sandbox and
    must not follow them.
    """
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        target.unlink()
    target.mkdir(exist_ok=True)
    for item in source.iterdir():
        place = target / item.name
        if item.is_dir() and not item.is_symlink():
            merge_into(item, place)
            continue
        if place.is_symlink() or place.is_file():
            place.unlink()
        elif place.is_dir():
            shutil.rmtree(place)
        shutil.copy2(item, place, follow_symlinks=False)
