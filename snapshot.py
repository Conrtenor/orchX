"""Layer 2 sets up git and commits what is uncommitted, so that a job can start.

The planner writes the message and names what should stay out. It sees file names only;
orchX runs git itself. Files that usually hold secrets stay out whatever the planner says.
Nothing is ever pushed.
"""

import re
import subprocess
from pathlib import Path

from agents import JobError, shape

NOTE = shape(message={"type": "string"},
             leave_out={"type": "array", "items": {"type": "string"}})
MOST_FILES, MOST_BYTES = 5000, 200_000_000  # more than this is not a project to commit blind
# Never committed by orchX. Written to .git/info/exclude, so your files are not changed.
SECRETS = (".env", ".env.*", "!.env.example", "!.env.sample", "*.pem", "*.key", "*.p12",
           "*.pfx", "*.keystore", "id_rsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc",
           "credentials*.json", "service-account*.json", "*.secret", ".aws/", ".ssh/")
JUNK = (".DS_Store", "__pycache__/", "*.pyc", "node_modules/", ".venv/", "venv/")


def git(folder, *arguments):
    """git with hooks off, as in jobs; returns (worked, what it printed)."""
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-C", str(folder), *arguments], capture_output=True, text=True, errors="replace")
    return not result.returncode, result.stdout if not result.returncode else result.stderr


def must(folder, *arguments):
    worked, output = git(folder, *arguments)
    if not worked:
        raise JobError(f"git {arguments[0]}: {output.strip()}")
    return output


def pending(folder):
    """[(is it new to git, path)] for everything not committed."""
    entries = must(folder, "status", "--porcelain", "-z", "--untracked-files=all",
                   "--no-renames").split("\0")
    return [(entry.startswith("??"), entry[3:]) for entry in entries if entry]


def check_folder(folder):
    """Committing all of a home folder, or of Downloads, is never what was meant."""
    home = Path.home().resolve()
    if home.is_relative_to(folder) or folder in (home / "Desktop", home / "Documents",
                                                 home / "Downloads"):
        raise JobError(f"orchX will not commit all of {folder}: run it inside a project folder")


def leave_out(folder, patterns):
    """Keep paths out of git without touching the project's own files."""
    path = Path(folder) / must(folder, "rev-parse", "--git-path", "info/exclude").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    present = path.read_text().splitlines() if path.exists() else []
    new = [p for p in patterns if p not in present]
    if new:
        path.write_text("\n".join(present + new) + "\n")


def literal(path):
    """A .git/info/exclude line that means this one path."""
    return "/" + re.sub(r"([*?\[\]\\])", r"\\\1", path)


def prepare(folder, ask):
    """Make folder a git repository with everything committed.

    ask(prompt, form) is the planner. Returns what was done in words, or "".
    """
    folder = Path(folder).resolve()
    repository = git(folder, "rev-parse", "--git-dir")[0]
    started = repository and git(folder, "rev-parse", "--verify", "-q", "HEAD")[0]
    if started and not pending(folder):
        return ""
    check_folder(folder)
    if repository:
        for mark in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                     "rebase-apply"):
            if (folder / must(folder, "rev-parse", "--git-path", mark).strip()).exists():
                raise JobError("a merge or rebase is half done here: finish it first")
    else:
        inside = [p.parent.name for p in [*folder.glob("*/.git"), *folder.glob("*/*/.git")]]
        if inside:
            raise JobError(f"this folder holds other repositories ({', '.join(inside[:5])}): "
                           "run orchX inside one project")
        must(folder, "init", "-q")
    environments = [literal(f"{p.parent.relative_to(folder)}/")
                    for p in folder.glob("*/pyvenv.cfg")]
    leave_out(folder, [*JUNK, *environments])
    before = pending(folder)
    leave_out(folder, SECRETS)
    files = pending(folder)
    secrets = [p for _, p in before if p not in {q for _, q in files}]
    # A repository inside this one would be committed as an empty stand-in.
    leave_out(folder, [literal(p) for new, p in files if new and p.endswith("/")])
    files = [(new, p) for new, p in files if not p.endswith("/")]
    size = sum((folder / p).lstat().st_size for _, p in files
               if (folder / p).is_symlink() or (folder / p).is_file())
    if len(files) > MOST_FILES or size > MOST_BYTES:
        raise JobError(f"{len(files):,} files ({size // 1_000_000:,} MB) are not committed: "
                       "add a .gitignore for what does not belong, or commit them yourself")
    if started and not files:
        return ""
    message, left = "Start" if not started else "Save work", []
    if files:
        names = "\n".join(f"{'new ' if new else 'changed '}{p}" for new, p in files[:400])
        more = f"\n[{len(files) - 400} more not shown]" if len(files) > 400 else ""
        answer = ask("Before work starts, the project must be committed. These files are not "
                     f"committed yet (names only):\n{names}{more}\n\nWrite a short commit "
                     "message. In 'leave_out' list, exactly as written, any new file that does "
                     "not belong in git: secrets, personal data, build output, large "
                     "downloads. Usually that is none.", NOTE)
        message = str(answer["message"]).strip()[:200] or message
        new_files = {p for new, p in files if new}
        left = [p for p in answer["leave_out"] if p in new_files]
        leave_out(folder, [literal(p) for p in left])
    left = secrets + left
    must(folder, "add", "-A")
    count = len(must(folder, "diff", "--cached", "--name-only", "-z").split("\0")) - 1
    identity = []
    for key, fallback in (("user.name", "orchX"), ("user.email", "orchx@localhost")):
        if not git(folder, "config", key)[0]:
            identity += ["-c", f"{key}={fallback}"]
    if count or not started:
        must(folder, *identity, "commit", "-q", "--allow-empty", "-m", message)
    else:
        return ""
    done = "set up git here and " if not repository else ""
    kept_out = f" Left out of git: {', '.join(left[:10])}." if left else ""
    return f"{done}committed {count} file(s) as \"{message}\".{kept_out}"
