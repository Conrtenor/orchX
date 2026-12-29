#!/usr/bin/env python3
"""orchX: you talk to Claude Code running Opus. It gives orders to a pair of agents,
who plan together and run workers. Each of them may be Claude or ChatGPT.

    orchX                   start in the current folder
    orchX plain             the same, on Claude Code's own screen
    orchX --also FOLDER     let it take a second project as well
    orchX settings          choose models, effort levels and limits
    orchX accounts          the sign-ins and API keys agents run on
    orchX accounts add [claude|chatgpt]      sign in one more subscription
    orchX accounts key claude|chatgpt        save an API key of yours
    orchX accounts forget claude|chatgpt     remove it again
    orchX diff [JOB]        read a job's changes yourself
    orchX map               what workers wrote down about where things are
    orchX skills            the skills the planner can hand to workers

Anything after "--" is passed on to Claude Code.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import accounts
import agents
import commands
import jobs
import orders
import panel
import projectmap
import screen
import session
import skills
import snapshot
from agents import JobError

ROOT = Path.home() / ".orchx"
SETTINGS_FILE = ROOT / "settings.json"
# Every role: what it is called, its default model and effort.
ROLES = {
    "orchestrator": ("Layer 1, orchestrator (you talk to it)", "claude-opus-5-6", "medium"),
    "communicator": ("Layer 2, communicator", "claude-sonnet-5-6", "medium"),
    "planner": ("Layer 2, planner", "gpt-6.2-sol", "medium"),
    "checker": ("Layer 2, code checker, first read", "gpt-6.1-terra", "medium"),
    "second_checker": ("Layer 2, code checker, second read", "claude-haiku-5-5", ""),
    "worker": ("Layer 3, workers", "gpt-6.2-sol", "low"),
    "reviewer": ("Layer 3, code reviewer", "gpt-6.2-sol", "low"),
}
# Every number: what it is called, its default and the smallest value allowed.
LIMITS = {
    "max_rounds": ("Most rounds of work and fixes", 3, 1),
    "discuss_rounds": ("Plan disagreements before Opus decides", 2, 1),
    "check_every": ("Worker steps between check-ups (0: none)", 12, 0),
    "worker_minutes": ("Minutes one agent may take", 20, 1),
    "worker_network": ("Workers reach (0 nothing, 1 internet, 2 and this Mac)", 0, 0),
    "skills_per_task": ("Most skills one worker is handed (0: none)", 2, 0),
    "job_token_limit": ("Pause a job after this many tokens (0: no limit)", 2_000_000, 0),
    "pause_on_usage_limit": ("Pause when a subscription runs out (1 yes, 0 fail)", 1, 0),
}
# Which of your sign-ins agents run on.
SIGN_INS = {"claude_sign_in": "claude", "chatgpt_sign_in": "chatgpt"}
USES = ("subscription", "key")
MIXABLE = ("worker", "reviewer")  # these may take several models in turn
CLAUDE_MODELS = ["claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6",
                 "claude-haiku-5-5"]
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


# --- settings --------------------------------------------------------------

def load_settings():
    settings = {role: {"model": model, "effort": effort}
                for role, (_, model, effort) in ROLES.items()}
    settings.update({key: default for key, (_, default, _) in LIMITS.items()})
    settings.update(dict.fromkeys(SIGN_INS, "subscription"))
    if not SETTINGS_FILE.exists():
        return settings
    try:
        for key, value in json.loads(SETTINGS_FILE.read_text()).items():
            if key in ROLES:
                settings[key].update(value)
            elif key in SIGN_INS and value in USES:
                settings[key] = value
            elif key in LIMITS and isinstance(value, int) and value >= LIMITS[key][2]:
                settings[key] = value
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise JobError(f"cannot read {SETTINGS_FILE}: {error}") from None
    return settings


def save_settings(settings):
    ROOT.mkdir(mode=0o700, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))


def available(role):
    """Models offered for a role, and the effort levels of each."""
    models = {model: CLAUDE_EFFORTS for model in CLAUDE_MODELS}
    if role == "orchestrator":  # it is Claude Code itself
        return models
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    try:
        cache = json.loads((home / "models_cache.json").read_text())
        models.update({m["slug"]: [e["effort"] for e in m["supported_reasoning_levels"]]
                       for m in cache["models"] if m.get("visibility") == "list"})
    except (OSError, ValueError, KeyError):
        pass
    return models


def pick(title, options, current):
    """Choose by number, type a name of your own, or press Enter to keep."""
    print(f"\n{title} (now: {current or 'model default'})")
    for number, option in enumerate(options, 1):
        print(f"  {number}. {option}")
    answer = input("Number or name, Enter to keep: ").strip()
    if not answer:
        return current
    if answer.isdigit() and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1]
    return answer


def settings_menu():
    settings = load_settings()
    keys = [*ROLES, *LIMITS, *SIGN_INS]
    while True:
        print(f"\norchX settings ({SETTINGS_FILE})")
        for number, key in enumerate(keys, 1):
            if key in ROLES:
                role = settings[key]
                print(f"  {number:2}. {ROLES[key][0]:50} {role['model']:20} "
                      f"{role['effort'] or 'model default'}")
            elif key in LIMITS:
                print(f"  {number:2}. {LIMITS[key][0]:50} {settings[key]:,}")
            else:
                label = accounts.PROVIDERS[SIGN_INS[key]][0]
                print(f"  {number:2}. {label + ' runs on':50} {settings[key]}")
        choice = input("Number to change, Enter to finish: ").strip()
        if not choice:
            return
        if not choice.isdigit() or not 1 <= int(choice) <= len(keys):
            continue
        key = keys[int(choice) - 1]
        if key in SIGN_INS:
            settings[key] = USES[1 - USES.index(settings[key])]  # the other one
        elif key in LIMITS:
            label, _, least = LIMITS[key]
            value = input(f"{label}: ").strip()
            if value.isdigit() and int(value) >= least:
                settings[key] = int(value)
        else:
            role, models = settings[key], available(key)
            model = pick("Model", list(models), role["model"])
            efforts = models.get(model, CLAUDE_EFFORTS)
            effort = pick("Effort", [*efforts, "default"], role["effort"])
            if effort != "default" and effort and effort not in efforts:
                print(f"'{effort}' is not an effort level; keeping the old one.")
                effort = role["effort"]
            settings[key] = {"model": model, "effort": "" if effort == "default" else effort}
        save_settings(settings)
        print("Saved. New jobs use it; the orchestrator from its next start.")


# --- projects --------------------------------------------------------------

def project_root(folder):
    result = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True)
    return Path(result.stdout.strip() if result.returncode == 0 else folder).resolve()


def state_folder(project):
    folder = ROOT / hashlib.sha256(str(project).encode()).hexdigest()[:12]
    folder.mkdir(parents=True, exist_ok=True)
    ROOT.chmod(0o700)
    return folder


def job_folders(project):
    """This project's jobs, oldest first."""
    return sorted(path.parent for path in (state_folder(project) / "jobs").glob("*/job.json"))


# --- the tool server the orchestrator uses ---------------------------------

def tool(name, description, required=(), **properties):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required)}}


JOB = {"type": "string", "description": "the job id start_job returned"}
TEXT = {"type": "string"}
TOOLS = [
    tool("start_job", "Give the pair a new order. Returns at once.", ["order"],
         order=TEXT, project={"type": "string", "description": "project name; default: first"}),
    tool("wait_job", "Wait until a job is finished, needs a decision or pauses.", ["job"],
         job=JOB, minutes={"type": "integer", "description": "longest wait, default 60"}),
    tool("job_status", "How a job stands, with the pair's discussion.", ["job"], job=JOB),
    tool("list_jobs", "Every job of this session's projects."),
    tool("tell_job", "Send the pair your decision, a new direction or a change.",
         ["job", "message"], job=JOB, message=TEXT),
    tool("stop_job", "Stop a running job.", ["job"], job=JOB),
    tool("resume_job", "Carry on a paused or stopped job.", ["job"], job=JOB),
    tool("merge_job", "Merge a finished job into the project. Ask the user first.",
         ["job"], job=JOB),
    tool("commit", "Have the pair set up git if needed and commit what is uncommitted.",
         project={"type": "string", "description": "project name; default: first"}),
    tool("allow_item", "Let in something that was held back. Ask the user first.",
         ["job", "item"], job=JOB,
         item={"type": "string", "description": "as job_status names it, like 'python: name'"}),
    tool("discard_job", "Delete a job and its unmerged work.", ["job"], job=JOB),
]


class Server:
    """The orchestrator's tools: jobs on your projects."""

    name, tools = "orchx", TOOLS

    def __init__(self, projects, make_agents=agents.Agents):
        self.projects = {}
        for path in map(Path, projects):
            name = path.name if path.name not in self.projects else str(path)
            self.projects[name] = path
        self.jobs, self.make_agents = {}, make_agents
        self.lock = threading.Lock()  # one change to the jobs at a time

    def project(self, name):
        if not name:
            return next(iter(self.projects.values()))
        if name in self.projects:
            return self.projects[name]
        raise JobError(f"'{name}' is not a project of this session "
                       f"({', '.join(self.projects)}). Start orchX with --also to add it.")

    def job(self, name):
        if name not in self.jobs:
            for path in self.projects.values():
                home = state_folder(path)
                if (home / "jobs" / str(name) / "job.json").is_file():
                    self.jobs[name] = jobs.Job.load(home, name, load_settings(),
                                                    self.make_agents)
                    break
            else:
                raise JobError(f"no job called {name}")
        found = self.jobs[name]
        if not found.busy():  # you may have changed models since it last ran
            found.use(load_settings())
        return found

    def start_job(self, order, project=None):
        path = self.project(project)
        if not str(order or "").strip():
            raise JobError("the order is empty")
        for job in self.jobs.values():
            if job.project == path and job.busy():
                raise JobError(f"job {job.id} is already running for this project: "
                               "tell_job it, or stop it first")
        job = jobs.Job.new(state_folder(path), path, str(order), load_settings(),
                           self.make_agents)
        self.jobs[job.id] = job
        job.start()
        return " ".join(filter(None, [f"Started job {job.id}.", job.state["prepared"],
                                      "Call wait_job."]))

    def commit(self, project=None):
        path = self.project(project)
        pair = self.make_agents(load_settings(), state_folder(path) / "office")
        done = snapshot.prepare(path, lambda prompt, form: pair.think(
            "planner", orders.text("planner", load_settings(), "commit"), prompt, form))
        return f"The pair {done}" if done else "Nothing to commit."

    def wait_job(self, job, minutes=60, cancelled=None, progress=lambda line: None):
        found = self.job(job)
        cancelled = cancelled or threading.Event()
        deadline, shown = time.monotonic() + 60 * max(1, int(minutes)), None
        while found.busy() and not cancelled.is_set() and time.monotonic() < deadline:
            found.settled.wait(1)
            if found.state["log"] and found.state["log"][-1] != shown:
                shown = found.state["log"][-1]
                progress(shown)
        if found.thread and found.settled.is_set():
            found.thread.join(5)
        return found.summary()

    def job_status(self, job):
        return self.job(job).summary(detail=True)

    def list_jobs(self):
        lines = []
        for name, path in self.projects.items():
            for folder in job_folders(path):
                state = self.job(folder.name).state
                lines.append(f"{folder.name} ({name}): {state['status']} - "
                             f"{state['order'][:100]}")
        return "\n".join(lines) or "No jobs yet."

    def tell_job(self, job, message):
        return self.job(job).tell(str(message))

    def stop_job(self, job):
        found = self.job(job)
        found.stop()
        found.settled.wait(10)
        return found.summary()

    def resume_job(self, job):
        self.job(job).resume()
        return "Carrying on. Call wait_job."

    def merge_job(self, job):
        found = self.job(job)
        found.merge()
        return f"Merged {job} into {found.project.name}."

    def allow_item(self, job, item):
        self.job(job).allow(str(item))
        return f"{item} is let in. Use tell_job to have the work carried on."

    def discard_job(self, job):
        self.job(job).discard()
        del self.jobs[job]
        return f"Discarded {job}."

    def call(self, name, arguments, cancelled, progress):
        if name not in {t["name"] for t in TOOLS}:
            raise JobError(f"unknown tool {name}")
        if name == "wait_job":  # long: must not hold the lock
            return self.wait_job(**arguments, cancelled=cancelled, progress=progress)
        with self.lock:
            return getattr(self, name)(**arguments)

    def close(self):
        for job in self.jobs.values():
            job.agents.cancel()
        for job in self.jobs.values():
            job.settled.wait(5)


COMMAND = tool(
    "run", "Run a shell command in your folder, to try your work or to look around. It sees "
    "nothing of the user's outside it. 5 minutes at most.", ["command"], command=TEXT)


class Box:
    """A Claude worker's command tool: the sandbox that holds ChatGPT workers' commands."""

    name, tools = "box", [COMMAND]

    def __init__(self, spec):
        self.spec = spec

    def call(self, name, arguments, cancelled, progress):
        if name != "run":
            raise JobError(f"unknown tool {name}")
        done = agents.boxed(
            ["/bin/sh", "-c", str(arguments.get("command", ""))], self.spec["folder"],
            self.spec["network"], write=self.spec["write"], reads=self.spec["reads"],
            extra=self.spec["extra"])
        text = done.stdout + done.stderr
        if len(text) > 20_000:
            text = f"{text[:10_000]}\n… (the middle is left out)\n{text[-10_000:]}"
        return f"exit {done.returncode}\n{text}".rstrip()

    def close(self):
        pass


def serve(server, source=None, sink=None):
    """A minimal MCP server over stdin and stdout."""
    source, sink = source or sys.stdin, sink or sys.stdout
    output, waiting = threading.Lock(), {}  # request id -> flag that ends a wait
    dropped = set()  # requests the client took back: they get no answer

    def send(payload):
        with output:
            try:
                print(json.dumps({"jsonrpc": "2.0", **payload}), file=sink, flush=True)
            except BrokenPipeError:
                pass

    def answer(number, params, cancelled):
        token = (params.get("_meta") or {}).get("progressToken")
        steps = []

        def progress(line):
            if token is not None:
                steps.append(line)
                send({"method": "notifications/progress", "params": {
                    "progressToken": token, "progress": len(steps), "message": line}})

        failed = False
        try:
            text = server.call(params.get("name"), params.get("arguments") or {},
                               cancelled, progress)
        except (JobError, OSError, TypeError, ValueError) as error:
            text, failed = str(error), True
        waiting.pop(number, None)
        if number not in dropped:
            send({"id": number, "result": {
                "content": [{"type": "text", "text": text}], "isError": failed}})

    threads = []
    for line in source:
        request = json.loads(line)
        method, params = request.get("method"), request.get("params") or {}
        if method == "notifications/cancelled" and params.get("requestId") in waiting:
            dropped.add(params["requestId"])
            waiting[params["requestId"]].set()  # stop waiting; the job carries on
        if "id" not in request:
            continue
        number = request["id"]
        if method == "tools/call":
            waiting[number] = threading.Event()
            thread = threading.Thread(target=answer, args=(number, params, waiting[number]))
            threads.append(thread)
            thread.start()
            continue
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": server.name, "version": "3"}}
        elif method == "tools/list":
            result = {"tools": server.tools}
        elif method == "ping":
            result = {}
        else:
            send({"id": number, "error": {"code": -32601, "message": "unknown method"}})
            continue
        send({"id": number, "result": result})
    for cancelled in list(waiting.values()):  # the orchestrator has gone
        cancelled.set()
    for thread in threads:  # let a job that is just starting start, so it gets closed
        thread.join(30)
    server.close()


# --- starting the orchestrator ---------------------------------------------

def plugins_off():
    """Your plugins stay out of the orchestrator's context: their agents cost tokens."""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    try:
        enabled = json.loads((home / "settings.json").read_text()).get("enabledPlugins", {})
    except (OSError, ValueError):
        return {}
    return dict.fromkeys(enabled, False)


def orchestrator_command(projects, settings, extra):
    role = settings["orchestrator"]
    arguments = ["-B", str(Path(__file__).resolve()), "mcp"]
    for path in projects:
        arguments += ["--project", str(path)]
    server = {"command": sys.executable, "args": arguments}
    # Claude Code itself asks you before anything is merged, thrown away or let in.
    asked = ("merge_job", "discard_job", "allow_item")
    options = {"enabledPlugins": plugins_off(), "permissions": {
        "allow": [f"mcp__orchx__{t['name']}" for t in TOOLS if t["name"] not in asked]
                 + ["WebSearch", "WebFetch"],
        "ask": [f"mcp__orchx__{name}" for name in asked]}}
    if settings.get("claude_sign_in") == "key":
        if not accounts.has_key("claude"):
            raise JobError('no Claude API key is saved: run "orchX accounts key claude"')
        options["apiKeyHelper"] = accounts.key_helper()
    command = [
        agents.program("claude"), "--model", role["model"],
        "--mcp-config", json.dumps({"mcpServers": {"orchx": server}}),
        "--strict-mcp-config",
        # No files, no shell: it cannot read or write your code. It may search the web.
        "--tools", "AskUserQuestion,WebSearch,WebFetch",
        "--settings", json.dumps(options),
    ]
    if role["effort"]:
        command += ["--effort", role["effort"]]
    rules = orders.text("orchestrator", settings,
                        projects=", ".join(path.name for path in projects))
    command += ["--append-system-prompt", rules]  # last, so no list swallows a prompt
    return command + extra


def environment():
    """Your environment without API keys or an enclosing Claude session's settings."""
    api = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
           "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY")
    return {key: value for key, value in os.environ.items() if key not in api
            and (not key.startswith("CLAUDE") or key == "CLAUDE_CONFIG_DIR")}


def show_diff(project, name):
    folders = [f for f in job_folders(project) if not name or f.name == name]
    if not folders:
        raise JobError("no such job for this project")
    state = json.loads((folders[-1] / "job.json").read_text())
    if state["status"] == "merged":
        raise JobError(f"job {state['id']} is already merged: use git log")
    print(jobs.git(project, "diff", state["base"], f"orchx/{state['id']}")
          or f"job {state['id']} has changed nothing")


def show_accounts():
    """The sign-ins and keys agents run on."""
    settings = load_settings()
    for whose, (label, _, _) in accounts.PROVIDERS.items():
        use = settings[f"{whose}_sign_in"]
        print(f"{label}, running on your {'API key' if use == 'key' else 'subscription'}:")
        calls = accounts.turns(whose)["calls"]
        for number, home in accounts.signed_in(whose).items():
            found = accounts.claims(whose, home)
            who = (found or {}).get("email") or ("signed in" if number > 1 else "usual sign-in")
            print(f"  {number}. {who}, {calls.get(str(number), 0)} agents so far  ({home})")
        saved = "saved" if accounts.has_key(whose) else "none"
        print(f"  API key: {saved}, {calls.get(accounts.KEY, 0)} agents so far")
    print(f'\n"orchX accounts add claude|chatgpt" signs in another, up to {accounts.MOST} of '
          'each.\n"orchX accounts key claude|chatgpt" saves a key; "/use" or '
          '"orchX settings" switches to it.')


def add_account(whose="chatgpt"):
    """Sign another subscription in, in a folder of its own."""
    label = accounts.PROVIDERS[whose][0]
    found = accounts.signed_in(whose)
    number = next((n for n in range(2, accounts.MOST + 1) if n not in found), None)
    if not number:
        raise JobError(f"{accounts.MOST} {label} accounts are signed in already")
    home = accounts.folder(number, whose)
    home.mkdir(mode=0o700, exist_ok=True)
    print(f"Signing in {label} account {number}. Open the link in a private window, so your "
          "browser does not reuse an account you added before.\n", flush=True)
    login = ([agents.program("codex"), "login", "--device-auth"] if whose == "chatgpt"
             else [agents.program("claude"), "auth", "login", "--claudeai"])
    subprocess.run(login, env={**environment(), **accounts.variables(whose, number, home)})
    if not accounts.is_signed_in(whose, home):
        raise JobError("that account did not sign in")
    person = accounts.who(home, whose)
    same = [n for n, other in found.items() if person and accounts.who(other, whose) == person]
    if same:
        print(f"\nWarning: this looks like the same {label} account as account {same[0]}. "
              f"To take it out: rm -r {home}")
    print()


def change_key(action, whose):
    label = accounts.PROVIDERS[whose][0]
    if action == "forget":
        accounts.forget_key(whose)
        print(f"The {label} key is removed.")
    else:
        command = agents.program("codex") if whose == "chatgpt" else None
        if not accounts.add_key(whose, command, environment()):
            raise JobError("no key was saved")
        print(f"The {label} key is saved. It is billed per use, and nothing runs on it until "
              f'you choose it: "/use {whose} key" in orchX, or "orchX settings".\n')
    settings = load_settings()
    if action == "forget" and settings[f"{whose}_sign_in"] == "key":
        save_settings({**settings, f"{whose}_sign_in": "subscription"})
        print(f"{label} is back on your subscription.")


def show_skills():
    """The skills layer 2 can hand to workers."""
    folder = ROOT / "skills"
    found = skills.shelf(folder)
    for name, (_, what) in found.items():
        print(f"{name}\n  {what}")
    print(f"\n{len(found)} on the shelf, {folder}\n"
          "Put a skill there (a folder with a SKILL.md, or a shortcut to one); remove it to "
          "take it off.")


def show_map(project):
    """What the workers have written down about this project."""
    lines = projectmap.load(state_folder(project))["lines"]
    for path in sorted(lines):
        if (project / path).exists():
            print(f"{path} - {lines[path]}")
    if not lines:
        print("No map yet. Workers write it during jobs.")


def main(argv=None):
    try:
        run(argv)
    except JobError as error:
        sys.exit(f"orchX: {error}")


def run(argv):
    argv = sys.argv[1:] if argv is None else argv
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(prog="orchX", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", choices=[
        "settings", "accounts", "diff", "map", "skills", "plain", "mcp", "box"])
    parser.add_argument("job", nargs="?")  # a job, or what to do with accounts
    parser.add_argument("whose", nargs="?", choices=list(accounts.PROVIDERS))
    parser.add_argument("-C", "--folder", type=Path, default=Path.cwd())
    parser.add_argument("--also", type=Path, action="append", default=[])
    parser.add_argument("--project", type=Path, action="append", default=[])
    args, extra = parser.parse_args(argv[:split]), argv[split + 1:]

    if args.mode == "settings":
        try:
            settings_menu()
        except (EOFError, KeyboardInterrupt):
            print()
        return
    if args.mode == "mcp":
        serve(Server(args.project))
        return
    if args.mode == "box":  # started by Claude Code for one of its workers
        serve(Box(json.loads(args.job)))
        return
    if args.mode == "skills":
        show_skills()
        return
    if args.mode == "accounts":
        if args.job == "add":
            add_account(args.whose or "chatgpt")
        elif args.job in ("key", "forget"):
            if not args.whose:
                raise JobError(f'say whose: "orchX accounts {args.job} claude|chatgpt"')
            change_key(args.job, args.whose)
        elif args.job:
            raise JobError(f"orchX accounts takes add, key or forget, not {args.job}")
        show_accounts()
        return
    project = project_root(args.folder.expanduser())
    if args.mode == "diff":
        show_diff(project, args.job)
        return
    if args.mode == "map":
        show_map(project)
        return
    projects = [project, *(project_root(p.expanduser()) for p in args.also)]
    settings = load_settings()
    variables = environment()
    variables["MCP_TOOL_TIMEOUT"] = str(2 * 60 * 60 * 1000)  # waits can run long
    if args.mode == "plain":  # Claude Code's own screen
        command = orchestrator_command(projects, settings, extra)
        os.chdir(project)
        os.execve(command[0], command, variables)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise JobError("orchX needs a terminal to draw on")
    limits = panel.Limits(agents.program("claude"), agents.program("codex"), environment(),
                          load_settings)

    def start():  # read the settings anew: /model may have changed them
        command = orchestrator_command(projects, load_settings(), []) + session.HEADLESS + extra
        return session.Session(command, variables, project)

    screen.run(start, limits, [state_folder(p) for p in projects], settings,
               f"orchX · {', '.join(p.name for p in projects)}",
               commands.roster(sys.modules[__name__], project))


if __name__ == "__main__":
    main()
