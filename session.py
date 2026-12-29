"""The conversation with the orchestrator: Claude Code without its screen.

Session runs it and passes messages both ways. Chat turns what comes back into what is shown,
and your answers into what is sent back.
"""

import json
import queue
import re
import subprocess
import threading

# Claude Code with no screen of its own. Its questions come to us, and a folder's own settings
# are not loaded: without its screen Claude Code would not ask whether you trust them.
HEADLESS = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--permission-prompt-tool", "stdio",
            "--permission-mode", "default", "--setting-sources", "user"]
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text):
    """Text that cannot move the cursor or recolour your terminal."""
    return CONTROL.sub("", str(text).expandtabs(4))


class Session:
    def __init__(self, command, variables, folder):
        self.events = queue.Queue()
        self.process = subprocess.Popen(
            command, cwd=folder, env=variables, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            start_new_session=True)
        self.errors = ""
        self.numbers = 0
        self.threads = [threading.Thread(target=target, daemon=True)
                        for target in (self.read, self.read_errors)]
        for thread in self.threads:
            thread.start()

    def read(self):
        for line in self.process.stdout:
            try:
                self.events.put(json.loads(line))
            except ValueError:
                pass
        self.process.wait()
        self.threads[1].join(5)
        self.events.put({"type": "closed", "error": self.errors[-600:].strip()})

    def read_errors(self):
        for line in self.process.stderr:
            self.errors = (self.errors + line)[-4000:]

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            pass  # it has gone; "closed" says so

    def say(self, text):
        self.send({"type": "user", "message": {"role": "user", "content": text}})

    def control(self, **request):
        self.numbers += 1
        self.send({"type": "control_request", "request_id": f"orchx-{self.numbers}",
                   "request": request})

    def interrupt(self):
        self.control(subtype="interrupt")

    def set_model(self, model):
        """For this conversation only; it costs nothing."""
        self.control(subtype="set_model", model=model)

    def reply(self, request, response):
        self.send({"type": "control_response", "response": {
            "subtype": "success", "request_id": request, "response": response}})

    def close(self):
        """End it, which also ends the tool server and whatever jobs it is running."""
        try:
            self.process.stdin.close()
            self.process.wait(20)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        for thread in self.threads:
            thread.join(5)
        self.process.stdout.close()
        self.process.stderr.close()


def question_of(tool, given):
    """What you are asked before Claude Code runs a tool."""
    job = given.get("job", "?")
    if tool == "merge_job":
        return f"Merge job {job} into your project?  (read it first: /diff {job})"
    if tool == "discard_job":
        return f"Throw job {job} away? This cannot be undone."
    if tool == "allow_item":
        rest = ", ".join(f"{k}: {v}" for k, v in given.items() if k != "job")
        return f"Let this into job {job} although the checkers doubted it?  {rest}"
    return f"Allow {tool}?  {json.dumps(given)[:400]}"


class Chat:
    """entries: [kind, text] pairs; asks: what is waiting for your answer, oldest first."""

    def __init__(self):
        self.entries, self.asks = [], []
        self.busy, self.doing = False, ""
        self.streamed = False  # whether this turn has shown any answer yet
        self.limits = None  # the newest Claude limits that came with an answer

    def add(self, kind, text):
        self.entries.append([kind, clean(text)])
        del self.entries[:-2000]

    def said(self, text):
        self.add("you", text)
        self.busy, self.doing = True, "thinking"

    def event(self, event, session):
        kind = event.get("type")
        if kind == "stream_event":
            self.stream(event.get("event") or {})
        elif kind == "assistant":
            for block in event["message"].get("content", []):
                if block.get("type") == "tool_use":
                    self.tool(block["name"], block.get("input") or {})
        elif kind == "user":
            content = event["message"].get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result" and block.get("is_error"):
                    self.add("bad", self.words(block.get("content"))[:500])
        elif kind == "control_request":
            self.request(event, session)
        elif kind == "control_cancel_request":
            self.asks = [a for a in self.asks if a["id"] != event.get("request_id")]
        elif kind == "rate_limit_event":
            self.limits = event.get("rate_limit_info")
        elif kind == "result":
            self.busy, self.doing = False, ""
            if event.get("subtype") == "error_during_execution":
                self.add("note", "stopped")
            elif event.get("is_error"):
                self.add("bad", event.get("result") or event.get("subtype"))
            elif not self.streamed and event.get("result"):
                self.add("note", event["result"])  # a command like /effort answers only here
            self.streamed = False
        elif kind == "closed":
            self.busy, self.doing, self.asks = False, "", []
            self.add("bad", "Claude Code ended. /new starts it again. " + event.get("error", ""))

    @staticmethod
    def words(content):
        if isinstance(content, list):
            return " ".join(part.get("text", "") for part in content)
        return str(content)

    def stream(self, event):
        if event.get("type") == "message_start":
            self.busy, self.doing = True, "thinking"
        elif event.get("type") == "content_block_start":
            if event["content_block"].get("type") == "text":
                self.doing = "answering"
                self.add("opus", "")
        elif event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and self.entries:
                if self.entries[-1][0] != "opus":
                    self.add("opus", "")
                self.entries[-1][1] += clean(delta["text"])
                self.streamed = True

    def tool(self, name, given):
        name = name.removeprefix("mcp__orchx__")
        self.doing = "waiting for the job" if name == "wait_job" else name
        if name == "AskUserQuestion":
            return  # shown as a question
        detail = next((str(given[k]) for k in ("order", "message", "query", "url", "job")
                       if given.get(k)), "")
        self.add("tool", f"{name}  {' '.join(detail.split())[:300]}")

    def request(self, event, session):
        asked = event.get("request") or {}
        if asked.get("subtype") != "can_use_tool":
            session.send({"type": "control_response", "response": {
                "subtype": "error", "request_id": event.get("request_id"),
                "error": "orchX does not handle this"}})
            return
        ask = {"id": event["request_id"], "tool": asked["tool_name"],
               "input": asked.get("input") or {}, "at": 0, "answers": {}}
        self.asks.append(ask)
        if len(self.asks) == 1:
            self.show_ask()

    def show_ask(self):
        ask = self.asks[0]
        if ask["tool"] != "AskUserQuestion":
            self.add("ask", question_of(ask["tool"].removeprefix("mcp__orchx__"), ask["input"])
                     + "\nType y and press Enter to allow it, n to refuse.")
            return
        question = ask["input"]["questions"][ask["at"]]
        lines = [question["question"]]
        for number, option in enumerate(question.get("options", []), 1):
            about = option.get("description", "")
            lines.append(f"  {number}. {option['label']}" + (f"  - {about}" if about else ""))
        many = ", or several like 1,3" if question.get("multiSelect") else ""
        lines.append(f"Type a number{many}, or your own answer.")
        self.add("ask", "\n".join(lines))

    def answer(self, text, session):
        """Answer the oldest question with what you typed. None means you dismissed it."""
        ask = self.asks[0]
        if text is None:
            response = {"behavior": "deny", "message": "the user dismissed the question"}
        elif ask["tool"] != "AskUserQuestion":
            word = text.strip().lower()
            if not word:
                return
            if word in ("y", "yes"):  # nothing else lets it through
                response = {"behavior": "allow", "updatedInput": ask["input"]}
            else:
                reason = "" if word in ("n", "no") else f": {text.strip()}"
                response = {"behavior": "deny", "message": f"the user said no{reason}"}
        else:
            if not text.strip():
                return
            questions = ask["input"]["questions"]
            question = questions[ask["at"]]
            ask["answers"][question["question"]] = chosen(question, text.strip())
            ask["at"] += 1
            if ask["at"] < len(questions):
                self.add("you", text)
                self.show_ask()
                return
            response = {"behavior": "allow",
                        "updatedInput": {**ask["input"], "answers": ask["answers"]}}
        self.add("you", text if text is not None else "(dismissed)")
        session.reply(ask["id"], response)
        self.asks.pop(0)
        if self.asks:
            self.show_ask()


def chosen(question, text):
    """"2" or "1,3" as the labels of those options; anything else stays as you wrote it."""
    options = question.get("options", [])
    parts = [part.strip() for part in text.split(",")]
    if all(part.isdigit() and 0 < int(part) <= len(options) for part in parts):
        if len(parts) == 1 or question.get("multiSelect"):
            return ", ".join(options[int(part) - 1]["label"] for part in parts)
    return text
