"""orchX's own screen: the conversation on the left; limits and agents on the right.

Keys: Enter sends, Esc stops the orchestrator, arrows and Page Up/Down scroll, Tab shows or
hides the side panel, Ctrl-R reads the limits again, Ctrl-C twice leaves.
Typing / lists the commands (commands.py): arrows choose, Tab or Enter take one.
"""

import curses
import locale
import re
import textwrap
import time

import commands as slash
import panel
from session import Chat, Session, clean

LOOK = {"you": ("› ", "you"), "opus": ("", ""), "tool": ("  · ", "dim"),
        "bad": ("  ! ", "bad"), "note": ("  ", "dim"), "ask": ("? ", "ask")}
REFRESH = 120  # seconds between looks at the limits
HEADING = re.compile(r"^(?:#+ +(.*)|\*\*([^*]+)\*\*:?)$")


def wrap(text, width, first=""):
    """Lines no wider than width; the first starts with `first`, the rest line up under it."""
    lines, lead = [], first
    for paragraph in text.split("\n"):
        indent = " " * (len(paragraph) - len(paragraph.lstrip(" ")))
        lines += textwrap.wrap(
            paragraph, width, initial_indent=lead, subsequent_indent=" " * len(first) + indent,
            replace_whitespace=False, drop_whitespace=True) or [lead]
        lead = " " * len(first)
    return lines


def chat_lines(entries, width):
    lines = []
    for kind, text in entries:
        if not text:
            continue
        first, style = LOOK[kind]
        if kind in ("you", "opus", "ask") and lines:
            lines.append(("", ""))
        for line in wrap(text, width, first):
            heading = kind == "opus" and HEADING.match(line)
            if kind == "opus":
                line = heading[1] or heading[2] if heading else line.replace("**", "")
            lines.append((line, "head" if heading else style))
    return lines


class Screen:
    def __init__(self, start, limits, homes, settings, title, commands=()):
        """start() gives a new Session; homes are this run's project folders in ~/.orchx."""
        self.start, self.limits, self.homes = start, limits, homes
        self.settings, self.title, self.commands = settings, title, list(commands)
        self.choice, self.closed, self.narrow = 0, None, False  # the list that pops up
        self.session, self.chat = start(), Chat()
        self.text, self.cursor, self.draft = "", 0, None
        self.scroll, self.toggled, self.over = 0, False, False
        self.job, self.live, self.read_at, self.limits_at = None, [], 0, 0
        self.leaving, self.asked = 0, 0
        self.style = {}

    # --- what comes in

    def update(self):
        while not self.session.events.empty():
            event = self.session.events.get()
            self.chat.event(event, self.session)
            if event.get("type") == "rate_limit_event":
                self.limits.heard(self.chat.limits)
            if event.get("type") == "result":
                self.limits_at = 0  # an answer cost something: look again
        now = time.monotonic()
        if now - self.read_at > 0.7:
            self.read_at = now
            self.job, self.live = panel.current_job(self.homes)
        if now - self.limits_at > (REFRESH if self.limits_at else 15):
            self.limits_at = now
            self.limits.refresh()
        self.stash()

    def stash(self):
        """A question must not be answered by what you were already typing."""
        waiting = len(self.chat.asks)
        if waiting and self.draft is None:
            self.draft, self.text, self.cursor, self.scroll = self.text, "", 0, 0
            self.asked += 1
        elif not waiting and self.draft is not None:
            if not self.text:
                self.text, self.cursor = self.draft, len(self.draft)
            self.draft = None

    # --- keys

    def key(self, key, more=False):
        """One key press. more: further keys are already waiting, so this is a paste."""
        if key == "\x03" or key == "\x04":
            self.quit(sure=time.monotonic() - self.leaving < 2)
            return
        popup = self.popup()
        if popup and key in (curses.KEY_UP, curses.KEY_DOWN):
            self.choice = (self.choice + (1 if key == curses.KEY_DOWN else -1)) % len(popup)
        elif popup and key == "\t":
            self.take(popup[self.choice % len(popup)])
        elif popup and key in ("\n", "\r", curses.KEY_ENTER) and not more:
            offer = popup[self.choice % len(popup)]
            self.take(offer)
            if offer[3]:  # nothing more is needed
                self.send()
        elif key == "\x1b":
            if popup:
                self.closed = self.text
            elif self.chat.asks:
                self.chat.answer(None, self.session)
            elif self.chat.busy:
                self.session.interrupt()
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if more:
                self.insert("\n")
            else:
                self.send()
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            if self.cursor:
                self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
                self.cursor -= 1
        elif key == curses.KEY_DC:
            self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
        elif key == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
        elif key == curses.KEY_RIGHT:
            self.cursor = min(len(self.text), self.cursor + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            self.cursor = 0
        elif key in (curses.KEY_END, "\x05"):
            self.cursor = len(self.text)
        elif key == "\x15":
            self.text, self.cursor = "", 0
        elif key in (curses.KEY_UP, curses.KEY_SR):
            self.scroll += 1
        elif key in (curses.KEY_DOWN, curses.KEY_SF):
            self.scroll = max(0, self.scroll - 1)
        elif key == curses.KEY_PPAGE:
            self.scroll += 10
        elif key == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - 10)
        elif key == "\t":
            self.toggled = not self.toggled
        elif key == "\x12":
            self.limits_at = 0
        elif isinstance(key, str) and key.isprintable():
            self.insert(key)

    def insert(self, text):
        self.text = self.text[:self.cursor] + text + self.text[self.cursor:]
        self.cursor += len(text)
        self.choice = 0
        if self.narrow:
            self.toggled = False  # you are typing: back to where it shows

    def popup(self):
        if self.text == self.closed or self.cursor != len(self.text):
            return []
        return slash.offers(self.commands, self.text)

    def take(self, offer):
        self.text, self.cursor, self.choice = offer[0], len(offer[0]), 0

    def send(self):
        text = self.text.strip()
        if not text:
            return
        self.text, self.cursor, self.scroll = "", 0, 0
        text = {"/exit": "/quit", "/clear": "/new"}.get(text, text)
        command, words = slash.find(self.commands, text) if text[0] == "/" else (None, [])
        if command:  # also while a question waits: /diff before you say yes
            self.chat.add("you", text)
            shown = command.run(self, words)
            if shown:
                self.chat.add("note", shown)
        elif self.chat.asks:
            self.chat.answer(text, self.session)
        else:
            self.tell(text)

    def tell(self, text):
        self.chat.said(text)
        self.session.say(text)

    def new(self):
        self.session.close()
        self.session, self.chat = self.start(), Chat()
        self.chat.add("note", "a new conversation; jobs and limits are unchanged")

    def leave(self):
        self.quit(sure=time.monotonic() - self.leaving < 30)

    def quit(self, sure):
        """Leave at once if nothing would be cut off, else only when asked twice."""
        job = bool(self.live) or bool(self.job and self.job["status"] == "running")
        running = job or self.chat.busy
        if sure or not running:
            self.over = True
            return
        self.leaving = time.monotonic()
        what = "A job is running and will pause" if job else "The orchestrator is still answering"
        self.chat.add("note", f"{what}. Press Ctrl-C again (or /quit again) to leave.")

    # --- drawing

    def put(self, window, row, column, text, width, style=""):
        if width > 0:
            try:
                window.addnstr(row, column, text, width, self.style.get(style, 0))
            except curses.error:
                pass  # the last cell of the screen

    def draw(self, window):
        height, width = window.getmaxyx()
        window.erase()
        # Wide enough: the panel sits beside the chat and Tab hides it.
        # Narrow: Tab puts the panel in the chat's place.
        narrow = self.narrow = width < 76
        side = 0 if narrow or self.toggled else min(46, max(38, width * 2 // 5))
        if narrow and self.toggled:
            for row, (line, style) in enumerate(self.side_lines(height, width - 1)[:height - 1]):
                self.put(window, row, 0, line, width - 1, style)
            self.put(window, height - 1, 0, "Tab goes back", width - 1, "dim")
            window.refresh()
            return
        chat_width = max(1, width - side - (2 if side else 0))

        typed = wrap(self.text[:self.cursor] + "\x00" + self.text[self.cursor:],
                     max(10, chat_width - 1), "› ")
        cursor_row = next((i for i, line in enumerate(typed) if "\x00" in line), 0)
        start = max(0, cursor_row - 3)
        typed = typed[start:start + 4]
        bottom = height - len(typed) - 1  # the line above what you type

        role = self.settings.get("orchestrator") or {}
        about = f"{panel.short(role.get('model', ''))} {role.get('effort', '')}".strip()
        self.put(window, 0, 0, " · ".join(filter(None, [self.title, about])), chat_width, "head")
        lines = chat_lines(self.chat.entries, chat_width - 1)
        room = max(0, bottom - 1)
        self.scroll = min(self.scroll, max(0, len(lines) - room))
        end = len(lines) - self.scroll
        for row, (line, style) in enumerate(lines[max(0, end - room):end], 1):
            self.put(window, row, 0, line, chat_width, style)

        if self.chat.asks:
            status, style = "waiting for your answer · Esc dismisses", "ask"
        elif self.chat.busy:
            status, style = f"{self.chat.doing}… · Esc stops", "live"
        elif self.scroll:
            status, style = f"{self.scroll} lines back · ↓ returns", "dim"
        else:
            tab = "Tab limits and agents" if narrow else "Tab panel"
            status, style = f"{tab} · /new · /quit", "dim"
        self.put(window, bottom, 0, f"─ {status} ".ljust(chat_width, "─"), chat_width, style)

        popup = self.popup()
        if popup:  # over the bottom of the conversation
            count = min(len(popup), 14, max(0, bottom - 1))
            chosen_row = self.choice % len(popup)
            first = min(max(0, chosen_row - count + 1), len(popup) - count)
            wide = max(len(offer[1]) for offer in popup)
            for row, number in enumerate(range(first, first + count), bottom - count):
                _, label, about, _ = popup[number]
                if row == bottom - 1 and number < len(popup) - 1:
                    about = f"{about}  ↓ {len(popup) - 1 - number} more"
                self.put(window, row, 0, f"  {label:<{wide}}  {about}".ljust(chat_width),
                         chat_width, "pick" if number == chosen_row else "dim")

        place = (height - 1, 0)
        for row, line in enumerate(typed, bottom + 1):
            column = line.find("\x00")
            if column >= 0:
                place = (row, column)
                line = line.replace("\x00", "")
            self.put(window, row, 0, line, chat_width)

        if side:
            left = width - side
            for row in range(height):
                self.put(window, row, left - 1, "│", 1, "dim")
            for row, (line, style) in enumerate(self.side_lines(height, side - 1)[:height]):
                self.put(window, row, left + 1, line, side - 1, style)
        try:
            window.move(min(place[0], height - 1), min(place[1], width - 1))
        except curses.error:
            pass
        window.refresh()

    def side_lines(self, height, width):
        thinking = self.chat.doing if self.chat.busy else ""
        lines = (panel.limit_lines(self.limits.rows(), resets=height >= 36) + [("", "")]
                 + panel.tree_lines(self.settings, self.job, self.live, thinking, width))
        return [(clean(line).replace("\n", " "), style) for line, style in lines]

    def colours(self):
        curses.use_default_colors()
        pairs = {"you": curses.COLOR_CYAN, "live": curses.COLOR_GREEN,
                 "warn": curses.COLOR_YELLOW, "bad": curses.COLOR_RED,
                 "ask": curses.COLOR_YELLOW}
        for number, (name, colour) in enumerate(pairs.items(), 1):
            curses.init_pair(number, colour, -1)
            self.style[name] = curses.color_pair(number)
        self.style["ask"] |= curses.A_BOLD
        self.style["head"] = curses.A_BOLD
        self.style["dim"] = curses.A_DIM
        self.style["pick"] = curses.A_REVERSE

    # --- running

    def loop(self, window):
        curses.raw()  # Ctrl-C arrives as a key
        curses.set_escdelay(25)
        window.keypad(True)
        self.colours()
        seen = 0
        while not self.over:
            self.update()
            if self.asked != seen:
                seen = self.asked
                curses.flushinp()  # keys pressed before the question showed do not answer it
            self.draw(window)
            window.timeout(100)
            keys = []
            try:
                keys.append(window.get_wch())
                window.timeout(0)
                while len(keys) < 4000:
                    keys.append(window.get_wch())
            except curses.error:
                pass
            for number, key in enumerate(keys, 1):
                self.key(key, more=number < len(keys))


def run(start, limits, homes, settings, title, commands):
    locale.setlocale(locale.LC_ALL, "")
    screen = Screen(start, limits, homes, settings, title, commands)
    try:
        curses.wrapper(screen.loop)
    finally:
        print("Closing…", flush=True)
        screen.session.close()
