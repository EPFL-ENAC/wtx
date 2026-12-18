# Changelog

## unreleased

Changed, read [docs/migration.md](docs/migration.md#from-wt-to-workmux) before
you update:

- workmux makes the worktrees and the tmux sessions, not wt and not wtx.
  Install it with `cargo install workmux --locked`. wtx writes its config to
  `.workmux.yaml` in the main checkout, from `wtx.toml` (no change to
  `wtx.toml`). `.wt.toml` is gone: `wtx init` removes it in a repo set up
  already, and adds `.workmux.yaml` to `.gitignore`.
- The session of `feat/x` is now `<repo>/feat-x`, not `<repo>/feat/x`. A new
  branch with upper case, `_` or `.` gets a lower case folder with dashes.
  `wtx go` refuses a branch whose name gives the same folder as another
  worktree's (`feat/x` and `feat-x`).
- `wtx monitor`, `wtmon`, the wtx picker on `prefix+s` and the grid on
  `prefix+g` are removed, with no alias. Use `workmux dashboard` or
  `workmux sidebar`. `install-machine` comments out the old bindings, and
  tmux's own `prefix+s` is back.
- `install-machine` runs `workmux setup --hooks`, for the dashboard, and stops
  writing `~/.config/wt/config.toml`. `wtx doctor` checks workmux instead of
  wt, and warns about workmux's `merge` skill, which goes around `wtx land`.
- With no tmux server, `wtx go` and `wtx all` start one, with a session
  `wtx-home`. `wtx all` ends on `workmux dashboard`.
- A paired repo with its own `wtx.toml` gets its worktree through workmux, and
  its setup runs there. A plain repo gets it from git.

New:

- `wtx waiting`: every Claude session that waits for you, on the whole
  machine, the longest wait first. wtx sessions of every repo, and plain
  `claude` sessions that run in no tmux session, which had no state before.
  The tmux status line shows them too. Claude needs the new `SessionEnd` hook,
  so re-run `wtx install-machine --apply`.
- Auto-land: `wtx land <branch> --auto`, or `prefix+X a`. When the land stops
  on uncommitted work, a conflict or a failed check, the agent of the branch
  gets the problem on its own conversation, and the land runs again when it
  stops. It waits while the agent works, and gives up after 3 tries or when the
  agent changed nothing. `--stop-auto` turns it off.
- wtx keeps accepted plans. It appends every plan that you accept in a
  worktree to `PLAN.md` at the worktree root, with or without
  `[agent.orchestration]`. `wtx land` then publishes the brief
  (`PROMPT.sent.md`) and the plans before it removes the worktree.
  `[repo].plans` says where: `pr` (default, one comment on the pull request,
  posted once, split when it is over the GitHub limit), `issue` (on each
  issue the pull request closes), `docs` (a file in `[repo].plans_dir`,
  committed on the branch) or `off`.
  Re-run `wtx install-machine --apply`, because `PLAN.md` is a new ignored
  file. Until you do, wtx saves no plan: it writes `PLAN.md` only when git
  ignores it. An unignored `PLAN.md` is an uncommitted change, and `wtx land`
  refuses the worktree.
- `[agent.orchestration]`: plan on one model, implement on another. A brief
  starts the agent on `plan_model` in plan mode; accepting the plan carries the
  same conversation on to `build_model` with `claude -r`, at the effort the
  plan's own `wtx-effort:` line asks for (`build_effort` when it names none). Works with opencode too: opencode.json gets a model per
  agent under `agent`, so the TUI swaps the model with the agent when the plan
  is accepted (no `wtx-effort:` routing there). Off unless a repo turns it on.
  Claude needs the new `ExitPlanMode` hook, so re-run
  `wtx install-machine --apply`.
- `wtx init --edit` re-runs the setup on a repo that already has wtx: it merges
  `wtx.toml` with a fresh scan and prints it, with a `_changes` block saying
  where the repo moved on since the file was written. The file's own values
  win, nothing is written. `/wtx-init` starts there now.
- `wtx handoff`, the command that hook calls. A pending handoff shows in
  `wtx status`.
- `wtx curl <family> [path] [curl args]` reaches one of this worktree's own
  servers without knowing its port. The baseline allows it with any flags and
  any method, which the plain `curl` rules cannot do: an ask rule beats every
  allow rule, so `curl -X POST` at your own backend prompts.
- Setup writes `.claude/rules/wtx.md`, loaded every session: the worktree's
  ports, its server log files, and `wtx curl`. The agent could not work any of
  it out from the repository. `wtx init` now names `wtx curl` in the CLAUDE.md
  section it writes, where it used to say only that curl to localhost was
  allowed.
- Permission modes and effort levels in `wtx.toml` are checked against the ones
  the agent actually knows.
- `prefix+X l` lands the branch from its own session. You don't have to go
  back to the main checkout anymore. A `land` window opens in the session and
  shows every step. When the land stops, the window stays open with the
  reason. When it works, the session closes and the status line says so.

Fixed:

- A landed session gave no sign that it had landed. The land killed it right
  after the merge, or, when the clean up did not run, left it as it was. Now
  the land window shows a recap (what landed into what, the PR, the commits,
  the size) and waits. Enter removes the worktree and the branch and closes
  the session. q keeps it, marked `landed` in green in the picker and on the
  board. A land on a branch that is already in the base goes straight to the
  recap. The green in the picker needs `wtx install-machine --apply` again.
- After `prefix+X l`, you saw no clear result: a 5 second message, often
  missed. Now the land result stays on the status line until you press a key,
  on the client that was in the session, and a desktop notification says it
  too. The text says what really happened: worktree removed or not, branch
  deleted or kept. A plain `wtx land` ends with the same line.
- The session picker never coloured a session that waits on you. wtx set its
  state option with `set-option -t =name`, which tmux refuses.
- Agents said the work was ready to land, but did not commit it, so
  `wtx land` refused the worktree. Now `.claude/rules/wtx.md` (written in every
  branch worktree, also with no servers), the handoff prompt and the CLAUDE.md
  section of `wtx init` say to commit first. And when a Claude agent stops with
  uncommitted changes, the `stop` hook sends it back one time to commit or say
  why not.
- `wtx land` and `wtx done` no longer refuse a checkout because of the empty
  files the Claude Code sandbox leaves (`.bashrc`, `.mcp.json`,
  `.claude/.claude/...`). Untracked files of 0 bytes don't count as changes,
  and they are deleted before the worktree is removed.
- The push guard could loop forever with lefthook: `lefthook install` moved
  the guard to `pre-push.old` and lefthook ran it again from there (one push
  left 33,000 processes). The hook now stops on re-entry, `wtx setup` removes
  stale guard copies, and `wtx doctor` warns about them.
- An agent could not make a signed commit: the sandbox refused the signing
  agent's socket ("can't connect to the gpg-agent"). When the main checkout has
  `commit.gpgsign` on, setup now allows that one socket: gpg-agent's for
  openpgp and x509, `$SSH_AUTH_SOCK` for ssh.
- An agent could not run a test suite that starts a server: the macOS sandbox
  refused to bind a local port. The baseline now sets
  `sandbox.network.allowLocalBinding`.

Review fixes:

- `{repo}` in a `[[repos]]` path was expanded to nothing when `[repo].name`
  was missing, so the k8s entry pointed at the whole lab folder. The default
  name now comes from the origin URL before any expansion.
- `wtx go` run from inside another worktree's session handed that worktree's
  `WTX_LLM` and `WTX_AGENT` to the new one. The hook now reads `WTX_GO_*`
  names no pane exports, and they are scrubbed from the tmux server.
- `wtx land` refused any branch whose base had moved on, so its rebase never
  did anything. It now rebases, aborts on conflicts with a message, and only
  refuses a branch cut from a newer protected branch.
- `--with <name>` alone pairs on a branch named like the app branch, as
  planned. It was a no-op.
- A `SetupError`, `CommandError` or `WtError` printed a traceback instead of
  a message.
- Claude sessions outside any wtx session got no desktop notification at all.
  They get one again, titled with the directory, and one click wakes one
  worker.
- `.env.worktree` always carries the "yours" marker, so a key added under it
  survives the next run and the header is true.
- `min_wtx_version` is checked. Shell completion for `--with` lists only the
  `[[repos]]` names. `python -m wtx` works. The tests no longer need `wt`
  installed.

## 0.1.0

First release. Replaces the bash scripts copied into resslab-hub, bluecity-viz
and speed-to-zero.

Added:

- `wtx init`, `go`, `all`, `done`, `land`, `open`, `status`, `setup`,
  `teardown`, `tmux`, `brief`, `hook`, `notify`, `tmux-status`, `monitor`,
  `doctor`, `install-machine`, `shell-init`, `guard`.
- One tracked `wtx.toml` per repo, and a `.wt.toml` that calls `wtx hook`.
- Claude Code and opencode backends, with the model, subagent model, effort,
  context cap and disabled MCP servers set per repo and per worktree.
- External repos: `read` for no-prompt reading with no writes, `pair` for a
  worktree of their own through `--with name=branch`.
- A push guard as a plain git hook, with the protected branches baked in.
- A tmux state per session, a status line segment, and `wtx monitor`.
- The `/wtx-init` skill, installed by `wtx install-machine`.

Fixed, compared with the bash version:

- `.env.worktree` is merged, so a key added by hand or by a repo hook survives.
- A stale worktree entry no longer resolves to the main checkout, which once let
  a push to a protected branch through.
- The guard refuses a `--dry-run` push to a protected branch. The lefthook job
  it replaces was skipped for "no matching files".
- Protected branches are declared once instead of in four files.
