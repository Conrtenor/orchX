"""The side panel: how much of each plan is used, and who is working under whom."""

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import accounts

DONE = ("merged", "discarded")


def short(model):
    """claude-opus-5-6 -> opus 5.6, gpt-6.2-sol -> sol 6.2; a mix is joined with +."""
    if "," in str(model):
        return " + ".join(short(part.strip()) for part in str(model).split(","))
    parts = str(model).split("-")
    if parts[0] == "claude" and len(parts) > 2:
        return f"{parts[1]} {'.'.join(parts[2:4])}"
    if parts[0] == "gpt" and len(parts) > 2:
        return f"{parts[2]} {parts[1]}"
    return str(model)


def when(epoch, now=None):
    if not epoch:
        return ""
    near = epoch - (now or time.time()) < 20 * 3600
    return time.strftime("%H:%M" if near else "%a %-d %b", time.localtime(epoch))


def reset_of(text, now=None):
    """"Jan 2, 2027 at 3am" as the panel writes times; unknown wording is left as it is."""
    year = time.localtime(now).tm_year
    given = text if re.search(r"\d{4}", text) else text.replace(" at ", f", {year} at ")
    for form in ("%b %d, %Y at %I:%M%p", "%b %d, %Y at %I%p"):
        try:
            return when(time.mktime(time.strptime(given, form)), now)
        except ValueError:
            pass
    return text


def parse_usage(text):
    """Claude Code's /usage text as [(percent, resets), ...]: five hours, then the week."""
    windows = []
    for label in ("Current session", r"Current week \(all models\)"):
        found = re.search(label + r":\s*(\d+)% used[^\n]*?(?:resets ([^\n(]+))?(?:\(|\n|$)",
                          text)
        if found:
            windows.append((int(found[1]), reset_of((found[2] or "").strip())))
    return windows


class Limits:
    """Plan limits, fetched in the background. No model is called for any of it."""

    def __init__(self, claude, codex, variables, settings=dict):
        self.claude_command, self.codex_command, self.variables = claude, codex, variables
        self.settings = settings  # called to see which sign-ins are in use
        self.claude, self.codex = {}, {}  # {number: windows}; {number: accounts.usage()}
        self.thread = None

    def refresh(self):
        if not (self.thread and self.thread.is_alive()):
            self.thread = threading.Thread(target=self.fetch, daemon=True)
            self.thread.start()

    def fetch(self):
        def chatgpt(number, home):
            self.codex[number] = accounts.usage(self.codex_command, self.variables, home)

        def claude(number, home):
            try:
                done = subprocess.run(
                    [self.claude_command, "-p", "/usage", "--output-format", "json",
                     "--setting-sources", "user", "--strict-mcp-config",
                     "--no-session-persistence"],
                    env={**self.variables, **accounts.variables("claude", number, home)},
                    capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                    start_new_session=True)
                found = parse_usage(json.loads(done.stdout)["result"])
                if found:
                    self.claude[number] = found
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                pass

        threads = [threading.Thread(target=one, args=pair, daemon=True)
                   for one, whose in ((chatgpt, "chatgpt"), (claude, "claude"))
                   for pair in accounts.signed_in(whose).items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(70)

    def heard(self, info):
        """The limits Claude sends along with an answer are the newest there are."""
        windows = (info or {}).get("unifiedWindows") or {}
        found = [(round(100 * windows[key]["utilization"]), when(windows[key].get("resetsAt")))
                 for key in ("five_hour", "seven_day") if key in windows]
        if found:
            self.claude[1] = found  # the orchestrator runs on the usual sign-in

    def rows(self):
        """[(name, windows, takes the next agent)]; a key has words instead of windows."""
        rows, settings = [], self.settings()
        for whose, (label, _, _) in accounts.PROVIDERS.items():
            if settings.get(f"{whose}_sign_in") == "key":
                rows.append((f"{label} key", "billed per use", False))
                continue
            found = accounts.signed_in(whose)
            upcoming = accounts.following(found, accounts.turns(whose)["last"])[0]
            for number in found:
                if whose == "claude":
                    name = f"{label} {number}" if len(found) > 1 else label
                    windows = self.claude.get(number) or []
                else:
                    account = self.codex.get(number) or {}
                    name = f"{number} {account.get('email', '').split('@')[0] or label}"
                    windows = [(percent, when(reset))
                               for percent, reset in account.get("windows", [])]
                rows.append((name, windows, number == upcoming and len(found) > 1))
        return rows


def bar(percent):
    filled = min(5, (percent + 10) // 20)
    return "█" * filled + "░" * (5 - filled)


def limit_lines(rows, resets=True):
    """resets=False leaves out when each limit starts over, for a short window."""
    lines = [(f"{'LIMITS':<15}{'5 hours':<11}week", "head")]
    for name, windows, upcoming in rows:
        text = f"{'▸' if upcoming else ' '}{name:<13.13} "
        if isinstance(windows, str):
            lines.append((text + windows, "warn"))
            continue
        text += " ".join(f"{bar(p)}{p:>3}% " for p, _ in windows) if windows else "…"
        worst = max((p for p, _ in windows), default=0)
        lines.append((text, "bad" if worst >= 90 else "warn" if worst >= 70 else ""))
        times = [reset for percent, reset in windows if percent and reset]
        if resets and times:
            lines.append((f"   resets {' · '.join(times)}", "dim"))
    return lines


def alive(pid):
    try:
        os.kill(pid, 0)
    except (OSError, TypeError):
        return False
    return True


def working(folder):
    """The agents a running orchX has at work for this folder (see Agents.publish)."""
    try:
        live = json.loads((Path(folder) / "live.json").read_text())
    except (OSError, ValueError):
        return []
    return live["agents"] if alive(live.get("pid")) else []


def current_job(homes):
    """(state, agents at work) of the job to show: a busy one, else the newest still open."""
    found = []
    for home in homes:
        for path in Path(home).glob("jobs/*/job.json"):
            try:
                state = json.loads(path.read_text())
                changed = path.stat().st_mtime
            except (OSError, ValueError):
                continue
            if state.get("status") in DONE:
                continue
            live = working(path.parent)
            found.append(((bool(live), changed), state, live))
    extra = [agent for home in homes for agent in working(home)]  # a commit between jobs
    if not found:
        return None, extra
    _, state, live = max(found, key=lambda item: item[0])
    return state, live + extra


def tree_lines(settings, state, live, thinking, width, now=None):
    """The orchestrator, the pair under it, and what the pair handed down."""
    now = now or time.time()
    lines = [("AGENTS", "head")]

    def node(branch, busy, name, note, style=""):
        lines.append((f"{branch}{'●' if busy else '○'} {name:<13} {note}",
                      "live" if busy else style))

    def activity(indent, agent):
        seconds = int(now - agent.get("since", now))
        lines.append((f"{indent}  › {agent.get('doing') or 'thinking'} · {seconds}s", "dim"))

    def role_note(role, agent):
        account = f" #{agent['account']}" if agent and agent.get("account") else ""
        return short(agent["model"] if agent else settings[role]["model"]) + account

    node("", thinking, "orchestrator", short(settings["orchestrator"]["model"]))
    if thinking:
        lines.append((f"│ › {thinking}", "dim"))
    if state:
        lines.append((f"│ job {state['id'][-4:]}: {state['status']}", ""))
        lines.append((f"│ \"{' '.join(state['order'].split())}", "dim"))

    def find(role):
        return [agent for agent in live if agent["role"] == role]

    for role, name in (("communicator", "communicator"), ("planner", "planner"),
                       ("checker", "checker"), ("second_checker", "checker 2"),
                       ("mapper", "mapper")):
        agents = find(role)
        if role == "mapper" and not agents:
            continue
        agent = agents[0] if agents else None
        node("├─", agent, name, role_note("worker" if role == "mapper" else role, agent))
        if agent:
            activity("│ ", agent)
    tasks = state.get("tasks", []) if state else []
    lines.append(("└─ handed down", ""))
    for task in tasks:
        agents = [a for a in live if a.get("task") == task["id"]]
        brief = " ".join(str(task.get("brief", "")).split())
        if agents:
            for agent in agents:
                who = "reviewer" if agent["role"] == "reviewer" else task["id"]
                node("   ├─", True, who, role_note(agent["role"], agent))
                lines.append((f"   │    {brief}", "dim"))
                activity("   │  ", agent)
        else:
            mark = {"done": "✓", "no changes": "✓", "failed": "✗"}.get(task["status"], "○")
            style = "bad" if mark == "✗" else ""
            lines.append((f"   ├─{mark} {task['id']:<13} {task['status']}", style))
            lines.append((f"   │    {brief}", "dim"))
    named = {task["id"] for task in tasks}
    for agent in live:  # at work on something that is not a task
        if agent["role"] in ("worker", "reviewer") and agent.get("task") not in named:
            node("   ├─", True, agent["role"], role_note(agent["role"], agent))
            activity("   │  ", agent)
    if not tasks:
        role = settings["worker"]
        lines.append((f"   └─○ workers       {short(role['model'])}, as needed", ""))
    if state and state.get("log"):
        lines.append(("", ""))
        lines.append(("LATELY", "head"))
        lines += [(line, "dim") for line in state["log"][-5:]]
    return [(text if len(text) <= width else text[:width - 1] + "…", style)
            for text, style in lines]
