"""Who the agents sign in as: your Claude and ChatGPT subscriptions, or an API key of yours.

Each has up to five subscription sign-ins, used in turn. Account 1 is the tool's usual one;
2 to 5 are in ~/.codex-2 ... ~/.codex-5 and ~/.claude-2 ... ~/.claude-5.
An API key is used only when you choose it, and then instead of the subscriptions. Claude's
is kept in your Keychain, ChatGPT's by Codex in ~/.codex-key. orchX writes neither down.
"""

import base64
import fcntl
import getpass
import json
import os
import shlex
import subprocess
import threading
from pathlib import Path

MOST = 5
KEY = "key"  # the account number of an API key
ITEM = "orchx-claude-key"  # the Keychain item holding Claude's
TURNS = Path.home() / ".orchx" / "turns.json"  # who had the last agent, and how many each
# name shown, the variable that moves the tool's sign-in, its usual folder
PROVIDERS = {
    "claude": ("Claude", "CLAUDE_CONFIG_DIR", ".claude"),
    "chatgpt": ("ChatGPT", "CODEX_HOME", ".codex"),
}


def folder(number, provider="chatgpt"):
    _, variable, name = PROVIDERS[provider]
    if number == 1:
        return Path(os.environ.get(variable) or Path.home() / name)
    return Path.home() / f"{name}-{number}"


def claims(provider, home):
    """What a sign-in folder says about who is signed in there, or None."""
    try:
        if provider == "claude":
            # The usual sign-in keeps this file beside its folder, the others inside.
            usual = home == Path.home() / ".claude" and not os.environ.get("CLAUDE_CONFIG_DIR")
            found = (Path.home() if usual else home) / ".claude.json"
            account = json.loads(found.read_text())["oauthAccount"]
            return {"person": account["accountUuid"], "team": account.get("organizationUuid"),
                    "email": account.get("emailAddress", "")}
        tokens = json.loads((home / "auth.json").read_text())["tokens"]
        middle = tokens["id_token"].split(".")[1]
        read = json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)))
        return {"person": read["sub"], "team": tokens.get("account_id"),
                "email": read.get("email", "")}
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return None


def who(home, provider="chatgpt"):
    """Who a folder is signed in as, to spot the same sign-in twice: (person, team).

    The team alone is not enough: every seat of a team has the same one.
    """
    found = claims(provider, home)
    return found and (found["person"], found["team"])


def is_signed_in(provider, home):
    if provider == "claude":
        return claims(provider, home) is not None
    return (home / "auth.json").is_file()


def signed_in(provider="chatgpt"):
    """{number: folder} of subscriptions. Account 1 is always there, the others once signed in."""
    found = {1: folder(1, provider)}
    for number in range(2, MOST + 1):
        home = folder(number, provider)
        if is_signed_in(provider, home) and home.resolve() != found[1].resolve():
            found[number] = home
    return found


# --- API keys --------------------------------------------------------------

def key_folder():
    return Path.home() / ".codex-key"


def keychain(action, *extra, **options):
    return subprocess.run(["/usr/bin/security", action, "-a", getpass.getuser(), "-s", ITEM,
                           *extra], **options)


def has_key(provider):
    if provider == "claude":  # without -w the key itself is not read
        return keychain("find-generic-password", capture_output=True).returncode == 0
    return (key_folder() / "auth.json").is_file()


def key_helper():
    """The command Claude Code runs to get your key, so it never sits in the environment."""
    return (f"/usr/bin/security find-generic-password -a {shlex.quote(getpass.getuser())} "
            f"-s {ITEM} -w")


def add_key(provider, command, environment):
    """Take your key from you and put it where the tool keeps it. True once it is there."""
    if provider == "claude":  # security asks for it itself, without showing it
        keychain("add-generic-password", "-U", "-w")
    else:
        key = getpass.getpass("Paste your OpenAI API key (it is not shown): ").strip()
        if not key:
            return False
        home = key_folder()
        home.mkdir(mode=0o700, exist_ok=True)
        subprocess.run([command, "login", "--with-api-key"], input=key, text=True,
                       env={**environment, "CODEX_HOME": str(home)})
    return has_key(provider)


def forget_key(provider):
    if provider == "claude":
        keychain("delete-generic-password", capture_output=True)
    else:
        (key_folder() / "auth.json").unlink(missing_ok=True)


# --- whose turn ------------------------------------------------------------

def variables(provider, number, home):
    """What the tool's process needs to be signed in as this account."""
    if provider == "claude" and number in (1, KEY):
        return {}  # its usual sign-in, or the key, which goes in the command
    return {PROVIDERS[provider][1]: str(home)}


def pool(provider, use):
    """The sign-ins agents may run on, for "subscription" or "key"."""
    if use != "key":
        return signed_in(provider)
    if not has_key(provider):
        raise LookupError(f"no {PROVIDERS[provider][0]} API key is saved: run "
                          f'"orchX accounts key {provider}"')
    return {KEY: key_folder() if provider == "chatgpt" else folder(1, provider)}


def turns(provider="chatgpt"):
    try:
        everything = json.loads(TURNS.read_text())
        # A file from before Claude took turns holds ChatGPT's at the top.
        found = everything.get(provider) or (everything if provider == "chatgpt" else {})
        return {"last": found["last"], "calls": found["calls"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"last": 0, "calls": {}}


def following(found, last):
    """The order the accounts in found are tried in, after the last one used."""
    return sorted(found, key=lambda number: (number != KEY and number <= last, str(number)))


def take(provider="chatgpt", use="subscription", tried=()):
    """(number, folder) of the account after the last one used, leaving out those in tried.

    None once every account has been tried. A key is never a stand-in for a used up
    subscription: it costs money, so only you switch to it.
    """
    found = pool(provider, use)
    TURNS.parent.mkdir(parents=True, exist_ok=True)
    with open(TURNS.with_suffix(".lock"), "w") as lock:  # agents start side by side
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = turns(provider)
        number = next((n for n in following(found, state["last"]) if n not in tried), None)
        if number is None:
            return None
        if number != KEY:
            state["last"] = number
        state["calls"][str(number)] = state["calls"].get(str(number), 0) + 1
        try:
            everything = json.loads(TURNS.read_text())
        except (OSError, ValueError):
            everything = {}
        TURNS.write_text(json.dumps({**everything, provider: state}))
    return number, found[number]


def usage(command, variables, home):
    """One ChatGPT account's plan limits, from Codex's own app server: no model is called.

    {"email":, "plan":, "windows": [(percent used, when it resets), ...]}, or None.
    """
    try:
        process = subprocess.Popen(
            [command, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env={**variables, "CODEX_HOME": str(home)})
    except OSError:
        return None
    timer = threading.Timer(30, process.kill)
    timer.start()

    def send(message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def ask(number, method, params):
        send({"id": number, "method": method, "params": params})
        for line in process.stdout:
            reply = json.loads(line)
            if reply.get("id") == number:
                return reply.get("result")
        return None

    try:
        ask(1, "initialize", {"clientInfo": {"name": "orchx", "version": "1"}})
        send({"method": "initialized"})
        account = ask(2, "account/read", {})["account"]
        limits = ask(3, "account/rateLimits/read", None)["rateLimits"]
        windows = [(w["usedPercent"], w.get("resetsAt"))
                   for w in (limits.get("primary"), limits.get("secondary")) if w]
        return {"email": account.get("email", ""), "plan": account.get("planType", ""),
                "windows": windows}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        timer.cancel()
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()
