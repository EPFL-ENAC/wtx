# What breaks, and what wtx does about it

Every rule in this tool is here because something went wrong once. This is the
list, so nobody has to learn them twice.

## git and workmux

**The main checkout is what git says.** The old wt tool exported `$WT_MAIN`,
which named whichever worktree held the default branch, and scripts that read
it ran in the wrong repo. workmux exports `WM_PROJECT_ROOT`. wtx reads neither
and resolves the main checkout with `git rev-parse --git-common-dir`. A test
asserts no module reads `$WT_MAIN`.

**A new branch tracks its base.** `workmux add --base origin/dev x` leaves `x`
tracking `origin/dev` with git's default `autoSetupMerge`. Then `git pull`
rebases the work onto dev and the next push is refused. wtx repairs this on
every setup, not only the first, because a branch can predate the fix.

**A local ref makes a stale base.** `--base somebranch` resolves whatever that
ref pointed at last time it was fetched. `wtx go` defaults to `origin/<base>`
and fetches first. Except with `land = "merge"`: there the local base is the
fresh one, because lands go there and are not pushed. So `wtx go` and
`wtx review` use the local `<base>`, with no fetch.

**`remove` and `close` take no `--config`.** Only `workmux add` and
`workmux open` do, and workmux does not remember it. The others read the first
`.workmux.yaml` they find from their working directory up, then the one in the
main checkout. With none, the session prefix is `wm-` and `remove` leaves the
session alive. So wtx writes its config to the main checkout and runs every
workmux command from there. A test removes a worktree that has its own
`.workmux.yaml` and checks the session went.

**A `.workmux.yaml` on a branch must change nothing.** Setup reads everything
from the main checkout, so a branch cannot change the rules its agent runs
under. wtx passes its own file to `add` and `open` with `--config`, and runs
the rest from the main checkout, where the branch file is not on the way up.
A workmux command typed inside that worktree still reads it: `wtx doctor`
warns.

**workmux slugifies every name.** `feat/Add_X` becomes `feat-add-x`, and so
does a name given with `--name`. wtx computes the handle itself (a-z, 0-9 and
single dashes, which slugify leaves alone) and passes it, so the session name
it computes is the one workmux makes. `feat/x` and `feat-x` share a handle,
so one folder and one session: `wtx go` refuses the second.

**`workmux add` on a branch only origin has cuts a new branch.** It starts
from the base, and the pushed work is not in it. wtx makes the local branch,
tracking `origin/<branch>`, before it calls workmux.

**`workmux remove` deletes the branch.** And for an unmerged one it asks a
question, with nobody to answer it. wtx always passes `--keep-branch`, and
`wtx land` deletes the branch itself, once it knows the base has it.

**`workmux add` and `open` refuse to run with no tmux server.** After a reboot
there is none, and `wtx all` is the first thing you run. wtx starts a server
first, with a session `wtx-home` that keeps it up. A test checks it starts
one, once.

**`workmux dashboard` jumps with `tmux switch-client`.** From a plain
terminal there is no client to switch. tmux moves another terminal that is
attached somewhere, and the dashboard quits as if it worked. `wtx dashboard`
(and `wtx all`) run it in place inside tmux, and from a plain terminal in a
session `wtx-dashboard` this terminal attaches to. A test checks both.

**The date of a conversation file is not when you last worked.** Claude Code
also writes to the file with no new message in it. On a real machine some
files were two weeks younger than their last message. `wtx recent` reads the
time of the last message in the file. And the folder name of a conversation
does not give the path back (every other character is a dash), so it reads
the `cwd` in the file too.

**The hook must not open the session.** When a human runs `workmux add`,
workmux opens the session after its `post_create` hook. When `wtx go` runs,
it opens the session once the brief is in place. A session opened by the hook
too launched the agent twice.

**What differs per worktree cannot go in the workmux config.** The file is
one per repo, and two `wtx go` can run at once. Whether the agent starts on a
brief, and in which phase, travels in a one-shot `<session>.launch` record
that the agent pane reads and deletes.

**`workmux setup` asks a question.** With no terminal it fails or hangs.
`install-machine` runs it only from a terminal, and prints the line otherwise.
Only `--hooks`: workmux's `merge` skill merges and removes the worktree around
`wtx land`, and `wtx doctor` warns when it is installed.

**`cargo install workmux` fails without `--locked`.** A newer version of a
dependency misses a feature workmux uses. `wtx doctor` and the docs say
`--locked`.

**A half deleted worktree still shows in `git worktree list`.** Resolving a
branch to a path then gave the main checkout, where the guard exempts itself,
and a push to the base branch went through. `worktree_path_for` prunes first and
checks that the `.git` entry really exists.

## the push guard

**lefthook skips a pre-push job it thinks has no matching files.** It did that
on a real push to a protected branch, and a guard that can be skipped is not a
guard. wtx installs a plain `.git/hooks/pre-push`, always, and it is installed
after the dependency step so a hook manager is not the one that replaces it.

**A guard that reads a file from the repo is not a guard either.** A branch cut
before the tooling existed has no such file. The whole guard, protected branch
list included, is baked into the hook.

**`core.hooksPath` wins over `.git/hooks`.** A guard in the directory git
ignores never runs, so wtx follows the setting.

**An existing pre-push hook is kept** as `pre-push.before-wt` and still runs,
with the same refs on its stdin.

**A copy of the guard under another name is a loop.** `lefthook install` moves
the hook it finds to `pre-push.old`, and lefthook runs `pre-push.old`. When the
hook it moved is the guard: guard, then lefthook (as `pre-push.before-wt`), then
the guard again as `pre-push.old`, then lefthook... One push left 33,000
processes. The guard sets `WTX_PUSH_GUARD_RUNNING` and exits at once when it is
already set, install removes every `pre-push.*` that holds the guard, and
`wtx doctor` warns about one.

## the agent sandbox

**It cannot reach loopback.** Even with localhost in the allowed domains.
That is what we want: the other worktrees' servers and the local databases are
all on loopback. `wtx curl` is the only command excluded from the sandbox, and
it can only reach this worktree's own ports (see below).

**A plain curl outside the sandbox reaches everything.** `curl *` and
`docker *` used to be in `excludedCommands`, so a plain `curl` hit every other
worktree's servers, every local DB, any host, with no sandbox at all. `docker`
was the same, and worse. Both run in the sandbox now. A `curl` GET to an
allowed domain still works, a local port does not. A test asserts that
`wtx curl *` is the only excluded command.

**It could not bind a port either, so test suites failed.** Go's httptest, and
any test that serves on `127.0.0.1:0`, got "bind: operation not permitted" on
macOS, so the agent could not run the repo's own checks. The baseline sets
`sandbox.network.allowLocalBinding`. A process may listen on a local port; the
agent still cannot reach another worktree's servers.

**A signed commit needs the signing agent.** The sandbox refuses every unix
socket it is not told about, so with `commit.gpgsign` on, `git commit` failed
with "can't connect to the gpg-agent". Setup reads the main checkout's git
config and allows the one socket git signs through: gpg-agent's
(`gpgconf --list-dirs agent-socket`) for openpgp and x509, `$SSH_AUTH_SOCK` for
ssh. macOS matches the real path and `/var` is a link to `/private/var`, so both
spellings are listed. Checking a gpg signature still fails in the sandbox (gpg
opens `~/.gnupg/trustdb.gpg`), and nothing needs it to.

**An ask rule beats an allow rule, so the agent could not POST to its own
backend.** `Bash(curl *-X*)` is in `ask` to catch a write to the internet, and
it catches `curl -X POST http://127.0.0.1:18065/items` with it. Rules are globs
over the command text with no way to say "not loopback", and a PreToolUse hook
cannot help either: a matching ask rule prompts whatever the hook answers. So
the agent gets a different verb. `wtx curl <family> [path] [args]` builds the
URL from the worktree's own ports, matches no ask rule, and is allowed with any
flags. It is narrower than the `curl http://localhost:*` rules it replaces,
which reach every other worktree's servers too.

**It cannot reach the tmux socket.** So server panes are mirrored to
`.wt-logs/*.log`, which is the agent's only window into why a server misbehaves.

**`wtx start` must not leave the sandbox.** A start command outside the
sandbox that types a server's `cmd` in its pane looks safe if it reads the
command from `wtx.toml`. It is not: wtx finds the main checkout from the
current directory, and the agent chooses that. It can make a small git repo
with its own `wtx.toml`, give it the same repo name and branch, and the start
command then types any command in a pane outside the sandbox. So `wtx start`
runs in the sandbox and only drops `.wt-logs/<name>.start`. The pane's own
`wtx wait` takes it and the pane runs the command it read when the session
opened. `.env.worktree` is loaded once, before the wait, and not on each start:
the agent can write that file, and a pane that sources it on request would run
the agent's line outside the sandbox whenever the agent likes. `wtx start`
also removes the request file before it creates it, and never follows a link:
a human runs it outside the sandbox, in a folder the agent can write.

**None of that is discoverable.** The ports are picked per worktree, the panes
are invisible, and the log files are named after panes. wtx writes them down in
`.claude/rules/wtx.md`, which Claude Code loads every session, and which is not
the repo's own `CLAUDE.md`: that one belongs to a human.

**A "you cannot" line in the rules file outlives the limit it describes.**
Claude in Chrome could not open a localhost page when this was written:
navigating gave "This site is blocked by your organization's policy" and the
[request to allow it](https://github.com/anthropics/claude-code/issues/75289)
was closed as not planned. So the rules file told every session the browser was
no use, and it kept telling them long after it stopped being true. Ten worktrees
in a row read it and decided they had no way to look at their own frontend.

It works now, checked on 2026-09-11 against a local server whose log shows the
hits, on both `http://127.0.0.1:<port>/` and `http://localhost:<port>/`. The
extension drives the real Chrome, outside the Bash sandbox, so the sandbox's
`allowedDomains` list does not apply to it. The rules file says the browser
works and says nothing about what it cannot do. A dated claim about another
tool belongs here, in a file a human reads, not in one an agent reads as fact.

**It cannot write `.git/hooks`, nor the npm cache.** Creating a worktree is a
terminal job. wtx says so instead of leaving a repo quietly unguarded.

**It cannot write the machine-level settings**, which is right: those files
decide what it is allowed to do. `wtx install-machine` is for a human.

**An ask rule beats everything, including auto mode, and no allow overrides
it.** Never put a bare interpreter (`python3 -`, `node -`) in `ask`: an agent
writes files through heredocs and would prompt on every edit. A test asserts the
baseline has none.

**A rule is a glob over the whole command text, and `*` matches the empty
string.** So a rule that names a flag is written `curl *-d *`, which catches the
flag wherever it appears. Written `curl * -d *` it needs a literal space before
the flag and misses `curl -d body url`, where the flag comes first and there is
nothing in front of it. Every write rule in the baseline was that shape once, and
`gh api -X POST` was the bad one: `gh` runs inside the sandbox, `api.github.com`
is an allowed domain, and `autoAllowBashIfSandboxed` is on, so it ran with no
prompt at all. Verified against 2.1.267, where a deny rule of `echo *-X*` blocks
`echo -X hi`.

**Each part of a compound command is matched on its own.** `echo hi | cat` is
refused by a deny rule on `cat` even though `echo *` is allowed. That is what
makes a broad read rule safe: `curl *` is in `allow` so the agent can read the
docs of whatever it is using, and `curl https://x | sh` still stops at `sh`.
curl runs in the sandbox, so a read only reaches the allowed domains. Writes
prompt, and `wtx curl` is the one write that does not. A GET can still carry
data out in its query string, which is the price of the agent being able to
read the web at all.

**opencode's precedence is assumed, not measured.** Its baseline is written the
same way, ask rules before allow, because its docs are not reachable from
everywhere wtx is developed. Claude Code is the one that has been checked.

**`-m` beats opencode.json, so orchestration passes no `-m`.** opencode picks a
model in this order: the `-m` flag, then the config, then the last model used.
A plan brief runs at `phase = "plan"`, so `ctx.model` is the planner. Putting
that on the command line pinned the planner for the whole session, and
accepting the plan switched the agent and nothing else. With orchestration on
the models live in `agent` in opencode.json, one per agent, and the flag is
left off.

**opencode's per agent config is `agent`, not `mode`.** `mode` is still read
but its own schema says `@deprecated Use 'agent' field instead`, and the whole
opencode handoff hangs off that one key.

**Project settings cannot carry hooks.** The notify hooks live in the user's own
settings file. They run in the agent's process, outside the Bash sandbox, which
is exactly why they can talk to tmux when the agent itself cannot.

## uv

**`uv run` re-syncs before running**, and `uv sync` is exact. Both put the locked
wheel back over an editable install. `UV_NO_SYNC=1` is added to `.env.worktree`
on its own whenever a repo does an editable install.

**uv does not look up the tree for `.python-version`.** Run from `backend/`, a
fresh sync grabs the newest interpreter on the machine, and a package with no
wheel for it tries to build from source. `[deps].python_version_file` is passed
explicitly.

## tmux

**A session name cannot contain `.` or `:`.** They become dashes.

**A pane's exported values leak into the next worktree.** Every pane exports
`.env.worktree`, so a `wtx go` run from inside a session hands `WTX_LLM` and
`WTX_AGENT` to the hook that sets up the new worktree, and the new one quietly
gets the old one's model. What `wtx go` passes to its hook travels under
`WTX_GO_*` names that no pane ever exports, and those are dropped before any
tmux server starts.

**Exported values leak into the tmux server.** If the command that starts the
server had a worktree's ports exported, every later pane in every session
inherits them, including the main checkout's. wtx scrubs them on every run.

**A blocked tmux socket still exits 0.** tmux prints the error on stderr and
returns success, so believing the exit code makes every session look present and
wtx creates none. Reachability is checked by looking at stderr too.

**A pane cannot be found by its title.** An agent rewrites its own pane title as
it works. Panes carry a `@wt_role` option instead. workmux sets nothing on a
pane, so each pane sets it on itself, in `wtx pane`.

**A tmux command in a pane without `-t` hits the active pane.** It does not
mean "this pane". When workmux typed the lines, every pane tagged the last one
it made. `wtx pane` names its pane with `-t $TMUX_PANE` in every call, the log
too. A test checks every call.

**`list-panes -t <session>` lists the window in front only.** It needs `-s` to
see every window of the session. Without it, notes sent when hunk quits found
no agent pane: the review window was in front.

**The `prefix+X` and `prefix+r` bindings are server wide** and the last run owns
them, whatever repo it came from. They bake in no path: the branch comes from
the pane's own directory at key time. The server runs them with their output
nowhere, so `prefix+r` only opens the review window and the slow part (asking
the agent) runs in it, where the human sees it and its errors.

**Closing the session you are sitting in kills the command doing the closing.**
`wtx done` hands the job to the tmux server with `run-shell -b`. And when a
human types `workmux remove` in a pane of the session it removes, the
`pre_remove` hook runs in that pane: the teardown leaves the session alone,
and workmux closes it once the worktree is gone.

**The pane's folder can be gone when you press `prefix+X d`.** tmux then adds
` (deleted)` to `#{pane_current_path}`. And a folder recreated under
`.claude/worktrees/` reads as the main checkout to `git rev-parse`, so wtx said
"dev is protected". The menu now also passes `#{session_name}`, and `wtx done
--path` finds the branch in `git worktree list` (by session, then by the
deepest worktree that holds the path, the main checkout only on an exact
match), never by asking git in the folder. When the worktree is already gone,
it prunes, kills the session and exits 0. Tests cover both cases.

**In a tmux config file `\;` is a literal argument, not a separator.** Only the
command line splits commands on `\;`. In `.tmux.conf` a plain `;` ends the
binding and tmux runs the rest at load time, and `\;` becomes an argument of the
command. A binding that has to do several things calls something that does them.

**A mouse selection in tmux never reached the clipboard.** tmux sends it to the
terminal with OSC 52, and GNOME Terminal, Ptyxis and the other VTE terminals
ignore it. So the copy stayed in a tmux buffer, and people used shift+drag,
which selects across all the panes (so they zoomed first). `install-machine`
sets `copy-command` to `pbcopy`, `wl-copy` or `xclip`, and every default mouse
binding ends in a copy that goes through it. The order matters. On Wayland it
must be `wl-copy` even when `xclip` is there: through Xwayland only X apps see
the copy. On a Mac, XQuartz sets `DISPLAY` too, so `pbcopy` comes first. Before
tmux 3.2 the option does not exist and tmux complains on every config load, so
wtx adds nothing there.


## the plan handoff

**A hook cannot respawn its own pane.** `wtx handoff` runs inside the agent
process, in the agent pane. Restarting that pane kills whatever is running in
it, the hook included, halfway through. The handoff is recorded and a detached
process does the restart, the same trick the desktop notification uses.

**The Stop hook fires on every turn.** More than one of them can see the same
pending handoff, and briefing an agent twice throws away the first run. The
record is claimed by renaming it, so exactly one wins.

**A handoff record must not look like a state file.** `wtx tmux-status` and
`wtx status` read every `*.json` in the runtime directory and key them by
session. A record named `<session>.handoff.json` would sit in that list with
no state. It is `<session>.handoff`. Same for the launch record
(`<session>.launch`) and the review files, `<session>.review` and the ones
next to it (`.meta`, `.notes`, `.sent`).

**A plan brief must not change the worktree's model.** The plan phase runs on
`plan_model` at `plan_effort`, but `.claude/settings.local.json` and a later
`claude --continue` keep the worktree's own model and `[agent].effort`. Writing
the planner into the settings file would leave every later session on it. The
settings are rendered from a context with no phase, which is what makes that
true: `ctx.model` and `ctx.effort` both answer with the worktree's own values
there.

**A flag passed to `wtx go` is gone by the time the handoff runs.** The hook,
the handoff and every later `wtx setup` build their context from scratch, in
another process. `--plan-model` and `--plan-effort` are written to
`.env.worktree` as `WTX_PLAN_MODEL` and `WTX_PLAN_EFFORT`, the same way
`--llm` already was, or the plan pane would start at the level asked for and
everything after it would fall back to the repo config.

**"PostToolUse cannot block" is about the tool, not the turn.** The hooks
reference lists `PostToolUse` as non-blocking, because the tool has already run
by then. A `{"continue": false, "stopReason": ...}` answer still ends the turn,
which is the whole handoff: checked against Claude Code 2.1.266 with a hook on
`Read`, where the hooked run stopped after the tool call and the same run
without the hook answered normally.

**A hook that stops the turn stops the Stop hook too.** The handoff used to be
left for `wtx notify stop` to pick up. Claude Code does not run the Stop hook
when a hook ended the turn itself, so the record was written and nothing ever
claimed it: checked against 2.1.267, where `handoff.log` showed
`record written` and no `claimed` line after it. `capture()` fires the handoff
itself now, and the Stop hook stays as a backup for a record left behind. The
detached process waits two seconds first, so the turn finishes printing before
its pane is respawned.

**The plan is not in the tool call any more.** Claude Code 2.1.267 took `plan`
out of the ExitPlanMode schema: the plan goes to a file and the tool only says
it is ready. A model that follows that description calls it with no arguments,
so a hook reading `tool_input["plan"]` sees an empty string and hands off
nothing, quietly. `plan_from()` tries the tool input, then the tool response,
then any file either of them names.

**A hook that answers "" leaves no trace at all.** Every guard in `capture()`
looks the same from outside: the agent just carries on planning. Finding out
which one fired meant guessing. Each one now writes a line to
`$XDG_RUNTIME_DIR/wtx/handoff.log`, and so does the respawn.

**`WT_BRANCH` is the branch of the shell, not of the directory.** It is
exported by whichever worktree started the pane, so an agent launched from
another worktree carries the wrong one. `notify.session_for()` used to prefer
it and then named a session that does not exist, which records a handoff
nothing ever drains. It reads the branch from the directory and keeps the
variable as a fallback for a detached head. Same trap as `$WT_MAIN`.

**The handoff resumes, it does not re-brief.** `claude -r <id>` continues the
conversation that wrote the plan, so the implementation still has everything the
planner read. A resumed session restores its own model and permission mode, so
`--model` and `--permission-mode` are passed explicitly to override them.

**A plan approved from outside the pane never fires the hook.** git-board's
"Approve the plan" button is the alternative to accepting in the pane, so the
ExitPlanMode hook never runs and there is no handoff record and no
conversation id. `wtx brief` used to restart the agent on a new conversation
in plan mode, so the planner's reading was lost and the person accepted the
plan a second time. `wtx brief --build` resumes the agent's own conversation
instead, by the id its hooks pass to `wtx notify`. notify keeps that id
beside the state file, and settle leaves it alone: an agent at work has no
state and still has a conversation. Not `claude --continue`, unless no id is
known: that takes the checkout's newest conversation, and a memory plugin's
`claude -p` side session in the same directory can be newer than the agent.
And nothing after `||`: a resume that fails (a crash, the person quit) would
start a second conversation on the same brief. The same flag carries a note
to an implementer already at work, as the next message of its conversation.

## the review

**The agent cannot write the review file, wtx does.** The sandbox does not let
the agent write `$XDG_RUNTIME_DIR/wtx`, and a file in the checkout would be one
more generated file for both ignore lists. So `wtx review` runs the agent
headless, reads the JSON from its stdout, checks it and writes the sidecar
itself. hunk refuses the whole file on one bad range, so the check runs before
the file is written, not after.

**The headless turn is forked and not saved.** `claude -p --continue` alone
writes into the conversation the agent pane is using. With `--fork-session`
it gets a new id, but the fork is still saved, and it is now the newest
conversation of the checkout: the pane's next `claude --continue` would open
the review turn instead of the real work. `--no-session-persistence` keeps it
off the disk. opencode has no such flag: `opencode run -c --fork` saves the
fork, and the pane's next `opencode -c` may pick it up. That is a known limit.

**The headless turn runs the machine hooks.** Its Stop would mark the session
as waiting on the human, and a plan in it would be handed off. `--settings
{"disableAllHooks": true}` turns them off, and `wtx notify` and `wtx handoff`
also return early when `WTX_HEADLESS` is set, in case a hook still fires.

**`--allowedTools` takes several values.** Put last, it eats the prompt as one
more tool name and the run has no prompt left. A flag with one value
always follows it in `review_cmd`.

**hunk's `--type all` returns the agent's notes too.** `--notes` must send back
what the human typed, not the agent's own notes, so it reads `--type user`.

**hunk keeps the human's notes in memory only.** Quit hunk and they are gone,
and quitting is how a review ends. The first version only had `--notes`, which
needs hunk still open, and the first real note was lost that way. The review
window runs `wtx review --hunk-window`: it runs hunk, copies the notes every
second to `<session>.review.notes`, and sends them when hunk quits.
`<session>.review.sent` holds what went already, so `--notes` then quit does
not send a note twice. The copy only adds notes, it never drops one: hunk
empties its notes while it shuts down, the copy taken in that moment was empty,
and the second real note was lost that way. The cost: a note deleted in hunk
after it was copied still goes. Closing the window (`Ctrl-b &`, or a new `wtx review`
that replaces it) is a SIGHUP, which kills the watcher before it sends: it is
caught and ends the review like quitting hunk. The window gets the PATH of the
shell that opened it: with the tmux server's PATH, the copy may not find hunk
and fail every second without a word. `prefix+r` only has the server's PATH,
the one from when the server started, so wtx also looks in `~/.hunk/bin`, where
hunk's installer puts it.

**The agent cannot read hunk's notes itself.** hunk talks to its daemon on
127.0.0.1, and the Linux sandbox cannot reach loopback: from the agent, hunk
says no session is open. So wtx pushes the notes into the pane, the agent
never pulls them.

## landing

**Refusing when the base moved on makes the rebase dead code.** The old script
refused to land a branch unless `origin/dev` was already an ancestor of it,
which is false the moment dev gets a commit, so its own rebase only ever ran as
a no-op and everyone rebased by hand. `wtx land` rebases, aborts cleanly on a
conflict, and refuses only the case that check was for: a branch cut from a
newer protected branch (stage while dev lags) that would drag stage into dev.

**A land in the branch's own session kills itself in the clean up.**
`prefix+X l` runs `wtx land` in a window of the branch session, so you see it.
But the last step removes the worktree, the `pre_remove` hook kills the
session, and the kill stops `workmux remove` and `wtx land` halfway: the branch is
merged and the worktree is half removed. So when land runs in the session of
the branch it lands, it hands the clean up to the tmux server with
`run-shell -b` (`wtx land <branch> --cleanup-only`), like `wtx done` does. The
job's output goes nowhere, so it puts the result on the status line. A test
lands a branch from "inside" its session and checks the worktree is still
there until the job runs.

**The land window closes with its command.** A land that stops (conflict,
failed check) would take the reason with it. In the window, land waits for
Enter when it fails, and only then.

**A land that must stay local has to tell its clean up job.** The job is
another process. Forced with `--merge` on a repo without the rule, it reads
`wtx.toml`, sees a normal repo, and runs `git push origin --delete`. So the
hand-off passes `--merge` too, and the land and the job both ask
`merges_locally`. A test runs the hand-off command and checks no push happens.

**With no remote, `git branch -D` can delete the only copy.** A commit can
arrive between the merge and the clean up job, and nothing on origin saves it.
So a local clean up deletes the branch only if the base contains it.

**The Claude Code sandbox leaves empty files in every checkout.** It mounts a
read-only file on each path it protects (`.bashrc`, `.mcp.json`,
`.claude/settings.json`, ...). When the path does not exist it creates an empty
file and never deletes it. `git status` sees them, and land refused every
checkout. So `git.is_clean()` ignores untracked files of 0 bytes, found by
looking at the files, not by a list of names that changes with each version.
Then `workmux remove` refuses a worktree with any untracked file. So
`workmux.remove()` deletes the empty untracked files first. It never passes
`--force` for that: real work can arrive after the check.

**An agent that says "ready" has often not committed.** Nothing told it to,
and `wtx land` refuses a dirty worktree. Every branch worktree gets the rule in
`.claude/rules/wtx.md`, also in a repo with no servers, where the file used to
be skipped. The handoff prompt says it too. And the `stop` hook sends the agent
back one time when the worktree is dirty. One time per human turn, with a
marker next to the state file plus `stop_hook_active`: a block on every stop is
a loop, and an agent that waits on a question has a reason to stop with work
in progress. The marker goes on the next `start` or `running`, and on
teardown.

**A land never closes the session on its own.** It did once: the clean up
ran right after the merge, and the session died under the human. The result
was a status message on some other session, easy to miss. When the clean up
did not run (a PR merged later, a land window closed early), the session
stayed with nothing in it to say the branch had landed. So `land.finish` shows
a recap in the land window and waits for Enter. Until then the session is
marked `landed` (the state file and `@wtx_state`), and a second land on it
finds the merge commit and goes straight back to the recap. A plain `wtx land`
in a terminal does not wait: the human runs it and reads its output.

**The result of the clean up must outlive the session.** Enter hands the clean
up to the tmux server, and the land window dies with the session. The land
names the client that watches it (`#{client_name}`) and passes it to the job
with `--client`. The job shows the result with `display-message -c <client> -d
0` (until a key). It sends a desktop banner only if the worktree is still
there, because then the human has to act. The text comes from
`land.outcome`, which looks at the repo: a "landed" next to a worktree still on
disk is a lie.

**Auto-land must not run under a working agent, nor loop.** A rebase or a
merge in the worktree while the agent edits it breaks the agent's work. So
`running` writes a `.busy` marker next to the state file, and `stop`, `idle`
and a new session (not a compaction) remove it. While it is there, auto-land
only writes its record, and the agent's `stop` hook opens the land window
again. The hook never runs the land itself: the try may restart the agent pane
the hook runs in. The window waits one second first. It gives up when HEAD did
not move since the last try (the agent changed nothing), after 3 tasks, or
when no conversation id is known. Only a human arms it: the record is in
`$XDG_RUNTIME_DIR/wtx`, which the sandbox cannot write. Each task tells the
agent not to run `wtx land`.

**`set-option -t =name` is no session to tmux.** `set-option` and
`show-options` take a pane, and tmux 3.6 answers "no such session" to `=name`.
Write `=name:`. `has-session`, `kill-session` and `switch-client` take a
session and are fine with `=name`. The real tmux tests caught it once they
stopped running against the fake tmux: their helper takes the real binary,
found before `fake_bin` changes PATH.

## desktop notifications

**A `default` action stops the notification from raising anything.** GNOME only
calls `source.open()`, which activates the app and switches to its workspace,
when the notification carries no default action. With one it emits
`ActionInvoked` and nothing else, so clicking used to leave you on the workspace
you were already on. wtx sends the banner with no action and a
`desktop-entry` hint naming the terminal, then watches `gdbus monitor` for
`NotificationClosed` to also move the tmux client.

**The close reason does not say click.** GNOME sends reason 2 (closed by the
user) for a click on the banner and for the x button and Clear alike, so
dismissing a banner also switches the tmux client to that session. The session
was waiting on you either way. `WTX_NOTIFY_CLICK=0` turns it off.

**Banners pile up in the list.** Every permission prompt of the day stays in the
GNOME list until something closes it, and a full list makes the shell crawl. The
notification id is kept next to the state file and `notify.settle()` calls
`CloseNotification` as soon as the session stops waiting, on `start`, `running`,
a handoff, and on teardown.

**One worker per notification is one worker too many.** The worker outlives the
hook (it waits for the click), so a session that asks ten times leaves ten
processes waiting on ids that are already gone, and one click then wakes several
at once. A new worker kills the one it replaces. It is killed by process group,
so the pid is checked against `/proc/<pid>/cmdline` first: pids are reused, and
killing a stale group takes down something unrelated.

## sessions outside tmux

**A plain session's key must never reach tmux.** It is `plain:<id>`, which no
tmux session can be called (`:` becomes a dash). But tmux reads `-t
=plain:<id>` as session `plain`, window `<id>`: a real session called `plain`
would get the mark or be raised by a click. `settle` and `_open_session` skip
tmux for a plain key.

**A plain session must return early in the hook.** The commit nudge, the
handoff and auto-land are about a wtx worktree. `handle` returns right after
`session_for` finds no tmux session. It never puts the plain key in `session`
and falls through.

**SessionEnd does not end a wtx session.** `land.finish` writes `landed` and
then the agent exits, and a handoff kills the old agent after the new one
started. `end` touches nothing in a wtx session. Teardown clears it.

**SessionEnd has 1.5 s and does not fire on a kill.** The hook removes the
state file first, then closes the banner (gdbus can be slow). A kill or a crash
fires nothing, so a plain state also keeps the pid of its agent, and every
read of the list drops a state whose process is gone.

**The parent of a hook is not the agent.** Claude Code runs a hook with
`sh -c`, so `getppid()` can be a shell that is gone a moment later. wtx walks up
past the shells. A pid alone is not enough either, pids are reused: the start
time from `/proc/<pid>/stat` must match too.

**The agent's sandbox hides every other process.** The Bash sandbox has its own
pid namespace. A `wtx waiting` run from an agent would see each plain agent as
dead and delete its state. The state keeps the pid namespace of the hook, and
only a reader in the same one judges.

## installing

**`uv tool install --force <path>` does not rebuild.** uv caches the built
wheel by version and reuses it, so the machine keeps running the first build
whatever the checkout says. For a local checkout use `--editable`, which
follows the working tree, or `--reinstall` to force a rebuild.

## everything else

**A generated file with no ignore line makes a worktree permanently dirty**, and
`wtx land` then refuses to land it. Every file wtx writes into a checkout is in
both ignore lists, the repo's `.gitignore` from `wtx init` and the machine-level
one from `wtx install-machine`. A test asserts a fresh setup leaves nothing
untracked.

**`.env.worktree` used to be rewritten whole**, so a key a human or a repo hook
added by hand was dropped on the next setup, including the automatic one. wtx
merges instead.

**`pkill -f uvicorn` kills every other worktree's servers.** Kill the process
tree you started, or the port.

**`from module import CONSTANT` copies the value.** A later change to the module
never reaches the importer. That is how a `--dry-run` once removed a worktree for
real. wtx calls `proc.is_dry_run()` and a test would catch it again.

**`wtx curl` finds the family and the path itself.** Its words used to be
argparse positionals then a `REMAINDER`. So `wtx curl backend -X POST
/api/health` sent the request to `/` and gave `/api/health` to curl as a second
URL, and `wtx curl /api/health` took the path as the family name. Now the
family is the first free word if it names one (else the first family), the
path is the first free word that starts with `/`, and the rest goes to curl. A
word right after a curl flag that takes a value (`-o /tmp/out`) is never the
path. A test runs the orders that broke.

**`wtx curl` was not pinned to the worktree's port.** It runs outside the
sandbox, so whatever it passes to curl can reach anything. An extra free word
went to curl as a second URL (`wtx curl backend http://other:5432`), and many
flags move the target: `--connect-to`, `--resolve`, `-x/--proxy`,
`-K/--config` (a config file can set `url`), `-:/--next`, `--url`,
`--unix-socket`, `-L` (a redirect). Now it takes an allowlist of flags and
refuses anything else, and refuses any free word past the family and the
path. A test runs each of these.

**The machine hooks fire in every Claude Code session, not only in wtx
worktrees.** `wtx install-machine` writes the notify hooks, the `ExitPlanMode`
hook and the haiku `Explore.md` agent to the user's own settings. In a session
that is not a wtx checkout, `wtx handoff` finds no `wtx.toml`, prints nothing
and the agent carries on. `wtx notify` still sends a desktop notification,
titled with the directory, and the Explore agent runs on haiku there too.
Nothing breaks, but it surprises people.

**`wtx land` splits plans on a marker line, not on headings.** A plan has its own
`#` headings and `---` rules, so `wtx land` cannot tell one plan from the next
by those. Each entry in `PLAN.md` starts with `<!-- wtx-plan -->`, and land
uses that line. The comment that land posts starts with
`<!-- wtx-plans <branch> <hash> -->`, and a second land looks for it before
it posts. The marker names the branch, so stage 2 of an issue (a new branch)
still posts on the same issue. The hash is of the text, so a plan accepted
after a failed land is posted on the next land. Both markers count only as a
whole line, because a wtx brief often quotes them in a sentence. A test posts
twice and finds one comment.
