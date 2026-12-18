# What wtx does

A short tour, one section per feature. Every key named here is in
[`schema.md`](schema.md). The last section lists every command.

## A worktree per branch

`wtx go <branch> [base]` makes the branch, its worktree, its tmux session and
its agent, then attaches you to the session. The base is
`origin/<base_branch>` unless you give one, and wtx fetches `origin` first.
With `land = "merge"` the default base is the local `<base_branch>`, with no
fetch (see [Local merge](#local-merge)). workmux creates the worktree under
`<repo>/.claude/worktrees/<handle>`. The handle is the branch in lower case,
with a dash for every other character: `feat/Add_X` gives `feat-add-x`.
`wtx go` refuses a branch whose handle another worktree already has
(`feat/x` and `feat-x`).

A protected branch is refused: it stays in the main checkout. Running
`wtx go` again on a branch that already has a worktree is safe, setup just runs
again. `--no-attach` skips the attach.

```sh
wtx go feat/thing                # cut from origin/<base_branch>
wtx go fix/bug origin/stage      # cut from another base
wtx all                          # after a reboot: every session back, detached
wtx recent                       # where you last worked, in every repo
wtx done feat/thing              # close the worktree, keep the branch
```

`wtx all` (the same as `wtx go all`) brings back the session of every worktree,
detached, then opens `wtx dashboard`. `wtx done [branch]` removes the
worktree and keeps the branch. It refuses a worktree with uncommitted changes,
`--force` discards them. Run from inside its own session, it hands the job to
the tmux server, because removing the worktree kills the shell that runs it.

`wtx all` works on one repo. `wtx recent [count]` works on all of them, and you
can run it from any folder. It lists the checkouts where an agent last worked,
the newest first, main checkouts included. Then it asks which ones to reopen:
type one number to attach to that session, or several (`1 3`) to bring them
back detached and open the dashboard. It lists 15 checkouts, `wtx recent 0`
lists all of them, and `--json` prints the list and asks nothing.

The list comes from the conversations that Claude Code and opencode keep on
disk, so it survives a reboot. It has only repos with a `wtx.toml`, and only
worktrees that wtx set up.

`wtx tmux [--no-attach] [--brief]` only creates or attaches the session of the
checkout you are in.

## The tmux session

workmux builds the session, from the config wtx writes for it (see
[workmux](#workmux)). The session is called `<repo>/<handle>` (a `.` or `:`
in the repo name becomes `-`). It has one window, `dev`, with the panes
listed in `[panes]`. The `agent` pane fills the left half, the other panes
stack on the right. With no tmux server running, wtx first starts one, with a
session `wtx-home` that keeps it up.

Each pane runs `wtx pane <name>` first. It tags the pane with its role,
exports `.env.worktree` (so a server started there gets its own ports), then
runs the command. A pane with `log = true` is copied to `.wt-logs/<name>.log`.
This is how the agent sees a server: it cannot reach the tmux socket, but it
can read a file.

`prefix+X` opens a small menu on the session you are in: open the review
(`r`, same as `prefix+r`), kill the session,
close the worktree and keep the branch, close it and discard uncommitted
changes, land the branch (`l`), merge it locally with no push (`m`), or
auto-land it (`a`, see [Landing](#landing)). `prefix+r` opens the review of the branch in hunk, see
[Review](#review).

### Servers on demand

With several worktrees open, each one runs its own servers, and most of the
time nobody uses them. A server pane with `on_demand = true` does not start
with the session. Its pane runs `wtx wait <name>` first, which prints that the
server is not started and waits. The server starts when:

- you press Enter in its pane, or
- you or the agent run `wtx start <name>` (or `wtx start` alone, when only one
  server waits).

It is the same pane as before: the log (`log = true`) and the ports of
`.env.worktree` work the same way. When the server stops, the pane waits
again, so it can be started again. Ctrl-C while it waits gives the shell back.
There is no stop command: the server stops with the session, or with Ctrl-C in
its pane.

`wtx start` sends nothing to tmux. It writes `.wt-logs/<name>.start`, and the
`wtx wait` in the pane takes that file and returns, so the pane runs its
command. That is why the agent can run it from its sandbox, and why it can
only start the command the pane read from the main checkout's `wtx.toml`. If
nobody takes the file within 5 seconds, `wtx start` removes it and says the
server runs already or the session is not open. A file older than 30 seconds
never starts anything.

`.claude/rules/wtx.md` lists the servers that wait and how to start them. When
`wtx curl` finds nothing on the port and a server waits, it says which one to
start.

## workmux

[workmux](https://github.com/raine/workmux) makes the worktrees and the tmux
sessions. wtx writes its config to `.workmux.yaml` in the main checkout, from
`wtx.toml`: the worktree folder, the session name, the panes, and two hooks
that call `wtx hook post-create` and `wtx hook pre-remove`. The file is
ignored by git, and `wtx go` writes it again each time. Do not edit it. wtx
refuses to overwrite a `.workmux.yaml` it did not write.

wtx passes this file to `workmux add` and `workmux open`, and runs every other
workmux command from the main checkout. A `.workmux.yaml` on a feature branch
has no effect on what wtx runs. `wtx doctor` warns when a worktree has one: a
workmux command you type in that worktree would read it.

You can use workmux next to wtx: `workmux dashboard` and `workmux sidebar`
show every session and its agent. `wtx dashboard` runs `workmux dashboard`
inside tmux. From a plain terminal it opens a session `wtx-dashboard` for it
and attaches, so `Enter` jumps to the agent in this terminal. The session
goes away with the dashboard. `workmux remove` runs the same teardown as
`wtx done`, but it also deletes the branch unless you pass `--keep-branch`. Do
not use `workmux merge`: `wtx land` runs the checks, posts the plans and
cleans up.

## Ports

Each worktree gets one offset, from a checksum of `<repo>/<branch>`, and one
port per `[[ports.family]]` at that offset. If a port is taken, the offset
moves on. The ports are written to `.env.worktree` as `<NAME>_PORT`. The main
checkout keeps the `main` port of each family.

Two commands use them, so you never need to know the number:

```sh
wtx open frontend                            # print the URL and open it
wtx open frontend feat/thing --print-only    # another worktree's URL, print only
wtx curl backend /api/health                 # curl this worktree's backend
wtx curl backend /items -X POST -d @body.json
```

For `wtx curl`, the order does not matter. The family can be left out (the
first family is used), and so can the path (`/` is used). `wtx open` also
takes a branch with no family. The agent may run `wtx curl` with any method,
because it can only reach a port this worktree owns. It takes one family and
one path, and only a short list of curl flags. A flag that changes the target
(`--connect-to`, `-x`, `--url`, `-K`, `-L`...) or an extra word is refused.
Plain `curl` runs in the sandbox and cannot reach a local port.

## `.env.worktree`

Setup writes `.env.worktree` at the worktree root. It holds `WT_BRANCH`,
`WT_SLUG`, the ports, `WTX_AGENT`, `WTX_LLM`, `WTX_PLAN_MODEL`,
`WTX_PLAN_EFFORT`, the keys from `[env].extra` and `[env].computed`, and the
`<PREFIX>_PATH` and `<PREFIX>_BRANCH` keys of the external repos.

The file is merged, never rewritten. A key wtx does not own survives every
run, so you can add your own under the "yours" marker.

## Setup and teardown

`wtx setup` makes a worktree runnable. The workmux `post_create` hook runs it
when a worktree is created, and `wtx go` runs it again each time. You can run it by hand too
(`--path` for another worktree, `--no-tmux` to skip the session). It is safe to
run many times. The steps, in order:

1. Fix the branch tracking, so a plain `git push` goes to its own branch.
2. Seed files from `[seed]`: copied or linked from the main checkout when
   missing, never overwritten.
3. External repos from `[[repos]]`.
4. Write `.env.worktree`.
5. Run the `post_setup` hook (a branch database, a Git LFS pull...).
6. Write the agent settings.
7. Run the dependency steps in `[[deps.step]]`, then `post_install` and the
   editable installs.
8. Install the push guard.
9. Open the tmux session, through `workmux open` (not from the hook).

Setup reads the config, the templates and the seed files from the main
checkout. A feature branch cannot change the rules its own agent runs under.

`wtx teardown` runs the `pre_teardown` hook, kills the session and frees the
ports. The workmux `pre_remove` hook calls it, so `wtx done`, `wtx land` and
`workmux remove` do too. Run inside the session it removes, it leaves the
session alone: workmux closes it once the worktree is gone.
It never removes the worktree of a paired repo, which may hold work not pushed.

## The push guard

The guard is a plain git `pre-push` hook, in the hooks folder git really uses
(it follows `core.hooksPath`). The protected branches are written inside it.
From a worktree, it refuses a push to a protected branch and a push to any
branch other than the worktree's own. The main checkout is free, it is where
`wtx land` works.

A `pre-push` hook that was there before is kept as `pre-push.before-wt` and
still runs. The guard works next to lefthook. Setup installs it, `wtx guard`
installs it by hand and `wtx guard --show` prints it.

## The agent

`[agent].tool` is `claude` or `opencode`. For one worktree, `wtx go --agent`
picks the tool and `wtx go --llm` the model.

With Claude Code, setup writes `.claude/settings.local.json` (model, subagent
model, effort, compact window, disabled MCP servers, permissions, sandbox) and
`.claude/rules/wtx.md`, which Claude loads every session: the ports, the log
file of each server pane, how to use `wtx curl`, which servers wait for
`wtx start`, and, in a branch worktree, to
commit the work before it says the work is ready to land. With
`explore_agent_model` it also writes `.claude/agents/Explore.md`. With
opencode, setup writes `opencode.json`.

The agent pane starts `claude --continue` (opencode: `opencode -c`), so you
find your conversation again. With a brief it starts a new conversation on that
brief (opencode runs the brief with `opencode run`, then opens the TUI on the
same session).

## Permissions

The agent runs on a baseline that wtx ships, plus the `[permissions]` of the
repo. A repo can only add rules, never remove one. In short: reading is
allowed, writing to the internet asks, force pushes and remote changes are
denied, and a push to a protected branch is denied on its own.

An `ask` rule beats every `allow` rule. So never put a bare interpreter
(`python`, `node`, `sh`) in `ask`: the agent writes files through those, and
would ask on every edit.

External repos in `[[repos]]` come in two kinds. `read`: the agent reads it
with no prompt and never writes there. `pair`: the same, until you run
`wtx go <branch> --with <name>[=<branch>]`. Then that repo gets a worktree of
its own, the agent can edit it, and the work lands through that repo's own
pull request.

## Briefs

A brief is a task written down for the agent. `wtx go <branch> --prompt <file
or text>` writes it to `PROMPT.md` at the worktree root. The agent pane renames
it to `PROMPT.sent.md` and starts on it, in `brief_permission_mode` (`plan` by
default). So the agent comes back with a plan, not with edits.

`wtx brief [branch] --prompt <file or text>` sends a brief to a worktree that
already exists. It restarts the agent pane on a new conversation, in plan mode.

`wtx brief [branch] --prompt ... --build` is for a plan approved from outside
the pane (git-board's "Approve the plan" button), or a note to an implementer
already at work. The agent's own conversation goes on with the brief as its
next message (`claude -r <id>`, the id its hooks gave `wtx notify`; `claude
--continue` when no id is known; opencode `run -c`), on `build_model`, at
`build_effort`, in `build_permission_mode`, and the brief carries no
`wtx-effort:` instruction.

In Claude Code, the `/wtx-create` skill writes the brief with you and runs
`wtx go` for you.

wtx appends every plan that you accept to `PLAN.md` at the worktree root,
with a header that gives the date and the model. It does this with or without
orchestration. A revision, or stage 2 of a big issue, goes after the first
plan and does not replace it. Both ignore lists carry `PLAN.md`, so the
worktree stays clean. wtx writes `PLAN.md` only when git ignores it, so a
`PLAN.md` that your repo tracks stays as it is. `wtx land` publishes the brief
and the plans before it removes the worktree. See [Keeping the plans](#keeping-the-plans). opencode has
no `ExitPlanMode` hook, so it saves no plan.

## Plan on one model, build on another

Turn on `[agent.orchestration]` and a brief plans on `plan_model`, in plan
mode, at `plan_effort`. The plan ends with a line `wtx-effort: <level>`. When
you accept the plan, the `ExitPlanMode` hook runs `wtx handoff`. It restarts
the agent pane on the same conversation (`claude -r`), on `build_model`, at
the effort the plan asked for (`build_effort` when it names none), in
`build_permission_mode`. You read the plan and press accept. Nothing else.

```toml
[agent.orchestration]
enabled = true
plan_model = "fable"     # writes the plan
plan_effort = "low"      # planning is reading and thinking
build_model = "opus"     # implements it, at the effort the plan asked for
```

For one worktree, when you already know the plan is a big one:

```sh
wtx go feat/thing --prompt brief.md --plan-effort high
```

`--plan-model` works the same way. A handoff that is waiting shows in
`wtx status`, and every handoff is traced in `$XDG_RUNTIME_DIR/wtx/handoff.log`.

With opencode there is no restart. When you accept the plan, the TUI switches
to the build agent, and `opencode.json` ties a model to each agent, so the
model follows. The `wtx-effort:` line does nothing there.

## Which session needs you

`wtx install-machine` adds hooks to Claude Code that call `wtx notify` with the
state of the session: `start`, `running`, `stop`, `idle`, `permission` or
`end`. wtx keeps one state file per session under `$XDG_RUNTIME_DIR/wtx` (or a
private `wtx-<uid>` directory in the temp dir when that variable is not set).

The hooks are for the whole machine, so they fire in every Claude session, not
only in the ones wtx started. A `claude` that runs in no tmux session (in a
plain terminal, in an editor, in a folder that is not a repo) gets a state too.
Its key is `plain:<conversation id>`, and it keeps the folder and the agent
process with it. It leaves the list:

- when the conversation ends (`/exit`, `/clear`, `/resume`): the `SessionEnd`
  hook, `wtx notify end`;
- when its process is gone (killed, crashed, terminal closed): the next read
  sees it, on Linux.

`wtx waiting` lists every session that waits for you, on the whole machine:
wtx sessions of every repo and plain ones, the longest wait first. A plain
session shows its folder.

```
$ wtx waiting
 2h05  permission  ~/code/chant          Claude needs your permission to use Bash
  12m  idle        intermittence/feat-x  Claude is waiting for your input
```

`--all` also shows the sessions that just finished, `--json` gives the session
key, the folder and the conversation id.

Inside tmux:

- the status line shows the sessions that wait for you (`wtx tmux-status`).
- `workmux dashboard` and `workmux sidebar` show every session and its agent,
  from workmux's own status hooks (`workmux setup --hooks`). They show
  working, waiting and done. The states only wtx knows (permission, idle,
  landed) are in the status line and in `wtx status`.

Outside tmux, a desktop notification tells you which session needs you. A click
brings the terminal to the front, on that session. `WTX_NOTIFY_CLICK=0` turns
the click off. The banner goes away on its own when the agent starts working
again.

The status line and the banner show plain sessions too. A click on the banner
of a plain session cannot bring its terminal to the front: it opens a new
terminal in its folder. The state keeps the conversation id and the process,
so a real jump is possible later, but each terminal needs its own code (kitty
and wezterm can focus a window from outside, GNOME Terminal on Wayland cannot).

When a Claude agent stops in a branch worktree with uncommitted changes, the
`stop` hook sends it back one time: commit the work, or say in one line why
not. `wtx land` refuses uncommitted changes, so an agent that says "ready"
without a commit is not ready. It happens once per prompt you send, never in a
loop, and never in the plan phase or in the main checkout. opencode has no
hooks, it only gets the written rule.

The commit nudge, the plan handoff and auto-land are for wtx sessions only. A
plain session gets a state and a banner, nothing else. And a wtx session keeps
its state when its agent exits: teardown clears it.

## Status

`wtx status [branch]` prints one line per worktree of this repo: the branch,
whether its session is up, its state, and its ports. For every session on the
machine that waits for you, in every repo and outside tmux, use `wtx waiting`
(see "Which session needs you"). Below it: a handoff that is waiting,
the external repos (paired branch and path, or read only), and whether the
review is up to date. `--json` gives the same data plus the session name, the
agent and the model.

## Landing

`wtx land [branch]` runs from the main checkout only. It needs `gh`.

1. It refuses a protected branch, a worktree with uncommitted changes, and a
   branch cut from a newer protected branch (for example from `stage` while
   `dev` is behind).
2. It rebases the branch on `origin/<base_branch>`. On a conflict it aborts
   the rebase and tells you where to fix it.
3. It pushes the branch with `--force-with-lease`.
4. It opens a pull request with `gh`, turns on auto-merge (or merges now if the
   repo has no auto-merge), and waits up to 30 minutes for the merge.
5. It removes the worktree and deletes the branch, local and remote.

`--local` skips GitHub. It runs the `[checks]` lint and test commands after
the rebase and before any push, so a branch that fails them never reaches
origin. Then it pushes the branch, merges it with `--no-ff` into the base
branch and pushes that. `--skip-checks` skips the checks, `--keep-branch` keeps
the branch.

You can also land from the branch session itself: press `prefix+X`, then `l`.
A `land` window opens in that session and runs `wtx land <branch>` from the
main checkout, so you see every step. If the land stops (a rebase conflict, a
failed check, a PR that is still open after 30 minutes), the window stays open
with the reason, next to the agent. Press `prefix+X l` again while a land runs
and you go back to its window. It does not start a second one.

If the land works, the window shows what landed and waits:

```
✓ landed feat/x into dev
  pull request https://github.com/org/repo/pull/37
  2 commits, 4 files changed, 120 insertions(+), 8 deletions(-)
    913b62d feat(land): auto-land, the agent fixes what stops the land
    7b3b654 fix(land): say clearly how an in-session land ended

  Enter  remove the worktree and the branch, close this session
  q      keep them, close this window
```

The commits and the size come from the merge commit. On the merge road the
second line is `merged locally, nothing was pushed`. A desktop notification
says the branch landed, because a PR land can take 30 minutes.

- Enter removes the worktree, closes the session and deletes the branch, local
  and remote (with `--keep-branch`, the branch stays). Your tmux client moves
  to another session. There the status line says how it ended, for example
  `landed feat/x into dev, worktree removed, branch deleted`, until you press
  a key. If the worktree could not be removed, it says so and tells you to run
  `wtx done <branch>`.
- q or Esc keeps everything. The session stays marked `landed`: in the tmux
  status line and in `wtx status`. Other keys do nothing.

Land a branch that is already in the base (a PR merged on GitHub, a land
window you closed with q) and it skips the rebase, the checks and the merge.
It goes straight to the same recap, so `prefix+X l` again is how you close a
landed session. It looks for the merge commit of the branch in
`origin/<base_branch>`, or in `<base_branch>` on the merge road.

A plain `wtx land` in a terminal prints the same recap, then cleans up at
once, with no key to press. Its last line is read from the repo after the
clean up, not guessed.

### Auto-land

`wtx land <branch> --auto`, or `prefix+X` then `a` in the branch session, tries
to land. When the land stops on something the agent of the branch can fix, it
gives the agent the problem, and tries again when the agent stops:

| the land stops on | the agent is asked to |
|---|---|
| uncommitted changes in the worktree | commit the work |
| a rebase conflict | run `git rebase origin/<base>`, resolve, run the lint and tests |
| a merge conflict (`--merge`) | run `git merge <base>`, resolve, commit |
| a failed check | fix what the check reports, commit |

The task goes to the agent's own conversation (`claude -r`), so it keeps
everything it knew. If the agent is in the middle of a turn, nothing runs: the
auto-land waits for its stop, because a rebase under an agent at work breaks
that work. `--merge`, `--local`, `--skip-checks` and `--keep-branch` go along,
and every try uses the flags of the first one.

It stops, and says why in the `land` window and on the desktop, after 3 tasks,
when the agent changed nothing since the last try (it could not, or said
why), or on a stop the agent cannot fix (a dirty main checkout, a protected
branch, a PR still open). The agent never lands itself, and never decides to.
`wtx land <branch> --stop-auto` turns a waiting auto-land off. It needs Claude
Code: opencode cannot take a task from wtx.

### Local merge

Some repos have no remote, or must never push. With `land = "merge"` under
`[repo]`, `wtx land` only runs `git merge --no-ff` into the base branch, in the
main checkout. No fetch, no rebase, no push, and it does not need `gh`.
`wtx land --merge` does the same for one land, on any repo.

`prefix+X` then `m` runs `wtx land --merge` from the branch session, in the same
`land` window. It works on any repo. On a repo with a remote, the base branch
ends up ahead of `origin/<base>`, and you push it when you want. In a repo with
the rule, `l` and `m` do the same thing.

The land stops before anything changes if the worktree or the main checkout
has uncommitted changes, or if a `[checks]` command fails. On a merge conflict
it aborts the merge. In all these cases the session, the worktree and the
branch stay, and the window shows why.

`[checks]` run in the worktree before the merge, as with `--local`. There is no
rebase, so if the base moved on, they test the branch alone, not the merge
result. The land says so. `--skip-checks` and `--keep-branch` work the same.
`--local` adds nothing here.

After the merge the worktree and the local branch go. The remote branch, if
there is one, is not touched. With no remote the local branch can be the only
copy, so it is deleted only if the base contains it. If not, land warns and
keeps it.

With the rule, the local base branch is also the default base for the rest.
`wtx go` cuts a new worktree from the local `<base_branch>`, not from
`origin/<base_branch>`, and does not fetch. `wtx review` diffs from it too. So
a new worktree sees what was landed and not pushed yet, and a review does not
show those commits as part of the branch. A base you give (`wtx go feat/x
origin/dev`, `wtx review --base <ref>`) still wins. `wtx land --merge` on a
repo without the rule does not change this: the default base stays origin.

### Keeping the plans

The brief (`PROMPT.sent.md`) and the accepted plans (`PLAN.md`) exist only in
the worktree, and the land removes it. `plans` under `[repo]` tells `wtx land`
where to publish them first. If the worktree has neither file, the land does
nothing.

| `plans` | What `wtx land` does |
| --- | --- |
| `pr` (default) | One comment on the pull request, before the merge. The brief and each plan are in their own collapsed block. |
| `issue` | The same comment, on each issue that the pull request closes. If it closes none, the comment goes on the pull request. |
| `docs` | Writes `<plans_dir>/<branch>.md` (`docs/plans` by default) in the worktree and commits it on the branch, before the land. No comment. |
| `off` | Nothing. wtx still keeps `PLAN.md` in the worktree. |

The comment starts with one line that you can read without a click. The
brief and each plan are folded below it, and each plan names its date and its
model. GitHub refuses a comment over 65,536 characters, so land splits a
longer text over several comments.

Land posts a comment once per branch and text. A second land finds it and
posts no copy. If you accept a new plan between two lands, the second land
posts a new comment with it. If a land stops halfway through several
comments, the next land posts only the missing ones.
`pr` and `issue` need a pull request, so `--local` and `--merge` post nothing.
`docs` works with every kind of land (pull request, `--local`, `--merge`),
because it is only a commit. A comment that fails gives a warning and the
land goes on. wtx never changes the pull request body.

## Review

`wtx review [branch]` shows the branch diff in [hunk](https://hunk.dev), with
the notes of the agent that wrote it beside the code. It runs from any checkout
of the repo, like `wtx brief`, and refuses a protected branch.

1. It asks the branch agent for its notes. This is one headless turn at the end
   of the worktree's last conversation, so the agent remembers why it did each
   thing. The turn is forked and not saved: the agent pane keeps its own
   conversation. The answer is a short plan, what the agent ran to check the
   change (tests, commands, a page it opened, or "nothing"), the files in the
   order to read them, and one note per hunk.
2. wtx checks the answer and writes it next to the handoff records, as
   `<session>.review` (the hunk sidecar) and `<session>.review.meta` (the
   commit it was written for). Nothing is written in the checkout.
3. It opens `hunk diff origin/<base_branch>...HEAD --agent-context <file>` in a
   `review` window (the local `<base_branch>` with `land = "merge"`) of the branch session. Outside tmux, hunk runs in the
   current terminal.

The notes are reused while the branch does not move. `--force` asks again,
`--base <ref>` reviews another range, `--no-open` only writes the notes. The
review only covers commits: uncommitted work gets a warning.

In tmux, `prefix+r` does the same from any pane of a branch session. The
`review` window opens at once, and asks the agent first when the saved notes do
not match the last commit. An error shows in that window, or on the status line
when there is no window to open (a protected branch, a session that is down).
`prefix+r` takes the place of tmux's own `r`, which redraws the screen.

In hunk, press `c` on a line to type a note. When you quit hunk (or close the
window), wtx sends your notes to the agent pane, as one message, and the agent
fixes them in the same conversation. `wtx review [branch] --notes` sends them
earlier, while hunk is still open. A note never goes twice. A note you delete
in hunk still goes if it was there for a second. If the agent pane is down, the
notes are kept and `--notes` sends them later.

Without hunk, wtx prints the agent's notes and then the plain diff.

It runs on demand only, never on a hook: each run costs one agent turn.
`wtx land` warns (and goes on) when a branch has no review or an old one, and
`wtx status` shows it.

## The Claude status line

`wtx install-machine` also sets the Claude Code status line to
`wtx statusline`. It shows, on one line:

```
Opus 5.5 high · 84k/500k 17% before compact · ⎇ feat/x · PR #29 · wtx build · 3 to land in dev
```

- the model and its effort (and `fast` in fast mode);
- the context in use, against the size where Claude Code compacts. That size
  comes from `autoCompactWindow`, read in the same settings files Claude Code
  reads (a value per model wins). Green, then yellow at 60%, red at 85%;
- the branch. It is a link to the branch on GitHub (or GitLab) once it is
  pushed, and dim before. The open pull request is a link too;
- in a wtx session, the phase: `plan` (the brief started in plan mode),
  `build` (the plan is accepted, or the brief started in build mode), or
  `review` (a `wtx review` matches the branch, or notes went back to the
  agent);
- in a wtx repo, whether the work is in the base branch: `3 to land in dev`
  (dim) while commits are not in it, `✓ landed in dev` (green) once they all
  are. A fresh branch with no commit shows neither. It reads local refs only,
  so a merge done on GitHub shows after the next fetch. A squash merge done on
  GitHub is not seen (its commit is a new one); `wtx land` never squashes.

Links need a terminal that knows OSC 8 (GNOME Terminal, Ptyxis, kitty,
WezTerm, iTerm2). In tmux, `install-machine` adds the `hyperlinks` terminal
feature (tmux 3.4 or later). It also sets `FORCE_HYPERLINK=1` in the Claude
settings, because inside tmux Claude Code thinks links do not work. Ctrl+click
opens them.

If you already have a status line, wtx keeps yours and says so.

## Machine setup

`wtx install-machine` prints what it would change. `--apply` writes it, with a
backup of each file. It sets up:

- `~/.bashrc`: `eval "$(wtx shell-init bash)"`.
- `~/.tmux.conf`: the status line. An older wtx also wrote `prefix+s` and
  `prefix+g` lines: they are commented out, tmux's own `prefix+s` is back. Also
  `copy-command` (`pbcopy`, `wl-copy`, `xclip` or `xsel`, the first one
  found), so text you select with the mouse in a pane goes to the system
  clipboard. No shift, no zoom. Double click copies a word, triple click a
  line. This needs tmux 3.2 or later and `set -g mouse on`, which wtx does
  not set for you. If you already set a `copy-command`, wtx keeps yours.
- the global git ignore, so the generated files never show as untracked.
- `~/.claude/agents/Explore.md`: the search agent on haiku.
- `~/.claude/settings.json`: the hooks that call `wtx notify` and
  `wtx handoff`, and the status line (`wtx statusline`).
- `~/.tmux.conf`, with tmux 3.4 or later: OSC 8 links go through, so the
  branch in the status line can be clicked.
- the skills `/wtx-init` and `/wtx-create` in `~/.claude/skills`.
- `workmux setup --hooks`, workmux's own status hooks for its dashboard. Only
  from a real terminal, it asks a question. Not its skills: its `merge` skill
  goes around `wtx land`, and `wtx doctor` warns when it is installed.

The hooks and the Explore agent are machine-wide. They also apply to Claude
Code sessions that are not wtx worktrees.

`wtx doctor` checks the machine and the repo you are in, and gives a fix for
each failed check. `--json` for scripts.

`wtx shell-init bash` prints what `~/.bashrc` sources: tab completion for
`wtx`, and three short aliases: `wtgo` (`wtx go`), `wtdone` (`wtx done`) and
`wtland` (`wtx land`).

## Dry run and help

`wtx -n <command>` (or `--dry-run`) prints what would change and runs none of
it. The flag goes before the command: `wtx -n go feat/x`.

`wtx help` lists the commands, `wtx help <command>` shows one.

## Commands called by machines

You do not run these yourself. They are listed so nothing is a mystery.

| Command | Called by |
| --- | --- |
| `wtx hook post-create`, `pre-remove` | workmux, when it creates or removes a worktree |
| `wtx pane <name>` | each pane of a session, when workmux opens it |
| `wtx wait <name>` | an on demand server pane, until it is started |
| `wtx notify <state>` | the agent hooks, to record the session state (`end`: `SessionEnd`) |
| `wtx handoff` | the `ExitPlanMode` hook, to start the build |
| `wtx tmux-status` | the tmux status line |
| `wtx statusline` | the Claude Code status line |

## Every command

| Command | What |
| --- | --- |
| `wtx init` | write `wtx.toml` for this repo. In a repo set up already: remove the old `.wt.toml`, add the new ignore lines |
| `wtx config [validate]` | check `wtx.toml` |
| `wtx go <branch> [base]` | branch, worktree, session, agent. Or `all`. |
| `wtx all` | bring every worktree's session back, detached |
| `wtx recent [count]` | where you last worked, in every repo, and reopen what you pick |
| `wtx dashboard` | `workmux dashboard`, inside tmux so a jump lands in this terminal |
| `wtx done [branch]` | close a worktree, keep the branch |
| `wtx land [branch]` | rebase, pull request, merge, clean up. `--merge`: local merge, nothing pushed. `--auto`: the agent fixes what stops the land |
| `wtx review [branch]` | the agent's notes beside the diff, in hunk. `--notes` sends yours back |
| `wtx open [family] [branch]` | print and open a dev server URL |
| `wtx curl [family] [path] [curl flags]` | curl one of this worktree's servers, without knowing its port |
| `wtx start [name ...]` | start a server pane that has `on_demand = true` |
| `wtx status [branch]` | ports, sessions and pairings |
| `wtx waiting` | every session that waits for you, in every repo and outside tmux |
| `wtx setup` | make a worktree runnable, again |
| `wtx teardown` | kill the session and free the ports |
| `wtx tmux` | create or attach this checkout's session |
| `wtx brief [branch] --prompt ... [--build]` | send a prompt to a worktree's agent pane. `--build`: continue the conversation, in build mode |
| `wtx hook <event>` | called by workmux |
| `wtx pane <name>` | called by each pane of a session |
| `wtx wait <name>` | called by an on demand server pane, before its command |
| `wtx notify <state>` | called by the agent's hooks |
| `wtx handoff` | called by the agent's `ExitPlanMode` hook |
| `wtx tmux-status` | one line for tmux `status-right` |
| `wtx statusline` | the Claude Code status line, reads its JSON on stdin |
| `wtx doctor` | check this machine |
| `wtx install-machine` | the shell, tmux and agent hook setup |
| `wtx shell-init [bash]` | print the shell functions to source |
| `wtx guard` | install or show the push guard |

`wtx init` has more options: `--scan` prints its guesses as JSON and writes
nothing,
`--edit` merges an existing `wtx.toml` with a fresh scan, `--from-json` writes
from answers (this is what `/wtx-init` uses), `--lab`, `--no-notes` and
`--force`. See `wtx help init`.
