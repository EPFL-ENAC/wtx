"""The interface every coding agent backend implements.

wtx knows how to make a worktree, pick ports and build a tmux session. What it
does not know is how a given agent is configured or started. That lives here,
one class per tool, so adding a third agent later touches nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..config import WtxConfig
from ..proc import warn, would_write
from ..repos import Resolved


def write_file(target: Path, text: str) -> list[Path]:
    """Write one generated file. Returns what it wrote, for the caller to say.

    Atomic, so a half written settings file never starts an agent. A sandboxed
    agent cannot write some of these, and that is a warning, not a failure:
    everything else about the worktree still works.
    """
    if would_write(target):
        return []
    tmp = target.with_name(target.name + ".wtx-tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text)
        tmp.replace(target)
    except OSError as exc:
        warn(f"could not write {target}: {exc}")
        tmp.unlink(missing_ok=True)
        return []
    return [target]


@dataclass
class RenderContext:
    """Everything a backend needs to write its settings and start."""

    root: Path
    main: Path
    branch: str
    session: str
    cfg: WtxConfig
    repos: list[Resolved] = field(default_factory=list)
    llm: str = ""
    brief: bool = False
    # Which side of the plan/build handoff this launch is on. Empty means a
    # plain session, which is neither. See orchestrate.py.
    phase: str = ""
    # The plan model and plan effort this launch uses, already resolved:
    # context.Ctx reads .env.worktree and falls back to the repo config, so
    # nothing below resolves them a second time.
    plan_model: str = ""
    plan_effort: str = ""
    # The effort the planner asked for, on a build launch.
    effort_override: str = ""
    # The agent's own conversation id, when one of its hooks told wtx. A build
    # brief resumes that one. See notify.remember_conversation.
    conversation: str = ""

    @property
    def read_repos(self) -> list[Resolved]:
        return [r for r in self.repos if r.exists and not r.paired]

    @property
    def pair_repos(self) -> list[Resolved]:
        return [r for r in self.repos if r.exists and r.paired]

    @property
    def model(self) -> str:
        """The model this launch runs on.

        A plan brief runs on the planning model and a build brief on the
        build model, whatever the worktree's own model is: that is the point
        of the handoff. Everything else, the settings file included, keeps the
        worktree's model.
        """
        orch = self.cfg.agent.orchestration
        if self.phase == "plan" and orch.enabled and self.plan_model:
            return self.plan_model
        if self.phase == "build" and orch.enabled and orch.build_model:
            return orch.build_model
        return self.llm or self.cfg.agent.llm

    @property
    def permission_mode(self) -> str:
        """The mode a brief starts in. A build brief is past the plan."""
        cfg = self.cfg.agent
        if self.phase == "build":
            return cfg.orchestration.build_permission_mode
        return cfg.brief_permission_mode

    @property
    def effort(self) -> str:
        """How hard the agent works.

        Planning and implementing are not the same job. Planning is reading and
        thinking, so it runs low unless the caller raised it. Implementing an
        accepted plan takes the effort the planner asked for. That is the lever
        the plan routes, not the model: a smaller model is the bigger bet and
        stays opt-in.
        """
        orch = self.cfg.agent.orchestration
        if self.phase == "plan" and orch.enabled:
            return self.plan_effort or self.cfg.agent.effort
        if self.phase == "build" and orch.enabled:
            return self.effort_override or orch.build_effort
        return self.cfg.agent.effort


class Agent(Protocol):
    name: str
    binary: str

    def render_settings(self, ctx: RenderContext) -> list[Path]:
        """Write the agent's per-worktree config. Returns the files written."""
        ...

    def launch_cmd(self, ctx: RenderContext, *, brief: bool) -> str:
        """The shell line the agent pane runs."""
        ...

    def handoff_cmd(self, ctx: RenderContext, *, session: str, prompt: str) -> str:
        """The shell line that continues conversation `session` on this ctx.

        Empty when the backend cannot resume a conversation by id, which is
        what orchestration is built on.
        """
        ...

    def review_cmd(self, ctx: RenderContext, *, prompt: str) -> list[str]:
        """argv for a headless turn at the end of this checkout's last
        conversation, which prints the answer. For `wtx review`.

        An argv and not a shell line: wtx runs it itself and reads stdout.
        Empty when the backend cannot resume a conversation that way.
        """
        ...

    def review_result(self, stdout: str) -> str:
        """The answer's text, out of what review_cmd printed."""
        ...

    def hook_fragment(self) -> dict:
        """Hooks for the user's machine-level config, used by install-machine."""
        ...

    def last_used(self) -> dict[Path, float]:
        """When a person or the agent last spoke, per directory it ran in.

        Epoch seconds, for every conversation on this machine, for `wtx
        recent`. Empty when the agent was never used or its files cannot be
        read.
        """
        ...


def _table() -> dict[str, Agent]:
    from .claude import ClaudeAgent
    from .opencode import OpencodeAgent

    return {"claude": ClaudeAgent(), "opencode": OpencodeAgent()}


def every() -> list[Agent]:
    return list(_table().values())


def get(name: str) -> Agent:
    table = _table()
    if name not in table:
        raise KeyError(f"unknown agent tool {name!r}, expected claude or opencode")
    return table[name]


PROMPT_FILE = "PROMPT.md"
PROMPT_SENT = "PROMPT.sent.md"
