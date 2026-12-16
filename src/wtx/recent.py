"""The checkouts you last worked in, across every repo, for `wtx recent`.

wtx keeps no list of repos, and its session state is gone after a reboot. The
agents keep their conversations on disk, each with the directory it ran in. So
the conversations say where the work was, and nothing has to be registered.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from . import context, envfile, git
from .agents import base as agents
from .proc import warn


@dataclass(frozen=True)
class Checkout:
    repo: str
    branch: str
    path: Path
    is_main: bool
    session: str
    used: float


def _last_used() -> list[tuple[Path, float]]:
    """Every directory an agent worked in, the last one first."""
    found: dict[Path, float] = {}
    for agent in agents.every():
        for path, when in agent.last_used().items():
            found[path] = max(when, found.get(path, 0.0))
    return sorted(found.items(), key=lambda item: item[1], reverse=True)


def _checkout_of(path: Path) -> tuple[Path, Path] | None:
    """The main checkout and the checkout `path` is in, for a wtx repo."""
    if not path.is_dir():
        return None
    top, main = git.toplevel(path), git.main_checkout(path)
    if top is None or main is None or not (main / config_mod.CONFIG_NAME).is_file():
        return None
    if top == main:
        # What is left of a removed worktree is a plain folder, and git then
        # answers with the main checkout, where nobody worked.
        if path.is_relative_to(main / ".claude" / "worktrees"):
            return None
    elif not (top / envfile.ENV_FILE).is_file():
        # Not set up by wtx, same rule as `wtx all`.
        return None
    return main, top


def checkouts(limit: int = 0) -> list[Checkout]:
    """The last `limit` checkouts, the newest first. 0 means all of them.

    Stops as soon as it has enough: each directory costs a few git calls.
    """
    rows: list[Checkout] = []
    seen: set[Path] = set()
    names: dict[Path, str] = {}
    for path, used in _last_used():
        if limit and len(rows) >= limit:
            break
        found = _checkout_of(path)
        if found is None or found[1] in seen:
            continue
        main, top = found
        seen.add(top)
        if main not in names:
            try:
                cfg = config_mod.load(main / config_mod.CONFIG_NAME)
                names[main] = cfg.repo.name or git.repo_name(main)
            except config_mod.ConfigError as exc:
                # One broken repo must not hide the others.
                warn(f"{main}: {exc}")
                names[main] = ""
        repo, branch = names[main], git.current_branch(top)
        if not repo or not branch:
            continue
        session = context.session_name(repo, branch)
        rows.append(Checkout(repo, branch, top, top == main, session, used))
    return rows


def parse_choice(text: str, count: int) -> list[int]:
    """The numbers typed (`1 3` or `1,3`) as indexes from 0. ValueError on anything else."""
    picked: list[int] = []
    for word in text.replace(",", " ").split():
        if not word.isdecimal() or not 1 <= int(word) <= count:
            raise ValueError(f"{word} is not a number from 1 to {count}")
        if int(word) - 1 not in picked:
            picked.append(int(word) - 1)
    return picked
