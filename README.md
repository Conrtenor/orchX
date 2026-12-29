# orchX

You talk to Opus on orchX's own screen. It gives orders to a pair, Sonnet and Sol, who plan
together and run Sol workers. Any agent under Opus may be Claude or ChatGPT. It runs on your
subscriptions, or on an API key of yours if you choose one.

## Use

Go into any project folder and run it:

```bash
orchX
```

| Command | What it does |
| :--- | :--- |
| `orchX` | start in the current folder |
| `orchX plain` | the same, on Claude Code's screen instead of orchX's |
| `orchX --also ~/other` | let the same Opus take a second project, with its own pair |
| `orchX settings` | models, effort levels and limits |
| `orchX accounts` | the sign-ins and API keys agents run on |
| `orchX diff` | read a job's changes yourself, in another terminal |
| `orchX map` | what the workers have written down about where things are |
| `orchX skills` | the skills the planner can hand to workers |

`orchX` is a shortcut in `~/.local/bin` to `orchX.py`. Make it once, from this folder:

```bash
ln -s "$PWD/orchX.py" ~/.local/bin/orchX
```

Opus follows your global `CLAUDE.md`, so it may name an effort level and wait: set it with
`/effort high` (or another level).

## Commands

Type `/` on orchX's screen and the list pops up. Arrows choose, Tab or Enter take one, and it
goes on to offer roles, models and levels. What you change is saved, as in `orchX settings`.

| Command | Does |
| :--- | :--- |
| `/model [role] <model>` | change a model; without a role, Opus's seat, at once |
| `/effort [role] <level>` | change an effort level, the same way |
| `/set <name> <number>` | rounds, token limit, minutes per agent and the other numbers |
| `/settings` | show every setting |
| `/limits` | read the usage limits again |
| `/accounts` | the sign-ins and keys in use |
| `/use claude\|chatgpt subscription\|key` | what each provider's agents run on |
| `/diff [job]`, `/map`, `/skills` | as the `orchX` commands of the same name |
| `/new`, `/compact`, `/context` | the conversation: start over, shorten it, see what fills it |
| `/quit` | leave |

A change to another role counts from the next job; one already running keeps what it had.

## The screen

The conversation is on the left. On the right:

- **Limits:** how much of the 5-hour and weekly limit each Claude and ChatGPT account has
  used; a provider on a key says "billed per use" instead. `▸` marks the account that takes the next agent. Read every 2 minutes and after each
  answer; no model is called for it. Reset times show when the window is tall enough.
- **Agents:** the orchestrator, the pair and the checkers under it, and the tasks the pair
  handed down. `●` is at work now, with its account number, what it is doing and for how long.
  Below it, the job's latest events.

| Key | Does |
| :--- | :--- |
| Enter | send |
| Esc | stop Opus (a running job keeps running), or dismiss a question |
| ↑ ↓, Page Up, Page Down | scroll the conversation |
| Tab | hide the panel; in a window under 76 columns, show it |
| Ctrl-R | read the limits again |
| Ctrl-C twice | leave; a running job pauses and can be resumed |

Before anything is merged, thrown away or let in, the screen asks. Only `y` and Enter allow
it; anything you had half typed is set aside first. To copy text with the mouse, hide the
panel with Tab.

Anything after `--` goes to Claude Code, so `orchX -- --continue` reopens the last
conversation (its earlier messages are remembered but not drawn again). Your folder's own
`.claude` settings are not loaded on this screen, because Claude Code would not ask first
whether you trust them.

## Who does what

| Layer | Agent | Does | Internet |
| :--- | :--- | :--- | :--- |
| 1 | Opus 5.6 medium | talks to you, gives orders, decides disagreements. No file or shell tools | search |
| 2 | Sonnet 5.6 medium | checks the plan against the order, reports upward, judges doubtful code | search |
| 2 | Sol 6.2 medium | plans, assigns files, orders fixes, fetches, judges doubtful code | search |
| 2 | Terra 6.1 medium | first reader of code from outside | none |
| 2 | Haiku 5.5 | second reader of code from outside | none |
| 3 | Sol 6.2 low | workers: read and change code | none |
| 3 | Sol 6.2 low | reviewer: reads the change and runs the tests | none |

Layers 1 and 2 never read your code. Either of the pair may stop a worker they think will
break something. Small fixes go round again without bothering you. Nothing reaches your
project until you approve the merge: the screen asks you.

## Claude or ChatGPT

Every role below the orchestrator takes either. The model's name decides which tool runs it:

```text
/model worker claude-sonnet-5-6
```

Workers and the reviewer also take several models, and their agents use them in turn, so
Claude and ChatGPT work side by side:

```text
/model worker gpt-6.2-sol claude-sonnet-5-6
```

A role with several models shares one effort level, so pick one that all of them have. The
orchestrator is always Claude: it is Claude Code with orchX's tools.

## Several accounts

Up to 5 for each. Each time an agent starts, it takes that provider's next signed-in account:
1, 2, 3 ... and back to 1. An account that has hit its limit is passed over; a job pauses only
when all of them have.

```bash
orchX accounts add chatgpt
```

```bash
orchX accounts add claude
```

Open the link it prints in a private window and sign in with the next account. ChatGPT may ask
you to switch on device code sign-in in its security settings first.

- Account 1 is your usual sign-in. The others are kept in `~/.codex-2` ... and `~/.claude-2` ...
  To take one out, delete its folder.
- The orchestrator always uses your usual Claude sign-in.
- Cached tokens are cheap only on the account that saw the text before, so switching accounts
  may raise the total a little.
- Check OpenAI's and Anthropic's terms: using several accounts to get around limits may not be
  allowed.

## API keys

Instead of a subscription, a provider can run on an API key of yours, billed per use.

```bash
orchX accounts key claude
```

```bash
orchX accounts key chatgpt
```

Saving a key changes nothing until you choose it, with `/use claude key` or in `orchX
settings`. `/use claude subscription` goes back, and `orchX accounts forget claude` removes the
key.

- Claude's key is kept in your Keychain, ChatGPT's by Codex in `~/.codex-key`. orchX writes
  neither into its own files, and no worker's command can read them.
- A used-up subscription never falls back to a key: only you switch to it.
- A key left in your shell (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) is ignored.
- A job still pauses at the token limit (`/set job_token_limit ...`). That counts tokens, not
  money.
- With Claude on a key, the orchestrator uses it too, from `/new` or your next start.

## When a service has trouble

If a service says it is at capacity or overloaded, or reports an error and then says nothing
for 2 minutes, that agent is started once more, on another account if there is one.

## What the agents are told

Every agent is sent its orders with each call, so it has nothing to look up, and it makes no
difference which model holds a role. The words are plain files in `orders/` that you can edit:

| File | Who gets it |
| :--- | :--- |
| `system.md` | everyone: the layers, who is above and below, how a job goes |
| `orchestrator.md`, `planner.md`, `communicator.md`, `worker.md`, `reviewer.md`, `mapper.md` | that role (a mapper runs as a worker) |
| `checker.md` | both code checkers |
| `judge.md`, `checkup.md`, `commit.md`, `find-code.md`, `find-file.md` | added for that one duty |

Write `$planner`, `$worker`, `$max_rounds` and the like for anything that comes from your
settings; it is filled in for you. Opus gets its orders when `orchX` starts, so restart it
after a change; the others get the current files at each call. Orders cost tokens on every
call (about 500 to 900), so keep them short.

## The map of your project

Workers write down what is where, a line for each file or folder, so that one starting fresh
does not have to search. The planner reads it too, to choose files and point workers at them.

- Before planning, a worker maps a project with more than 8 files that have no line. No file
  is asked about twice. Measured on 13 small files: 30 seconds, about 11,000 new tokens and
  21,000 cached. A large project costs more, once.
- Workers add or correct lines for what they touch. Lines about changes are kept when you merge.
- It is kept in `~/.orchx`, not in your project. Read it with `orchX map`.
- A file you change by hand keeps its old line until a worker touches it.

## Skills

No agent below the orchestrator uses a skill of its own accord. The planner can hand a worker skills from
your shelf, `~/.orchx/skills`, and that worker uses those and no others.

- `orchX skills` lists the shelf. To add one, put a folder with a `SKILL.md` there, or a
  shortcut to one. Delete it to take it off.
- The planner sees each one's name and the start of its description. The whole `SKILL.md` goes
  into that worker's task, so a long one costs tokens.
- A worker cannot ask you anything or start other agents, whatever a skill says.
- `orchX settings` sets the most one worker is handed (2). `0` turns the handout off.
- A worker on a Claude model may be unable to open a skill's other files.

## Git

You do not have to prepare the folder. When a job starts or merges, the pair sets up git if
there is none and commits whatever is uncommitted. Sol picks the message and what stays
out, from file names only. Opus tells you what was committed. You can also just ask Opus to
commit.

- Files that usually hold secrets (`.env`, `*.pem`, `*.key`, `.npmrc` and the like) are
  never added. They are listed in `.git/info/exclude`, so your own files are not changed.
  A secret under some other name can still be committed, and workers read what is committed.
- It refuses your home folder, Desktop, Documents, Downloads, a folder holding several
  projects, a half-done merge, and more than 5,000 files or 200 MB.
- Nothing is pushed anywhere. Your git hooks do not run.

## Getting things from outside

A worker that lacks a library, a piece of code or a file asks for it and stops.

1. Layer 2 gets it. Python and npm packages come from their official registries with
   everything they depend on, and downloading runs none of it.
2. Terra reads every line. If Terra calls it safe, Haiku reads it again.
3. Only what both call safe goes in. Anything else goes to the two reasoners, who read the
   doubted part and must **both** say yes.
4. If they do not, it stays out. Opus tells you why, and you can still let it in yourself.

Compiled files cannot be read by anyone, so a package that has some stays out until you
say yes. Pictures, sound and fonts go in unread if they really are what their names say.
Text an agent finds on the web and copies is read the same way.

Reading is not free. Measured: three very small libraries (`six`, `is-odd`, `is-number`) cost
46,000 tokens across the two readers, more than the rest of that job together. A popular
library will cost many times that. The same version is only paid for once.

The two readers are cheaper models and can miss things. What both call safe is never seen by
anyone else.

## What a worker can reach

Each works in its own copy (a git worktree). Its commands run inside Codex's sandbox:

- writes only to its copy and a throwaway home folder, and only its own files are kept;
- has no internet, and cannot reach this Mac's servers, your home network or your SSH agent;
- reads nothing else of yours, apart from what was brought in, the project's installed
  libraries, installed developer tools (Xcode, Homebrew, `/usr/local`) and the project's git
  history;
- gets no API keys or tokens from your shell.

The copy holds **committed files only**, plus the libraries you installed in the project:

- `node_modules` is cloned into the copy. It takes no disk space, and a worker's changes
  stay in the clone.
- A Python environment (a folder with `pyvenv.cfg`, such as `.venv`) is read where it is and
  cannot be changed. A project installed into it as "editable" is imported from the copy.

Libraries of other languages kept inside the project are not passed on. What is brought in
from outside is thrown away after the merge: if your project needs it from now on, install
it yourself.

Without internet, tests that start a local server fail. The setting "Workers reach" changes
this: `0` nothing (the default), `1` internet, `2` internet and this Mac. With `1` or `2`,
workers can fetch without anything being checked, and could send your code out.

A Claude worker runs its commands in the same sandbox, through one tool orchX gives it, so
the list above holds for it too. No sign-in to ChatGPT is needed for that, but the `codex`
command must be installed; without it a Claude worker can read and edit, not run. It reads and
edits files with Claude Code's own tools, which are held to its copy by Claude Code's
permissions. It gets none of your Claude settings, `CLAUDE.md`, skills or plugins.

## Limits

There is no cap on workers: one starts for each task the pair asks for, all at once. More
workers use your limits faster.

A job pauses at your token limit (new input plus output; cached is shown apart) or when a
limit is reached, and carries on when you ask. A worker that is stopped part-way does
not report what it used.
