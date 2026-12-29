"""Running the Claude and Codex CLIs, and deciding what each agent can reach.

Layers 1 and 2 only think: no file access; they may be given web search. Layer 3 works in
one folder, inside the CLI's own sandbox.
"""

import collections
import functools
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import accounts


class JobError(Exception):
    pass


class Paused(JobError):
    """A limit was reached; the job can carry on later."""


class Stalled(JobError):
    """A CLI reported an error and then said nothing more."""


class Stopped(JobError):
    pass


FALLBACKS = {
    "claude": Path.home() / ".local/bin/claude",
    "codex": Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
}
# Only these reach the CLIs, so no API key or token from your shell does.
KEEP = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "TERM",
        "CODEX_HOME", "CLAUDE_CONFIG_DIR")
USAGE_LIMIT = re.compile(r"(usage|rate|session|weekly) limit|quota|too many requests|"
                         r"credit balance", re.I)
# The service's trouble, not the order's: worth one more go.
BUSY = re.compile(r"at capacity|overloaded|stream disconnected|internal server error", re.I)
STALL = 120  # seconds a CLI may stay silent after reporting an error
CODEX_OFF = ("multi_agent", "goals", "plugins", "apps", "hooks", "browser_use",
             "computer_use", "image_generation", "shell_snapshot")
CLAUDE_TOOLS = {None: "", "read": "Read,Glob,Grep", "write": "Read,Glob,Grep,Edit,Write"}
# Layers 1 and 2: nothing readable but their own empty folder.
THINK_RULES = {":root": "deny", ":minimal": "read", ":workspace_roots": {".": "read"}}


def shape(**properties):
    """The form an agent must answer in."""
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


def program(name):
    found = shutil.which(name) or str(FALLBACKS[name])
    if not os.access(found, os.X_OK):
        raise JobError(f"cannot find the '{name}' command")
    return found


def environment():
    kept = {key: os.environ[key] for key in KEEP if key in os.environ}
    return {**kept, "PYTHONDONTWRITEBYTECODE": "1"}


def provider(model):
    claude = ("claude", "opus", "sonnet", "haiku", "fable")
    return "claude" if model.startswith(claude) else "codex"


def strip_code(text, limit=1500):
    """Layers 1 and 2 never read code: drop code blocks and indented lines."""
    text = re.sub(r"(```|~~~).*?(\1|\Z)", "[code left out]", str(text), flags=re.S)
    text = "\n".join(line for line in text.splitlines()
                     if not line.startswith(("    ", "\t"))).strip()
    return text if len(text) <= limit else text[:limit] + " [cut]"


def toml(value):
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k)}={toml(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


@functools.cache
def developer_tools():
    """Where installed tools live: (folders a worker may read, PATH for its commands)."""
    reads = [f for f in ("/opt/homebrew", "/usr/local") if Path(f).is_dir()]
    path = [f"{folder}/bin" for folder in reads]
    found = subprocess.run(["xcode-select", "-p"], capture_output=True, text=True).stdout.strip()
    if found:
        reads.append(found.split("/Contents/")[0])
        path.append(f"{found}/usr/bin")  # the /usr/bin stand-ins are slow or fail here
    return reads, ":".join(path + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def sandbox_rules(write, reads=(), home=None):
    """A worker's commands and patch tool: its own folder, and none of your other files."""
    rules = {":root": "deny", ":minimal": "read", ":slash_tmp": "deny",
             ":workspace_roots": {".": "write" if write else "read", ".git": "read"}}
    for folder in [*developer_tools()[0], *map(str, reads)]:
        rules[folder] = "read"
    if home:
        rules[str(home)] = "write"
    return rules


def network_rules(level):
    """What a worker's commands may reach: 0 nothing, 1 the internet, 2 also this Mac.

    Codex's filtering proxy carries the traffic. Whatever goes around it is cut off, and
    so are local sockets, your SSH agent among them.
    """
    if not level:
        return {"enabled": False}
    return {"enabled": True, "mode": "full", "domains": {"*": "allow"},
            "allow_local_binding": level == 2}


def shell_variables(home=None, extra=None):
    """The environment of a worker's commands."""
    shell = {"PATH": developer_tools()[1], "GIT_CONFIG_GLOBAL": "/dev/null",
             "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1", **(extra or {})}
    if home:  # somewhere it can write temporary files and package caches
        shell.update(HOME=str(home), TMPDIR=str(home))
    return shell


def boxed(command, folder, network=1, minutes=5, write=True, reads=(), extra=None):
    """Run a command, no model involved, in Codex's sandbox: it can write only to folder."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
        base = Path(temporary).resolve()
        home = base / "home"
        home.mkdir()
        proxy = "[features]\nnetwork_proxy = true\n" if network else ""
        (base / "config.toml").write_text(
            f'default_permissions = "orchx"\n{proxy}[permissions.orchx]\n'
            f"filesystem = {toml(sandbox_rules(write, reads, home))}\n"
            f"network = {toml(network_rules(network))}\n")
        variables = {**environment(), "CODEX_HOME": str(base), **shell_variables(home, extra)}
        # To files, not pipes: something it leaves running would hold a pipe open.
        with tempfile.TemporaryFile("w+", errors="replace") as out, \
                tempfile.TemporaryFile("w+", errors="replace") as err:
            try:
                code = subprocess.run(
                    [program("codex"), "sandbox", "-P", "orchx", "-C", str(folder), "--",
                     *command], cwd=folder, env=variables, stdin=subprocess.DEVNULL,
                    stdout=out, stderr=err, timeout=minutes * 60).returncode
            except subprocess.TimeoutExpired:
                raise JobError(f"{command[0]} took more than {minutes} minutes") from None
            out.seek(0)
            err.seek(0)
            return subprocess.CompletedProcess(command, code, out.read(), err.read())


def codex_command(role, rules, schema_file, answer_file, thinking, network=0, home=None,
                  search=False, extra=None):
    shell = shell_variables(home, extra)
    command = [program("codex"), "exec", "--ignore-user-config", "--skip-git-repo-check",
               "--ephemeral", "--color", "never", "--json", "--model", role["model"],
               "--no-subagents", "--web-search", "live" if network or search else "disabled"]
    for setting in (
            # Without "never" the patch tool writes outside the sandbox unasked.
            'approval_policy="never"',
            'default_permissions="orchx"',
            f"permissions.orchx.filesystem={toml(rules)}",
            f"permissions.orchx.network={toml(network_rules(network))}",
            "allow_login_shell=false",
            # An agent gets no skills of its own accord; layer 2 hands them out (skills.py).
            "skills.include_instructions=false",
            "skills.bundled.enabled=false",
            'shell_environment_policy.inherit="core"',
            f"shell_environment_policy.set={toml(shell)}",
            'model_reasoning_summary="concise"'):
        command += ["-c", setting]
    if role["effort"]:
        command += ["--effort", role["effort"]]
    if network:
        command += ["--enable", "network_proxy"]
    for feature in CODEX_OFF + (("shell_tool", "unified_exec") if thinking else ()):
        command += ["--disable", feature]
    if schema_file:
        command += ["--output-schema", str(schema_file)]
    return command + ["--output-last-message", str(answer_file), "-"]


def claude_command(role, instructions, schema, access, search=False, box=None, key=None):
    """access is None (think only), "read" or "write".

    box is the MCP server that runs a worker's commands in the sandbox; key is the command
    that prints your API key, when Claude runs on one.
    """
    web = ["WebSearch", "WebFetch"] if search else []
    allowed = [*web, *(["mcp__box__run"] if box else [])]
    settings = {"apiKeyHelper": key} if key else {}
    # Nothing of yours reaches an agent: no settings, CLAUDE.md, skills, hooks or servers.
    # --safe-mode would also switch off the command tool, so workers go without it.
    command = [program("claude"), "-p", "--model", role["model"],
               "--safe-mode" if access is None else "--disable-slash-commands",
               "--setting-sources", "", "--strict-mcp-config",
               "--no-session-persistence", "--output-format", "stream-json", "--verbose",
               "--tools", ",".join(filter(None, [CLAUDE_TOOLS[access], *web]))]
    if access is not None:
        settings["permissions"] = {"blockReadsOutsideWorkingDirectories": True}
    if box:
        command += ["--mcp-config", json.dumps({"mcpServers": {"box": box}})]
    if allowed:
        command += ["--allowedTools", *allowed]
    if access == "write":
        command += ["--permission-mode", "acceptEdits"]  # edits inside its folder only
    if settings:
        command += ["--settings", json.dumps(settings)]
    if role["effort"]:
        command += ["--effort", role["effort"]]
    if schema:
        command += ["--json-schema", json.dumps(schema)]
    flag = "--system-prompt" if access is None else "--append-system-prompt"
    return command + [flag, instructions]


def box_server(folder, network, write, reads, extra):
    """How Claude Code starts the command tool: orchX itself, told what the box may hold."""
    spec = {"folder": str(folder), "network": network, "write": write,
            "reads": [str(path) for path in reads], "extra": extra or {}}
    main = Path(__file__).resolve().with_name("orchX.py")
    return {"command": sys.executable, "args": ["-B", str(main), "box", json.dumps(spec)]}


def claude_tokens(result):
    """(new input, cached input, output) of a finished Claude run.

    "usage" leaves out what its web searches spent; "modelUsage" has all of it.
    """
    models = (result.get("modelUsage") or {}).values()
    if models:
        def total(*keys):
            return sum(model.get(key) or 0 for model in models for key in keys)

        return (total("inputTokens", "cacheCreationInputTokens"),
                total("cacheReadInputTokens"), total("outputTokens"))
    usage = result.get("usage") or {}
    return ((usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0),
            usage.get("cache_read_input_tokens") or 0, usage.get("output_tokens") or 0)


def digest(event):
    """One line about what a worker is doing, with no file contents or output."""
    item = event.get("item") if event.get("type") == "item.completed" else None
    if item:  # Codex
        kind = item.get("type")
        if kind in ("reasoning", "agent_message"):
            return "says: " + strip_code(item.get("text", ""), 300)
        if kind == "command_execution":
            first = str(item.get("command", "")).split("\n")[0].split("<<")[0]
            return f"ran: {first[:80]} (exit {item.get('exit_code')})"
        if kind == "file_change":
            return "changed: " + ", ".join(str(c.get("path")) for c in item.get("changes", []))
    elif event.get("type") == "assistant":  # Claude
        parts = []
        for block in (event.get("message") or {}).get("content", []):
            if block.get("type") == "text":
                parts.append("says: " + strip_code(block.get("text", ""), 300))
            elif block.get("type") == "tool_use" and block.get("name") == "mcp__box__run":
                first = str((block.get("input") or {}).get("command", ""))
                parts.append("ran: " + first.split("\n")[0].split("<<")[0][:80])
            elif block.get("type") == "tool_use":
                path = (block.get("input") or {}).get("file_path", "")
                parts.append(f"uses: {block.get('name')} {path}".strip())
        return "; ".join(parts) or None
    return None


def kill(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class Watch:
    """One running worker: what it has done so far, and a way to stop it."""

    def __init__(self, on_line=None, label=""):
        self.lines, self.on_line = [], on_line
        self.stopped, self.kill = None, None
        self.label, self.live = label, None  # its task, and what the screen is told

    def add(self, line):
        self.lines.append(line)
        if self.on_line:
            self.on_line(self)

    def stop(self, reason):
        self.stopped = reason
        if self.kill:
            self.kill()


class Agents:
    """Starts agents and counts what they use."""

    def __init__(self, settings, office, usage=None):
        self.settings, self.office = settings, Path(office)
        self.usage = {} if usage is None else usage  # role -> [calls, new, cached, output]
        self.cancelled = threading.Event()
        self.running, self.lock = set(), threading.Lock()
        self.live, self.numbers = {}, itertools.count()  # who is working now
        self.mixed = collections.defaultdict(itertools.count)  # turns among a role's models

    def spent(self):
        return sum(new + output for _, new, _, output in list(self.usage.values()))

    def count(self, name, new, cached, output):
        with self.lock:
            total = self.usage.setdefault(name, [0, 0, 0, 0])
            for index, value in enumerate((1, new, cached, output)):
                total[index] += value

    def publish(self):
        """Write down who is working now, for the screen: live.json in the job's folder."""
        with self.lock:
            folder = self.office.parent
            if folder.is_dir():
                temporary = folder / "live.tmp"
                temporary.write_text(json.dumps(
                    {"pid": os.getpid(), "agents": list(self.live.values())}))
                temporary.replace(folder / "live.json")

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            for process in self.running:
                kill(process)

    def think(self, name, instructions, prompt, schema, web=False):
        """An agent of layer 1 or 2: it answers from the words it is given, or finds."""
        self.office.mkdir(parents=True, exist_ok=True)
        return self.ask(name, instructions, prompt, self.office, None, schema, Watch(),
                        web=web)

    def work(self, name, instructions, prompt, folder, write, schema=None, watch=None,
             reads=(), extra=None):
        """An agent of layer 3, working in one folder."""
        access = "write" if write else "read"
        return self.ask(name, instructions, prompt, folder, access, schema,
                        watch or Watch(), reads, extra=extra)

    def ask(self, name, instructions, prompt, folder, access, schema, watch, reads=(),
            web=False, extra=None):
        role = self.settings[name]
        if self.cancelled.is_set():
            raise Stopped("stopped")
        models = [model.strip() for model in role["model"].split(",") if model.strip()]
        if len(models) > 1:  # a mix: its agents take the models in turn
            role = {**role, "model": models[next(self.mixed[name]) % len(models)]}
        whose = "claude" if provider(role["model"]) == "claude" else "chatgpt"
        run = self.claude if whose == "claude" else self.codex
        key = next(self.numbers)
        watch.live = {"role": name, "task": watch.label, "model": role["model"],
                      "account": None, "since": time.time(), "doing": ""}
        with self.lock:
            self.live[key] = watch.live
        self.publish()
        try:
            answer = self.rotate(whose, run, name, role, instructions, prompt, folder,
                                 access, schema, watch, reads, web, extra)
        except JobError as error:
            if self.cancelled.is_set():
                raise Stopped("stopped") from None
            if watch.stopped:
                raise JobError(f"stopped: {watch.stopped}") from None
            if USAGE_LIMIT.search(str(error)):
                raise Paused(f"{role['model']} hit its usage limit") from None
            raise
        finally:
            with self.lock:
                self.live.pop(key, None)
            self.publish()
        if self.cancelled.is_set():
            raise Stopped("stopped")
        if watch.stopped:
            raise JobError(f"stopped: {watch.stopped}")
        return answer

    def stream(self, command, prompt, folder, watch, handle, variables=None):
        """Run a CLI, giving each JSON line it prints to handle and to the watch."""
        minutes = self.settings["worker_minutes"]
        with tempfile.TemporaryFile("w+") as errors:
            process = subprocess.Popen(
                command, cwd=folder, env={**environment(), **(variables or {})},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=errors, encoding="utf-8", errors="replace",
                start_new_session=True)
            timed_out = threading.Event()

            def expire():
                timed_out.set()
                kill(process)

            timer = threading.Timer(minutes * 60, expire)
            timer.start()
            stall, silent = None, []

            def give_up(message):
                silent.append(message)
                kill(process)

            watch.kill = lambda: kill(process)
            with self.lock:
                self.running.add(process)
            try:
                if watch.stopped or self.cancelled.is_set():
                    kill(process)
                try:
                    process.stdin.write(prompt)
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                for line in process.stdout:
                    if stall:
                        stall.cancel()
                        stall = None
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("type") in ("error", "turn.failed"):
                        message = str(event.get("message") or event.get("error"))[-300:]
                        stall = threading.Timer(STALL, give_up, [message])
                        stall.start()
                    handle(event)
                    summary = digest(event)
                    if summary:
                        if watch.live:
                            watch.live["doing"] = summary[:160]
                            self.publish()
                        watch.add(summary)
                process.wait()
            finally:
                timer.cancel()
                if stall:
                    stall.cancel()
                kill(process)  # anything it left running
                process.stdout.close()
                watch.kill = None
                with self.lock:
                    self.running.discard(process)
            if timed_out.is_set():
                raise JobError(f"no answer after {minutes} minutes")
            if silent:
                raise Stalled(f"went silent after: {silent[0]}")
            errors.seek(0)
            return process.returncode, errors.read().strip()[-600:]

    def rotate(self, whose, run, *call):
        """Run on the account whose turn it is; if it is used up, on the next.

        A service that is too busy, or that goes silent, gets one more go.
        """
        watch, tried, again = call[7], set(), False
        use = self.settings.get(f"{whose}_sign_in", "subscription")
        label, several = accounts.PROVIDERS[whose][0], False

        def take():
            try:
                return accounts.take(whose, use, tried)
            except LookupError as error:
                raise JobError(str(error)) from None

        turn = take()
        while True:
            number, home = turn
            tried.add(number)
            several = several or number == accounts.KEY or len(accounts.signed_in(whose)) > 1
            if watch.live and several:
                watch.live["account"] = number
                self.publish()
            try:
                return run(accounts.variables(whose, number, home), number == accounts.KEY, *call)
            except JobError as error:
                if not (watch.stopped or self.cancelled.is_set()):
                    used_up = USAGE_LIMIT.search(str(error))
                    if used_up:
                        turn = take()
                        if turn:
                            watch.add(f"account {number} is used up, going on with {turn[0]}")
                            continue
                    elif not again and (isinstance(error, Stalled) or BUSY.search(str(error))):
                        again = True
                        tried.clear()
                        if len(accounts.signed_in(whose)) > 1 and use != "key":
                            tried.add(number)  # try somebody else
                        turn = take()
                        watch.add(f"trying once more: {str(error)[:80]}")
                        continue
                if several:
                    which = "API key" if number == accounts.KEY else f"account {number}"
                    raise type(error)(f"{label} {which}: {error}") from None
                raise

    def codex(self, variables, keyed, name, role, instructions, prompt, folder, access, schema,
                 watch, reads, web, extra):
        network = 0 if access is None else self.settings["worker_network"]
        problems = []

        def handle(event):
            if event.get("type") == "turn.completed":
                usage = event.get("usage") or {}
                cached = usage.get("cached_input_tokens") or 0
                self.count(name, (usage.get("input_tokens") or 0) - cached, cached,
                           usage.get("output_tokens") or 0)
            elif event.get("type") in ("error", "turn.failed"):
                problems.append(str(event.get("message") or event.get("error")))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            home, rules = None, THINK_RULES
            if access is not None:
                home = Path(temporary).resolve() / "home"
                home.mkdir()
                rules = sandbox_rules(access == "write", reads, home)
            schema_file = None
            if schema:
                schema_file = Path(temporary) / "schema.json"
                schema_file.write_text(json.dumps(schema))
            answer_file = Path(temporary) / "answer.txt"
            command = codex_command(role, rules, schema_file, answer_file, access is None,
                                    network, home, web, extra)
            code, errors = self.stream(command, f"{instructions}\n\n{prompt}", folder,
                                       watch, handle, variables)
            answer = answer_file.read_text().strip() if answer_file.exists() else ""
        if code or not answer:
            raise JobError((problems[-1] if problems else errors)[-600:] or f"exit {code}")
        if not schema:
            return answer
        try:
            return json.loads(answer)
        except ValueError:
            raise JobError("the agent did not answer in the expected form") from None

    def claude(self, variables, keyed, name, role, instructions, prompt, folder, access,
               schema, watch, reads, web, extra):
        final = {}

        def handle(event):
            if event.get("type") == "result":
                final.update(event)

        network = self.settings["worker_network"]
        search = web if access is None else bool(network)
        box = None
        if access is not None:
            try:
                program("codex")  # its sandbox, no sign-in needed, runs the commands
                box = box_server(folder, network, access == "write", reads, extra)
            except JobError:
                watch.add("no codex command here, so this worker cannot run anything")
        command = claude_command(role, instructions, schema, access, search, box,
                                 accounts.key_helper() if keyed else None)
        variables = {**variables, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
        code, errors = self.stream(command, prompt, folder, watch, handle, variables)
        if not final:
            raise JobError(errors or f"exit {code}")
        self.count(name, *claude_tokens(final))
        if code or final.get("is_error"):
            raise JobError(str(final.get("result") or final.get("subtype") or errors)[-600:])
        if not schema:
            return str(final.get("result", "")).strip()
        if not isinstance(final.get("structured_output"), dict):
            raise JobError("the agent did not answer in the expected form")
        return final["structured_output"]
