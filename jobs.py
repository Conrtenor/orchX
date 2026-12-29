"""A job: the planner and the communicator agree on a plan, workers carry it out in
their own git worktrees, a reviewer reads the result, and the pair report back in
plain words. Workers have no internet; what they ask for comes through supply.py.
Every phase is saved, so a paused job carries on where it was.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import installed
import orders
import projectmap
import skills
import snapshot
import supply
from agents import JobError, Paused, Stopped, Watch, provider, shape, strip_code


TEXT, YES = {"type": "string"}, {"type": "boolean"}
TASKS = {"type": "array", "items": shape(
    id=TEXT, kind={"type": "string", "enum": ["read", "code"]}, brief=TEXT,
    files={"type": "array", "items": TEXT}, skills={"type": "array", "items": TEXT})}
PLAN = shape(reasoning=TEXT, tasks=TASKS)
VERDICT = shape(agree=YES, reasoning=TEXT)
CHECK = shape(stop=YES, reason=TEXT)
REVIEW = shape(ok=YES, findings=TEXT)
DECISION = shape(done=YES, reasoning=TEXT, tasks=TASKS)
REPORT = shape(report=TEXT)
WORK = shape(report=TEXT, map=projectmap.LINES, needs={"type": "array", "items": shape(
    kind={"type": "string", "enum": list(supply.KINDS)}, name=TEXT)})

# What a worker is told about the network, by the worker_network setting.
REACH = {0: "There is no internet here: ask for what you lack in 'needs'.",
         1: "You have internet, but no server on this machine can be started or reached: a "
            "command that tries is cut off. Say in your report which tests that stopped."}


# --- git and paths ---------------------------------------------------------

def git(folder, *arguments):
    """git with hooks off: what agents wrote must never run outside their sandbox."""
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-C", str(folder), *arguments], capture_output=True, text=True, errors="replace")
    if result.returncode:
        raise JobError(f"git {arguments[0]}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def owned_paths(root, files):
    """Check the paths a task asks to own. Folders end with "/"."""
    paths = []
    for name in files or []:
        clean = os.path.normpath(str(name).strip())
        parts = Path(clean).parts
        if (not str(name).strip() or os.path.isabs(clean) or clean == "."
                or ".." in parts or parts[0].lower() == ".git"):
            raise JobError(f"'{name}' is not a path inside the project. Give paths from its "
                           'top folder, such as "app.py" or "src/"; to own files there, name them')
        if str(name).strip().endswith("/") or (Path(root) / clean).is_dir():
            clean += "/"
        paths.append(clean)
    return paths


def covers(owned, path):
    return any(path == item or (item.endswith("/") and path.startswith(item))
               for item in owned)


def overlap(first, second):
    for a in first:
        for b in second:
            x, y = a.rstrip("/").lower(), b.rstrip("/").lower()
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False


def check_tasks(root, tasks):
    if not isinstance(tasks, list) or not tasks:
        raise JobError("give at least one task")
    checked = []
    for number, task in enumerate(tasks, 1):
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", str(task.get("id", "")))[:30].strip("-")
        name = name or f"task{number}"
        kind, brief = task.get("kind"), str(task.get("brief", "")).strip()
        if kind not in ("read", "code") or not brief:
            raise JobError(f"{name}: needs a kind (read or code) and a brief")
        files = owned_paths(root, task.get("files")) if kind == "code" else []
        if kind == "code" and not files:
            raise JobError(f"{name}: a code task must list the files it owns")
        for other in checked:
            if other["id"].lower() == name.lower():
                raise JobError(f"two tasks are called '{name}'")
            if overlap(files, other["files"]):
                raise JobError(f"{name} and {other['id']} own overlapping files")
        checked.append({"id": name, "kind": kind, "brief": brief, "files": files,
                        "skills": list(task.get("skills") or []), "status": "pending",
                        "report": ""})
    return checked


def commit_owned(worktree, base, files, message, ours=()):
    """Commit a task's work if it stayed inside its own files. True if it changed any.

    Folders named in ours were put there by orchX and are left out.
    """
    git(worktree, "add", "-A", "--", ".")
    if ours:  # not an exclude pathspec: git add fails on one that names an ignored folder
        git(worktree, "reset", "-q", base, "--", *ours)
    changed = [p for p in git(worktree, "diff", "--cached", "--name-only", "--no-renames",
                              "-z", base).split("\0") if p]
    junk = [p for p in changed if "__pycache__/" in p or p.endswith(".pyc")]
    kept = [p for p in changed if p not in junk]
    outside = [p for p in kept if not covers(files, p)]
    if outside:
        raise JobError("changed files it does not own: " + ", ".join(outside[:10]))
    links = [p for p in kept if (Path(worktree) / p).is_symlink()]
    if links:
        raise JobError("made shortcuts (symlinks), which are not accepted: " + ", ".join(links))
    if junk:
        git(worktree, "reset", "-q", base, "--", *junk)
    if not kept:
        return False
    git(worktree, "-c", "user.name=orchX", "-c", "user.email=orchx@localhost",
        "commit", "-q", "-m", message)
    return True


# --- a job -----------------------------------------------------------------

class Job:
    def __init__(self, home, state, settings, make_agents):
        self.folder = Path(home) / "jobs" / state["id"]
        self.home = Path(home)  # this project's folder in ~/.orchx, beside the skill shelf
        self.shelf = self.home.parent / "skills"
        state.setdefault("map", {})  # lines about changes that are not merged yet
        self.state, self.settings, self.make_agents = state, settings, make_agents
        self.lock = threading.RLock()
        self.repository = threading.Lock()  # git locks the repository while it changes
        self.supplying = threading.Lock()  # one delivery at a time
        self.lending = threading.Lock()  # read tasks share a folder
        state.setdefault("items", {})
        self.settled = threading.Event()  # set when nothing is running
        self.settled.set()
        self.thread = None
        self.agents = self.new_agents()

    def use(self, settings):
        if settings != self.settings:
            self.settings = settings
            self.agents = self.new_agents()

    def new_agents(self):
        return self.make_agents(self.settings, self.folder / "office", self.state["usage"])

    @classmethod
    def new(cls, home, project, order, settings, make_agents):
        project = Path(project)
        name = f"{time.strftime('%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        folder = Path(home) / "jobs" / name
        folder.mkdir(parents=True)
        state = {"id": name, "project": str(project), "base": "", "order": order,
                 "prepared": "", "status": "new", "reason": "", "phase": "plan", "round": 1, "exchanges": 0,
                 "bad_plans": 0, "decided": False, "tasks": [], "talk": [], "review": "",
                 "report": "", "allowance": settings["job_token_limit"], "usage": {},
                 "items": {},
                 "log": []}
        job = cls(home, state, settings, make_agents)
        try:
            job.prepare()
            state["base"] = git(project, "rev-parse", "HEAD").strip()
            git(project, "worktree", "add", "-q", "-b", job.branch, str(folder / "all"),
                state["base"])
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        job.save()
        return job

    def prepare(self):
        """The pair sets up git and commits what is uncommitted."""
        done = snapshot.prepare(self.project, lambda prompt, form: self.agents.think(
            "planner", orders.text("planner", self.settings, "commit"), prompt, form))
        if done:
            done = strip_code(f"The pair {done}", 600)
            with self.lock:
                self.state["prepared"] = f"{self.state.get('prepared', '')} {done}".strip()
            self.log(done)

    @classmethod
    def load(cls, home, name, settings, make_agents):
        if not re.fullmatch(r"[0-9a-f-]+", str(name)):
            raise JobError("that is not a job name")
        try:
            state = json.loads((Path(home) / "jobs" / name / "job.json").read_text())
        except (OSError, ValueError):
            raise JobError(f"no job called {name}") from None
        if state["status"] == "running":  # orchX was closed in the middle of it
            state.update(status="paused", reason="orchX closed while it was running")
        return cls(home, state, settings, make_agents)

    @property
    def id(self):
        return self.state["id"]

    @property
    def project(self):
        return Path(self.state["project"])

    @property
    def branch(self):
        return f"orchx/{self.id}"

    def history(self):
        """Where the project's git data is, which workers may read but not change."""
        found = git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return Path(found.strip())

    # --- records

    def save(self):
        with self.lock:
            if not self.folder.is_dir():  # discarded
                return
            temporary = self.folder / "job.tmp"
            # usage gains keys from other threads, so write a copy of it
            snapshot = {**self.state, "usage": self.state["usage"].copy()}
            temporary.write_text(json.dumps(snapshot, indent=1))
            temporary.replace(self.folder / "job.json")

    def log(self, message):
        with self.lock:
            line = f"{time.strftime('%H:%M:%S')} {message}"
            self.state["log"] = (self.state["log"] + [line])[-200:]
            self.save()

    def say(self, who, text):
        with self.lock:
            self.state["talk"].append(f"{who}: {strip_code(text)}")
            self.save()

    def talk(self):
        return "\n".join(self.state["talk"])[-12000:] or "(nothing yet)"

    def brief(self):
        return (f"Order from the orchestrator:\n{self.state['order']}\n\n"
                f"Discussion so far:\n{self.talk()}\n")

    def reports(self):
        return "\n".join(f"- {t['id']} ({t['kind']}, {t['status']}): {t['report']}"
                         for t in self.state["tasks"]) or "(none)"

    # --- running

    def check_allowance(self):
        limit = self.state["allowance"]
        if limit and self.agents.spent() >= limit:
            raise Paused(f"the job reached its token limit ({limit:,} new and output tokens)")

    def think(self, role, prompt, schema, duty=None, web=True):
        """A layer 2 agent. Whoever reads code from outside is given web=False."""
        self.check_allowance()
        return self.agents.think(role, orders.text(role, self.settings, duty), prompt, schema,
                                 web=web)

    # --- what workers ask for

    @property
    def delivery(self):
        return self.folder / "delivery"

    def passed_file(self):
        return self.folder.parents[2] / "passed.txt"  # shared by every project and job

    def has_passed(self, mark):
        path = self.passed_file()
        return path.exists() and mark in path.read_text().split()

    def remember_passed(self, mark):
        with self.passed_file().open("a") as file:
            file.write(mark + "\n")

    def need(self, kind, name):
        """Answer one request from a worker, in a line the worker can act on."""
        try:
            name = supply.request(kind, name)
        except JobError as problem:
            return f"Refused: {problem}"
        key = f"{kind}: {name}"
        with self.supplying:
            item = self.state["items"].get(key)
            if not item:
                self.log(f"fetching {key}")
                holding = self.folder / "holding" / str(len(self.state["items"]) + 1)
                supply.clear(holding)
                try:
                    status, note = supply.bring(self, kind, name, holding)
                    if status == "ready":
                        supply.KINDS[kind].put(holding, self.delivery)
                except (Paused, Stopped):
                    raise
                except Exception as problem:  # a bad download must not end the job
                    status, note = "unavailable", str(problem)
                with self.lock:
                    item = {"kind": kind, "status": status, "note": strip_code(note, 900),
                            "holding": str(holding)}
                    self.state["items"] = {**self.state["items"], key: item}
                self.log(f"{key}: {status}")
        if item["status"] == "ready":
            return f"{key} is " + supply.KINDS[kind].ready.format(delivery=self.delivery)
        return f"{key} is not available ({item['note']}). Do what you can without it."

    def brought(self):
        """What is already there, so no worker has to ask for it twice."""
        lines = [f"- {key} is " + supply.KINDS[i["kind"]].ready.format(delivery=self.delivery)
                 for key, i in self.state["items"].items() if i["status"] == "ready"]
        return "Already brought in:\n" + "\n".join(lines) + "\n" if lines else ""

    def ledger(self):
        """What the job asked for and got, so nobody has to go looking for proof."""
        lines = [f"- {key}: {item['status']}" for key, item in self.state["items"].items()]
        return "\nAsked for by workers:\n" + "\n".join(lines) + "\n" if lines else ""

    def allow(self, key):
        """The user lets in something that was held back."""
        item = self.state["items"].get(key)
        if not item or item["status"] != "held":
            held = [k for k, i in self.state["items"].items() if i["status"] == "held"]
            raise JobError(f"nothing held is called '{key}' (held: {', '.join(held) or 'none'})")
        supply.KINDS[item["kind"]].put(Path(item["holding"]), self.delivery)
        item.update(status="ready", note="allowed by the user")
        self.save()

    def ignored(self):
        """What git ignores in the project: where installed libraries are."""
        return git(self.project, "ls-files", "-z", "--others", "--ignored",
                   "--exclude-standard", "--directory").split("\0")

    def lend(self, folder, role):
        """Give a copy of the project what is installed in the project."""
        # Every model the role mixes must be held by the sandbox for the shortcut.
        sandboxed = all(provider(model.strip()) == "codex"
                        for model in self.settings[role]["model"].split(","))
        with self.lending:
            loan = installed.lend(self.project, folder, self.ignored(), sandboxed)
        for problem in loan.problems:
            self.log(f"could not copy all of {problem}")
        return loan

    def workshop(self, loan):
        """What a worker is given besides its own folder."""
        self.delivery.mkdir(exist_ok=True)
        imports = [*loan.pythonpath, self.delivery / "python"]
        return {"reads": [self.history(), self.delivery, *loan.reads],
                "extra": {**loan.extra, "PYTHONPATH": os.pathsep.join(map(str, imports)),
                          "NODE_PATH": str(self.delivery / "node_modules")}}

    def tracked(self, folder):
        return [path for path in git(folder, "ls-files", "-z").split("\0") if path]

    def where(self, folder):
        """The map as an agent working in this folder is shown it."""
        lines = {**projectmap.load(self.home)["lines"], **self.state["map"]}
        return projectmap.render(lines, self.tracked(folder))

    def map_project(self):
        """Before planning, have a worker describe files that have no line in the map yet."""
        folder, kept = self.folder / "all", projectmap.load(self.home)
        files = self.tracked(folder)
        missing = [f for f in projectmap.unmapped(kept["lines"], files)
                   if f not in set(kept["asked"])]  # never pay twice for the same file
        if len(missing) <= projectmap.UNMAPPED:
            return
        self.check_allowance()
        self.log(f"mapping {len(missing)} files")
        asked = missing[:projectmap.ASKED]
        try:
            answer = self.agents.work(
                "worker", orders.text("mapper", self.settings),
                "Files that have no line yet:\n" + "\n".join(asked), folder, write=False,
                schema=projectmap.MAP, watch=Watch(label="map"))
        except (Paused, Stopped):
            raise
        except JobError as error:  # the job can do without
            self.log(f"could not map the project: {error}")
            return
        self.note(projectmap.entries(answer["map"]), files, asked)

    def note(self, lines, files, asked=()):
        """Keep lines about files that are in the project."""
        with self.lock:
            kept = projectmap.load(self.home)["lines"]
            projectmap.save(self.home, {**kept, **lines}, files, asked)

    def offered(self):
        """The skills on the shelf, as the planner is told of them."""
        found = skills.shelf(self.shelf) if self.settings["skills_per_task"] else {}
        if not found:
            return ""
        return ("\n\nSkills you may put in a task:\n"
                + "\n".join(f"- {name}: {what}" for name, (_, what) in found.items()))

    def stock(self, folder):
        modules = self.delivery / "node_modules"
        if modules.is_dir():
            installed.merge_into(modules, folder / "node_modules")

    def start(self):
        with self.lock:
            self.state.update(status="running", reason="")
            self.settled.clear()
            self.save()
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def finish(self, status, reason):
        with self.lock:
            self.state.update(status=status, reason=reason)
            self.log(f"{status}: {reason}" if reason else status)

    def run(self):
        try:
            while self.state["status"] == "running":
                if self.agents.cancelled.is_set():
                    raise Stopped("stopped")
                getattr(self, "phase_" + self.state["phase"])()
                self.save()
        except Paused as why:
            token_limit = "token limit" in str(why)
            keep = token_limit or self.settings["pause_on_usage_limit"]
            self.finish("paused" if keep else "failed", str(why))
        except Stopped:
            self.finish("stopped", "stopped on request")
        except Exception as error:  # a job must never die silently
            self.finish("failed", f"{type(error).__name__}: {error}")
        finally:
            self.settled.set()

    def phase_plan(self):
        state = self.state
        if state["round"] == 1 and not state["exchanges"]:
            self.map_project()
        listing = self.where(self.folder / "all")
        libraries = sum(installed.found(self.project, self.ignored()), [])
        if libraries:
            listing += ("\n\nLibraries installed in the project, which workers can use: "
                        + ", ".join(libraries))
        proposal = self.think(
            "planner", self.brief() + "\nThe map of the project, then files not yet described:\n"
            + listing + self.offered() + "\n\nGive your plan for this round.", PLAN)
        lines = "\n".join(
            f"- {t.get('id')} ({t.get('kind')}): {t.get('brief')} "
            f"[{', '.join(t.get('files') or [])}]"
            + (f" skills: {', '.join(t['skills'])}" if t.get("skills") else "")
            for t in proposal["tasks"])
        self.say("planner", f"{proposal['reasoning']}\n{lines}")
        tasks = self.usable(proposal["tasks"])
        if tasks is None:
            return
        if not state["decided"]:  # the orchestrator has not already settled it
            verdict = self.think("communicator", self.brief() + "\nDoes the planner's latest "
                                 "plan do what the orchestrator asked? Agree, or say exactly "
                                 "what is off.", VERDICT)
            self.say("communicator", ("Agreed. " if verdict["agree"] else "Not agreed. ")
                     + verdict["reasoning"])
            if not verdict["agree"]:
                state["exchanges"] += 1
                if state["exchanges"] >= self.settings["discuss_rounds"]:
                    state.update(status="needs_decision",
                                 reason="the planner and the communicator disagree")
                return
        state.update(tasks=tasks, phase="work", exchanges=0, bad_plans=0, decided=False)

    def usable(self, tasks):
        """The planner's tasks if they can be run; otherwise tell it why, and None."""
        try:
            checked = check_tasks(self.folder / "all", tasks)
            found = skills.shelf(self.shelf)
            for task in checked:  # only what is on the shelf, and no more than allowed
                task["skills"] = [n for n in dict.fromkeys(task["skills"])
                                  if n in found][:self.settings["skills_per_task"]]
            return checked
        except JobError as problem:
            self.state["bad_plans"] += 1
            if self.state["bad_plans"] > 2:
                raise JobError(f"the planner kept giving unusable plans: {problem}") from None
            self.say("orchx", f"That plan cannot be used: {problem}")
            return None

    def phase_work(self):
        pending = [t for t in self.state["tasks"] if t["status"] == "pending"]
        with ThreadPoolExecutor(max(1, len(pending))) as pool:  # as many as the pair asked for
            for kind in ("read", "code"):  # readers first: they inform nobody's edits yet
                list(pool.map(self.run_task, [t for t in pending if t["kind"] == kind]))
        self.state["phase"] = "review"

    def add_worktree(self, folder, *arguments):
        with self.repository:
            self.remove_worktree(folder)
            git(self.project, "worktree", "add", "-q", *arguments)

    def remove_worktree(self, folder):
        if folder.exists():
            git(self.project, "worktree", "remove", "--force", str(folder))

    def run_task(self, task):
        code = task["kind"] == "code"
        name = f"{self.branch}-{self.state['round']}-{task['id']}"
        folder = self.folder / (f"task-{self.state['round']}-{task['id']}" if code else "all")
        watch = Watch(lambda watch: self.checkpoint(task, watch))
        watch.label = task["id"]
        report = ""
        try:
            self.check_allowance()
            ours, stocked = [], False
            if code:
                self.add_worktree(folder, "-B", name, str(folder), self.branch)
                base = git(folder, "rev-parse", "HEAD").strip()
                pointer = (folder / ".git").read_text()
                if not (folder / "node_modules").exists():  # not part of the project
                    ours, stocked = ["node_modules"], True
            loan = self.lend(folder, "worker")
            if code:  # lent things are never part of the task's work
                ours += [n for n in [*loan.modules, *loan.environments] if n not in ours]
            with self.lending:
                given, reads = skills.hand(task.get("skills", []), skills.shelf(self.shelf),
                                           self.folder / "skills")
            self.log(f"{task['id']}: started"
                     + (f" with {', '.join(task['skills'])}" if given else ""))
            notes, noted = "", {}
            for turn in range(orders.ASKS + 1):
                if stocked:
                    self.stock(folder)
                workshop = self.workshop(loan)
                workshop["reads"] += reads
                answer = self.agents.work(
                    "worker", orders.text("worker", self.settings),
                    self.task_prompt(task, loan, folder) + given + notes, folder, write=code,
                    watch=watch, schema=WORK, **workshop)
                report = answer["report"]
                noted.update(projectmap.entries(answer.get("map")))
                if turn == orders.ASKS or not answer["needs"]:
                    break
                lines = [self.need(n["kind"], n["name"]) for n in answer["needs"][:5]]
                notes += ("\nYou asked, and were started again with your changes kept:\n"
                          + "\n".join(lines) + "\n")
            task["status"] = "done"
            if code:
                if (folder / ".git").read_text() != pointer:
                    raise JobError("it changed git's own files")
                if commit_owned(folder, base, task["files"], f"orchx: {self.id}/{task['id']}",
                                ours):
                    with self.repository:
                        git(self.folder / "all", "-c", "user.name=orchX", "-c",
                            "user.email=orchx@localhost", "merge", "--no-ff", "--no-edit",
                            "-q", name)
                else:
                    task["status"] = "no changes"
            if code:  # about changes: kept for the map once they are merged
                with self.lock:
                    self.state["map"].update(noted)
            else:
                self.note(noted, self.tracked(folder))
        except (Paused, Stopped):
            raise
        except (JobError, OSError) as error:
            task["status"], report = "failed", f"{error}"
        finally:
            if code:
                with self.repository:
                    self.remove_worktree(folder)
        task["report"] = strip_code(report)
        self.log(f"{task['id']}: {task['status']}")

    def task_prompt(self, task, loan, folder):
        rules = ""
        for name in ("CLAUDE.md", ".claude/CLAUDE.md"):
            path = self.project / name
            if path.is_file():
                rules = f"\nProject instructions:\n{path.read_text(errors='replace')[:20000]}\n"
                break
        files = f"Your files: {', '.join(task['files'])}" if task["files"] else "Change nothing."
        return (f"Task: {task['brief']}\n{files}\n{self.reach()}\n{loan.note()}"
                f"{self.brought()}{rules}\nWhere things are:\n{self.where(folder)}\n")

    def reach(self):
        return REACH.get(self.settings["worker_network"], "")

    def checkpoint(self, task, watch):
        """Every few steps one of the pair looks at what a worker is doing, taking turns."""
        every = self.settings["check_every"]
        if not every or len(watch.lines) % every:
            return
        role = "communicator" if len(watch.lines) // every % 2 else "planner"

        def look():
            try:
                verdict = self.think(
                    role, self.brief() + f"\nA worker is on this task: {task['brief']}\n"
                    "What it has done so far:\n" + "\n".join(watch.lines[-40:]),
                    CHECK, "checkup", web=False)
            except JobError:
                return
            if verdict["stop"] and task["status"] == "pending":
                self.say(role, f"Stopped {task['id']}: {verdict['reason']}")
                watch.stop(strip_code(verdict["reason"], 300))

        threading.Thread(target=look, daemon=True).start()

    def diff(self, *options):
        return git(self.project, "diff", *options, self.state["base"], self.branch)

    def phase_review(self):
        state = self.state
        if all(t["kind"] == "read" for t in state["tasks"]) and not self.diff():
            state["phase"] = "report"
            return
        change = self.diff()
        if change:
            self.check_allowance()
            folder = self.folder / "review"
            self.add_worktree(folder, "--detach", str(folder), self.branch)
            try:
                vendored = (folder / "node_modules").exists()
                loan = self.lend(folder, "reviewer")
                if not vendored:
                    self.stock(folder)
                review = self.agents.work(
                    "reviewer", orders.text("reviewer", self.settings),
                    f"Order:\n{state['order']}\n\nWorker reports:\n{self.reports()}\n"
                    f"{self.ledger()}\n"
                    f"{self.reach()}\n{loan.note()}\nWhere things are:\n{self.where(folder)}\n"
                    f"<change>\n{change[:60000]}\n</change>",
                    folder, write=True, schema=REVIEW, **self.workshop(loan))
            finally:
                with self.repository:
                    self.remove_worktree(folder)
            state["review"] = strip_code(("Passed. " if review["ok"] else "Problems. ")
                                         + review["findings"])
        else:
            state["review"] = "No files were changed."
        decision = self.think("planner", self.brief() + f"\nWorker reports:\n{self.reports()}"
                              f"{self.ledger()}\n\nReview: {state['review']}\n\nIs the order done? If "
                              "something is wrong or missing, give the tasks that fix it "
                              "(done=false). If it is done, give no tasks." + self.offered(),
                              DECISION)
        self.say("planner", decision["reasoning"])
        if not decision["done"] and state["round"] < self.settings["max_rounds"]:
            tasks = self.usable(decision["tasks"])
            if tasks is None:
                state.update(phase="plan", round=state["round"] + 1)
            else:
                state.update(tasks=tasks, phase="work", round=state["round"] + 1)
            return
        if not decision["done"]:
            self.say("orchx", "Out of rounds with work still open.")
        state["phase"] = "report"

    def phase_report(self):
        report = self.think(
            "communicator", self.brief() + f"\nWorker reports:\n{self.reports()}{self.ledger()}"
            "\n\nReview: "
            f"{self.state['review']}\n\nWrite your report to the orchestrator, under 200 "
            "words: what changed, what was checked, anything still open, and any "
            "disagreement between the two of you.", REPORT)
        self.state.update(report=strip_code(report["report"], 2500), status="done")
        self.log("done")

    # --- what the orchestrator can do

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def tell(self, message):
        if self.thread and self.state["status"] != "running":
            self.thread.join(10)  # let the finished run end before starting another
        with self.lock:
            status = self.state["status"]
            self.say("orchestrator", message)
            if status == "needs_decision":
                self.state.update(decided=True, exchanges=0)
            elif status == "done":
                self.state.update(phase="plan", tasks=[], round=1, exchanges=0,
                                  decided=False, review="", report="")
            elif status == "running":
                return "Passed on. The pair sees it at their next step; workers do not."
            else:
                return f"Noted. The job is {status}: use resume_job to carry on."
        self.start()
        return "Passed on. The job is running again."

    def stop(self):
        self.agents.cancel()
        if not self.busy() and self.state["status"] not in ("done", "merged"):
            self.finish("stopped", "stopped on request")

    def resume(self):
        if self.state["status"] not in ("paused", "stopped", "failed") or self.busy():
            raise JobError(f"the job is {self.state['status']}; there is nothing to resume")
        self.agents = self.new_agents()
        limit = self.settings["job_token_limit"]
        if limit and self.agents.spent() >= self.state["allowance"]:
            self.state["allowance"] = self.agents.spent() + limit
        self.start()

    def changed_files(self):
        return self.diff("--name-only").splitlines()

    def merge(self):
        if self.state["status"] != "done":
            raise JobError(f"the job is {self.state['status']}; only a finished job merges")
        self.prepare()  # commit what you changed in the meantime
        try:
            git(self.project, "merge", "--no-ff", "--no-edit", "-q", self.branch)
        except JobError:
            subprocess.run(["git", "-C", str(self.project), "merge", "--abort"],
                           capture_output=True)
            raise
        self.note(self.state["map"], self.tracked(self.project))
        self.clean_up()
        self.finish("merged", "")

    def clean_up(self):
        """Remove the job's worktrees and branches."""
        for folder in self.folder.iterdir():
            if (folder / ".git").is_file():
                self.remove_worktree(folder)
        git(self.project, "worktree", "prune")
        for name in ("delivery", "holding"):  # downloads are not kept
            shutil.rmtree(self.folder / name, ignore_errors=True)
        for branch in git(self.project, "branch", "--format=%(refname:short)",
                          "--list", f"{self.branch}*").split():
            git(self.project, "branch", "-q", "-D", branch)

    def discard(self):
        if self.busy():
            raise JobError("stop the job before discarding it")
        self.clean_up()
        shutil.rmtree(self.folder)

    def summary(self, detail=False):
        """What the orchestrator is told: plain words and file names, never code."""
        state = self.state
        lines = [f"Job {self.id} ({self.project.name}): {state['status']}"
                 + (f" - {state['reason']}" if state["reason"] else "")]
        if state["status"] == "needs_decision":
            lines += ["Their discussion:", self.talk()[-4000:],
                      "Decide, and send your decision with tell_job."]
        elif state["status"] == "done":
            lines += [state["report"], "Files changed: "
                      + (", ".join(self.changed_files()) or "none"),
                      "Ask the user before merge_job."]
        else:
            lines += [f"round {state['round']}, {state['phase']}"]
            lines += [f"  {t['id']}: {t['status']}" for t in state["tasks"]]
            lines += state["log"][-8:]
        if state.get("prepared"):
            lines.append(f"{state['prepared']} Tell the user.")
        for key, item in state["items"].items():
            if item["status"] == "ready":
                lines.append(f"Brought in: {key}")
            elif item["status"] == "held":
                lines.append(f"Held back: {key}. {item['note']}\n  Only if the user says yes: "
                             "allow_item, then tell_job to carry on.")
            else:
                lines.append(f"Could not fetch: {key}. {item['note']}")
        if detail:
            lines += ["Discussion:", self.talk()[-6000:]]
        lines += ["Used:"] + [
            f"  {role}: {calls} calls, {new:,} new + {cached:,} cached tokens in, {out:,} out"
            for role, (calls, new, cached, out) in sorted(state["usage"].items())]
        return "\n".join(lines)
