"""The wtx command line."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
import tomllib
import traceback
from pathlib import Path

from . import (
    __version__,
    autoland,
    context,
    doctor,
    envfile,
    git,
    guard,
    machine,
    notify,
    orchestrate,
    recent,
    repos,
    review,
    tmux,
    workmux,
)
from . import (
    config as config_mod,
)
from . import (
    init as init_mod,
)
from . import (
    land as land_mod,
)
from . import (
    pane as pane_mod,
)
from . import (
    setup as setup_mod,
)
from . import (
    teardown as teardown_mod,
)
from .agents import base as agents
from .agents.base import PROMPT_FILE
from .hooks import (
    EVENTS,
    GO_AGENT_ENV,
    GO_ENV_KEYS,
    GO_LLM_ENV,
    GO_PLAN_EFFORT_ENV,
    GO_PLAN_MODEL_ENV,
    run_hook,
)
from .proc import CommandError, is_dry_run, say, set_dry_run, warn


class UserError(Exception):
    """Something the user can fix. Printed without a traceback."""


# ---------------------------------------------------------------------------
# helpers


def _main_checkout(cwd: Path | None = None) -> Path:
    here = (cwd or Path.cwd()).resolve()
    main = git.main_checkout(here)
    if main is None:
        raise UserError(f"{here} is not inside a git repository")
    return main


def _load_cfg(main: Path) -> config_mod.WtxConfig:
    """The repo's config, or a message the user can act on."""
    path = main / config_mod.CONFIG_NAME
    if not path.is_file():
        raise UserError(f"no {config_mod.CONFIG_NAME} in {main}. Run `wtx init` there first.")
    try:
        return config_mod.load(path)
    except config_mod.ConfigError as exc:
        raise UserError(str(exc)) from exc


def _load(cwd: Path | None = None) -> context.Ctx:
    try:
        return context.load(cwd=cwd)
    except context.ContextError as exc:
        raise UserError(str(exc)) from exc


def _require_valid(cfg: config_mod.WtxConfig) -> None:
    """Refuse to build a worktree from a config with problems.

    Setting one up wrong is worse than not setting it up: it writes permissions,
    installs a guard and starts servers from values nobody checked.
    """
    problems = config_mod.validate(cfg)
    if problems:
        joined = "\n  - ".join(problems)
        raise UserError(
            f"{config_mod.CONFIG_NAME} has problems, fix them first "
            f"(wtx config validate):\n  - {joined}"
        )


def _worktree_for(main: Path, cfg: config_mod.WtxConfig, branch: str) -> Path:
    """The worktree of a feature branch, for the commands that act on one."""
    # The main checkout holds a protected branch, so without this a brief
    # lands in it and an agent starts working there.
    if branch in cfg.repo.protected_branches:
        raise UserError(
            f"{branch} is protected. It stays in the main checkout, "
            "worktrees are for feature branches."
        )
    path = git.worktree_path_for(main, branch)
    if path is None:
        raise UserError(f"no worktree for {branch}")
    return path


def _write_prompt(
    path: Path, prompt: str, cfg: config_mod.WtxConfig, *, phase: str = "plan"
) -> None:
    """A brief is a file at the checkout root. The agent pane starts on it.

    With orchestration on, the planner is also told to mark the effort the
    implementation needs, so wtx knows how hard to start it. A build brief
    (the plan is approved) gets no such line: there is no plan to end.
    """
    candidate = Path(prompt).expanduser()
    try:
        is_file = candidate.is_file()
    except (OSError, ValueError):
        # A long brief is not a path: stat refuses a name that long.
        is_file = False
    text = candidate.read_text() if is_file else prompt
    text = text.rstrip() + "\n"
    if cfg.agent.orchestration.enabled and phase == "plan":
        text += orchestrate.PLAN_INSTRUCTION
    (path / PROMPT_FILE).write_text(text)


# ---------------------------------------------------------------------------
# commands


def cmd_init(args: argparse.Namespace) -> int:
    main = _main_checkout()
    if args.edit:
        try:
            answers = init_mod.edit_answers(main)
        except ValueError as exc:
            raise UserError(str(exc)) from exc
    elif args.from_json:
        answers = init_mod.load_answers(Path(args.from_json))
    else:
        answers = init_mod.scan(main)
        if args.lab:
            answers["repo"]["lab"] = args.lab
    if args.scan or args.edit:
        if args.no_notes:
            answers.pop("_notes", None)
        print(json.dumps(answers, indent=2))
        return 0
    answers.pop("_notes", None)
    answers.pop("_changes", None)
    try:
        written = init_mod.write_all(main, answers, force=args.force)
    except FileExistsError as exc:
        # A repo set up by an older wtx: retire its .wt.toml and add the new
        # ignore lines, keep its wtx.toml as it is.
        changed = init_mod.upgrade(main)
        if not changed:
            raise UserError(str(exc)) from exc
        for path in changed:
            say(f"{'updated' if path.exists() else 'removed'} {path}")
        say(f"kept {config_mod.CONFIG_NAME} as it is. Commit the changes above.")
        return 0
    for path in written:
        say(f"{'wrote' if path.exists() else 'removed'} {path}")
    print()
    init_mod.print_next_steps(answers)
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    main = _main_checkout()
    path = main / config_mod.CONFIG_NAME
    cfg = _load_cfg(main)
    problems = config_mod.validate(cfg)
    # Warnings, not problems: the file still loads, wtx just ignores the key.
    unknown = [
        f"unknown key {key}, wtx ignores it"
        for key in config_mod.unknown_keys(tomllib.loads(path.read_text()))
    ]
    if args.json:
        out = {"ok": not problems, "problems": problems, "warnings": unknown}
        print(json.dumps(out, indent=2))
        return 1 if problems else 0
    for w in unknown:
        warn(w)
    if not problems:
        say(f"{path} is valid")
        return 0
    for p in problems:
        warn(p)
    return 1


def cmd_go(args: argparse.Namespace) -> int:
    main = _main_checkout()
    cfg = _load_cfg(main)
    _require_valid(cfg)

    if args.branch == "all":
        return _go_all(main, cfg)

    branch = args.branch
    if branch in cfg.repo.protected_branches:
        raise UserError(
            f"{branch} is protected. It stays in the main checkout, "
            "worktrees are for feature branches."
        )
    if not workmux.available():
        raise UserError("workmux is not installed. See `wtx doctor`.")
    _refuse_same_handle(main, branch)

    base = args.base or config_mod.default_base(cfg)
    if base.startswith("origin/"):
        git.fetch(main)

    with_repos = repos.parse_with(args.with_repo or [])
    # The hook runs in a fresh process started by workmux, so what wtx go
    # decided travels in the environment. Under names no pane exports: see
    # hooks.py.
    for key in GO_ENV_KEYS:
        os.environ.pop(key, None)
    if with_repos:
        os.environ[repos.WITH_ENV] = repos.encode_with(with_repos)
    if args.agent:
        os.environ[GO_AGENT_ENV] = args.agent
    if args.llm:
        os.environ[GO_LLM_ENV] = args.llm
    if args.plan_model:
        os.environ[GO_PLAN_MODEL_ENV] = args.plan_model
    if args.plan_effort:
        os.environ[GO_PLAN_EFFORT_ENV] = args.plan_effort

    try:
        workmux.write_config(main, cfg, cfg.repo.name or git.repo_name(main))
        path, _existed = workmux.ensure(main, branch, base)
    except workmux.WorkmuxError as exc:
        raise UserError(str(exc)) from exc
    finally:
        # The hook has run. Drop what was meant for it: a tmux server started
        # below would inherit these, and every later pane would pass them on.
        for key in GO_ENV_KEYS:
            os.environ.pop(key, None)
    if path is None:
        if is_dry_run():
            say(f"dry run: the worktree for {branch} would be created and set up")
            # What would come next, so the dry run shows the whole flow.
            new = main / ".claude" / "worktrees" / context.handle(branch)
            workmux.open_session(main, new, branch)
            return 0
        raise UserError(f"could not find the worktree for {branch} after creating it")

    ctx = context.for_worktree(main, path, branch, cfg)
    # A worktree that was already there did not fire post_create, and setup is
    # idempotent, so run it either way. This is also what applies --with and
    # --llm to a worktree that exists.
    setup_mod.run_setup(
        ctx,
        with_repos=with_repos,
        agent_tool=args.agent,
        llm=args.llm,
        plan_model=args.plan_model,
        plan_effort=args.plan_effort,
        # The session is created once, below, when the brief is in place.
        start_tmux=False,
        attach=False,
    )

    if args.prompt:
        if args.llm and cfg.agent.orchestration.enabled:
            orch = cfg.agent.orchestration
            warn(
                f"--llm {args.llm} names the model for a plain session. This brief "
                f"plans on {ctx.plan_model} (--plan-model) and implements on "
                f"{orch.build_model}: see [agent.orchestration]"
            )
        _write_prompt(path, args.prompt, cfg)

    ctx.reload_env()
    resolved = repos.resolve_all(ctx)
    agent = agents.get(ctx.agent_tool)
    tmux.ensure_session(
        ctx,
        agent,
        resolved,
        attach_after=not args.no_attach,
        brief=bool(args.prompt),
    )
    return 0


def _refuse_same_handle(main: Path, branch: str) -> None:
    """feat/x and feat-x get the same folder and the same session name."""
    try:
        name = context.handle(branch)
    except context.ContextError as exc:
        raise UserError(str(exc)) from exc
    for item in git.list_worktrees(main):
        if not item.branch or item.branch == branch or item.path.resolve() == main.resolve():
            continue
        with contextlib.suppress(context.ContextError):
            if context.handle(item.branch) == name:
                raise UserError(
                    f"{branch} and {item.branch} give the same worktree name {name}, and "
                    f"{item.branch} already has one at {item.path}. Pick another branch name."
                )


def _go_all(main: Path, cfg: config_mod.WtxConfig) -> int:
    """Bring every worktree's session back, detached. After a reboot."""
    count = 0
    for info in git.list_worktrees(main):
        if info.path.resolve() == main.resolve():
            continue
        if not (info.path / envfile.ENV_FILE).is_file():
            continue
        ctx = context.for_worktree(main, info.path, info.branch, cfg)
        resolved = repos.resolve_all(ctx)
        try:
            agent = agents.get(ctx.agent_tool)
        except KeyError as exc:
            warn(str(exc))
            continue
        tmux.ensure_session(ctx, agent, resolved, attach_after=False)
        count += 1
    say(f"{count} session(s) up")
    if count and sys.stdin.isatty() and sys.stdout.isatty() and workmux.available():
        tmux.open_dashboard()
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """workmux's dashboard, from inside tmux, so a jump works (see open_dashboard)."""
    if not workmux.available():
        raise UserError("workmux is not installed: cargo install workmux --locked")
    state, err = tmux.server_status()
    if state not in ("up", "absent"):
        raise UserError(tmux.server_remedy(state, err))
    return tmux.open_dashboard()


def cmd_recent(args: argparse.Namespace) -> int:
    """Where you last worked, in every repo, and reopen what you pick.

    Runs from anywhere: after a reboot you may not know which repo it was.
    """
    if args.count < 0:
        raise UserError("the count must be 0 (everything) or more")
    rows = recent.checkouts(args.count)
    live = set(tmux.list_sessions()) if tmux.available() else set()
    if args.json:
        out = [
            {
                "repo": row.repo,
                "branch": row.branch,
                "path": str(row.path),
                "main": row.is_main,
                "session": row.session,
                "live": row.session in live,
                "last_used": int(row.used),
            }
            for row in rows
        ]
        print(json.dumps(out, indent=2))
        return 0
    if not rows:
        say("no agent conversation found in a repo with a wtx.toml")
        return 0
    repo_width = max(len(row.repo) for row in rows)
    for number, row in enumerate(rows, 1):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row.used))
        tag = " (main)" if row.is_main else ""
        up = "  [up]" if row.session in live else ""
        print(f"{number:>3}  {when}  {row.repo:{repo_width}}  {row.branch}{tag}{up}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return 0
    try:
        picked = recent.parse_choice(input("reopen (numbers, Enter for none): "), len(rows))
    except (EOFError, KeyboardInterrupt):
        print()
        return 0
    except ValueError as exc:
        raise UserError(str(exc)) from exc
    return _reopen([rows[i] for i in picked])


def _reopen(rows: list[recent.Checkout]) -> int:
    """One checkout: attach to its session. Several: detached, then the dashboard."""
    failed = False
    for row in rows:
        try:
            ctx = context.load(cwd=row.path)
            agent = agents.get(ctx.agent_tool)
        except (context.ContextError, config_mod.ConfigError, KeyError) as exc:
            # The others must still come back.
            warn(f"{row.session}: {exc}")
            failed = True
            continue
        tmux.ensure_session(ctx, agent, repos.resolve_all(ctx), attach_after=len(rows) == 1)
    if len(rows) > 1 and workmux.available():
        tmux.open_dashboard()
    return 1 if failed else 0


def cmd_done(args: argparse.Namespace) -> int:
    if args.path:
        return _done_path(args)
    main = _main_checkout()
    cfg = _load_cfg(main)
    repo = cfg.repo.name or git.repo_name(main)
    branch = args.branch or git.current_branch(Path.cwd())
    if not branch:
        raise UserError("no branch given and none could be worked out from here")
    if branch in cfg.repo.protected_branches:
        raise UserError(f"{branch} is protected, there is no worktree to close")
    target = git.worktree_path_for(main, branch)
    if target is None:
        session = context.session_name(repo, branch)
        if tmux.available() and tmux.has_session(session):
            return _close_gone(main, session, f"the worktree of {branch}")
        raise UserError(f"no worktree for {branch}")
    return _done(args, main, repo, branch, target)


# tmux adds this to #{pane_current_path} when the pane's folder was deleted.
_DELETED = " (deleted)"


def _done_path(args: argparse.Namespace) -> int:
    """`wtx done --path`, what the tmux menu runs from the pane's folder.

    The folder can be gone, or be any folder the pane went to. So the branch
    comes from `git worktree list` (by session name first, then by path),
    never from `git rev-parse` in the folder: a folder that is not a worktree
    any more, under `.claude/worktrees/` of the main checkout, reads as the
    main checkout and wtx then said "dev is protected".
    """
    target = Path(args.path.removesuffix(_DELETED)).resolve()
    session = args.session
    main = _main_near(target)
    if main is None:
        # The tmux server runs this with its output nowhere. If the folder is
        # gone, there is nothing else to clean up than the session.
        if session and not target.exists():
            teardown_mod.close_session(session)
            return 0
        raise UserError(f"{target} is not inside a git repository")
    cfg = _load_cfg(main)
    repo = cfg.repo.name or git.repo_name(main)

    found = _pane_worktree(main, repo, target, session)
    if found is None:
        if session.startswith(context.session_prefix(repo)):
            # No worktree has this session any more: workmux or git already
            # removed it, only the session is left.
            return _close_gone(main, session, target)
        raise UserError(f"{target} is not in a worktree of {repo}")
    branch = found.branch
    if not branch:
        raise UserError(f"{found.path} is not on a branch")
    if branch in cfg.repo.protected_branches:
        raise UserError(f"{branch} is protected, there is no worktree to close")
    if not (found.path / ".git").exists():
        return _close_gone(main, session or context.session_name(repo, branch), found.path)
    return _done(args, main, repo, branch, found.path)


def _main_near(target: Path) -> Path | None:
    """The main checkout for a folder that may not exist any more."""
    here = target
    while not here.exists() and here != here.parent:
        here = here.parent
    main = git.main_checkout(here)
    if main is None:
        # A worktree next to the repo, not inside it. The tmux server runs
        # this from the pane's folder, which can be gone too.
        try:
            main = git.main_checkout(Path.cwd())
        except FileNotFoundError:
            return None
    return main


def _pane_worktree(main: Path, repo: str, target: Path, session: str) -> git.WorktreeInfo | None:
    """The worktree a tmux key was pressed in, for `done` and `land`."""
    # Not pruned first: a deleted folder stays in the list until a prune, and
    # that entry is the only place its branch is still written.
    items = git.list_worktrees(main)
    if session:
        for item in items:
            if item.branch and context.session_name(repo, item.branch) == session:
                return item
        return None
    # By path: the worktree the folder is in, the deepest one. The main
    # checkout only on an exact match, so a folder left under
    # .claude/worktrees/ is never read as it.
    best = None
    for item in items:
        path = item.path.resolve()
        if path == main.resolve():
            if target == path:
                return item
            continue
        if target.is_relative_to(path) and (best is None or len(path.parts) > len(best[0].parts)):
            best = (path, item)
    return best[1] if best else None


def _close_gone(main: Path, session: str, what: object) -> int:
    """The worktree folder is already gone: close the session, prune, exit 0."""
    from .proc import run

    run(["git", "worktree", "prune"], cwd=main, check=False, quiet=True)
    teardown_mod.close_session(session)
    say(f"{what} was already gone, closed what was left")
    return 0


def _done(args: argparse.Namespace, main: Path, repo: str, branch: str, target: Path) -> int:
    # Before the handoff below: the tmux server runs the rest with its output
    # nowhere, so a refusal there is never seen and nothing happens.
    if not args.force and not git.is_clean(target):
        raise UserError(
            f"{target} has uncommitted changes. Commit them, or pass --force to "
            "discard them and remove the worktree."
        )

    session = context.session_name(repo, branch)
    if not args.from_tmux and tmux.current_session() == session:
        # Removing the worktree kills the shell running this command. Hand the
        # job to the tmux server so it outlives the session.
        say("handing off to the tmux server, this session is about to close")
        force = " --force" if args.force else ""
        tmux.cmd(
            [
                "run-shell",
                "-b",
                f"wtx done --path '{target}' --session '{session}' --from-tmux{force}",
            ]
        )
        return 0

    try:
        workmux.remove(main, branch, force=args.force)
    except workmux.WorkmuxError as exc:
        raise UserError(str(exc)) from exc
    say(f"closed {branch}, the branch is kept")
    return 0


def cmd_land(args: argparse.Namespace) -> int:
    if args.stop_auto:
        ctx = _load()
        autoland.stop(ctx, args.branch or git.current_branch(Path.cwd()))
        return 0
    if args.from_tmux:
        return _land_from_tmux(args)
    if args.cleanup_only:
        return _land_cleanup(args)
    if args.window:
        return _land_in_window(args)
    if args.auto:
        return _auto_land(args)
    return _land(args)


def _land(args: argparse.Namespace) -> int:
    ctx = _load()
    branch = args.branch or git.current_branch(Path.cwd())
    try:
        landed = land_mod.land(
            ctx,
            branch,
            local=args.local,
            merge=args.merge,
            skip_checks=args.skip_checks,
            keep_branch=args.keep_branch,
        )
    except land_mod.LandError as exc:
        raise UserError(str(exc)) from exc
    land_mod.finish(ctx, landed, ask=args.window)
    return 0


def _auto_land(args: argparse.Namespace) -> int:
    """One try of an auto-land. See autoland.py for the loop."""
    ctx = _load()
    branch = args.branch or git.current_branch(Path.cwd())
    flags = {
        "local": args.local,
        "merge": args.merge,
        "skip_checks": args.skip_checks,
        "keep_branch": args.keep_branch,
    }
    try:
        note = autoland.run(ctx, branch, flags, resume=args.resume)
    except autoland.GiveUp as exc:
        autoland.announce(branch, str(exc))
        raise UserError(f"auto-land stopped: {exc}") from exc
    except land_mod.LandError as exc:
        autoland.announce(branch, str(exc))
        raise UserError(str(exc)) from exc
    if isinstance(note, land_mod.Landed):
        # The try landed. The window waits for Enter like any land.
        land_mod.finish(ctx, note, ask=args.window)
        return 0
    if note:
        say(note)
        if args.window:
            # The window closes now, and takes its output with it.
            tmux.cmd(["display-message", "-d", "8000", f"wtx: {note}"])
    return 0


def _land_from_tmux(args: argparse.Namespace) -> int:
    """prefix+X l and prefix+X m, from any pane of a branch session.

    The tmux server runs this with its output nowhere, so it only opens the
    land window, and the land runs there, where the human sees it. What fails
    before that is shown on the status line. The branch is found like
    `done --path` finds it.
    """
    try:
        target = Path(args.path.removesuffix(_DELETED)).resolve()
        main = _main_near(target)
        if main is None:
            raise UserError(f"{target} is not inside a git repository")
        cfg = _load_cfg(main)
        repo = cfg.repo.name or git.repo_name(main)
        found = _pane_worktree(main, repo, target, args.session)
        if found is None or not (found.path / ".git").exists():
            raise UserError(f"{args.session or target} is not a worktree of {repo}")
        branch = found.branch
        if not branch:
            raise UserError(f"{found.path} is not on a branch")
        if branch in cfg.repo.protected_branches:
            raise UserError(f"{branch} is protected, there is nothing to land")
        session = context.session_name(repo, branch)
        if not tmux.has_session(session):
            raise UserError(f"no tmux session {session}, start it with wtx go {branch}")
    except UserError as exc:
        tmux.cmd(["display-message", "-d", "5000", f"wtx land: {exc}"])
        return 1
    land_mod.open_window(session, main, branch, merge=args.merge, auto=args.auto)
    return 0


def _land_in_window(args: argparse.Namespace) -> int:
    """What the land window runs.

    When the land works, the window shows what landed and waits for Enter,
    which removes the worktree and closes the session (land.finish). When it
    stops, the window waits too, or it would close and take the reason with it.
    """
    if args.resume:
        # The agent's Stop hook opened this window. Let the hook end before a
        # try restarts the agent pane it runs in.
        time.sleep(1)
    try:
        code = _guarded(_auto_land if args.auto else _land, args)
    except Exception:
        traceback.print_exc()
        code = 1
    if code:
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("\nwtx land stopped, see above. Press Enter to close this window. ")
    return code


def _land_cleanup(args: argparse.Namespace) -> int:
    """The end of a land, handed to the tmux server by the land window.

    Its output goes nowhere and the land window is gone with the session. A
    5 second message on no client in particular was easy to miss, and the
    human ran land again to see if it had worked. So the result stays on the
    status line of the client that watched the land until a key is pressed.

    The human just pressed Enter in the land window, so they look at that
    client. A desktop banner only when the clean up left the worktree: that
    one needs them to act.
    """
    ctx = _load()
    branch = args.branch
    merge = land_mod.merges_locally(ctx.cfg, args.merge)
    land_mod.cleanup(ctx, branch, keep_branch=args.keep_branch, remote=not merge)
    message = land_mod.outcome(ctx, branch, merge=merge)
    show = ["display-message", "-d", "0"]
    if args.client:
        show += ["-c", args.client]
    # A client that went away in the meantime is no error for tmux, the
    # message just shows nowhere.
    tmux.cmd([*show, f"wtx: {message}"])
    if git.worktree_path_for(ctx.main, branch):
        notify.announce("wtx land", message)
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    ctx = _load()
    families = [f.name for f in ctx.cfg.ports.families]
    family, branch = args.family, args.branch
    # Like wtx curl, the family can be left out: `wtx open feat/x` is a
    # branch, and gets the first family.
    if family and family not in families and not branch:
        family, branch = "", family
    if branch:
        path = git.worktree_path_for(ctx.main, branch)
        if path is None:
            raise UserError(f"no worktree for {branch}")
        ctx = context.for_worktree(ctx.main, path, branch, ctx.cfg)
    name = family or (families[0] if families else "")
    if name not in families:
        raise UserError(f"no port family called {name!r}. Known: {', '.join(families)}")
    port = ctx.port(name)
    if port is None:
        raise UserError(f"no port for {name} in this checkout")
    url = f"http://localhost:{port}/"
    print(url)
    if not args.print_only:
        from .proc import run

        run(["xdg-open", url], check=False, quiet=True)
    return 0


def cmd_curl(args: argparse.Namespace) -> int:
    """Reach one of this worktree's own servers.

    The agent cannot know its ports, and the classifier rules that stop a POST
    to the internet also stop a POST to its own backend: an ask rule beats every
    allow rule. This builds the URL itself, so it can only ever reach a port
    this checkout owns, which is why the baseline allows it with any method.

    It is also the one command outside the sandbox (the sandbox cannot reach
    loopback). So `_split_curl_args` only lets through flags that cannot move
    the target, and refuses any extra word.
    """
    ctx = _load()
    families = [f.name for f in ctx.cfg.ports.families]
    if not families:
        raise UserError(f"no [[ports.family]] in {config_mod.CONFIG_NAME}")
    name, path, rest = _split_curl_args(args.args, families)
    port = ctx.port(name)
    if port is None:
        raise UserError(f"no port for {name} in this checkout, run `wtx setup`")
    from .proc import run

    code = run(["curl", *rest, f"http://127.0.0.1:{port}{path}"], check=False)
    if code == CURL_CONNECTION_REFUSED:
        hint = _not_started_hint(ctx.cfg, name, port)
        if hint:
            print(f"wtx: {hint}", file=sys.stderr)
    return code


# curl's exit code when nothing listens on the port.
CURL_CONNECTION_REFUSED = 7


def _not_started_hint(cfg: config_mod.WtxConfig, family: str, port: int) -> str:
    """Why nothing answers, when a server waits for `wtx start`.

    The pane named like the family is the likely one. Without one, every
    server that waits is named, the agent picks.
    """
    waiting = [p.name for p in cfg.panes.on_demand]
    if not waiting:
        return ""
    names = [family] if family in waiting else waiting
    return (
        f"nothing listens on port {port}. Not started with the session: "
        f"{', '.join(names)}. Start it with `wtx start {names[0]}`."
    )


def cmd_start(args: argparse.Namespace) -> int:
    """Start a server pane that has `on_demand = true`.

    The agent runs this from its sandbox, and it needs nothing more: it drops
    a file in .wt-logs/ that the pane's `wtx wait` is watching. The pane runs
    the command it read from the main checkout's wtx.toml, so nothing given
    here can change what runs. See pane.py.
    """
    ctx = _load()
    waiting = {p.name: p for p in ctx.cfg.panes.on_demand}
    if not waiting:
        raise UserError(
            f"no server pane has on_demand = true in {config_mod.CONFIG_NAME}, "
            "they all start with the session"
        )
    names = list(args.names) or (list(waiting) if len(waiting) == 1 else [])
    if not names:
        raise UserError(f"which server? These wait for wtx start: {', '.join(waiting)}")
    for name in names:
        if name not in waiting:
            raise UserError(
                f"{name!r} is not a server that waits for wtx start. These do: {', '.join(waiting)}"
            )
    failed = 0
    for name in dict.fromkeys(names):
        log = f".wt-logs/{name}.log" if waiting[name].log else ""
        if pane_mod.request_start(ctx, name):
            print(f"{name} starts." + (f" Its log is {log}." if log else ""))
            continue
        failed = 1
        print(
            f"wtx: {name} did not take the request. It runs already, or the "
            f"session {ctx.session} is not open." + (f" Look at {log}." if log else ""),
            file=sys.stderr,
        )
    return failed


def cmd_wait(args: argparse.Namespace) -> int:
    """What an on demand server pane runs before its command. See pane.py."""
    return pane_mod.wait(_load(), args.name)


# `wtx curl` is the one command outside the sandbox, so these lists are what
# keep it on the worktree's own port. A flag that is not here is refused. Never
# add one that changes the target: `--connect-to`, `--resolve`, `-x/--proxy`,
# `-K/--config` (a config file can set `url`), `-:/--next`, `--url`,
# `--unix-socket`, `-L/--location` (a redirect can leave the port).

# Flags that take the next word as their value. That word is never the family
# or the path, even when it starts with `/` (`-o /tmp/out`).
_CURL_VALUE_FLAGS = frozenset(
    [
        "-X",
        "-d",
        "-H",
        "-o",
        "-F",
        "-T",
        "-u",
        "-A",
        "-b",
        "-c",
        "-e",
        "-m",
        "-w",
        "--request",
        "--data",
        "--data-raw",
        "--data-binary",
        "--data-urlencode",
        "--json",
        "--header",
        "--output",
        "--form",
        "--upload-file",
        "--user",
        "--user-agent",
        "--cookie",
        "--cookie-jar",
        "--referer",
        "--max-time",
        "--write-out",
    ]
)

# Flags that take no value. Short ones may be grouped: `-sS`.
_CURL_BOOL_FLAGS = frozenset(
    [
        "-s",
        "-S",
        "-v",
        "-i",
        "-I",
        "-f",
        "-N",
        "-k",
        "-G",
        "-g",
        "--silent",
        "--show-error",
        "--verbose",
        "--include",
        "--head",
        "--fail",
        "--no-buffer",
        "--insecure",
        "--get",
        "--globoff",
        "--compressed",
    ]
)


def _curl_flag_ok(word: str) -> bool:
    """A flag `wtx curl` passes on alone (no value word after it)."""
    if word in _CURL_BOOL_FLAGS:
        return True
    if word.startswith("--") and "=" in word:
        return word.split("=", 1)[0] in _CURL_VALUE_FLAGS
    if word.startswith("-") and not word.startswith("--") and len(word) > 2:
        return all(f"-{c}" in _CURL_BOOL_FLAGS for c in word[1:])
    return False


def _split_curl_args(words: list[str], families: list[str]) -> tuple[str, str, list[str]]:
    """Find the family and the path in `wtx curl`'s words, wherever they are.

    The order used to matter: the curl flags were an argparse REMAINDER, so a
    path after a flag went to curl as a second URL. Now the family is the first
    free word if it names one (else the first family), the path is the first
    free word that starts with `/` (else `/`), and the allowed flags go to curl.

    Anything else is refused: an extra free word would reach curl as a second
    URL, and many flags change the target. This command runs outside the
    sandbox, so it must never reach anything but this worktree's port.
    """
    name = path = ""
    rest: list[str] = []
    skip = False
    for word in words:
        if skip:
            rest.append(word)
            skip = False
            continue
        if word in _CURL_VALUE_FLAGS:
            rest.append(word)
            skip = True
            continue
        if word.startswith("-"):
            if not _curl_flag_ok(word):
                allowed = " ".join(sorted(_CURL_VALUE_FLAGS | _CURL_BOOL_FLAGS))
                raise UserError(
                    f"wtx curl does not take {word}. It only reaches this worktree's "
                    f"ports. Allowed flags: {allowed}"
                )
            rest.append(word)
            continue
        if not name and not path and not word.startswith("/"):
            # The first free word: a family, or a typo the user must see.
            if word not in families:
                raise UserError(f"no port family called {word!r}. Known: {', '.join(families)}")
            name = word
            continue
        if not path and word.startswith("/"):
            path = word
            continue
        raise UserError(
            f"extra word {word!r}: wtx curl takes one family and one path, it builds the URL itself"
        )
    if skip:
        raise UserError(f"{rest[-1]} needs a value")
    return name or families[0], path or "/", rest


def cmd_status(args: argparse.Namespace) -> int:
    main = _main_checkout()
    cfg = _load_cfg(main)
    states = notify.all_states()
    rows = []
    for info in git.list_worktrees(main):
        is_main = info.path.resolve() == main.resolve()
        if args.branch and info.branch != args.branch:
            continue
        values = envfile.read_worktree(info.path)
        session = context.session_name(cfg.repo.name or git.repo_name(main), info.branch)
        rows.append(
            {
                "branch": info.branch,
                "path": str(info.path),
                "main": is_main,
                "session": session,
                "live": tmux.available() and tmux.has_session(session),
                "state": states.get(session, {}).get("state", ""),
                "ports": {
                    f.name: values.get(f.env_key) or (str(f.main) if is_main else "")
                    for f in cfg.ports.families
                },
                "agent": values.get("WTX_AGENT", cfg.agent.tool),
                "llm": values.get("WTX_LLM", cfg.agent.llm),
                "handoff": orchestrate.pending(session),
                "review": "" if is_main else review.status(session, info.head),
                "repos": {
                    spec.name: {
                        "path": values.get(spec.path_key, ""),
                        "branch": values.get(spec.branch_key, ""),
                    }
                    for spec in cfg.repos
                },
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        tag = " (main)" if row["main"] else ""
        live = "up" if row["live"] else "down"
        state = f" {row['state']}" if row["state"] else ""
        ports = " ".join(f"{k}={v}" for k, v in row["ports"].items() if v)
        print(f"{row['branch']}{tag}  [{live}{state}]  {ports}")
        handoff = row["handoff"]
        if handoff:
            print(
                f"    handoff pending: plan -> {handoff.get('model', '')} "
                f"at {handoff.get('effort', '')}"
            )
        if row["review"]:
            print(f"    review: {REVIEW_WORDS[row['review']]}")
        for name, info in row["repos"].items():
            if info["branch"]:
                print(f"    {name}: {info['branch']} at {info['path']}")
            elif info["path"]:
                print(f"    {name}: read only, {info['path']}")
    return 0


REVIEW_WORDS = {
    "none": "none yet, see wtx review",
    "stale": "older than the last commit",
    "ok": "up to date",
}


def cmd_setup(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve() if args.path else Path.cwd()
    ctx = _load(cwd=root)
    _require_valid(ctx.cfg)
    setup_mod.run_setup(
        ctx,
        with_repos=repos.parse_with(args.with_repo or []),
        agent_tool=args.agent,
        llm=args.llm,
        plan_model=args.plan_model,
        plan_effort=args.plan_effort,
        start_tmux=not args.no_tmux,
        attach=False,
    )
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve() if args.path else Path.cwd()
    teardown_mod.run_teardown(_load(cwd=root))
    return 0


def cmd_tmux(args: argparse.Namespace) -> int:
    ctx = _load()
    resolved = repos.resolve_all(ctx)
    agent = agents.get(ctx.agent_tool)
    tmux.ensure_session(ctx, agent, resolved, attach_after=not args.no_attach, brief=args.brief)
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    main = _main_checkout()
    cfg = _load_cfg(main)
    branch = args.branch or git.current_branch(Path.cwd())
    path = _worktree_for(main, cfg, branch)
    # --build: the plan is approved, from outside the pane. The agent carries
    # on its conversation on the build model, in build mode. See orchestrate.py.
    phase = "build" if args.build else "plan"
    _write_prompt(path, args.prompt, cfg, phase=phase)
    ctx = context.for_worktree(main, path, branch, cfg)
    resolved = repos.resolve_all(ctx)
    agent = agents.get(ctx.agent_tool)
    if not tmux.has_session(ctx.session):
        tmux.ensure_session(ctx, agent, resolved, attach_after=False, brief=True, phase=phase)
    else:
        tmux.send_brief(ctx, agent, tmux.render_ctx(ctx, resolved, phase=phase))
    say(f"brief sent to {ctx.session}")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    """The branch agent's notes beside its diff, in hunk. See review.py."""
    if args.from_tmux:
        return _review_from_tmux(Path(args.path))
    main = _main_checkout()
    cfg = _load_cfg(main)
    branch = args.branch or git.current_branch(Path.cwd())
    path = _worktree_for(main, cfg, branch)
    ctx = context.for_worktree(main, path, branch, cfg)
    try:
        if args.hunk_window:
            return review.run_window(ctx)
        if args.notes:
            return _send_review_notes(ctx)
        data, rng = review.fresh(ctx, args.base, force=args.force)
    except review.ReviewError as exc:
        raise UserError(str(exc)) from exc
    if args.no_open:
        if not is_dry_run():
            say(f"notes written to {review.sidecar_file(ctx.session)}")
        return 0
    if not review.open_in_hunk(ctx, rng):
        warn("hunk is not installed (https://hunk.dev), here are the notes and the plain diff")
        review.print_fallback(data, path, rng)
    return 0


def _review_from_tmux(pane_dir: Path) -> int:
    """prefix+r, from any pane of a branch session.

    The tmux server runs this with its output nowhere, so it only opens the
    review window, and the window asks the agent and shows what goes wrong.
    What fails before that is shown on the status line.
    """
    try:
        main = _main_checkout(pane_dir)
        cfg = _load_cfg(main)
        branch = git.current_branch(pane_dir)
        if not branch:
            raise UserError(f"{pane_dir} is not on a branch")
        path = _worktree_for(main, cfg, branch)
        ctx = context.for_worktree(main, path, branch, cfg)
        if not tmux.has_session(ctx.session):
            raise UserError(f"no tmux session {ctx.session}, start it with wtx go {branch}")
    except UserError as exc:
        tmux.cmd(["display-message", "-d", "5000", f"wtx review: {exc}"])
        return 1
    review.open_window(ctx)
    return 0


def _send_review_notes(ctx: context.Ctx) -> int:
    notes = review.current_notes(ctx)
    if not notes:
        say("no notes typed in hunk yet, press c on a line to add one")
        return 0
    sent = review.deliver(ctx, notes)
    if not sent:
        say("these notes were already sent")
        return 0
    say(f"sent {review.plural(len(sent), 'note')} to the agent of {ctx.session}")
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    return run_hook(args.event)


def _waited(seconds: float) -> str:
    """45s, 12m, 2h05, 3d: how long a session waits, short enough for a column."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{seconds % 3600 // 60:02d}"
    return f"{seconds // 86400}d"


def cmd_waiting(args: argparse.Namespace) -> int:
    """Every session on the machine that waits for you, the longest first.

    Runs from anywhere: it reads the state files, not a repo.
    """
    rows = notify.waiting(everything=args.all)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        say("no session waits for you")
        return 0
    now = time.time()
    width = max(len(row["state"]) for row in rows)
    for row in rows:
        waited = _waited(now - float(row["since"] or now))
        line = f"{waited:>5}  {row['state']:{width}}  {row['label']}"
        first = str(row["message"]).strip().splitlines()[:1]
        if first:
            line += f"  {first[0]}"
        print(line)
    return 0


def cmd_pane(args: argparse.Namespace) -> int:
    """What a pane of a workmux session runs. Prints shell code, see pane.py."""
    sys.stdout.write(pane_mod.script(_load(), args.name, pane_mod.pane_id()))
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    return notify.handle(args.state)


def cmd_handoff(args: argparse.Namespace) -> int:
    """PostToolUse on ExitPlanMode: hand an accepted plan to its model."""
    answer = orchestrate.capture(notify.payload_from_stdin())
    if answer:
        print(answer)
    return 0


def cmd_tmux_status(args: argparse.Namespace) -> int:
    line = notify.status_line()
    if line:
        print(line)
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    from . import statusline

    return statusline.main()


def cmd_doctor(args: argparse.Namespace) -> int:
    report = doctor.run()
    print(doctor.as_json(report) if args.json else doctor.render(report))
    return 1 if report.failed else 0


def cmd_install_machine(args: argparse.Namespace) -> int:
    tool = args.agent or "claude"
    if args.apply:
        machine.apply(tool)
        return 0
    print(machine.show(tool))
    return 0


def cmd_shell_init(args: argparse.Namespace) -> int:
    from importlib import resources

    print(resources.files("wtx.shell").joinpath("wtx.bash").read_text())
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    main = _main_checkout()
    cfg = _load_cfg(main)
    if args.show:
        print(guard.render_hook(cfg))
        return 0
    ok = guard.install(cfg, main)
    if ok:
        say(f"guard installed in {guard.hooks_dir(main)}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wtx",
        description="Every branch gets its own worktree, ports, tmux session and coding agent.",
    )
    p.add_argument("--version", action="version", version=f"wtx {__version__}")
    p.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print the commands that change things, run none of them",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="write wtx.toml for this repo, or update an older setup")
    s.add_argument("--lab", default="", help="EPFL lab short name, fills {lab} in paths")
    # Three ways in, and they are exclusive: guess, guess on top of the file
    # that is already there, or take answers back from the skill.
    source = s.add_mutually_exclusive_group()
    source.add_argument(
        "--scan", action="store_true", help="print the guesses as JSON, write nothing"
    )
    source.add_argument(
        "--edit",
        action="store_true",
        help="re-run on a repo that has wtx: merge wtx.toml with a fresh scan, print it, write nothing",
    )
    source.add_argument(
        "--from-json", default="", metavar="FILE", help="write from answers ('-' for stdin)"
    )
    s.add_argument(
        "--no-notes", action="store_true", help="with --scan or --edit, drop the _notes block"
    )
    s.add_argument("--force", action="store_true", help="replace an existing wtx.toml")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("config", help="check wtx.toml")
    s.add_argument("action", nargs="?", default="validate", choices=["validate"])
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("go", help="branch, worktree, session, agent. Or 'all'.")
    s.add_argument("branch")
    s.add_argument(
        "base",
        nargs="?",
        default="",
        help="default origin/<base_branch>, or <base_branch> with land = merge",
    )
    s.add_argument("--prompt", default="", help="a brief: a file, or the text itself")
    s.add_argument("--no-attach", action="store_true")
    s.add_argument("--agent", default="", choices=["", "claude", "opencode"])
    s.add_argument("--llm", default="", metavar="MODEL", help="model for this worktree")
    s.add_argument(
        "--plan-model",
        default="",
        metavar="MODEL",
        help="model for the plan brief, default the repo's plan_model",
    )
    s.add_argument(
        "--plan-effort",
        default="",
        choices=["", *config_mod.EFFORT_LEVELS],
        help="how hard the plan brief works, default low. Raise it for a big plan.",
    )
    s.add_argument(
        "--with",
        dest="with_repo",
        action="append",
        metavar="NAME[=BRANCH]",
        help="pair an external repo: its own worktree on BRANCH, or on a branch named like this one",
    )
    s.set_defaults(func=cmd_go)

    s = sub.add_parser("all", help="bring every worktree's session back, detached")
    s.set_defaults(
        func=lambda a: cmd_go(
            argparse.Namespace(
                branch="all", base="", prompt="", no_attach=True, agent="", llm="", with_repo=None
            )
        )
    )

    s = sub.add_parser(
        "recent", help="where you last worked, in every repo, and reopen what you pick"
    )
    s.add_argument(
        "count", nargs="?", type=int, default=15, help="how many to list, 0 for all (default: 15)"
    )
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_recent)

    s = sub.add_parser("dashboard", help="workmux dashboard, inside tmux so Enter jumps here")
    s.set_defaults(func=cmd_dashboard)

    s = sub.add_parser("done", help="close a worktree, keep the branch")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument("--path", default="", help="the worktree directory instead of a branch")
    s.add_argument("--force", action="store_true", help="discard uncommitted changes")
    s.add_argument("--from-tmux", action="store_true", help=argparse.SUPPRESS)
    # The tmux menu passes its own session: the pane's folder can be gone, or
    # be any folder the pane went to.
    s.add_argument("--session", default="", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_done)

    s = sub.add_parser("land", help="rebase, pull request, merge, clean up")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument("--local", action="store_true", help="merge locally instead of a PR")
    s.add_argument(
        "--merge",
        action="store_true",
        help="merge into the local base branch, never touch the remote",
    )
    s.add_argument("--skip-checks", action="store_true")
    s.add_argument("--keep-branch", action="store_true")
    s.add_argument(
        "--auto",
        action="store_true",
        help="when the land stops on a conflict, a failed check or uncommitted work, "
        "the agent fixes it and the land runs again when it stops",
    )
    s.add_argument("--stop-auto", action="store_true", help="turn a waiting auto-land off")
    # prefix+X l and m pass the pane's folder and session, like done. The
    # window they open runs --window, and the land there hands --cleanup-only
    # to the tmux server. See _land_from_tmux.
    s.add_argument("--path", default="", help=argparse.SUPPRESS)
    s.add_argument("--session", default="", help=argparse.SUPPRESS)
    s.add_argument("--from-tmux", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--window", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--cleanup-only", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--client", default="", help=argparse.SUPPRESS)
    s.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_land)

    s = sub.add_parser("open", help="print and open a dev server URL")
    s.add_argument("family", nargs="?", default="")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument("--print-only", action="store_true")
    s.set_defaults(func=cmd_open)

    s = sub.add_parser(
        "curl",
        help="curl one of this worktree's servers, without knowing its port",
    )
    s.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="[family] [/path] and curl flags, in any order. "
        "Default family: the first one. Default path: /",
    )
    s.set_defaults(func=cmd_curl)

    s = sub.add_parser(
        "start",
        help="start a server that waits (on_demand = true), in its own pane",
    )
    s.add_argument("names", nargs="*", help="pane names. Default: the only one that waits, if one")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("status", help="ports, sessions and pairings")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("waiting", help="every session that waits for you, in every repo")
    s.add_argument("--all", action="store_true", help="also the sessions that just finished")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_waiting)

    s = sub.add_parser("setup", help="make a worktree runnable, again")
    s.add_argument("--path", default="")
    s.add_argument("--no-tmux", action="store_true")
    s.add_argument("--agent", default="", choices=["", "claude", "opencode"])
    s.add_argument("--llm", default="")
    s.add_argument(
        "--plan-model",
        default="",
        metavar="MODEL",
        help="model for the plan brief, default the repo's plan_model",
    )
    s.add_argument(
        "--plan-effort",
        default="",
        choices=["", *config_mod.EFFORT_LEVELS],
        help="how hard the plan brief works, default low. Raise it for a big plan.",
    )
    s.add_argument("--with", dest="with_repo", action="append", metavar="NAME[=BRANCH]")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("teardown", help="kill the session and free the ports")
    s.add_argument("--path", default="")
    s.set_defaults(func=cmd_teardown)

    s = sub.add_parser("tmux", help="create or attach this checkout's session")
    s.add_argument("--no-attach", action="store_true")
    s.add_argument("--brief", action="store_true")
    s.set_defaults(func=cmd_tmux)

    s = sub.add_parser("brief", help="send a prompt to a worktree's agent pane")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument("--prompt", required=True)
    s.add_argument(
        "--build",
        action="store_true",
        help="the plan is approved: continue the agent's conversation on "
        "build_model, in build_permission_mode, with no plan instruction",
    )
    s.set_defaults(func=cmd_brief)

    s = sub.add_parser("review", help="the branch agent's notes beside the diff, in hunk")
    s.add_argument("branch", nargs="?", default="")
    s.add_argument(
        "--base", default="", metavar="REF", help="diff from this ref, default the base of wtx go"
    )
    s.add_argument("--force", action="store_true", help="ask the agent again")
    s.add_argument("--no-open", action="store_true", help="write the notes, do not open hunk")
    s.add_argument(
        "--notes",
        action="store_true",
        help="send the notes typed in hunk to the agent pane now, quitting hunk also does",
    )
    # What the review window and prefix+r run. Not for humans.
    s.add_argument("--hunk-window", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--path", default="", help=argparse.SUPPRESS)
    s.add_argument("--from-tmux", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("hook", help="called by workmux, from the config wtx writes")
    s.add_argument("event", choices=list(EVENTS))
    s.set_defaults(func=cmd_hook)

    s = sub.add_parser("pane", help="called by each pane of a workmux session")
    s.add_argument("name")
    s.set_defaults(func=cmd_pane)

    s = sub.add_parser("wait", help="called by an on demand server pane, before its command")
    s.add_argument("name")
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("notify", help="called by the agent's hooks")
    s.add_argument("state", choices=list(notify.STATES))
    s.set_defaults(func=cmd_notify)

    s = sub.add_parser("handoff", help="called by the agent's ExitPlanMode hook")
    s.set_defaults(func=cmd_handoff)

    s = sub.add_parser("tmux-status", help="one line for tmux status-right")
    s.set_defaults(func=cmd_tmux_status)

    s = sub.add_parser("statusline", help="the Claude Code status line, reads its JSON on stdin")
    s.set_defaults(func=cmd_statusline)

    s = sub.add_parser("doctor", help="check this machine")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("install-machine", help="the shell, tmux and agent hook setup")
    s.add_argument("--apply", action="store_true", help="make the changes, with backups")
    s.add_argument("--agent", default="", choices=["", "claude", "opencode"])
    s.set_defaults(func=cmd_install_machine)

    s = sub.add_parser("shell-init", help="print the shell functions to source")
    s.add_argument("shell", nargs="?", default="bash", choices=["bash"])
    s.set_defaults(func=cmd_shell_init)

    s = sub.add_parser("guard", help="install or show the push guard")
    s.add_argument("--show", action="store_true", help="print the hook, install nothing")
    s.set_defaults(func=cmd_guard)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    # `wtx` and `wtx help [command]` print help. argparse alone answers both
    # with an error, which is a poor first contact.
    if not argv:
        parser.print_help()
        return 0
    if argv[0] == "help":
        parser.parse_args([*argv[1:], "--help"] if argv[1:] else ["--help"])
        return 0
    curl_words = None
    # argparse refuses a REMAINDER that starts with a flag, so `wtx curl -X
    # POST /x` would never reach cmd_curl. Cut the words after `curl` off here.
    # Only global flags may come before it.
    for i, word in enumerate(argv):
        if word == "curl" and argv[i + 1 :] not in (["-h"], ["--help"]):
            curl_words = argv[i + 1 :]
            argv = argv[: i + 1]
            break
        if not word.startswith("-"):
            break
    args = parser.parse_args(argv)
    if curl_words is not None:
        args.args = curl_words
    set_dry_run(bool(getattr(args, "dry_run", False)))
    return _guarded(args.func, args)


def _guarded(func, args: argparse.Namespace) -> int:
    """Run a command. What the user can fix is printed without a traceback."""
    try:
        return func(args)
    except (
        UserError,
        setup_mod.SetupError,
        context.ContextError,
        config_mod.ConfigError,
        workmux.WorkmuxError,
    ) as exc:
        print(f"wtx: {exc}", file=sys.stderr)
        return 1
    except CommandError as exc:
        print(f"wtx: {exc}", file=sys.stderr)
        if exc.output:
            print(exc.output, file=sys.stderr)
        return exc.code or 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
