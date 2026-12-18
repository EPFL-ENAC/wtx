# wtx.toml

One file per repo, tracked in git. Everything that differs between repos lives
here. Most keys have a default. The ones marked "required" do not:
`[[ports.family]]` `name` and `main`, `[[deps.step]]` `run`, `[[panes.pane]]`
`name`, `[[repos]]` `name` and `path`, and `run` in an `editable_install`.

Check a file with `wtx config validate`. `wtx go` and `wtx setup` refuse a file
with problems. The hooks workmux runs only warn. A key wtx does not know is not a
problem, but `wtx config validate` names it, so a typo does not go unseen.

A yes or no key takes `true` or `false`, without quotes. `"false"` is an error.

This file has a copy in `src/wtx/skills/wtx-init/references/schema.md`. Keep the
two identical.

## Top level

| Key | Default | What |
| --- | --- | --- |
| `schema_version` | `1` | Bumped when the shape changes. Any other value is an error. |
| `min_wtx_version` | none | `wtx go` and `wtx setup` refuse to run when the installed wtx is older. |

## `[repo]`

| Key | Default | What |
| --- | --- | --- |
| `name` | from the origin URL | Used in the session name and the port hash. Changing it moves every port. |
| `lab` | none | Fills `{lab}` in an external repo path. |
| `base_branch` | `main` | What a worktree is cut from, and what `wtx land` lands into. Must be in `protected_branches`. |
| `protected_branches` | `[base_branch]` | Branches a worktree may never push. The one source for the push guard, the agent's deny rules and the shell completion. |
| `land` | `pr` | How `wtx land` lands. `pr` goes through origin. `merge` is one `git merge --no-ff` into the local base branch: no fetch, no rebase, no push. Use it for a repo with no remote, or one that must never push. With `merge`, `wtx go` and `wtx review` also start from the local base branch, not from `origin/<base_branch>`, and do not fetch. |
| `plans` | `pr` | Where `wtx land` publishes the brief and the accepted plans before it removes the worktree. `pr`: one comment on the pull request. `issue`: one comment on each issue the pull request closes (the pull request if none). `docs`: a file in `plans_dir`, committed on the branch. `off`: nothing. |
| `plans_dir` | `docs/plans` | The folder `plans = "docs"` writes to, relative to the repo root. |

## `[ports]` and `[[ports.family]]`

A worktree gets one offset, from a checksum of `<repo>/<branch>`, and one port
per family at that offset. The offset steps forward past ports another worktree
wrote and past anything listening.

| Key | Default | What |
| --- | --- | --- |
| `range_start` | `18000` | First family's low base. |
| `step` | `1000` | Gap between families. Must be positive. |
| `slots` | `500` | How many offsets exist. |

Each `[[ports.family]]`:

| Key | Default | What |
| --- | --- | --- |
| `name` | required | `backend`, `frontend`, anything. |
| `main` | required | The port the main checkout keeps. |
| `env` | `<NAME>_PORT` | The key written to `.env.worktree`. |

## `[seed]`

Gitignored files a fresh worktree needs, copied from the main checkout. Never
overwritten: a worktree may have changed its copy on purpose.

| Key | What |
| --- | --- |
| `copy` | Files to copy when missing. |
| `symlink` | Paths to link instead of copy, for large data. |
| `required` | Setup fails if these are missing from the main checkout. |

## `[deps]` and `[[deps.step]]`

| Key | Default | What |
| --- | --- | --- |
| `python_version_file` | none | Read and substituted for `{python_version}`. uv does not look up the tree for `.python-version`, so a uv step run from a subdirectory needs this. |
| `post_install` | none | Commands run after the steps. A failure is a warning, not an error. |

Each `[[deps.step]]`:

| Key | Default | What |
| --- | --- | --- |
| `run` | required | The command. `{python_version}` is substituted. |
| `if_missing` | none | Skip the step when this path already exists. |
| `cwd` | `.` | Relative to the worktree root. |

## `[env]`

| Key | What |
| --- | --- |
| `extra` | Static keys written into `.env.worktree`. Names must be shell-safe (letters, digits, `_`). `UV_NO_SYNC = "1"` is added on its own when a repo does an editable install. |
| `computed` | Keys a `[hooks]` script writes. wtx never sets them, it carries them over and unsets them in a checkout that has no `.env.worktree`. |

Anything else already in `.env.worktree` is kept as it is, comments included.

## `[panes]` and `[[panes.pane]]`

The pane with `role = "agent"` fills the left half. The rest stack on the right,
in the order they are listed. wtx turns this table into the workmux config
(`.workmux.yaml` in the main checkout, generated, never edited by hand).

| Key | Default | What |
| --- | --- | --- |
| `name` | required | Pane title. |
| `role` | `shell` | `agent`, `server` or `shell`. Exactly one `agent` when panes are listed. |
| `cwd` | `.` | Relative to the worktree root. |
| `cmd` | none | What the pane runs. Required for a `server`. |
| `log` | `false` | Mirror the pane to `.wt-logs/<name>.log`. The agent cannot reach the tmux socket, so this is how it sees a server. Leave it on for every server. |
| `on_demand` | `false` | Only for a `server`. The pane does not run `cmd` when the session opens. It waits until someone presses Enter in it or runs `wtx start <name>`, the agent included. |

Setup writes `.claude/rules/wtx.md` in the worktree, which Claude Code loads
every session: the ports this checkout got, the log file for each logged server
pane, how to reach a server with `wtx curl`, and which servers wait for
`wtx start`. None of it is discoverable from the repository, and the file is
gitignored.

## `[agent]`

| Key | Default | What |
| --- | --- | --- |
| `tool` | `claude` | `claude` or `opencode`. `wtx go --agent` overrides it for one worktree. |
| `llm` | none | The worker model. `wtx go --llm` overrides it. |
| `brief_permission_mode` | `plan` | What the agent starts in on a brief (`wtx go --prompt`, `wtx brief`). Plan mode by default, so the agent comes back with a plan instead of editing. |
| `subagent_model` | `sonnet` | Every subagent runs its own requests. |
| `effort` | none | `low`, `medium`, `high`, `xhigh` or `max`. |
| `auto_compact_window` | `0` (off) | Compact at this many tokens. A long session re-sends its whole context every turn, so this is usually the biggest cost. |
| `disabled_mcp_servers` | none | Servers a worker never needs. |
| `explore_agent_model` | none | Writes a project Explore agent on that model. The built-in one inherits the main model. |

`brief_permission_mode` and `build_permission_mode` take the modes the agent
knows: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`.
`effort`, `plan_effort` and `build_effort` take the levels listed for `effort`.

`[agent.opencode]`: `provider` (prefix for `provider/model`), `small_model`,
`plan_agent` (default `plan`), `build_agent` (default `build`). With
orchestration on, opencode.json gets a model per agent under `agent`, so
accepting a plan switches the model with the agent.

## `[agent.orchestration]`

Plan on one model, implement on another, with no dance in between. Off unless
you turn it on.

A brief starts the agent on `plan_model`, in plan mode, at `plan_effort`, and
asks it to end the plan with a `wtx-effort:` line. When you accept the plan, wtx
restarts the agent pane on `claude -r <that conversation>`, on `build_model`, at
the effort the plan asked for. Reading the plan stays your job; the model
switching stops being one.

With `tool = "opencode"` there is no restart: when you accept the plan the TUI
itself asks to switch to the build agent, and opencode.json ties a model to
each agent under `agent`, so the model follows. wtx passes no `-m` then, that
flag beats the config. The `wtx-effort:` routing does
not fire there, it is part of the ExitPlanMode handoff, which is Claude's. The
effort still reaches a brief: wtx passes it to `opencode run --variant`.

| Key | Default | What |
| --- | --- | --- |
| `enabled` | `false` | Turns the whole thing on. `plan_model` and `build_model` must not be empty then. |
| `plan_model` | `fable` | Writes the plan. The strongest model you have: a plan is cheap and a bad one is not. |
| `plan_effort` | `low` | How hard it works while planning. Planning is reading and thinking, so low is usually enough. |
| `build_model` | `opus` | Implements it. |
| `build_effort` | `xhigh` | What a plan with no `wtx-effort:` line implements at. |
| `build_permission_mode` | `auto` | What the implementation starts in. The plan is already agreed, so the build does not stop to ask about each step. |

Per worktree, `wtx go --plan-model` and `wtx go --plan-effort` beat the two plan
keys. They are written to `.env.worktree`, so they survive a later `wtx setup`
and the handoff. Use `--plan-effort high` when you already know the plan is a
big one.

**The plan routes effort, not the model.** Anthropic's guidance is that tuning
effort is usually a better lever than switching models, and that model choice
suits the kind of work you do rather than the task in front of you. So every
plan implements on `build_model`, and a small one gets the same model working
less hard.

`wtx-effort:` takes any level the agent knows: `low`, `medium`, `high`, `xhigh`,
`max`. A plan that names none implements at `build_effort`.

**The implementation continues the planning conversation**, it does not start a
new one, which is how Claude Code's own `opusplan` switches models. Everything
the planner read while writing the plan is still there. The prompt cache is lost
across a model switch either way, so the transcript is re-read once and cached
again.

`[agent].llm` and `wtx go --llm` name the model for a plain session. A brief
takes its models from this block instead, and `wtx go` says so when both are
given.

With Claude it needs the `ExitPlanMode` hook from `wtx install-machine`. Without
it nothing ever fires and a brief simply runs on `plan_model`. opencode needs no
hook: it switches agents and models on its own, but the `wtx-effort:` line does
nothing there.

Subagents are a separate dial, and one that already exists: `subagent_model`
covers every subagent, `explore_agent_model` the search agent, which should be
the smallest model that can read.

## `[permissions]`

Added to the baseline wtx ships. A repo can tighten, never loosen: if it could
subtract, one typo would reopen force pushes.

| Key | What |
| --- | --- |
| `allow` | Routine commands that skip the prompt. |
| `ask` | Always prompts, even in auto mode. Never put a bare interpreter here: an agent writes files through heredocs and would prompt on every edit. |
| `deny` | Never allowed, even in auto mode. |
| `allowed_domains` | Added to the sandbox network allowlist. Claude Code only. |

You do not need to list the protected branches: the rules that deny a push to
them are added on their own, from `[repo].protected_branches`.

## `[checks]`

Run by `wtx land --local` and by a local merge (`land = "merge"` or
`wtx land --merge`), from the worktree, before the merge. `lint` and `test`,
each a list of shell commands. Both are empty by default.

## `[[repos]]`

An external directory the agent needs.

| Key | Default | What |
| --- | --- | --- |
| `name` | required | Used by `--with` and in the env keys. |
| `path` | required | Absolute, `~`-relative, or relative to the main checkout. `{lab}` and `{repo}` are expanded. `{lab}` needs `[repo].lab`. |
| `access` | `read` | `read` or `pair`. |
| `base_branch` | `main` | What a paired branch is cut from. |
| `env_prefix` | `WTX_REPO_<NAME>` | Writes `<PREFIX>_PATH` and `<PREFIX>_BRANCH`. |
| `editable_install` | none | `{ cwd = "...", run = "..." }`, run after the dependency steps. `run` is required, `cwd` defaults to `.`. Needs `access = "pair"`. `{path}` is the resolved directory. |

`read`: readable with no prompt, never writable.
`pair`: the same until someone runs `wtx go <branch> --with <name>=<branch>`,
which makes a worktree in that repo, under its `.claude/worktrees/`. A repo
with its own `wtx.toml` gets it through workmux, so its own setup runs there.
A plain repo gets it from git, with no setup. `--with <name>` alone pairs it
on a branch named like the app branch. The agent edits there, and it lands through
that repo's own pull request. A pairing is remembered, so a later plain
`wtx go` never un-pairs a worktree, and `wtx done` never removes the paired one.

## `[hooks]`

This repo's own steps. They run through `sh`, from the worktree root, with the
worktree's environment.

| Key | When |
| --- | --- |
| `post_setup` | After `.env.worktree` is written, before the agent settings. Where a branch database or a Git LFS pull goes. |
| `pre_teardown` | Before the session is killed. |
