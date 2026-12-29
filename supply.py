"""What a worker asks for. Layer 2 gets it, two checkers read every line that can run, the
two reasoners judge what a checker doubts, and only then can a worker see it.

Downloading runs nothing, and happens inside Codex's sandbox. Whoever reads code that came
from outside has no tools and no internet, so nothing written in it can make them act.
"""

import hashlib
import json
import re
import shutil
import tarfile
import uuid
import zipfile
from collections import namedtuple
from pathlib import Path

from agents import JobError, boxed, shape, strip_code

PIECE = 60_000  # characters of code a checker reads at once
MOST_PACKAGES = 60
MOST_BYTES = 200_000_000  # unpacked
PIP = ["python3", "-m", "pip", "download", "--isolated", "--disable-pip-version-check",
       "--no-cache-dir", "--only-binary=:all:", "--index-url", "https://pypi.org/simple"]
NPM = ["npm", "pack", "--ignore-scripts", "--registry", "https://registry.npmjs.org/"]

NPM_NAME = r"(@[a-z0-9][a-z0-9._-]{0,60}/)?[a-z0-9][a-z0-9._-]{0,80}"
RANGE = r"[0-9A-Za-z.*^~<>=| +-]{0,60}"  # no addresses, folders or other sources
NAMES = {"python": r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}(==[A-Za-z0-9.+!-]{1,30})?",
         "npm": rf"{NPM_NAME}(@{RANGE})?"}

# Pictures, sound and fonts cannot run: they go in unread if their first bytes fit.
MEDIA = {".png": [b"\x89PNG"], ".jpg": [b"\xff\xd8\xff"], ".jpeg": [b"\xff\xd8\xff"],
         ".gif": [b"GIF8"], ".webp": [b"RIFF"], ".ico": [b"\0\0\1\0"],
         ".ttf": [b"\0\1\0\0", b"true"], ".otf": [b"OTTO"], ".woff": [b"wOFF"],
         ".woff2": [b"wOF2"], ".mp3": [b"ID3", b"\xff\xfb"], ".ogg": [b"OggS"],
         ".wav": [b"RIFF"], ".mo": [b"\xde\x12\x04\x95", b"\x95\x04\x12\xde"]}
COMPILED = (".so", ".pyd", ".dylib", ".dll", ".exe", ".node", ".wasm", ".pyc", ".pyo",
            ".pkl", ".pickle", ".jar", ".class", ".o", ".a")

TEXT, YES = {"type": "string"}, {"type": "boolean"}
LABEL = shape(label={"type": "string", "enum": ["safe", "suspicious", "dangerous"]},
              reason=TEXT)
RULING = shape(allow=YES, reason=TEXT)
FOUND_CODE = shape(found=YES, name=TEXT, source=TEXT, content=TEXT)
FOUND_FILE = shape(found=YES, name=TEXT, url=TEXT)


def request(kind, name):
    """A worker's request, made fit to take outside: one short line with no code in it."""
    if kind not in KINDS:
        raise JobError(f"there is no '{kind}' to ask for")
    name = " ".join(str(name).split())
    if kind in NAMES:
        if not re.fullmatch(NAMES[kind], name):
            raise JobError(f"'{name[:60]}' is not a plain package name")
        return name
    name = strip_code(name, 200)
    if not name:
        raise JobError("the request is empty")
    return name


def run(command, folder):
    result = boxed(command, folder)
    if result.returncode:
        raise JobError((result.stderr or result.stdout).strip()[-400:] or "the download failed")
    return result.stdout


def file_name(name):
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(str(name)).name).strip(".-")
    return name[:80] or "file"


# --- getting, one kind at a time ------------------------------------------

def get_python(job, name, folder):
    """Ready-made packages only, so nothing in them runs. Pure Python ones if there are any."""
    pure = ["--platform", "any", "--implementation", "py", "--abi", "none"]
    try:
        run([*PIP, *pure, "--dest", ".", "--", name], folder)
    except JobError:  # something it needs only comes compiled: that will be held back
        clear(folder)
        run([*PIP, "--dest", ".", "--", name], folder)
    return sorted(folder.glob("*.whl"))


def manifest(archive):
    with tarfile.open(archive) as tar:
        for member in tar:
            if member.isfile() and re.fullmatch(r"[^/]+/package\.json", member.name):
                return json.load(tar.extractfile(member))
    raise JobError(f"{archive.name} has no package.json")


def get_npm(job, name, folder):
    """The package and everything it depends on, noting who asked for whom."""
    wanted, seen, tree = [(name, "")], set(), []
    while wanted:
        spec, parent = wanted.pop(0)
        if (spec, parent) in seen:
            continue
        seen.add((spec, parent))
        if len(tree) >= MOST_PACKAGES:
            raise JobError("it pulls in too many other packages")
        archive = folder / run([*NPM, "--", spec], folder).strip().splitlines()[-1]
        data = manifest(archive)
        package = str(data.get("name", ""))
        if not re.fullmatch(NPM_NAME, package):
            raise JobError("a package has a name that cannot be used")
        if any(entry["file"] == archive.name for entry in tree):
            continue  # already here, and so are its own needs
        tree.append({"file": archive.name, "name": package, "parent": parent})
        for dependency, wish in (data.get("dependencies") or {}).items():
            if not (re.fullmatch(NPM_NAME, dependency) and re.fullmatch(RANGE, str(wish))):
                raise JobError(f"{package} depends on something from outside the registry")
            wanted.append((f"{dependency}@{wish}", package))
    (folder / "tree.json").write_text(json.dumps(tree))
    return [folder / entry["file"] for entry in tree]


def get_code(job, wanted, folder):
    found = job.think("planner", f"A worker asks for: {wanted}", FOUND_CODE, "find-code")
    if not found["found"] or not found["content"].strip():
        raise JobError("nothing suitable was found")
    path = folder / file_name(found["name"])
    path.write_text(found["content"])
    return [path]


def get_file(job, wanted, folder):
    found = job.think("planner", f"A worker asks for: {wanted}", FOUND_FILE, "find-file")
    address = found["url"].strip()
    if not found["found"] or not re.fullmatch(r"https://[^\s@]{4,500}", address):
        raise JobError("nothing suitable was found")
    path = folder / file_name(found["name"])
    run(["curl", "-sSfL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "120",
         "--max-filesize", "20000000", "-o", path.name, "--", address], folder)
    return [path]


# --- putting it where workers can read it ---------------------------------

def write(base, name, data):
    path = base / name
    if not path.resolve().is_relative_to(base.resolve()):
        raise JobError(f"{name} would land outside its folder")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def put_python(holding, delivery):
    for wheel in sorted(holding.glob("*.whl")):
        for name, data in members(wheel):
            moved = re.sub(r"^[^/]+\.data/(purelib|platlib)/", "", name)
            if data is not None and not re.match(r"[^/]+\.data/", moved):
                write(delivery / "python", moved, data)


def put_npm(holding, delivery):
    modules = delivery / "node_modules"
    placed = {}  # package -> its folder
    for entry in json.loads((holding / "tree.json").read_text()):
        folder = modules / entry["name"]
        other = folder / "package.json"
        if other.exists() and entry["parent"] in placed:
            old = json.loads(other.read_text()).get("version")
            if old != manifest(holding / entry["file"]).get("version"):
                folder = placed[entry["parent"]] / "node_modules" / entry["name"]
        placed[entry["name"]] = folder
        for name, data in members(holding / entry["file"]):
            if data is not None and "/" in name:
                write(folder, name.split("/", 1)[1], data)


def put_files(kind):
    def put(holding, delivery):
        for path in holding.iterdir():
            write(delivery / kind, path.name, path.read_bytes())
    return put


Kind = namedtuple("Kind", "get put ready")  # ready: what the worker is told
KINDS = {
    "python": Kind(get_python, put_python, "installed: import it as usual"),
    "npm": Kind(get_npm, put_npm, "installed in node_modules"),
    "code": Kind(get_code, put_files("code"), "in {delivery}/code"),
    "file": Kind(get_file, put_files("files"), "in {delivery}/files"),
}


# --- reading it -----------------------------------------------------------

def members(path):
    """(name, bytes) of everything in a download. No bytes: it is a link."""
    total = 0
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                total += info.file_size
                if total > MOST_BYTES:
                    raise JobError(f"{path.name} is too large to unpack")
                if not info.is_dir():
                    yield info.filename, archive.read(info)
    elif path.suffix == ".tgz":
        with tarfile.open(path) as archive:
            for member in archive:
                total += member.size
                if total > MOST_BYTES:
                    raise JobError(f"{path.name} is too large to unpack")
                if member.isfile():
                    yield member.name, archive.extractfile(member).read()
                elif not member.isdir():
                    yield member.name, None
    else:
        yield path.name, path.read_bytes()


def as_text(name, data):
    """The code as text, "" for pictures, sound and fonts, None if nobody can read it."""
    if data is None:
        return None
    suffix = Path(name).suffix.lower()
    if suffix in MEDIA and data.startswith(tuple(MEDIA[suffix])):
        return ""
    if suffix in COMPILED or b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def pieces(files):
    """All the readable code, cut into pieces; and the names of what cannot be read."""
    result, current, unreadable = [], "", []
    for path in files:
        for name, data in members(path):
            if name.endswith(".dist-info/RECORD"):  # a list of checksums
                continue
            text = as_text(name, data)
            if text is None:
                unreadable.append(name)
                continue
            for start in range(0, len(text), PIECE):
                block = f"=== {path.name}: {name}\n{text[start:start + PIECE]}\n"
                if current and len(current) + len(block) > PIECE:
                    result.append(current)
                    current = ""
                current += block
    return result + ([current] if current else []), unreadable


def wrapped(name, piece):
    tag = f"code-{uuid.uuid4().hex[:8]}"  # so the code cannot pretend to end early
    return f"It is called: {name}\n<{tag}>\n{piece}\n</{tag}>"


# --- the gate -------------------------------------------------------------

def check(job, name, piece):
    """Both checkers must call it safe. Otherwise what the first doubter said."""
    for role in ("checker", "second_checker"):  # no point asking the second after a doubt
        answer = job.think(role, wrapped(name, piece), LABEL, web=False)
        if answer["label"] != "safe":
            return f"A checker called it {answer['label']}: {strip_code(answer['reason'], 500)}"
    return None


def judge(job, name, piece, doubt):
    """The two heads think it over. (True, ...) only if both allow it."""
    said = {}
    for _ in range(job.settings["discuss_rounds"]):
        for head, other in (("planner", "communicator"), ("communicator", "planner")):
            view = (f"\nThe other reasoner said {'yes' if said[other]['allow'] else 'no'}: "
                    f"{said[other]['reason']}" if other in said else "")
            said[head] = job.think(head, f"{doubt}{view}\n\n{wrapped(name, piece)}",
                                   RULING, "judge", web=False)
            said[head]["reason"] = strip_code(said[head]["reason"], 300)
            job.say(head, f"On {name}: {'allow' if said[head]['allow'] else 'keep out'}. "
                          f"{said[head]['reason']}")
        if said["planner"]["allow"] == said["communicator"]["allow"]:
            break
    against = [s["reason"] for s in said.values() if not s["allow"]]
    return not against, " / ".join(against)


def bring(job, kind, name, holding):
    """Download, then read all of it. Returns ("ready" or "held", why)."""
    files = KINDS[kind].get(job, name, holding)
    if not files:
        raise JobError("nothing was found")
    code, unreadable = pieces(files)
    for piece in code:
        job.check_allowance()
        mark = hashlib.sha256(piece.encode()).hexdigest()
        if job.has_passed(mark):  # read and passed before: do not pay for it again
            continue
        doubt = check(job, name, piece)
        if doubt:
            allowed, why = judge(job, name, piece, doubt)
            if not allowed:
                return "held", f"{doubt} The reasoners would not both allow it: {why}"
        job.remember_passed(mark)
    if unreadable:
        return "held", (f"{len(unreadable)} of its files are compiled and nobody can read them "
                        f"(such as {', '.join(unreadable[:3])}); the readable code passed")
    return "ready", f"{len(code)} piece(s) of code passed"


def clear(folder):
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
