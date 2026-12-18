"""Read and validate a repo's wtx.toml.

The consumer repo holds one tracked `wtx.toml`. Everything that differs between
repos lives there. This module turns it into frozen dataclasses with defaults
filled in, so the rest of wtx never touches raw dicts.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

CONFIG_NAME = "wtx.toml"
SCHEMA_VERSION = 1

# Keys wtx always writes into .env.worktree, on top of the port families,
# [env].extra and the external repo prefixes.
BASE_ENV_KEYS = (
    "WT_BRANCH",
    "WT_SLUG",
    "WTX_AGENT",
    "WTX_LLM",
    "WTX_PLAN_MODEL",
    "WTX_PLAN_EFFORT",
)


class ConfigError(Exception):
    """wtx.toml is missing, unreadable or invalid."""


def _expand(text: str, *, lab: str, repo: str) -> str:
    return text.replace("{lab}", lab).replace("{repo}", repo)


@dataclass(frozen=True)
class RepoCfg:
    name: str = ""
    lab: str = ""
    base_branch: str = "main"
    protected_branches: tuple[str, ...] = ("main",)
    # How `wtx land` lands: see LAND_MODES.
    land: str = "pr"
    # Where `wtx land` publishes the brief and the accepted plans: see PLANS_MODES.
    plans: str = "pr"
    # The folder plans = "docs" writes into, relative to the worktree root.
    plans_dir: str = "docs/plans"


@dataclass(frozen=True)
class PortFamily:
    name: str
    main: int
    env: str = ""

    @property
    def env_key(self) -> str:
        return self.env or f"{self.name.upper()}_PORT"


@dataclass(frozen=True)
class PortsCfg:
    range_start: int = 18000
    step: int = 1000
    slots: int = 500
    families: tuple[PortFamily, ...] = ()

    def base_for(self, index: int) -> int:
        return self.range_start + index * self.step


@dataclass(frozen=True)
class SeedCfg:
    copy: tuple[str, ...] = ()
    symlink: tuple[str, ...] = ()
    required: tuple[str, ...] = ()


@dataclass(frozen=True)
class DepStep:
    run: str
    if_missing: str = ""
    cwd: str = "."


@dataclass(frozen=True)
class DepsCfg:
    python_version_file: str = ""
    steps: tuple[DepStep, ...] = ()
    post_install: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pane:
    name: str
    role: str = "shell"  # agent | server | shell
    cwd: str = "."
    cmd: str = ""
    log: bool = False
    # A server that waits for `wtx start` instead of starting with the session.
    on_demand: bool = False


@dataclass(frozen=True)
class PanesCfg:
    panes: tuple[Pane, ...] = ()

    def by_role(self, role: str) -> tuple[Pane, ...]:
        return tuple(p for p in self.panes if p.role == role)

    @property
    def on_demand(self) -> tuple[Pane, ...]:
        """The server panes that wait for `wtx start`."""
        return tuple(p for p in self.by_role("server") if p.on_demand)

    @property
    def always_on(self) -> tuple[Pane, ...]:
        """The server panes that start with the session."""
        return tuple(p for p in self.by_role("server") if not p.on_demand)

    @property
    def agent_pane(self) -> Pane | None:
        found = self.by_role("agent")
        return found[0] if found else None


@dataclass(frozen=True)
class OpencodeCfg:
    provider: str = ""
    small_model: str = ""
    plan_agent: str = "plan"
    build_agent: str = "build"


# The permission modes an agent may be started in. A typo here is a launch
# that fails after the pane is already respawned, so it is checked up front.
PERMISSION_MODES = (
    "default",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
)


# What [repo].land may say. pr goes through the remote. merge never touches it:
# a typo here would send a repo that must stay local to its remote, so it is an
# error, not a fallback.
LAND_MODES = ("pr", "merge")

# What [repo].plans may say. pr and issue post one comment, docs commits a
# file on the branch, off publishes nothing. A typo is an error: falling back
# to a comment would publish a brief the repo meant to keep to itself.
PLANS_MODES = ("pr", "issue", "docs", "off")


def default_base(cfg: WtxConfig) -> str:
    """What `wtx go` cuts a worktree from and what `wtx review` diffs against,
    when the user gives no base.

    Under land = "merge" the local base branch is the truth: lands go there
    and are not pushed, so origin/<base> is behind it. With pr, origin is the
    truth and a local ref can be stale (see docs/traps.md).
    """
    name = cfg.repo.base_branch
    return name if cfg.repo.land == "merge" else f"origin/{name}"


# The effort levels the agent accepts. Same reason as the permission modes.
# Also the levels a plan's wtx-effort: line may name, so it must match the
# list PLAN_INSTRUCTION gives the planner.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class OrchestrationCfg:
    """Plan on one model, implement on another.

    Off by default: it changes what a brief does. See docs/schema.md.

    Every plan implements on build_model. The plan's own `wtx-effort:` line
    decides how hard it works, and build_effort is what an unmarked plan gets.
    Effort is the better lever: that is Anthropic's own guidance.
    """

    enabled: bool = False
    plan_model: str = "fable"
    # Planning is reading and thinking, not writing. Low is enough for most
    # briefs, and `wtx go --plan-effort high` raises it for the ones it is not.
    plan_effort: str = "low"
    build_model: str = "opus"
    # What a plan with no wtx-effort: line implements at.
    build_effort: str = "xhigh"
    # auto, not acceptEdits: the plan is already read and agreed, so stopping
    # the build to ask about every command puts the human back in the loop they
    # just stepped out of. The permission baseline is still what says no.
    build_permission_mode: str = "auto"


@dataclass(frozen=True)
class AgentCfg:
    tool: str = "claude"
    llm: str = ""
    brief_permission_mode: str = "plan"
    subagent_model: str = "sonnet"
    effort: str = ""
    auto_compact_window: int = 0
    disabled_mcp_servers: tuple[str, ...] = ()
    explore_agent_model: str = ""
    orchestration: OrchestrationCfg = field(default_factory=OrchestrationCfg)
    opencode: OpencodeCfg = field(default_factory=OpencodeCfg)


@dataclass(frozen=True)
class PermissionsCfg:
    allow: tuple[str, ...] = ()
    ask: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChecksCfg:
    lint: tuple[str, ...] = ()
    test: tuple[str, ...] = ()


@dataclass(frozen=True)
class EditableInstall:
    run: str
    cwd: str = "."


@dataclass(frozen=True)
class ExtRepo:
    """An external directory an agent may need: a data repo, a sibling library,
    the k8s GitOps config."""

    name: str
    path: str
    access: str = "read"  # read | pair
    base_branch: str = "main"
    env_prefix: str = ""
    editable_install: EditableInstall | None = None
    # path as the file wrote it, before {lab} and {repo} are filled. validate
    # needs it: once {lab} is expanded with an empty lab, nothing shows it was
    # there. Set by _post_process, never read from the file.
    raw_path: str = field(default="", metadata={"derived": True})

    @property
    def prefix(self) -> str:
        if self.env_prefix:
            return self.env_prefix
        safe = "".join(c if c.isalnum() else "_" for c in self.name).upper()
        return f"WTX_REPO_{safe}"

    @property
    def path_key(self) -> str:
        return f"{self.prefix}_PATH"

    @property
    def branch_key(self) -> str:
        return f"{self.prefix}_BRANCH"

    def resolve(self, main_checkout: Path) -> Path:
        raw = self.path
        if raw.startswith("~"):
            return Path(raw).expanduser().resolve()
        p = Path(raw)
        if p.is_absolute():
            return p.resolve()
        return (main_checkout / raw).resolve()


@dataclass(frozen=True)
class HooksCfg:
    post_setup: str = ""
    pre_teardown: str = ""


@dataclass(frozen=True)
class WtxConfig:
    repo: RepoCfg = field(default_factory=RepoCfg)
    ports: PortsCfg = field(default_factory=PortsCfg)
    seed: SeedCfg = field(default_factory=SeedCfg)
    deps: DepsCfg = field(default_factory=DepsCfg)
    env_extra: dict[str, str] = field(default_factory=dict)
    env_computed: tuple[str, ...] = ()
    panes: PanesCfg = field(default_factory=PanesCfg)
    agent: AgentCfg = field(default_factory=AgentCfg)
    permissions: PermissionsCfg = field(default_factory=PermissionsCfg)
    checks: ChecksCfg = field(default_factory=ChecksCfg)
    repos: tuple[ExtRepo, ...] = ()
    hooks: HooksCfg = field(default_factory=HooksCfg)
    schema_version: int = SCHEMA_VERSION
    min_wtx_version: str = ""

    # -- derived ---------------------------------------------------------
    @property
    def owned_env_keys(self) -> tuple[str, ...]:
        """Every key wtx writes into .env.worktree.

        Anything else in that file was put there by a human or a repo hook and
        must survive a setup re-run.
        """
        keys: list[str] = list(BASE_ENV_KEYS)
        keys += [f.env_key for f in self.ports.families]
        keys += list(self.env_extra)
        keys += list(self.env_computed)
        for r in self.repos:
            keys += [r.path_key, r.branch_key]
        return tuple(dict.fromkeys(keys))


# ---------------------------------------------------------------------------
# parsing


def _as_int(value: Any, where: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where} must be a number") from exc


def _as_bool(value: Any, where: str) -> bool:
    # bool("false") is True. A quoted value must be an error, not the opposite
    # of what the file says.
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false, without quotes")
    return value


def _as_str_tuple(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(value)


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    return value


# How a scalar field is read, by the type it declares. A field whose type is
# not here is a nested table and the caller passes it in.
_SCALARS: dict[str, Callable[[Any, str], Any]] = {
    "str": lambda v, where: str(v),
    "int": _as_int,
    "bool": _as_bool,
    "tuple[str, ...]": _as_str_tuple,
}


def _build(cls: type[T], table: dict[str, Any], where: str, **override: Any) -> T:
    """Build one config dataclass from its table.

    Each key reads its own default off the field, so the defaults live on the
    dataclass alone and adding a key is one line there. A field with no default
    is required and the error names it. override carries what this cannot do:
    a nested table, or a default that depends on another key.
    """
    values = dict(override)
    for f in fields(cls):
        read = _SCALARS.get(str(f.type))
        if f.name in values or read is None or f.metadata.get("derived"):
            continue
        if f.name in table:
            values[f.name] = read(table[f.name], f"{where}.{f.name}")
        elif f.default is MISSING:
            raise ConfigError(f"{where} needs {f.name}")
        else:
            values[f.name] = f.default
    return cls(**values)


def _build_all(cls: type[T], rows: Any, where: str) -> tuple[T, ...]:
    """The same, for a [[section]] list."""
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise ConfigError(f"{where} must be a list of tables")
    out = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise ConfigError(f"{where} must be a list of tables")
        out.append(_build(cls, raw, where))
    return tuple(out)


def parse(data: dict[str, Any], *, default_name: str = "") -> WtxConfig:
    """Turn a parsed wtx.toml into a WtxConfig. Raises ConfigError.

    default_name fills [repo].name when the file has none. It must be known
    here, before {repo} is expanded: an expansion with an empty name turns
    `epfl-{lab}/{repo}` into the whole lab folder, and nothing can put the
    placeholder back afterwards.
    """
    repo_t = _table(data, "repo")
    repo = _build(
        RepoCfg,
        repo_t,
        "[repo]",
        name=repo_t.get("name", "") or default_name,
        # The base branch is protected unless the file says otherwise.
        protected_branches=_as_str_tuple(
            repo_t.get("protected_branches", [repo_t.get("base_branch", "main")]),
            "[repo].protected_branches",
        ),
    )

    ports_t = _table(data, "ports")
    ports = _build(
        PortsCfg,
        ports_t,
        "[ports]",
        families=_build_all(PortFamily, ports_t.get("family"), "[[ports.family]]"),
    )

    deps_t = _table(data, "deps")
    deps = _build(
        DepsCfg,
        deps_t,
        "[deps]",
        steps=_build_all(DepStep, deps_t.get("step"), "[[deps.step]]"),
    )

    env_t = _table(data, "env")
    env_extra_raw = env_t.get("extra", {})
    if not isinstance(env_extra_raw, dict):
        raise ConfigError("[env].extra must be a table")

    panes_t = _table(data, "panes")
    panes = _build(
        PanesCfg,
        panes_t,
        "[panes]",
        panes=_build_all(Pane, panes_t.get("pane"), "[[panes.pane]]"),
    )

    agent_t = _table(data, "agent")
    agent = _build(
        AgentCfg,
        agent_t,
        "[agent]",
        orchestration=_build(
            OrchestrationCfg, _table(agent_t, "orchestration"), "[agent.orchestration]"
        ),
        opencode=_build(OpencodeCfg, _table(agent_t, "opencode"), "[agent.opencode]"),
    )

    ext_repos = []
    for raw in data.get("repos") or []:
        if not isinstance(raw, dict):
            raise ConfigError("[[repos]] must be a list of tables")
        ext_repos.append(
            _build(
                ExtRepo,
                raw,
                "[[repos]]",
                editable_install=_editable(raw.get("editable_install"), raw.get("name", "")),
            )
        )

    cfg = WtxConfig(
        repo=repo,
        ports=ports,
        seed=_build(SeedCfg, _table(data, "seed"), "[seed]"),
        deps=deps,
        env_extra={str(k): str(v) for k, v in env_extra_raw.items()},
        env_computed=_as_str_tuple(env_t.get("computed"), "[env].computed"),
        panes=panes,
        agent=agent,
        permissions=_build(PermissionsCfg, _table(data, "permissions"), "[permissions]"),
        checks=_build(ChecksCfg, _table(data, "checks"), "[checks]"),
        repos=tuple(ext_repos),
        hooks=_build(HooksCfg, _table(data, "hooks"), "[hooks]"),
        schema_version=_as_int(data.get("schema_version", SCHEMA_VERSION), "schema_version"),
        min_wtx_version=str(data.get("min_wtx_version", "")),
    )
    return _post_process(cfg)


def _editable(raw: Any, name: str) -> EditableInstall | None:
    if not raw:
        return None
    if not isinstance(raw, dict) or "run" not in raw:
        raise ConfigError(f"[[repos]] {name}: editable_install needs a run key")
    return _build(EditableInstall, raw, f"[[repos]] {name}.editable_install")


def _post_process(cfg: WtxConfig) -> WtxConfig:
    """Fill in what the config implies: {lab}/{repo} expansion, UV_NO_SYNC."""
    lab, name = cfg.repo.lab, cfg.repo.name
    repos = tuple(
        replace(r, path=_expand(r.path, lab=lab, repo=name), raw_path=r.path) for r in cfg.repos
    )
    env_extra = dict(cfg.env_extra)
    if any(r.editable_install for r in repos) and "UV_NO_SYNC" not in env_extra:
        env_extra["UV_NO_SYNC"] = "1"
    return replace(cfg, repos=repos, env_extra=env_extra)


# The nested tables and arrays of tables of each part of wtx.toml, for
# unknown_keys. A key here is read by parse() itself, not by _build.
_NESTED: dict[str, tuple[type, dict]] = {
    "repo": (RepoCfg, {}),
    "ports": (PortsCfg, {"family": (PortFamily, {})}),
    "seed": (SeedCfg, {}),
    "deps": (DepsCfg, {"step": (DepStep, {})}),
    "panes": (PanesCfg, {"pane": (Pane, {})}),
    "agent": (
        AgentCfg,
        {"orchestration": (OrchestrationCfg, {}), "opencode": (OpencodeCfg, {})},
    ),
    "permissions": (PermissionsCfg, {}),
    "checks": (ChecksCfg, {}),
    "hooks": (HooksCfg, {}),
    "repos": (ExtRepo, {"editable_install": (EditableInstall, {})}),
}


def _unknown_in(value: Any, cls: type, where: str, nested: dict) -> list[str]:
    known = {
        f.name for f in fields(cls) if str(f.type) in _SCALARS and not f.metadata.get("derived")
    }
    out: list[str] = []
    for table in value if isinstance(value, list) else [value]:
        if not isinstance(table, dict):
            continue
        for key, sub in table.items():
            if key in nested:
                sub_cls, sub_nested = nested[key]
                out += _unknown_in(sub, sub_cls, f"{where}.{key}", sub_nested)
            elif key not in known:
                out.append(f"{where}.{key}")
    return out


def unknown_keys(data: dict[str, Any]) -> list[str]:
    """Keys wtx does not read, so a typo does not go unseen.

    Only `wtx config validate` asks. Loading never fails on one: an old
    wtx.toml with a key a later wtx dropped must still work.
    """
    out: list[str] = []
    for key, value in data.items():
        if key in _NESTED:
            cls, nested = _NESTED[key]
            out += _unknown_in(value, cls, key, nested)
        elif key == "env":
            if isinstance(value, dict):
                out += [f"env.{k}" for k in value if k not in ("extra", "computed")]
        elif key not in ("schema_version", "min_wtx_version"):
            out.append(key)
    return out


def load(path: Path) -> WtxConfig:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"no {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return parse(data, default_name=_default_name(path.parent))


def _default_name(main: Path) -> str:
    """The repo name when wtx.toml has none: from the origin URL, like the old
    scripts, so the port hash lands on the same numbers."""
    from . import git

    return git.repo_name(main)


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.strip().split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def validate(cfg: WtxConfig) -> list[str]:
    """Return a list of problems. Empty means the config is usable."""
    errs: list[str] = []
    if cfg.schema_version != SCHEMA_VERSION:
        errs.append(
            f"schema_version {cfg.schema_version} is not {SCHEMA_VERSION}, "
            "this wtx may not understand the file"
        )
    if not cfg.repo.name:
        errs.append("[repo].name is empty and could not be guessed")
    if cfg.min_wtx_version:
        from . import __version__

        if _version_tuple(__version__) < _version_tuple(cfg.min_wtx_version):
            errs.append(
                f"this repo needs wtx {cfg.min_wtx_version} or newer, "
                f"installed is {__version__}: uv tool upgrade wtx"
            )
    if not cfg.repo.base_branch:
        errs.append("[repo].base_branch is empty")
    if cfg.repo.base_branch not in cfg.repo.protected_branches:
        errs.append(
            f"[repo].protected_branches does not contain the base branch "
            f"'{cfg.repo.base_branch}', a worktree could push to it"
        )
    if cfg.repo.land not in LAND_MODES:
        errs.append(f"[repo].land '{cfg.repo.land}' is not one of {', '.join(LAND_MODES)}")
    if cfg.repo.plans not in PLANS_MODES:
        errs.append(f"[repo].plans '{cfg.repo.plans}' is not one of {', '.join(PLANS_MODES)}")
    if cfg.repo.plans == "docs" and (
        not cfg.repo.plans_dir
        or Path(cfg.repo.plans_dir).is_absolute()
        or ".." in Path(cfg.repo.plans_dir).parts
    ):
        errs.append(f"[repo].plans_dir '{cfg.repo.plans_dir}' must be a folder inside the repo")
    seen_env: set[str] = set()
    for f in cfg.ports.families:
        if f.env_key in seen_env:
            errs.append(f"two port families write the same env key {f.env_key}")
        seen_env.add(f.env_key)
        if f.main <= 0:
            errs.append(f"port family {f.name}: main must be a port number")
    if cfg.ports.step <= 0:
        errs.append("[ports].step must be positive")
    if cfg.ports.slots <= 0:
        errs.append("[ports].slots must be positive")
    if cfg.agent.tool not in ("claude", "opencode"):
        errs.append(f"[agent].tool '{cfg.agent.tool}' is not claude or opencode")
    for key, mode in (
        ("[agent].brief_permission_mode", cfg.agent.brief_permission_mode),
        (
            "[agent.orchestration].build_permission_mode",
            cfg.agent.orchestration.build_permission_mode,
        ),
    ):
        if mode and mode not in PERMISSION_MODES:
            errs.append(f"{key} '{mode}' is not one of {', '.join(PERMISSION_MODES)}")
    orch = cfg.agent.orchestration
    for key, effort in (
        ("[agent].effort", cfg.agent.effort),
        ("[agent.orchestration].plan_effort", orch.plan_effort),
        ("[agent.orchestration].build_effort", orch.build_effort),
    ):
        if effort and effort not in EFFORT_LEVELS:
            errs.append(f"{key} '{effort}' is not one of {', '.join(EFFORT_LEVELS)}")
    if orch.enabled:
        for name, value in (
            ("plan_model", orch.plan_model),
            ("build_model", orch.build_model),
        ):
            if not value:
                errs.append(
                    f"[agent.orchestration] is enabled but {name} is empty, "
                    "there is nothing to hand the plan to"
                )
        # Both agent tools here can split the plan from the build. Claude
        # fires the handoff from its ExitPlanMode hook. opencode switches
        # agents itself when the plan is accepted, and the agents/opencode.py
        # settings carry one model per agent, so there is nothing to gate on
        # the tool.
    agent_panes = cfg.panes.by_role("agent")
    if cfg.panes.panes and not agent_panes:
        errs.append('no pane has role = "agent", the coding agent has nowhere to run')
    if len(agent_panes) > 1:
        errs.append('more than one pane has role = "agent"')
    names = [p.name for p in cfg.panes.panes]
    if len(names) != len(set(names)):
        errs.append("two panes share a name")
    for p in cfg.panes.panes:
        if p.role == "server" and not p.cmd:
            errs.append(f"pane {p.name} has role server but no cmd")
        if p.on_demand and p.role != "server":
            errs.append(f"pane {p.name} has on_demand but its role is not server")
    seen_repo: set[str] = set()
    for r in cfg.repos:
        if r.name in seen_repo:
            errs.append(f"two [[repos]] are named {r.name}")
        seen_repo.add(r.name)
        if r.access not in ("read", "pair"):
            errs.append(f"[[repos]] {r.name}: access must be read or pair")
        if r.editable_install and r.access != "pair":
            errs.append(f'[[repos]] {r.name}: editable_install needs access = "pair"')
        if "{lab}" in r.raw_path and not cfg.repo.lab:
            errs.append(f"[[repos]] {r.name}: path uses {{lab}} but [repo].lab is empty")
    for key in cfg.env_extra:
        if not key.replace("_", "").isalnum():
            errs.append(f"[env].extra key {key!r} is not a shell-safe name")
    return errs
