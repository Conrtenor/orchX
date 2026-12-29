"""What each agent is told: the map of orchX, the orders of its role, and a duty if it has one.

The words are in orders/*.md, so you can change them without touching code. Models and limits
are filled in from your settings, so swapping a model needs no edit.
"""

from pathlib import Path
from string import Template

FOLDER = Path(__file__).resolve().parent / "orders"
ASKS = 2  # how often one worker may stop to ask and be started again
INTERNET = {0: "none", 1: "yes, but nothing on this computer", 2: "yes, this computer too"}
SAME_AS = {"second_checker": "checker"}  # roles that work from another role's orders


def text(role, settings, duty=None, projects=""):
    """The instructions for one agent."""
    values = {name: ", ".join(filter(None, (value["model"], value["effort"])))
              if isinstance(value, dict) else value for name, value in settings.items()}
    values.update(asks=ASKS, projects=projects,
                  internet=INTERNET.get(settings["worker_network"], "none"))
    names = ["system", SAME_AS.get(role, role), *([duty] if duty else [])]
    words = "\n".join((FOLDER / f"{name}.md").read_text() for name in names)
    return Template(words).safe_substitute(values).strip()
