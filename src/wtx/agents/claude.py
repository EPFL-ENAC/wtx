"""Claude Code backend.

Writes <worktree>/.claude/settings.local.json and, when asked, an Explore
subagent that searches on a small model.

The settings are always built from the main checkout's wtx.toml and from the
baseline shipped with wtx. A feature branch must not be able to change the
permissions the agent working on it runs under.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
from collections.abc import Iterator
from datetime import datetime
from importlib import resources
from pathlib import Path

from ..proc import capture, which
from .base import PROMPT_FILE, PROMPT_SENT, RenderContext, write_file

SETTINGS_PATH = ".claude/settings.local.json"
EXPLORE_PATH = ".claude/agents/Explore.md"
# Loaded every session, same priority as .claude/CLAUDE.md, and not the repo's
# own CLAUDE.md, which is a human's file wtx must not touch.
RULES_PATH = ".claude/rules/wtx.md"

COMMENT = (
    "Written by wtx from the main checkout's wtx.toml. Edits here are lost on the "
    "next setup run, change wtx.toml instead. deny = never; ask = always prompts, "
    "even in auto mode, so it holds only real write-to-the-internet forms (never a "
    "bare interpreter: auto mode edits files through heredocs and would prompt on "
    "every edit); allow = skip the classifier for routine commands. curl runs in the "
    "sandbox like everything else, so it only reaches the allowed domains. `wtx curl` "
    "is the one command outside it, and it can only reach this worktree's own ports."
)

EXPLORE_AGENT = """---
name: Explore
description: Read-only search agent for broad fan-out searches across the repo. Use when answering means sweeping many files or directories and only the conclusion is needed, not the file contents.
model: {model}
tools: Bash, Glob, Grep, Read, NotebookRead, WebFetch, WebSearch, TodoWrite
---

You search the repository and report what you found. You never edit files.

Report back with file paths and line numbers, a short answer to the question
asked, and nothing else. Quote at most a few lines per file. If the answer is
not in the repository, say so instead of guessing.
"""


def worktree_rules(ctx: RenderContext) -> str:
    """What the agent cannot work out for itself.

    Its ports are picked per worktree, its servers run in tmux panes it cannot
    reach, and the only window it has into them is a log file. None of that is
    discoverable from the repository, so it is written down here. Kept short:
    this loads into every session.
    """
    from ..envfile import read_worktree

    env = read_worktree(ctx.root)
    is_main = ctx.root.resolve() == ctx.main.resolve()
    ports = []
    for f in ctx.cfg.ports.families:
        port = env.get(f.env_key) or (str(f.main) if is_main else "")
        if port:
            ports.append((f.name, port))
    logs = [p.name for p in ctx.cfg.panes.by_role("server") if p.log]
    lazy = [p.name for p in ctx.cfg.panes.on_demand]
    running = bool(ctx.cfg.panes.always_on)
    # Agents used to say "ready to land" with nothing committed, and land
    # refuses a dirty worktree. Every branch worktree gets this, even with no
    # servers. The main checkout holds the base branch: nothing lands from it.
    finishing = not is_main and ctx.branch not in ctx.cfg.repo.protected_branches
    if not ports and not logs and not lazy and not finishing:
        return ""

    out = [
        "# This worktree",
        "",
        f"Written by wtx. Branch `{ctx.branch}`, tmux session `{ctx.session}`.",
    ]
    if ports:
        first = ports[0][0]
        out += [
            "",
            "## Testing the app",
            "",
        ]
        if not lazy:
            out += [
                "The dev servers are already running, in tmux panes you cannot see or",
                "reach. Do not start them again. They listen on ports picked for this",
                "worktree alone:",
            ]
        else:
            # A server that waits is not running: saying it is sends the
            # agent to curl a port where nothing listens.
            out += [
                "The dev servers run in tmux panes you cannot see or reach. Some",
                "do not start with the session, see below. They listen on ports",
                "picked for this worktree alone:",
            ]
        out.append("")
        out += [f"- {name}: <http://127.0.0.1:{port}/>" for name, port in ports]
        out += [
            "",
            "`wtx curl <family> [path] [curl args]` is how you reach them. It fills",
            "in the port and never prompts, whatever the method:",
            "",
            "```sh",
            f"wtx curl {first} /api/health",
            f"wtx curl {first} /items -X POST -d @body.json",
            "```",
            "",
            "It is the way to test these servers from the shell. Plain `curl` runs",
            "in the sandbox and cannot reach a local port at all. `wtx curl` is the",
            "only way, and it only reaches the ports of this worktree. It takes one",
            "family and one path, and refuses flags that change the target.",
            "",
            "A browser opens these URLs fine. Claude in Chrome drives a real Chrome,",
            "outside the sandbox, so localhost is not blocked for it: open a URL",
            "from the list above. Read the page with `read_page` or `find`, and",
            "click by element ref, not by screen position. Take a screenshot only",
            "when the look of the page matters. Use the ports listed here only,",
            "the other ones belong to other agents.",
        ]
    if lazy:
        out += [
            "",
            "## Servers that are not started",
            "",
            "These servers do not start with the session. Each one waits in its",
            "own pane until someone starts it:",
            "",
        ]
        out += [f"- `{name}`" for name in lazy]
        out += [
            "",
            f"Start one only when you need it, with `wtx start {lazy[0]}`. It runs",
            "in its pane, with this worktree's ports and its log, and stays up",
            "until the session closes. Never run its command yourself: in the",
            "sandbox nothing can reach it. If `wtx start` says the server did not",
            "take the request, it runs already or the session is closed.",
        ]
        if running:
            out += ["", "The other servers are already running. Do not start them again."]
    if logs:
        out += [
            "",
            "## Server logs",
            "",
            "The panes are mirrored to files you can read:",
            "",
        ]
        out += [f"- `.wt-logs/{name}.log`" for name in logs]
        out += [
            "",
            f"Read them with `tail -n 50 .wt-logs/{logs[0]}.log`. Never `tail -f`,",
            "and never `grep` them without a line limit: they grow while you work.",
        ]
    if finishing:
        out += [
            "",
            "## Finishing",
            "",
            f"When the work is done, commit it on `{ctx.branch}`, then say it is",
            "ready to land. `wtx land` refuses a worktree with uncommitted changes,",
            "so work that is not committed cannot land. A human runs `wtx land`,",
            "not you.",
        ]
    return "\n".join(out) + "\n"


def _baseline() -> dict:
    text = resources.files("wtx.templates.claude").joinpath("settings.baseline.json").read_text()
    return json.loads(text)


def _dedup(items: list[str]) -> list[str]:
    out: list[str] = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def signing_sockets(main: Path) -> list[str]:
    """The agent socket git signs commits through, when this repo signs them.

    The sandbox refuses every unix socket it is not told about, so a signed
    commit failed with "can't connect to the gpg-agent". Making a signature
    needs the agent and nothing else: checking one opens ~/.gnupg/trustdb.gpg,
    which stays closed, and wtx never checks. macOS matches the real path and
    /var is a link to /private/var, so both spellings are listed.
    """
    if not main.is_dir():
        return []
    if capture(["git", "config", "--type=bool", "--get", "commit.gpgsign"], cwd=main) != "true":
        return []
    fmt = capture(["git", "config", "--get", "gpg.format"], cwd=main) or "openpgp"
    if fmt == "ssh":
        sock = os.environ.get("SSH_AUTH_SOCK", "")
    elif which("gpgconf"):
        sock = capture(["gpgconf", "--list-dirs", "agent-socket"])
    else:
        sock = ""
    return _dedup([sock, os.path.realpath(sock)]) if sock else []


def protected_branch_rules(branches: tuple[str, ...]) -> list[str]:
    """Deny pushing to a protected branch, in the spellings git accepts.

    This is the classifier layer. The real stop is the pre-push hook, which
    holds whatever the agent tries.
    """
    rules: list[str] = []
    for b in branches:
        rules += [f"Bash(git push * {b})", f"Bash(git push *:{b})"]
    return rules


# How much of the end of a conversation to read for its last message.
TAIL = 256 * 1024


def _records(lines: list[bytes]) -> Iterator[dict]:
    for line in lines:
        # The first line of a tail is cut, and the last one can be half written.
        with contextlib.suppress(ValueError):
            record = json.loads(line)
            if isinstance(record, dict):
                yield record


def _conversation_cwd(path: Path) -> str:
    """The directory a conversation started in.

    Read from the file: the folder name has a dash for every other character,
    so it does not give the path back.
    """
    with path.open("rb") as f:
        for line in f:
            for record in _records([line]):
                if isinstance(record.get("cwd"), str):
                    return record["cwd"]
    return ""


def _last_message(path: Path) -> float:
    """When the last message was written, 0 when there is none.

    Not the date of the file: Claude Code also writes to it with no new message,
    and a file can be two weeks younger than its last one. See docs/traps.md.
    """
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - TAIL))
        tail = f.read().splitlines()
        records = list(_records(tail))
        if size > TAIL and not any(r.get("type") in ("user", "assistant") for r in records):
            # One huge message at the end. Rare, so read it all.
            f.seek(0)
            records = list(_records(f.read().splitlines()))
    for record in reversed(records):
        if record.get("type") in ("user", "assistant"):
            with contextlib.suppress(KeyError, TypeError, ValueError):
                return datetime.fromisoformat(record["timestamp"]).timestamp()
    return 0.0


class ClaudeAgent:
    name = "claude"
    binary = "claude"

    # -- settings --------------------------------------------------------
    def build_settings(self, ctx: RenderContext) -> dict:
        cfg = ctx.cfg
        data = _baseline()
        perms = data["permissions"]

        perms["allow"] = _dedup(list(perms["allow"]) + list(cfg.permissions.allow))
        perms["ask"] = _dedup(list(perms["ask"]) + list(cfg.permissions.ask))
        perms["deny"] = _dedup(
            list(perms["deny"])
            + protected_branch_rules(cfg.repo.protected_branches)
            + list(cfg.permissions.deny)
        )

        if cfg.permissions.allowed_domains:
            domains = data["sandbox"]["network"]["allowedDomains"]
            data["sandbox"]["network"]["allowedDomains"] = _dedup(
                list(domains) + list(cfg.permissions.allowed_domains)
            )

        sockets = signing_sockets(ctx.main)
        if sockets:
            data["sandbox"]["network"]["allowUnixSockets"] = sockets

        extra_dirs: list[str] = []
        deny_write: list[str] = []
        allow_write: list[str] = []

        for r in ctx.read_repos:
            path = str(r.path)
            extra_dirs.append(path)
            # additionalDirectories grants read only. This makes the no-write
            # explicit at the classifier layer too. A deny on Edit also stops
            # file creation; Write path rules are ignored by Claude Code.
            perms["deny"].append(f"Edit(//{path.lstrip('/')}/**)")
            deny_write.append(f"{path}/**")

        for r in ctx.pair_repos:
            path = str(r.path)
            extra_dirs.append(path)
            perms["allow"].append(f"Edit(//{path.lstrip('/')}/**)")
            allow_write.append(path)

        if extra_dirs:
            perms["additionalDirectories"] = _dedup(extra_dirs)
        if deny_write:
            data["sandbox"].setdefault("filesystem", {})["denyWrite"] = _dedup(deny_write)
        if allow_write:
            # Only written when something is paired. The worktree itself is
            # listed first so this still works if a project-level list replaces
            # the machine-level one instead of extending it.
            fs = data["sandbox"].setdefault("filesystem", {})
            fs["allowWrite"] = _dedup([str(ctx.root), *allow_write])

        # The agent sees its own worktree, not the secrets and not the other
        # worktrees. The worktree itself lives under <main>/.claude/worktrees,
        # so "." is allowed back. The Read rules cover the Read tool, which
        # does not go through the sandbox.
        main = str(ctx.main)
        fs = data["sandbox"].setdefault("filesystem", {})
        fs["denyRead"] = _dedup([f"{main}/secrets", f"{main}/.claude/worktrees"])
        fs["allowRead"] = ["."]
        perms["deny"] = _dedup(
            perms["deny"]
            + [
                f"Read(//{main.lstrip('/')}/secrets/**)",
                f"Read(//{main.lstrip('/')}/.claude/worktrees/*/secrets/**)",
            ]
        )

        out: dict = {"_comment": COMMENT}
        if ctx.model:
            out["model"] = ctx.model
        env: dict[str, str] = {}
        if cfg.agent.subagent_model:
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = cfg.agent.subagent_model
        if env:
            out["env"] = env
        # ctx.effort, not cfg.agent.effort: the file has to say the same thing
        # as the --effort flag on the command line, or a `claude` started by
        # hand in this worktree runs at another level than the pane does.
        if ctx.effort:
            out["effortLevel"] = ctx.effort
        if cfg.agent.auto_compact_window:
            out["autoCompactWindow"] = cfg.agent.auto_compact_window
        if cfg.agent.disabled_mcp_servers:
            out["disabledMcpServers"] = list(cfg.agent.disabled_mcp_servers)
        out["permissions"] = perms
        out["sandbox"] = data["sandbox"]
        return out

    def render_settings(self, ctx: RenderContext) -> list[Path]:
        payload = json.dumps(self.build_settings(ctx), indent=2) + "\n"
        written = write_file(ctx.root / SETTINGS_PATH, payload)

        rules = worktree_rules(ctx)
        if rules:
            written += write_file(ctx.root / RULES_PATH, rules)

        model = ctx.cfg.agent.explore_agent_model
        if model:
            written += write_file(ctx.root / EXPLORE_PATH, EXPLORE_AGENT.format(model=model))
        return written

    # -- conversations ---------------------------------------------------
    def last_used(self) -> dict[Path, float]:
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        found: dict[Path, float] = {}
        for path in (home / "projects").glob("*/*.jsonl"):
            # Another session can delete or write a file while we read.
            with contextlib.suppress(OSError):
                when = _last_message(path)
                cwd = _conversation_cwd(path) if when else ""
                if cwd:
                    found[Path(cwd)] = max(when, found.get(Path(cwd), 0.0))
        return found

    # -- running ---------------------------------------------------------
    def launch_cmd(self, ctx: RenderContext, *, brief: bool) -> str:
        """What the agent pane runs.

        With a brief, rename it first so a session recreated later resumes the
        conversation instead of firing the same brief twice. Without one, resume
        the checkout's last conversation; a fresh worktree has none and claude
        exits nonzero, so a new conversation starts.

        A build brief is a plan approved from outside the pane (git-board), or
        a note to an implementer already at work. Either way the conversation
        that holds the plan goes on, with the brief as its next message: the
        agent's own, when a hook told wtx its id, else the checkout's newest.
        No `|| claude ...` after it: a resume that fails (the agent crashed,
        the person quit) would start a second conversation on the same brief.
        The branch is decided here, before anything runs.
        """
        if brief:
            flags = self._flags(ctx)
            if ctx.phase == "build":
                resume = f"-r {shlex.quote(ctx.conversation)}" if ctx.conversation else "--continue"
                return f'mv {PROMPT_FILE} {PROMPT_SENT} && claude {resume}{flags} "$(cat {PROMPT_SENT})"'
            return f'mv {PROMPT_FILE} {PROMPT_SENT} && claude{flags} "$(cat {PROMPT_SENT})"'
        flags = f" --model {ctx.model}" if ctx.model else ""
        return f"claude{flags} --continue || claude{flags}"

    def _flags(self, ctx: RenderContext) -> str:
        flags = ""
        if ctx.model:
            flags += f" --model {ctx.model}"
        if ctx.permission_mode:
            flags += f" --permission-mode {ctx.permission_mode}"
        if ctx.effort:
            flags += f" --effort {ctx.effort}"
        return flags

    def handoff_cmd(self, ctx: RenderContext, *, session: str, prompt: str) -> str:
        """Carry on the planning conversation on the implementation model.

        Resuming keeps everything the planner read while writing the plan, so
        the implementation does not pay to read it again. --model and
        --permission-mode override what a resumed session would restore.
        """
        return f"claude -r {shlex.quote(session)}{self._flags(ctx)} {shlex.quote(prompt)}"

    def review_cmd(self, ctx: RenderContext, *, prompt: str) -> list[str]:
        """One headless turn at the end of the checkout's last conversation.

        Forked and not saved: the pane's own `claude --continue` must find the
        real conversation next time, not this side trip. Hooks off: a Stop from
        here would tell the human the session waits on them. --allowedTools
        takes several values, so a single-value flag must follow it or it
        swallows the prompt.
        """
        from ..review import SIDECAR_SCHEMA

        argv = [
            "claude",
            "-p",
            "--continue",
            "--fork-session",
            "--no-session-persistence",
            "--allowedTools",
            "Bash(git diff *)",
            "Bash(git log *)",
            "Bash(git show *)",
            "--settings",
            json.dumps({"disableAllHooks": True}),
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(SIDECAR_SCHEMA),
        ]
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.effort:
            argv += ["--effort", ctx.effort]
        return [*argv, prompt]

    def review_result(self, stdout: str) -> str:
        """--output-format json wraps the answer. With --json-schema it is in
        structured_output, already parsed. Without, it is the text in result."""
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout
        if not isinstance(data, dict):
            return stdout
        if isinstance(data.get("structured_output"), dict):
            return json.dumps(data["structured_output"])
        return str(data.get("result", ""))

    def hook_fragment(self) -> dict:
        """Machine-level hooks. Project settings files cannot carry hooks, and
        these must run outside the Bash sandbox to reach tmux anyway.

        ExitPlanMode fires once the human has accepted the plan, which is the
        one moment wtx can swap the model without losing anything. See
        orchestrate.py.
        """

        def entry(matcher: str, command: str) -> dict:
            return {
                "matcher": matcher,
                "hooks": [{"type": "command", "command": command}],
            }

        return {
            "Notification": [
                entry("permission_prompt", "wtx notify permission"),
                entry("idle_prompt", "wtx notify idle"),
            ],
            "Stop": [entry("*", "wtx notify stop")],
            "SessionStart": [entry("*", "wtx notify start")],
            # Takes a plain session (no tmux) off the list. A wtx session
            # ignores it, see notify.handle.
            "SessionEnd": [entry("*", "wtx notify end")],
            "UserPromptSubmit": [entry("*", "wtx notify running")],
            "PostToolUse": [entry("ExitPlanMode", "wtx handoff")],
        }
