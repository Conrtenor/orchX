"""The / commands of orchX's screen: the list that pops up as you type, and what each does.

To add one, add a Command to roster().
"""

import contextlib
import io
from collections import namedtuple

import accounts
from agents import JobError
from panel import short

# words: one function for each word that can be offered, (words before it) -> [(word, about)]
# ready: (words) -> whether the command can run with them
# run:   (screen, words) -> what to show, or None
Command = namedtuple("Command", "name about run words ready",
                     defaults=((), lambda words: True))
LONGEST = 20_000  # characters of a diff or list shown on the screen


def offers(commands, text):
    """What can come next: [(the line it makes, label, about, whether it can run)]."""
    if not text.startswith("/"):
        return []
    name, *words = text.split(" ")
    if not words:
        found = sorted((c for c in commands if c.name.startswith(name)),
                       key=lambda c: c.name != name)
        return [(c.name + ("" if c.ready([]) else " "), c.name, c.about, c.ready([]))
                for c in found]
    command = next((c for c in commands if c.name == name), None)
    given, typed = words[:-1], words[-1].lower()
    if not command or len(given) >= len(command.words):
        return []
    matches = sorted((item for item in command.words[len(given)](given)
                      if typed in item[0].lower()),
                     key=lambda item: not item[0].lower().startswith(typed))
    result = []
    for word, about in matches:
        ready = command.ready([*given, word])
        result.append((" ".join([name, *given, word]) + ("" if ready else " "),
                       word, about, ready))
    return result


def find(commands, text):
    """(command, words) for a line that is one of these commands, else (None, [])."""
    name, *words = text.split()
    command = next((c for c in commands if c.name == name), None)
    return command, words


def printed(function, *arguments):
    """What one of orchX's terminal commands would have printed."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            function(*arguments)
        except (JobError, OSError) as error:
            print(error)
    text = out.getvalue().rstrip()
    return text if len(text) <= LONGEST else text[:LONGEST] + "\n… (the rest is left out)"


def roster(app, project):
    """app is orchX itself: its settings and what its terminal commands print."""
    def current(role):
        chosen = app.load_settings()[role]
        return f"{short(chosen['model'])} {chosen['effort']}".strip()

    def roles(words):
        return [(role, current(role)) for role in app.ROLES]

    def levels(role):
        """The effort levels every model of the role takes."""
        models, allowed = app.load_settings()[role]["model"].split(","), app.available(role)
        each = [allowed.get(model.strip(), app.CLAUDE_EFFORTS) for model in models]
        return [level for level in each[0] if all(level in other for other in each)]

    def role_of(words):
        """(role, the rest): a role may be left out, and then it is the orchestrator."""
        if words and words[0] in app.ROLES:
            return words[0], words[1:]
        return "orchestrator", words

    def models(words):
        if words[0] not in app.ROLES:
            return []
        return [(model, "") for model in app.available(words[0])]

    def efforts(words):
        if words[0] not in app.ROLES:
            return []
        return [(level, "") for level in [*levels(words[0]), "default"]]

    def change(screen, role, model, effort):
        settings = app.load_settings()
        before = settings[role]
        settings[role] = {"model": model, "effort": effort}
        app.save_settings(settings)
        screen.settings = app.load_settings()
        if role == "orchestrator":  # the conversation you are in changes too
            if model != before["model"]:
                screen.session.set_model(model)
            if effort != before["effort"] and effort:
                screen.session.say(f"/effort {effort}")
            return f"Opus's seat: {model} {effort or '(model default)'}, from now on."
        return (f"{app.ROLES[role][0]}: {model} {effort or '(model default)'}. "
                "New jobs use it; running ones keep what they had.")

    def set_model(screen, words):
        role, rest = role_of(words)
        rest = [model for word in rest for model in word.split(",") if model]
        if not rest or (len(rest) > 1 and role not in app.MIXABLE):
            return ("Use /model [role] <model>. Only "
                    f"{' and '.join(app.MIXABLE)} take several, in turn.")
        allowed = app.available(role)
        for model in rest:
            if model not in allowed:
                return (f"{model} is not on the list for the {role}: {', '.join(allowed)}. "
                        '"orchX settings" takes any name.')
        effort = app.load_settings()[role]["effort"]
        if effort and any(effort not in allowed[model] for model in rest):
            effort = "medium" if all("medium" in allowed[m] for m in rest) else ""
        return change(screen, role, ",".join(rest), effort)

    def set_effort(screen, words):
        role, rest = role_of(words)
        choices = [*levels(role), "default"]
        if len(rest) != 1 or rest[0] not in choices:
            return f"Use /effort [role] <level>. Levels for the {role}: {', '.join(choices)}."
        effort = "" if rest[0] == "default" else rest[0]
        return change(screen, role, app.load_settings()[role]["model"], effort)

    def numbers(words):
        settings = app.load_settings()
        return [(key, f"{label}: {settings[key]:,}") for key, (label, _, _) in app.LIMITS.items()]

    def set_number(screen, words):
        if len(words) == 2 and words[0] in app.LIMITS:
            label, _, least = app.LIMITS[words[0]]
            value = words[1].replace(",", "").replace("_", "")
            if value.isdigit() and int(value) >= least:
                settings = app.load_settings()
                settings[words[0]] = int(value)
                app.save_settings(settings)
                screen.settings = app.load_settings()
                return f"{label}: {int(value):,}. New jobs use it."
            return f"{label} takes a whole number of at least {least}."
        return "Use /set <name> <number>."

    def providers(words):
        return [(whose, f"now on your {app.load_settings()[whose + '_sign_in']}")
                for whose in accounts.PROVIDERS]

    def uses(words):
        return [("subscription", "your plan"), ("key", "your API key, billed per use")]

    def use(screen, words):
        if len(words) != 2 or words[0] not in accounts.PROVIDERS or words[1] not in app.USES:
            return "Use /use claude|chatgpt subscription|key."
        whose, chosen = words
        label = accounts.PROVIDERS[whose][0]
        if chosen == "key" and not accounts.has_key(whose):
            return (f'No {label} API key is saved yet. In a terminal: '
                    f'orchX accounts key {whose}')
        settings = app.load_settings()
        settings[f"{whose}_sign_in"] = chosen
        app.save_settings(settings)
        screen.settings = app.load_settings()
        if chosen == "subscription":
            said = f"{label} agents run on your subscription again."
        else:
            said = (f"{label} agents run on your API key from now on, billed per use. A job "
                    f"still pauses at {settings['job_token_limit']:,} tokens.")
        if whose == "claude":
            said += " This conversation changes at /new."
        return said

    def show_settings(screen, words):
        settings = app.load_settings()
        lines = [f"{role:<15} {settings[role]['model']:<18} "
                 f"{settings[role]['effort'] or '(model default)'}" for role in app.ROLES]
        lines += [f"{key:<22} {settings[key]:,}" for key in app.LIMITS]
        lines += [f"{key:<22} {settings[key]}" for key in app.SIGN_INS]
        return "\n".join(lines)

    def jobs(words):
        return [(folder.name, "") for folder in reversed(app.job_folders(project))]

    def read_limits(screen, words):
        screen.limits_at = 0
        return "Reading the limits again."

    half = lambda words: len(words) >= (1 if words and words[0] not in app.ROLES else 2)
    return [
        Command("/model", "[role] <model>", set_model,
                (roles, models), half),
        Command("/effort", "[role] <level>", set_effort,
                (lambda words: roles(words) + [(level, "for Opus's seat")
                                               for level in levels("orchestrator")], efforts),
                half),
        Command("/use", "subscription or API key", use,
                (providers, uses), lambda words: len(words) >= 2),
        Command("/set", "rounds, token limit …", set_number,
                (numbers,), lambda words: len(words) >= 2),
        Command("/settings", "show every setting", show_settings),
        Command("/limits", "read the limits again", read_limits),
        Command("/accounts", "sign-ins and keys",
                lambda screen, words: printed(app.show_accounts)),
        Command("/diff", "a job's changes",
                lambda screen, words: printed(app.show_diff, project,
                                              words[0] if words else None), (jobs,)),
        Command("/map", "where things are",
                lambda screen, words: printed(app.show_map, project)),
        Command("/skills", "skills for workers",
                lambda screen, words: printed(app.show_skills)),
        Command("/new", "fresh conversation", lambda screen, words: screen.new()),
        Command("/compact", "shorten it, save tokens",
                lambda screen, words: screen.tell(" ".join(["/compact", *words]))),
        Command("/context", "what fills it",
                lambda screen, words: screen.tell("/context")),
        Command("/quit", "leave orchX", lambda screen, words: screen.leave()),
    ]
