"""Which session needs you.

A coding agent's hooks run in the agent's own process, outside the sandbox its
Bash tool calls run in, so they can reach the tmux socket and the desktop. That
is the whole trick: the agent itself cannot talk to tmux, its hooks can.

Two outputs per event:

- a state file under $XDG_RUNTIME_DIR/wtx, read by `wtx tmux-status` and by
  `wtx status`, so the state survives and can be shown for every session at
  once;
- the tmux session option @wtx_state, so a tmux format string can show it
  without running anything.

workmux keeps its own agent state, for its dashboard. wtx never reads it: wtx
has states workmux does not have (permission, idle, landed, the phase).

The hooks are machine wide, so they also fire for a plain `claude` that runs
in no tmux session. That one gets a state too, keyed `plain:<conversation>`,
and `wtx waiting` lists it with the others. Only the state and the banner:
nothing else here is for it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from . import git, tmux
from .context import session_name
from .proc import is_dry_run, say, which

# What an agent hook can report. "landed" is not one: only land.finish writes
# it, when a branch landed and its window waits for Enter to close it. "end"
# is the SessionEnd hook: the conversation is over (exit, /clear, /resume).
STATES = ("permission", "idle", "stop", "start", "running", "end")

EMOJI = {
    "permission": "\N{CLOSED LOCK WITH KEY}",
    "idle": "\N{SPEECH BALLOON}",
    "stop": "\N{WHITE HEAVY CHECK MARK}",
    "landed": "\N{WHITE HEAVY CHECK MARK}",
}

# What the user has to act on. running and start are just noise on a board.
# A landed session waits too: Enter in its land window closes it.
WAITING = ("permission", "idle", "landed")

# Set on an agent wtx runs headless (wtx review). Its hooks still fire, and a
# Stop from there must not say the session waits on the human.
HEADLESS_ENV = "WTX_HEADLESS"

# The key of an agent that runs in no tmux session: a plain `claude` in a
# terminal or an editor. A tmux session name cannot hold `:` (tmux turns it
# into a dash), so this key never names a tmux session, and a tmux session
# never takes the state of a plain one.
PLAIN = "plain:"


def plain_name(conversation: str) -> str:
    return f"{PLAIN}{conversation}"


def is_plain(session: str) -> bool:
    return session.startswith(PLAIN)


def state_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        d = Path(base) / "wtx"
        d.mkdir(parents=True, exist_ok=True)
        return d
    # No runtime dir (cron, ssh without a login session). A shared /tmp/wtx let
    # another user read the states and write handoff records that we then run.
    d = Path(tempfile.gettempdir()) / f"wtx-{os.getuid()}"
    d.mkdir(mode=0o700, exist_ok=True)
    if d.stat().st_uid != os.getuid():
        raise PermissionError(f"{d} belongs to another user, remove it or set XDG_RUNTIME_DIR")
    d.chmod(0o700)
    return d


def safe_name(name: str) -> str:
    """A file name for a session, one to one.

    Mapping every odd char to `-` made `repo/feat/login` and `repo/feat-login`
    share one state file, so one session's state showed on the other.
    Percent-encoding cannot collide.
    """
    return quote(name, safe="-._")


def _old_safe_name(name: str) -> str:
    """The name an older wtx used, so its files are still read and cleared."""
    return "".join(c if c.isalnum() or c in "-._" else "-" for c in name)


def state_file(session: str) -> Path:
    return state_dir() / f"{safe_name(session)}.json"


def _old_state_file(session: str) -> Path:
    return state_dir() / f"{_old_safe_name(session)}.json"


def _load(path: Path) -> dict:
    """One state file. A missing or half written one reads as no state."""
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def read_state(session: str) -> dict:
    state = _load(state_file(session))
    if state:
        return state
    # A file an older wtx wrote. It may belong to a colliding session.
    old = _load(_old_state_file(session))
    return old if old.get("session") == session else {}


def all_states() -> dict[str, dict]:
    try:
        files = sorted(state_dir().glob("*.json"))
    except OSError:
        return {}
    states = (_load(f) for f in files)
    return {d["session"]: d for d in states if d.get("session")}


def live_states() -> dict[str, dict]:
    """The states of sessions that still exist, and only those.

    A session killed from tmux never runs settle, so its state file stays
    behind. Nothing wants a state whose session is gone, so drop it here, once,
    and clear the file with it.

    A plain session is not in tmux, so tmux cannot say it is gone. Its agent
    process can: SessionEnd does not fire on a kill or a crash.
    """
    states = all_states()
    for name in [n for n in states if is_plain(n) and not _alive(states[n])]:
        del states[name]
        settle(name)
    if not tmux.available():
        return states
    live = set(tmux.list_sessions())
    for name in [n for n in states if not is_plain(n) and n not in live]:
        del states[name]
        clear_state(name)
    return states


def write_state(session: str, state: str, message: str = "", **extra: object) -> None:
    """extra is for a plain session (where it runs, its process). A wtx
    session passes none, and its file keeps the four fields it always had."""
    payload = {
        "session": session,
        "state": state,
        "since": time.time(),
        "message": message[:400],
        **extra,
    }
    with contextlib.suppress(OSError):
        state_file(session).write_text(json.dumps(payload))


def conversation_file(session: str) -> Path:
    """Beside the state file, but not *.json: those are states."""
    return state_dir() / f"{safe_name(session)}.conversation"


def remember_conversation(session: str, conversation: str) -> None:
    """The agent's own conversation id, from its latest hook.

    `wtx brief --build` resumes exactly that one with `claude -r`. The
    alternative, `claude --continue`, takes the checkout's newest conversation,
    and that is not always the agent's: a memory plugin runs `claude -p` side
    sessions in the same directory, and one that ran after the agent's last
    turn would win. Settle never clears this: an agent at work has no state
    and still has a conversation. Teardown does.
    """
    with contextlib.suppress(OSError):
        conversation_file(session).write_text(conversation)


def conversation(session: str) -> str:
    try:
        return conversation_file(session).read_text().strip()
    except OSError:
        return ""


def forget_conversation(session: str) -> None:
    with contextlib.suppress(OSError):
        conversation_file(session).unlink(missing_ok=True)


PHASES = ("plan", "build")


def phase_file(session: str) -> Path:
    """Beside the state file, but not *.json: those are states."""
    return state_dir() / f"{safe_name(session)}.phase"


def remember_phase(session: str, phase: str) -> None:
    """plan or build, for the agent's status line. See statusline.py.

    The agent pane cannot say it: a resumed conversation does not know it was
    briefed, and plan mode is not in what Claude Code gives the status line.
    """
    if phase not in PHASES or is_dry_run():
        return
    with contextlib.suppress(OSError):
        phase_file(session).write_text(phase)


def phase(session: str) -> str:
    try:
        value = phase_file(session).read_text().strip()
    except OSError:
        return ""
    return value if value in PHASES else ""


def forget_phase(session: str) -> None:
    with contextlib.suppress(OSError):
        phase_file(session).unlink(missing_ok=True)


def nudge_file(session: str) -> Path:
    """Marks a session already sent back once to commit. Not *.json either."""
    return state_dir() / f"{safe_name(session)}.nudged"


def forget_nudge(session: str) -> None:
    with contextlib.suppress(OSError):
        nudge_file(session).unlink(missing_ok=True)


def busy_file(session: str) -> Path:
    """Marks an agent in the middle of a turn. Not *.json, those are states.

    No state file is not enough to tell: `start` clears the state too, and a
    fresh agent waiting for its first prompt has none either.
    """
    return state_dir() / f"{safe_name(session)}.busy"


def mark_busy(session: str) -> None:
    with contextlib.suppress(OSError):
        busy_file(session).write_text(str(int(time.time())))


def forget_busy(session: str) -> None:
    with contextlib.suppress(OSError):
        busy_file(session).unlink(missing_ok=True)


def is_busy(session: str) -> bool:
    """True from a prompt to the stop that ends its turn. auto-land waits for it."""
    try:
        return busy_file(session).exists()
    except OSError:
        return False


NUDGE_REASON = (
    "wtx: this worktree has uncommitted changes, and `wtx land` refuses them. "
    "If the work is finished, commit it on this branch now, then say it is ready "
    "to land. If it is not finished, or you are waiting on the human, say so in "
    "one line and stop."
)


def commit_nudge(where: Path, session: str, payload: dict) -> str:
    """What the Stop hook prints to send the agent back to commit, or "".

    Agents said "ready to land" with nothing committed, and land refuses a
    dirty worktree. Once per human turn and no more: the marker and
    stop_hook_active both stop a loop, and an agent that has a reason not to
    commit says so and is let through.
    """
    if not session or payload.get("stop_hook_active"):
        return ""
    if phase(session) == "plan":
        return ""  # a plan touches nothing, and plan mode cannot commit
    marker = nudge_file(session)
    if marker.exists():
        return ""
    from . import config as config_mod
    from . import context

    try:
        ctx = context.load(cwd=where)
    except (context.ContextError, config_mod.ConfigError):
        return ""
    if not ctx.is_worktree or ctx.session != session:
        return ""
    if not ctx.branch or ctx.branch in ctx.cfg.repo.protected_branches:
        return ""
    if git.is_clean(ctx.root):
        return ""
    with contextlib.suppress(OSError):
        marker.write_text(str(int(time.time())))
    return json.dumps({"decision": "block", "reason": NUDGE_REASON})


def clear_state(session: str) -> None:
    with contextlib.suppress(OSError):
        state_file(session).unlink(missing_ok=True)
        old = _old_state_file(session)
        if _load(old).get("session") == session:
            old.unlink(missing_ok=True)


def settle(session: str) -> None:
    """The session stopped waiting: drop the state, the mark and the banner.

    Closing the banner is what keeps the desktop list short. Left alone, every
    permission prompt of the day piles up in it.
    """
    clear_state(session)
    close_desktop(session)
    # tmux reads `=plain:<id>` as session "plain", window "<id>".
    if not is_plain(session) and tmux.available():
        tmux.set_session_option(session, tmux.STATE_OPTION, "")


# ---------------------------------------------------------------------------
# resolving which session a hook came from


def repo_name_for(main: Path) -> str:
    """The name the session was built from: wtx.toml's, or the origin URL's.

    Guessing from the URL alone gives a different session name in a repo that
    sets [repo].name, and then a hook cannot find its own session.
    """
    from . import config as config_mod

    path = main / config_mod.CONFIG_NAME
    if path.is_file():
        try:
            return config_mod.load(path).repo.name or git.repo_name(main)
        except config_mod.ConfigError:
            pass
    return git.repo_name(main)


def session_for(cwd: Path) -> str:
    """The session name for the directory a hook reported.

    First the name the branch implies, then, if there is no such session, a scan
    of every pane for one sitting in that directory.

    The branch is read from the directory, not from `WT_BRANCH`. That variable
    holds whatever the shell that started the pane exported, which is another
    worktree's branch as soon as an agent is launched from one. It is only a
    fallback for a checkout git cannot name (a detached head).
    """
    if not tmux.available():
        return ""
    main = git.main_checkout(cwd)
    branch = ""
    if main is not None:
        branch = git.current_branch(cwd) or os.environ.get("WT_BRANCH", "")
    if main is not None and branch:
        name = session_name(repo_name_for(main), branch)
        if tmux.has_session(name):
            return name
    out = tmux.out(["list-panes", "-a", "-F", "#{session_name}\t#{pane_current_path}"])
    target = str(cwd.resolve())
    for line in out.splitlines():
        name, _, path = line.partition("\t")
        if path and Path(path).resolve(strict=False).as_posix() == target:
            return name
    return ""


def payload_from_stdin() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except OSError:
        return {}
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


# ---------------------------------------------------------------------------
# an agent outside tmux

# What can sit between the agent and its hook. Claude Code runs a hook with
# `sh -c`, and a `wtx` wrapper script would add one more.
SHELLS = ("sh", "bash", "dash", "zsh", "fish")


def _read_stat(pid: int) -> tuple[str, int, int] | None:
    """The name, the parent and the start time of a process, from /proc.

    The name is between the first `(` and the last `)`, and it can hold
    spaces and brackets itself. So the rest is split after the last one.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    head, _, rest = raw.rpartition(")")
    fields = rest.split()
    if "(" not in head or len(fields) < 20:
        return None
    try:
        return head.partition("(")[2], int(fields[1]), int(fields[19])
    except ValueError:
        return None


def _pid_namespace() -> str:
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return ""


def agent_pid() -> tuple[int, int]:
    """The agent process that ran this hook, and its start time. (0, 0) when
    there is no /proc to ask.

    The parent of the hook is not always the agent: it can be the `sh -c`
    that ran the hook line, and that shell is gone a moment later.
    """
    pid = os.getppid()
    for _ in range(4):
        stat = _read_stat(pid)
        if stat is None:
            return 0, 0
        name, parent, born = stat
        if name not in SHELLS:
            return pid, born
        pid = parent
    return 0, 0


def _alive(data: dict) -> bool:
    """Is the agent of a plain state still running? True when nobody can tell.

    A pid alone says nothing, pids are reused: the start time must match too.
    And the agent's Bash sandbox has a pid namespace of its own, where every
    other process is hidden: from there each plain session would look dead
    and lose its state. So only a reader in the hook's namespace judges.
    """
    pid = data.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return True  # only SessionEnd removes it
    if not data.get("pidns") or data.get("pidns") != _pid_namespace():
        return True
    stat = _read_stat(pid)
    return stat is not None and stat[2] == data.get("born")


def _label(cwd: str) -> str:
    """The folder of a plain session, short: `~` for the home."""
    if not cwd:
        return "?"
    path, home = Path(cwd), Path.home()
    if path == home:
        return "~"
    if path.is_relative_to(home):
        return "~/" + path.relative_to(home).as_posix()
    return cwd


def label(session: str, data: dict) -> str:
    """What a human reads for a session: its tmux name, or a plain one's folder."""
    return _label(str(data.get("cwd", ""))) if is_plain(session) else session


def _handle_plain(state: str, where: Path, payload: dict) -> int:
    """A hook from an agent in no tmux session: a plain `claude`.

    Only the state and the banner. The commit nudge, the handoff and auto-land
    are about a wtx worktree and its tmux session, and a plain session has
    neither. That is why handle returns here and never falls through.
    """
    conversation_id = str(payload.get("session_id", ""))
    if not conversation_id:
        # Nothing to key a state on. The banner, as before.
        if state not in ("start", "running", "end"):
            _spawn_desktop(where.name, state, str(payload.get("message", "")), cwd=where)
        return 0
    key = plain_name(conversation_id)
    if state in ("start", "running", "end"):
        # settle clears the state file first, then the banner: SessionEnd has
        # 1.5 s, and the file is what the list reads.
        settle(key)
        return 0
    message = str(payload.get("message", ""))
    pid, born = agent_pid()
    write_state(
        key,
        state,
        message,
        cwd=str(where),
        conversation=conversation_id,
        pid=pid,
        born=born,
        pidns=_pid_namespace() if pid else "",
    )
    _spawn_desktop(key, state, message, cwd=where, title=where.name)
    return 0


def handle(state: str, *, cwd: Path | None = None) -> int:
    """Called by the agent's hook. Reads the hook payload on stdin."""
    if state not in STATES:
        return 2
    if os.environ.get(HEADLESS_ENV):
        return 0
    if is_dry_run():
        say(f"would record {state} and notify the desktop")
        return 0
    payload = payload_from_stdin()
    where = Path(payload.get("cwd") or cwd or Path.cwd())
    session = session_for(where)
    if not session:
        return _handle_plain(state, where, payload)
    if state == "end":
        # A wtx session keeps its state when its agent exits: land.finish
        # writes "landed" and then the agent quits, and a handoff kills the
        # old agent after the new one started. Teardown clears it.
        return 0
    message = str(payload.get("message", ""))
    conversation_id = str(payload.get("session_id", ""))
    if conversation_id:
        remember_conversation(session, conversation_id)

    if state in ("start", "running"):
        settle(session)
        # A new turn: the agent may be sent back to commit once more.
        forget_nudge(session)
        if state == "running":
            mark_busy(session)
        elif payload.get("source") != "compact":
            # A compaction starts a session in the middle of a turn.
            forget_busy(session)
        return 0

    if state == "idle":
        # It waits on the human. A turn cut short with Esc fires no stop.
        forget_busy(session)

    if state in ("stop", "idle"):
        # An accepted plan waiting for its implementation model: the session is
        # not waiting on the human, it is about to start work.
        from . import orchestrate

        if orchestrate.drain(session):
            settle(session)
            return 0

    if state == "stop":
        nudge = commit_nudge(where, session, payload)
        if nudge:
            # The agent goes on working: no state, no banner.
            print(nudge)
            return 0
        forget_busy(session)
        from . import autoland

        if autoland.resume(session):
            # The land runs again: the session does not wait on the human.
            settle(session)
            return 0

    write_state(session, state, message)
    if tmux.available():
        tmux.set_session_option(session, tmux.STATE_OPTION, state)
    _spawn_desktop(session, state, message, cwd=where)
    return 0


def _spawn_desktop(session: str, state: str, message: str, *, cwd: Path, title: str = "") -> None:
    """Fork the desktop notification so the hook returns straight away.

    session keys the banner (its id file), title is what the banner shows.
    A plain session's key is no name for a human, its folder is.
    """
    if which("notify-send") is None:
        return
    cmd = [
        sys.executable,
        "-m",
        "wtx.notify",
        "--worker",
        session,
        state,
        message,
        str(cwd),
        title or session,
    ]
    with contextlib.suppress(OSError):
        subprocess.Popen(  # noqa: S603
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


# ---------------------------------------------------------------------------
# the desktop notification

NOTIFY_DEST = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"

# Why a notification closed, from the freedesktop spec: 1 expired, 2 the user
# closed it, 3 CloseNotification was called, 4 undefined.
CLOSED_BY_USER = 2

# The terminals wtx knows, in the order it tries them: the desktop file GNOME
# should raise when the banner is clicked, and the flag that runs a command.
TERMINALS = (
    ("gnome-terminal", "org.gnome.Terminal", "--"),
    ("ptyxis", "org.gnome.Ptyxis", "--"),
    ("kitty", "kitty", ""),
    ("alacritty", "Alacritty", "-e"),
    ("x-terminal-emulator", "", "-e"),
    ("xterm", "xterm", "-e"),
)


def id_file(session: str) -> Path:
    return state_dir() / f"{safe_name(session)}.id"


def write_id(session: str, ident: str, pid: int) -> None:
    with contextlib.suppress(OSError):
        id_file(session).write_text(f"{ident} {pid}")


def read_id(session: str) -> tuple[str, int]:
    """The notification id and the worker pid last written for a session."""
    try:
        parts = id_file(session).read_text().split()
    except OSError:
        return "", 0
    ident = parts[0] if parts and parts[0].isdigit() else ""
    pid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return ident, pid


def _is_worker(pid: int) -> bool:
    """Is that pid still one of our workers?

    pids are reused, and a worker is killed by process group, so acting on a
    stale number would take down an unrelated group and its children with it.
    """
    if pid <= 0:
        return False
    try:
        return b"wtx.notify" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def _stop_worker(pid: int) -> None:
    """Kill a worker and the bus monitor it is waiting on.

    The worker is started with start_new_session, so its pid is also its
    process group: killing the group gets the gdbus child too.
    """
    if not _is_worker(pid):
        return
    with contextlib.suppress(OSError, ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)


def close_desktop(session: str) -> None:
    """Take a session's notification out of the desktop list.

    Without this every permission prompt leaves a banner behind. A day of
    agents fills the GNOME list, and a full list makes the shell crawl.
    """
    ident, pid = read_id(session)
    _stop_worker(pid)
    if ident and which("gdbus") is not None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    NOTIFY_DEST,
                    "--object-path",
                    NOTIFY_PATH,
                    "--method",
                    f"{NOTIFY_DEST}.CloseNotification",
                    ident,
                ],
                capture_output=True,
                timeout=5,
                check=False,
            )
    with contextlib.suppress(OSError):
        id_file(session).unlink(missing_ok=True)


def _desktop_entry() -> str:
    """The .desktop name the notification points at.

    Guessed from the terminals on PATH, which is wrong on a machine that has
    more than one installed. WTX_DESKTOP_ENTRY settles it.
    """
    forced = os.environ.get("WTX_DESKTOP_ENTRY", "").strip()
    if forced:
        return forced
    for name, entry, _ in TERMINALS:
        if entry and which(name):
            return entry
    return ""


def announce(title: str, body: str) -> None:
    """A one-shot banner about something with no session left to open: the end
    of a land. No worker, no id and no click, the session is gone. -e keeps
    it out of the list for ever.
    """
    if is_dry_run() or which("notify-send") is None:
        return
    args = ["notify-send", "-a", "wtx", "-e"]
    entry = _desktop_entry()
    if entry:
        args += ["-h", f"string:desktop-entry:{entry}"]
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(  # noqa: S603
            [*args, title, body], capture_output=True, check=False, timeout=10
        )


def _text(title: str, state: str, message: str) -> tuple[str, str]:
    icon = EMOJI.get(state, "")
    title = f"{icon} {title}".strip()
    body = message or {
        "permission": "waiting for permission",
        "idle": "waiting for you",
        "stop": "finished",
    }.get(state, state)
    return title, body


def _send(
    title: str, state: str, message: str, replace: str, *, action: bool = False
) -> tuple[str, str]:
    """Show the banner. Returns its id and what notify-send printed.

    Without action it carries none, on purpose: GNOME only raises the app named
    by desktop-entry when the notification has no default action. With one it
    emits ActionInvoked and nothing else, which is why clicking used to leave
    you on the wrong workspace. The click is caught on the bus instead, see
    _clicked. action=True is the fallback for a machine with no bus to watch.
    """
    title, body = _text(title, state, message)
    args = ["notify-send", "-p", "-a", "wtx"]
    if replace:
        args += ["-r", replace]
    if action:
        args += ["-A", "default=Open session"]
    entry = _desktop_entry()
    if entry:
        args += ["-h", f"string:desktop-entry:{entry}"]
    if state not in WAITING:
        # A finished run is worth a banner, not a line in the list for ever.
        args += ["-e"]
    args += [title, body]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    except OSError:
        return "", ""
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    ident = lines[0] if lines and lines[0].isdigit() else ""
    return ident, proc.stdout


def closed_reason(line: str, ident: str) -> int:
    """Why our notification closed, from one line of `gdbus monitor`.

    The line looks like:
      /org/freedesktop/Notifications: org.freedesktop.Notifications\
      .NotificationClosed (uint32 7, uint32 2)

    0 means the line is about something else.
    """
    if "NotificationClosed" not in line:
        return 0
    numbers = re.findall(r"uint32 (\d+)", line)
    if len(numbers) != 2 or numbers[0] != ident:
        return 0
    return int(numbers[1])


def _start_monitor() -> subprocess.Popen | None:
    """Watch the bus before the banner is sent, not after.

    Started first so a click on a banner that is already on screen (a replaced
    notification) is not missed in the gap.
    """
    if which("gdbus") is None or os.environ.get("WTX_NOTIFY_CLICK") == "0":
        return None
    try:
        return subprocess.Popen(  # noqa: S603
            [
                "gdbus",
                "monitor",
                "--session",
                "--dest",
                NOTIFY_DEST,
                "--object-path",
                NOTIFY_PATH,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return None


def _clicked(proc: subprocess.Popen, ident: str) -> bool:
    """Block until our notification closes. True when you closed it.

    GNOME sends the same reason for a click on the banner and for the x
    button, so both send you to the session. That is a fair trade: the session
    was waiting on you either way. WTX_NOTIFY_CLICK=0 turns it off.
    """
    if proc.stdout is None:
        return False
    for line in proc.stdout:
        reason = closed_reason(line, ident)
        if reason:
            return reason == CLOSED_BY_USER
    return False


def _end(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.terminate()
        proc.wait(timeout=2)


def worker(session: str, state: str, message: str, cwd: str = "", title: str = "") -> int:
    """The half that outlives the hook: show the banner, act on a click.

    One worker per session at a time. A new one kills the one it replaces, or
    every replaced notification leaves a process waiting on an id that is
    already gone, and a click then wakes several at once.
    """
    previous_id, previous_pid = read_id(session)
    _stop_worker(previous_pid)
    # Claim the file before sending, not after. A hook that fires in the gap
    # would otherwise read the pid of the worker just killed, and the banner
    # this one is about to raise would never be closed.
    write_id(session, previous_id, os.getpid())

    if which("gdbus") is None:
        # No bus to watch, so the banner carries the action itself. It costs
        # the focus: a notification with an action is not allowed to raise its
        # app, so a click only moves the tmux client. notify-send blocks until
        # then and prints the action name.
        ident, printed = _send(title or session, state, message, previous_id, action=True)
        if ident:
            write_id(session, ident, os.getpid())
        if "default" in printed:
            _open_session(session, cwd)
        return 0

    watcher = _start_monitor()
    try:
        ident, _ = _send(title or session, state, message, previous_id)
        if not ident:
            return 0
        write_id(session, ident, os.getpid())
        if watcher is not None and _clicked(watcher, ident):
            _open_session(session, cwd)
    finally:
        _end(watcher)
    return 0


def _open_terminal(args: list[str]) -> None:
    for name, _, flag in TERMINALS:
        if which(name):
            line = [name, *([flag] if flag else []), *args]
            subprocess.Popen(  # noqa: S603
                line,
                start_new_session=True,
            )
            return


def _open_session(session: str, cwd: str = "") -> None:
    if is_plain(session) or not tmux.available() or not tmux.has_session(session):
        # A plain session cannot be raised from here: see "Which session needs
        # you" in docs/features.md. A terminal in its folder is the best offer.
        if cwd:
            _open_terminal(["sh", "-c", f"cd {shlex.quote(cwd)} && exec ${{SHELL:-sh}}"])
        return
    pane = tmux.agent_pane_id(session)
    if pane:
        tmux.cmd(["select-pane", "-t", pane])
    if not tmux.focus_session(session):
        _open_terminal(["tmux", "attach-session", "-t", f"={session}"])


def status_line(max_items: int = 4) -> str:
    """One line for tmux status-right: the sessions waiting on you."""
    waiting = [
        (data.get("since", 0), label(name, data), data.get("state", ""))
        for name, data in live_states().items()
        if data.get("state") in WAITING
    ]
    if not waiting:
        return ""
    waiting.sort(reverse=True)
    parts = [f"{EMOJI.get(state, '')} {name}".strip() for _, name, state in waiting[:max_items]]
    more = len(waiting) - max_items
    if more > 0:
        parts.append(f"+{more}")
    return " ".join(parts)


def waiting(everything: bool = False) -> list[dict]:
    """Every session on the machine that waits for you, the longest wait first.

    wtx sessions of every repo and plain ones. everything adds the states
    that are not a wait (a finished run).
    """
    rows = []
    for name, data in live_states().items():
        state = data.get("state", "")
        if not everything and state not in WAITING:
            continue
        rows.append(
            {
                "session": name,
                "plain": is_plain(name),
                "label": label(name, data),
                "state": state,
                "since": data.get("since", 0),
                "message": data.get("message", ""),
                "cwd": data.get("cwd", ""),
                "conversation": data.get("conversation", ""),
            }
        )
    rows.sort(key=lambda row: row["since"])
    return rows


def main(argv: list[str]) -> int:  # pragma: no cover - process entry point
    if argv and argv[0] == "--worker":
        # _spawn_desktop is the only caller and always passes all five.
        return worker(*argv[1:6])
    return handle(argv[0] if argv else "idle")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
