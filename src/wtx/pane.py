"""What a pane runs when workmux opens a session.

workmux builds the panes and types one line in each: `eval "$(wtx pane NAME)"`.
That line asks wtx, at run time, what the pane is:

- workmux marks nothing on a pane, so the pane tags itself with @wt_role and
  its title. agent_pane_id, the handoff and the review paste find it that way.
  Every tmux command here names the pane with -t $TMUX_PANE: without a
  target, tmux takes the active pane of the session, not the one this runs in.
- a pane with `log = true` mirrors itself to .wt-logs/<name>.log before its
  command starts, so no first line is lost. The agent has no tmux socket, the
  file is how it sees a server.
- what it prints is the line to run: cd to the pane's folder, export
  .env.worktree, then the command.

Whether the agent pane starts on its brief, and on which side of the plan and
build handoff, is not in the workmux config: that file is the same for every
worktree. It travels in a one-shot launch record next to the state files,
written by ensure_session just before `workmux open`, read and deleted here.
No record means a plain session.

A server pane with `on_demand = true` does not run its command when the
session opens. It runs `wtx wait <name>` first, in a loop, see wait() below.
`wtx start` only drops a file the pane is watching. The command itself stays
the one this pane read from the main checkout's wtx.toml, so no caller can
choose what the pane runs, and `wtx start` needs no tmux and no way out of the
agent sandbox.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shlex
import sys
import time
from pathlib import Path
from typing import TextIO

from . import envfile, notify, tmux
from .agents import base as agents
from .agents.base import PROMPT_FILE
from .context import Ctx
from .proc import is_dry_run, warn, would_write


def launch_file(session: str) -> Path:
    """Beside the state files, but not named *.json: those are states."""
    return notify.state_dir() / f"{notify.safe_name(session)}.launch"


def write_launch(session: str, *, brief: bool, phase: str) -> None:
    """Say how the next agent pane of this session starts.

    Without a brief, any record left over from a failed open goes: a session
    opened later must not fire an old brief.
    """
    if is_dry_run():
        return
    if not brief:
        clear_launch(session)
        return
    with contextlib.suppress(OSError):
        launch_file(session).write_text(json.dumps({"brief": True, "phase": phase}))


def take_launch(session: str) -> dict:
    """Read and delete the record. Only the first agent pane gets the brief:
    the launch line moves PROMPT.md away, a second one would find nothing."""
    path = launch_file(session)
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        data = {}
    clear_launch(session)
    return data if isinstance(data, dict) else {}


def clear_launch(session: str) -> None:
    with contextlib.suppress(OSError):
        launch_file(session).unlink(missing_ok=True)


def tag(ctx: Ctx, pane_id: str, name: str, role: str, log: bool) -> None:
    """Mark this pane for wtx, and start its log. Always -t pane_id."""
    tmux.cmd(["select-pane", "-t", pane_id, "-T", name])
    tmux.cmd(["set-option", "-p", "-t", pane_id, tmux.ROLE_OPTION, role])
    tmux.cmd(["set-option", "-w", "-t", pane_id, "pane-border-status", "top"])
    if log:
        tmux.pipe_log(ctx.logs_dir, name, pane_id)


def script(ctx: Ctx, name: str, pane_id: str) -> str:
    """The shell code the pane evals. Empty when there is nothing to run."""
    pane = next((p for p in ctx.cfg.panes.panes if p.name == name), None)
    if pane is None:
        warn(f"no pane named {name} in the wtx.toml of {ctx.main}, plain shell")
        return ""
    if pane_id:
        tag(ctx, pane_id, pane.name, pane.role, pane.log)

    agent = None
    brief = False
    phase = ""
    if pane.role == "agent":
        try:
            agent = agents.get(ctx.agent_tool)
        except KeyError as exc:
            warn(str(exc))
            return ""
        launch = take_launch(ctx.session)
        brief = bool(launch.get("brief")) and (ctx.root / PROMPT_FILE).is_file()
        phase = str(launch.get("phase") or "plan") if brief else ""
    # No [[repos]] here: the launch line never reads them, and resolving them
    # can create a paired worktree, which a pane must not do.
    rctx = tmux.render_ctx(ctx, [], phase=phase)
    line = tmux.pane_command(ctx, pane, agent, rctx, brief=brief)
    load = envfile.load_snippet(ctx.cfg.owned_env_keys)
    folder = shlex.quote(str(ctx.root / pane.cwd))
    if pane.role == "server" and pane.on_demand:
        # .env.worktree is loaded once, before the loop, as for every pane.
        # Loaded again on each start, a line the agent wrote in it would run
        # outside the sandbox whenever the agent asks, not only when a human
        # opens the session.
        wait_line = f"wtx wait {shlex.quote(pane.name)}"
        return f"cd {folder} && {{ {load}; while {wait_line}; do {line}; done; }}\n"
    return f"cd {folder} && {{ {load}; {line}; }}\n"


def pane_id() -> str:
    return os.environ.get("TMUX_PANE", "")


# A request older than this is left over from a session that was not there to
# take it. It must not start a server in the next one.
STALE_AFTER = 30.0


def request_file(ctx: Ctx, name: str) -> Path:
    """The file `wtx start` drops and the pane's `wtx wait` takes.

    In .wt-logs/, which both ignore lists already hold, and which the agent
    can write from its sandbox.
    """
    return ctx.logs_dir / f"{name}.start"


def _take_request(path: Path) -> bool:
    """True when a fresh request was there. It is gone after this either way."""
    try:
        age = time.time() - path.lstat().st_mtime
    except OSError:
        return False
    try:
        path.unlink()
    except OSError:
        # Taken by someone else, or not a file at all: no request.
        return False
    return age <= STALE_AFTER


def _readable(stream: TextIO | None) -> bool:
    if stream is None or stream.closed:
        return False
    try:
        stream.fileno()
    except (OSError, ValueError):
        return False
    return True


def wait(ctx: Ctx, name: str, *, stdin: TextIO | None = None, poll: float = 0.5) -> int:
    """Hold an on demand server pane until someone starts it.

    The pane runs `while wtx wait NAME; do CMD; done`. This returns 0 on
    Enter in the pane or on a request from `wtx start`, and the pane runs its
    command. When the server stops, the pane waits again, so it can be
    started again. Ctrl-C here gives the shell back (130 from _guarded).
    """
    if not name or "/" in name or name.startswith("."):
        warn(f"{name!r} is not a pane name")
        return 1
    path = request_file(ctx, name)
    stream = sys.stdin if stdin is None else stdin
    watch = _readable(stream)
    hint = "Press Enter here, or run" if watch else "Run"
    print(f"wtx: {name} is not started. {hint} `wtx start {name}`.", flush=True)
    while True:
        if _take_request(path):
            print(f"wtx: starting {name}, asked by wtx start", flush=True)
            return 0
        if not watch:
            time.sleep(poll)
            continue
        ready, _, _ = select.select([stream], [], [], poll)
        if ready:
            if stream.readline() == "":
                # End of input is not an Enter. Keep waiting on the file.
                watch = False
                continue
            print(f"wtx: starting {name}", flush=True)
            return 0


def request_start(ctx: Ctx, name: str, *, timeout: float = 5.0, poll: float = 0.1) -> bool:
    """Ask the pane of an on demand server to start it. True when it did.

    False when nobody took the request: the server runs already, or the
    session is not open. The request is removed then, see STALE_AFTER.
    """
    path = request_file(ctx, name)
    if would_write(path):
        return True
    ctx.logs_dir.mkdir(parents=True, exist_ok=True)
    # A human runs this outside the sandbox, on a folder the agent can write.
    # Never follow a link it left there: remove the name, then create it new.
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(f"{time.time()}\n")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not os.path.lexists(path):
            return True
        time.sleep(poll)
    try:
        path.unlink()
    except FileNotFoundError:
        # Taken in the last moment.
        return True
    except OSError:
        pass
    return False
