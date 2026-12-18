"""End to end against a real temp git repo, with faked workmux, tmux and agents."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import calls_of, commit, fake_sessions, remote_git_calls

from wtx import config as config_mod
from wtx import context, envfile, git, guard
from wtx import init as init_mod
from wtx import setup as setup_mod
from wtx.cli import main


def run(args: list[str]) -> int:
    return main(args)


def git_out(args: list[str], cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    ).stdout.strip()


def make_worktree(repo: Path, branch: str, base: str = "origin/dev") -> Path:
    """A worktree in the layout workmux makes, without needing workmux."""
    path = repo / ".claude" / "worktrees" / context.handle(branch)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", branch, str(path), base],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return path


# -- init ---------------------------------------------------------------------


def test_init_writes_a_config_that_validates(repo: Path) -> None:
    answers = init_mod.scan(repo)
    answers.pop("_notes")
    init_mod.write_all(repo, answers)
    cfg = config_mod.load(repo / "wtx.toml")
    assert config_mod.validate(cfg) == []
    assert cfg.repo.base_branch == "dev"
    assert [f.name for f in cfg.ports.families] == ["backend", "frontend"]
    assert cfg.ports.families[0].main == 8000
    assert cfg.ports.families[1].main == 5173


def test_init_finds_the_python_pin_and_the_install_steps(repo: Path) -> None:
    answers = init_mod.scan(repo)
    assert answers["deps"]["python_version_file"] == ".python-version"
    runs = [s["run"] for s in answers["deps"]["step"]]
    assert "npm ci" in runs
    assert any("uv sync" in r and "{python_version}" in r for r in runs)


OLD_WT_TOML = """# Hooks for the wt worktree manager (https://github.com/timvw/wt).
[hooks]
post_create = ["wtx hook post-create"]
post_checkout = ["wtx hook post-checkout"]
pre_remove = ["wtx hook pre-remove"]
"""


def test_init_writes_no_wt_toml_and_ignores_the_workmux_config(wtx_repo: Path) -> None:
    assert not (wtx_repo / ".wt.toml").exists()
    assert ".workmux.yaml" in (wtx_repo / ".gitignore").read_text().splitlines()


def test_init_retires_the_wt_toml_an_older_wtx_wrote(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The eleven repos have a wtx.toml already. init keeps it, removes the
    .wt.toml and adds the new ignore line."""
    (wtx_repo / ".wt.toml").write_text(OLD_WT_TOML)
    gitignore = wtx_repo / ".gitignore"
    gitignore.write_text(gitignore.read_text().replace(".workmux.yaml\n", ""))
    cfg = (wtx_repo / "wtx.toml").read_text()
    monkeypatch.chdir(wtx_repo)

    assert run(["init"]) == 0
    assert not (wtx_repo / ".wt.toml").exists()
    assert ".workmux.yaml" in gitignore.read_text().splitlines()
    assert (wtx_repo / "wtx.toml").read_text() == cfg
    assert run(["init"]) == 1, "nothing left to update: the old refusal"


def test_init_keeps_a_wt_toml_with_more_than_the_wtx_hooks(wtx_repo: Path) -> None:
    (wtx_repo / ".wt.toml").write_text(OLD_WT_TOML + 'post_merge = ["make notify"]\n')
    assert init_mod.retire_wt_toml(wtx_repo) is None
    assert (wtx_repo / ".wt.toml").is_file()


def test_init_does_not_overwrite_without_force(wtx_repo: Path) -> None:
    with pytest.raises(FileExistsError):
        init_mod.write_all(wtx_repo, init_mod.scan(wtx_repo))


def test_edit_answers_keeps_what_the_file_chose(repo: Path) -> None:
    """A re-run must not reset what the human wrote into wtx.toml."""
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)
    text = (repo / "wtx.toml").read_text()
    protect = (
        "protected_branches = ["
        + ", ".join(f'"{b}"' for b in answers["repo"]["protected_branches"])
        + "]"
    )
    assert protect in text
    text = text.replace(protect, 'protected_branches = ["dev", "stage"]')
    assert 'plan_model = "fable"' in text
    text = text.replace('plan_model = "fable"', 'plan_model = "grid"')
    (repo / "wtx.toml").write_text(text)

    merged = init_mod.edit_answers(repo)
    assert merged["repo"]["protected_branches"] == ["dev", "stage"]
    assert merged["agent"]["orchestration"]["plan_model"] == "grid"
    # the keys the old file does not name come from the scan
    assert merged["agent"]["orchestration"]["build_model"] == "opus"
    assert merged["deps"]["python_version_file"] == ".python-version"


def test_edit_answers_reports_where_the_repo_moved_on(repo: Path) -> None:
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)

    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "deploy.yml").write_text(
        "name: deploy\non:\n  push:\n    branches:\n      - stage\njobs:\n  build:\n"
    )
    (repo / "backend" / "Makefile").write_text("BACKEND_PORT ?= 8010\ndev:\n\trun:\n")

    merged = init_mod.edit_answers(repo)
    marked = {c["what"]: c for c in merged["_changes"]}
    assert marked["repo.protected_branches"]["scan"] == ["dev", "stage"]
    assert marked["ports.backend.main"]["file"] == 8000
    assert marked["ports.backend.main"]["scan"] == 8010
    assert marked["panes.backend.cmd"]["file"] == "make run"
    assert marked["panes.backend.cmd"]["scan"] == "make dev"
    # the file's own values are what comes out, the skill asks before moving
    assert merged["ports"]["family"][0]["main"] == 8000


def test_edit_answers_reports_a_service_the_repo_grew(repo: Path) -> None:
    """The file was written before the frontend existed. Keeping the file's
    lists is right, but staying quiet about it means nobody ever adds the
    port and the pane."""
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    answers["ports"]["family"] = [f for f in answers["ports"]["family"] if f["name"] != "frontend"]
    answers["panes"]["pane"] = [p for p in answers["panes"]["pane"] if p["name"] != "frontend"]
    init_mod.write_all(repo, answers)

    merged = init_mod.edit_answers(repo)
    marked = {c["what"]: c for c in merged["_changes"]}
    assert marked["ports.frontend"]["file"] is None
    assert marked["ports.frontend"]["scan"]["name"] == "frontend"
    assert marked["panes.frontend"]["file"] is None
    # the file's own lists still win, the skill asks before adding
    assert [f["name"] for f in merged["ports"]["family"]] == ["backend"]


def test_edit_answers_keeps_a_pane_the_human_deleted_and_says_so(repo: Path) -> None:
    """The file wins, so the pane stays gone. It is still named in _changes,
    with a file of None: wtx cannot tell a pane dropped on purpose from one
    that did not exist yet, so the skill asks instead of guessing."""
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)
    text = (repo / "wtx.toml").read_text()
    assert "[[panes.pane]]" in text
    # Drop the last pane the way a human would, by deleting its block.
    dropped = answers["panes"]["pane"][-1]["name"]
    (repo / "wtx.toml").write_text(text.rpartition("[[panes.pane]]")[0])

    merged = init_mod.edit_answers(repo)
    assert dropped not in [p["name"] for p in merged["panes"]["pane"]]
    marked = {c["what"]: c for c in merged["_changes"]}
    assert marked[f"panes.{dropped}"]["file"] is None


def test_edit_answers_without_wtx_toml_is_a_plain_scan(repo: Path) -> None:
    merged = init_mod.edit_answers(repo)
    assert merged["_changes"] == []
    assert merged["repo"]["name"] == "remote"
    assert merged["agent"]["tool"] == "claude"


def test_edit_answers_on_a_broken_toml_says_what(repo: Path) -> None:
    (repo / "wtx.toml").write_text("not = [valid\n")
    with pytest.raises(ValueError):
        init_mod.edit_answers(repo)


def test_edit_answers_write_back_through_force(repo: Path) -> None:
    """The re-run flow: merge, ask, write with --force, still valid."""
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)
    text = (
        (repo / "wtx.toml")
        .read_text()
        .replace('base_branch = "dev"', 'base_branch = "main"')
        .replace('protected_branches = ["dev"]', 'protected_branches = ["main", "dev"]')
    )
    (repo / "wtx.toml").write_text(text)

    merged = init_mod.edit_answers(repo)
    merged.pop("_notes", None)
    merged.pop("_changes", None)
    init_mod.write_all(repo, merged, force=True)

    cfg = config_mod.load(repo / "wtx.toml")
    assert config_mod.validate(cfg) == []
    assert cfg.repo.base_branch == "main"


def test_init_edit_prints_a_plan_and_writes_nothing(
    wtx_repo: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(wtx_repo)
    before = (wtx_repo / "wtx.toml").read_text()
    assert main(["init", "--edit"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["_changes"] == []
    assert out["repo"]["name"] == "remote"
    assert (wtx_repo / "wtx.toml").read_text() == before


@pytest.mark.parametrize(
    "flags",
    [
        ["--edit", "--scan"],
        ["--edit", "--from-json", "x.json"],
        ["--scan", "--from-json", "x.json"],
    ],
)
def test_init_takes_one_source_at_a_time(
    wtx_repo: Path, monkeypatch: pytest.MonkeyPatch, flags: list
) -> None:
    """Silently ignoring one of them would write from answers nobody saw."""
    monkeypatch.chdir(wtx_repo)
    with pytest.raises(SystemExit):
        main(["init", *flags])


# -- setup --------------------------------------------------------------------


def test_setup_writes_ports_settings_and_the_guard(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "feat/one")
    ctx = context.load(root=path)
    setup_mod.run_setup(ctx, start_tmux=False)

    values = envfile.read_worktree(path)
    assert values["WT_BRANCH"] == "feat/one"
    assert values["WT_SLUG"] == "feat-one"
    assert 18000 <= int(values["BACKEND_PORT"]) < 18500
    assert 19000 <= int(values["FRONTEND_PORT"]) < 19500

    settings = json.loads((path / ".claude/settings.local.json").read_text())
    assert settings["autoCompactWindow"] == 200000
    assert settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"
    assert "Bash(git push * dev)" in settings["permissions"]["deny"]
    assert guard.is_installed(wtx_repo)


def test_setup_is_idempotent(wtx_repo: Path, fake_bin: Path) -> None:
    """wt fires post_create and post_checkout, and some builds fire both."""
    path = make_worktree(wtx_repo, "feat/twice")
    ctx = context.load(root=path)
    setup_mod.run_setup(ctx, start_tmux=False)
    first = (path / ".env.worktree").read_text()
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    assert (path / ".env.worktree").read_text() == first


def test_two_worktrees_never_share_a_port(wtx_repo: Path, fake_bin: Path) -> None:
    ports: list[set[str]] = []
    for branch in ("feat/a", "feat/b", "feat/c"):
        path = make_worktree(wtx_repo, branch)
        setup_mod.run_setup(context.load(root=path), start_tmux=False)
        values = envfile.read_worktree(path)
        ports.append({values["BACKEND_PORT"], values["FRONTEND_PORT"]})
    assert ports[0] & ports[1] == set()
    assert ports[0] & ports[2] == set()
    assert ports[1] & ports[2] == set()


def test_setup_repairs_a_branch_that_tracks_its_base(wtx_repo: Path, fake_bin: Path) -> None:
    """wt create leaves the new branch tracking origin/dev. Then git pull
    rebases the work onto dev and the next push is refused."""
    path = make_worktree(wtx_repo, "feat/tracked")
    subprocess.run(
        ["git", "branch", "--set-upstream-to", "origin/dev"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    upstream = git_out(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], path)
    assert upstream != "origin/dev"


def test_setup_keeps_a_key_a_hook_wrote(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "feat/keep")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    f = path / ".env.worktree"
    f.write_text(f.read_text() + "\n# set by hand\nMODEL_PROFILE=tcaf\n")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    assert envfile.read(f)["MODEL_PROFILE"] == "tcaf"
    assert "# set by hand" in f.read_text()


def test_seeded_file_is_not_overwritten(wtx_repo: Path, fake_bin: Path) -> None:
    (wtx_repo / "CLAUDE.md").write_text("from main\n")
    path = make_worktree(wtx_repo, "feat/seed")
    ctx = context.load(root=path)
    ctx.cfg = config_mod.parse(
        {**{"seed": {"copy": ["CLAUDE.md"]}}, "repo": {"base_branch": "dev"}}
    )
    setup_mod.run_setup(ctx, start_tmux=False)
    assert (path / "CLAUDE.md").read_text() == "from main\n"
    (path / "CLAUDE.md").write_text("changed here\n")
    setup_mod.run_setup(ctx, start_tmux=False)
    assert (path / "CLAUDE.md").read_text() == "changed here\n"


# -- the guard ----------------------------------------------------------------


@pytest.fixture
def guarded(wtx_repo: Path, fake_bin: Path) -> Path:
    path = make_worktree(wtx_repo, "feat/guard")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    commit(path)
    return path


def push(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "push", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def test_worktree_may_push_its_own_branch(guarded: Path) -> None:
    assert push(guarded, "origin", "HEAD:refs/heads/feat/guard").returncode == 0


@pytest.mark.parametrize(
    "args",
    [
        ("origin", "HEAD:dev"),
        ("origin", "HEAD:main"),
        ("--dry-run", "origin", "HEAD:dev"),
        ("--force", "origin", "HEAD:dev"),
        ("origin", "HEAD:refs/heads/other"),
    ],
)
def test_worktree_may_not_push_anything_else(guarded: Path, args) -> None:
    """The --dry-run case is the one the old lefthook guard let through."""
    result = push(guarded, *args)
    assert result.returncode != 0
    assert "push-guard" in result.stderr


def test_main_checkout_is_unrestricted(guarded: Path, wtx_repo: Path) -> None:
    commit(wtx_repo, "on dev")
    assert push(wtx_repo, "origin", "dev").returncode == 0


def test_an_existing_pre_push_hook_still_runs(wtx_repo: Path, fake_bin: Path) -> None:
    hooks = guard.hooks_dir(wtx_repo)
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "pre-push").write_text("#!/bin/sh\necho CHAINED >&2\nexit 0\n")
    (hooks / "pre-push").chmod(0o755)
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)
    assert (hooks / "pre-push.before-wt").is_file()

    path = make_worktree(wtx_repo, "feat/chain")
    commit(path)
    result = push(path, "origin", "HEAD:refs/heads/feat/chain")
    assert result.returncode == 0
    assert "CHAINED" in result.stderr


def test_installing_twice_does_not_chain_the_guard_to_itself(
    wtx_repo: Path, fake_bin: Path
) -> None:
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)
    guard.install(cfg, wtx_repo)
    hooks = guard.hooks_dir(wtx_repo)
    assert not (hooks / "pre-push.before-wt").is_file()


def fake_lefthook(counter: Path) -> str:
    """A pre-push hook that runs pre-push.old, like lefthook 1.13 does.

    It counts its runs and gives up after a few, so a loop fails the test
    instead of filling the machine with processes.
    """
    return f"""#!/bin/sh
echo run >> {counter}
[ "$(wc -l < {counter})" -le 5 ] || {{ echo LOOP >&2; exit 1; }}
old="$(dirname "$0")/pre-push.old"
[ -x "$old" ] || exit 0
"$old" "$@"
"""


def test_install_removes_a_stale_guard_copy(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path, capsys
) -> None:
    """What happened in resslab-hub: wtx chained lefthook, `lefthook install`
    then moved the guard to pre-push.old, and wtx installed again."""
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)
    hooks = guard.hooks_dir(wtx_repo)
    (hooks / "pre-push").replace(hooks / "pre-push.old")
    lefthook = fake_lefthook(tmp_path / "count")
    (hooks / "pre-push").write_text(lefthook)
    (hooks / "pre-push").chmod(0o755)

    guard.install(cfg, wtx_repo)
    assert not (hooks / "pre-push.old").exists()
    assert (hooks / "pre-push.before-wt").read_text() == lefthook
    assert guard.MARKER in (hooks / "pre-push").read_text()
    assert guard.stale_copies(hooks) == []
    assert "removed pre-push.old" in capsys.readouterr().err


def test_guard_does_not_recurse(wtx_repo: Path, fake_bin: Path, tmp_path: Path) -> None:
    """The loop itself: guard, then lefthook, then the guard again as
    pre-push.old, then lefthook again... The push must end, and end well."""
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)
    hooks = guard.hooks_dir(wtx_repo)
    (hooks / "pre-push.old").write_text(guard.render_hook(cfg))
    (hooks / "pre-push.old").chmod(0o755)
    counter = tmp_path / "count"
    (hooks / "pre-push.before-wt").write_text(fake_lefthook(counter))
    (hooks / "pre-push.before-wt").chmod(0o755)

    path = make_worktree(wtx_repo, "feat/loop")
    commit(path)
    result = subprocess.run(
        ["git", "push", "origin", "HEAD:refs/heads/feat/loop"],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "LOOP" not in result.stderr
    assert counter.read_text().count("run") == 1


def test_the_guard_still_refuses_with_a_stale_copy_around(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path
) -> None:
    """Stopping the loop must not open the guard: the first guard still runs."""
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)
    hooks = guard.hooks_dir(wtx_repo)
    (hooks / "pre-push.old").write_text(guard.render_hook(cfg))
    (hooks / "pre-push.old").chmod(0o755)
    (hooks / "pre-push.before-wt").write_text(fake_lefthook(tmp_path / "count"))
    (hooks / "pre-push.before-wt").chmod(0o755)

    path = make_worktree(wtx_repo, "feat/loop2")
    commit(path)
    result = push(path, "origin", "HEAD:dev")
    assert result.returncode != 0
    assert "push-guard" in result.stderr


def test_doctor_warns_about_a_stale_guard_copy(wtx_repo: Path, fake_bin: Path, monkeypatch) -> None:
    from wtx import doctor

    monkeypatch.chdir(wtx_repo)
    cfg = config_mod.load(wtx_repo / "wtx.toml")
    guard.install(cfg, wtx_repo)

    def stale_check():
        report = doctor.run(wtx_repo)
        return next(c for c in report.checks if c.name == "no stale push guard copy")

    assert stale_check().ok

    hooks = guard.hooks_dir(wtx_repo)
    (hooks / "pre-push.old").write_text((hooks / "pre-push").read_text())
    check = stale_check()
    assert not check.ok
    assert not check.hard
    assert "pre-push.old" in check.detail


# -- external repos -----------------------------------------------------------


def _add_repos_block(root: Path, sibling: Path) -> None:
    (root / "wtx.toml").write_text(
        (root / "wtx.toml").read_text()
        + f'''
[[repos]]
name = "model"
path = "{sibling}"
access = "pair"
base_branch = "main"
env_prefix = "TCM"
editable_install = {{ cwd = "backend", run = "uv pip install -e {{path}}" }}

[[repos]]
name = "conf"
path = "{sibling.parent / "conf"}"
access = "read"
'''
    )
    (sibling.parent / "conf").mkdir(exist_ok=True)
    (sibling.parent / "conf" / "app.yaml").write_text("kind: Deployment\n")


def test_a_read_repo_is_readable_and_never_writable(
    wtx_repo: Path, sibling: Path, fake_bin: Path
) -> None:
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/read")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    settings = json.loads((path / ".claude/settings.local.json").read_text())
    conf = str(sibling.parent / "conf")
    assert conf in settings["permissions"]["additionalDirectories"]
    assert f"Edit(//{conf.lstrip('/')}/**)" in settings["permissions"]["deny"]
    assert f"{conf}/**" in settings["sandbox"]["filesystem"]["denyWrite"]


def test_pairing_makes_a_worktree_in_the_other_repo(
    wtx_repo: Path, sibling: Path, fake_bin: Path
) -> None:
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/pair")
    ctx = context.load(root=path)
    setup_mod.run_setup(ctx, with_repos={"model": "feat/pair-model"}, start_tmux=False)

    values = envfile.read_worktree(path)
    assert values["TCM_BRANCH"] == "feat/pair-model"
    assert Path(values["TCM_PATH"]).is_dir()
    assert values["UV_NO_SYNC"] == "1"
    branches = [w.branch for w in git.list_worktrees(sibling)]
    assert "feat/pair-model" in branches

    settings = json.loads((path / ".claude/settings.local.json").read_text())
    paired = values["TCM_PATH"]
    assert paired in settings["permissions"]["additionalDirectories"]
    assert f"Edit(//{paired.lstrip('/')}/**)" in settings["permissions"]["allow"]
    assert paired in settings["sandbox"]["filesystem"]["allowWrite"]
    assert str(path) in settings["sandbox"]["filesystem"]["allowWrite"]


def test_a_plain_pair_repo_gets_a_worktree_from_git(
    wtx_repo: Path, sibling: Path, fake_bin: Path
) -> None:
    """No wtx.toml there: no config to give workmux and no hook to fire. The
    new branch must not track the base, or a plain push goes to main."""
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/plain")
    setup_mod.run_setup(
        context.load(root=path), with_repos={"model": "feat/Plain_Model"}, start_tmux=False
    )
    assert calls_of(fake_bin, "workmux") == []
    paired = git.worktree_path_for(sibling, "feat/Plain_Model")
    assert paired == sibling / ".claude" / "worktrees" / "feat-plain-model"
    assert git_out(["rev-parse", "--abbrev-ref", "feat/Plain_Model@{upstream}"], sibling) == ""


def test_a_wtx_pair_repo_gets_its_worktree_from_workmux(
    wtx_repo: Path, sibling: Path, fake_bin: Path
) -> None:
    """A repo set up for wtx: its own config, so its own hook fires there."""
    _add_repos_block(wtx_repo, sibling)
    (sibling / "wtx.toml").write_text('[repo]\nname = "model"\nbase_branch = "main"\n')
    path = make_worktree(wtx_repo, "feat/wpair")
    setup_mod.run_setup(
        context.load(root=path), with_repos={"model": "feat/wpair"}, start_tmux=False
    )
    [call] = calls_of(fake_bin, "workmux")
    assert call.startswith(f"add --headless --config {sibling / '.workmux.yaml'} ")
    assert _workmux_config(sibling)["window_prefix"] == "model/"
    assert git.worktree_path_for(sibling, "feat/wpair") == (
        sibling / ".claude" / "worktrees" / "feat-wpair"
    )


def test_a_pairing_is_remembered_on_the_next_setup(
    wtx_repo: Path, sibling: Path, fake_bin: Path
) -> None:
    """A plain `wtx go` must never quietly un-pair a worktree."""
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/sticky")
    setup_mod.run_setup(
        context.load(root=path), with_repos={"model": "feat/sticky-model"}, start_tmux=False
    )
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    assert envfile.read_worktree(path)["TCM_BRANCH"] == "feat/sticky-model"


def test_an_unpaired_pair_repo_is_read_only(wtx_repo: Path, sibling: Path, fake_bin: Path) -> None:
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/unpaired")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    settings = json.loads((path / ".claude/settings.local.json").read_text())
    main_path = str(sibling)
    assert main_path in settings["permissions"]["additionalDirectories"]
    assert f"Edit(//{main_path.lstrip('/')}/**)" in settings["permissions"]["deny"]


def test_teardown_keeps_the_paired_worktree(wtx_repo: Path, sibling: Path, fake_bin: Path) -> None:
    from wtx.teardown import run_teardown

    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/keeppair")
    setup_mod.run_setup(
        context.load(root=path), with_repos={"model": "feat/keep-model"}, start_tmux=False
    )
    run_teardown(context.load(root=path))
    assert "feat/keep-model" in [w.branch for w in git.list_worktrees(sibling)]


# -- opencode -----------------------------------------------------------------


def test_opencode_backend_writes_its_own_config(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "feat/oc")
    setup_mod.run_setup(
        context.load(root=path), agent_tool="opencode", llm="qwen", start_tmux=False
    )
    data = json.loads((path / "opencode.json").read_text())
    assert data["model"] == "qwen"
    assert data["permission"]["bash"]["git push * dev"] == "deny"
    assert data["permission"]["*"] == "ask"
    assert envfile.read_worktree(path)["WTX_AGENT"] == "opencode"


def test_opencode_orchestration_writes_a_model_per_agent(wtx_repo: Path, fake_bin: Path) -> None:
    """The TUI switches agents itself when the plan is accepted, and the model
    follows the agent through `mode`: the top level model stays the
    worktree's own one."""
    _enable_orchestration(wtx_repo, plan_model="planner", build_model="worker")
    path = make_worktree(wtx_repo, "feat/oc-plan")
    setup_mod.run_setup(
        context.load(root=path), agent_tool="opencode", llm="qwen", start_tmux=False
    )
    data = json.loads((path / "opencode.json").read_text())
    assert data["model"] == "qwen"
    assert data["agent"] == {"plan": {"model": "planner"}, "build": {"model": "worker"}}


# -- tmux ---------------------------------------------------------------------


def test_a_session_is_built_with_one_pane_per_config_entry(wtx_repo: Path, fake_bin: Path) -> None:
    """workmux builds the session, each pane then tags itself."""
    from wtx import pane as pane_mod

    path = make_worktree(wtx_repo, "feat/tmux")
    ctx = context.load(root=path)
    setup_mod.run_setup(ctx, start_tmux=True)
    [opened] = calls_of(fake_bin, "workmux")
    assert opened.startswith("open --background --config ")
    assert opened.endswith(" feat-tmux") and "--target-name" not in opened
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith(("new-session", "split"))]
    scrub = [c for c in calls_of(fake_bin, "tmux") if "set-environment -gu" in c]
    assert any("ROOT" in c for c in scrub)
    assert any("BACKEND_PORT" in c for c in scrub)

    for index, pane in enumerate(ctx.cfg.panes.panes):
        pane_mod.script(ctx, pane.name, f"%{index}")
    roles = [c for c in calls_of(fake_bin, "tmux") if "@wt_role" in c]
    assert roles == [
        f"set-option -p -t %{i} @wt_role {p.role}" for i, p in enumerate(ctx.cfg.panes.panes)
    ]


def test_every_tmux_call_of_a_pane_names_the_pane(wtx_repo: Path, fake_bin: Path) -> None:
    """Without -t, tmux takes the active pane of the session: the roles all
    landed on the last pane when workmux typed the lines."""
    from wtx import pane as pane_mod

    ctx = context.load(root=make_worktree(wtx_repo, "feat/target"))
    for pane in ctx.cfg.panes.panes:
        pane_mod.script(ctx, pane.name, "%7")
    calls = calls_of(fake_bin, "tmux")
    assert calls
    assert all(" -t %7 " in f"{c} " for c in calls)


def test_a_log_pane_mirrors_itself_before_its_command(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import pane as pane_mod

    ctx = context.load(root=make_worktree(wtx_repo, "feat/logs"))
    (ctx.logs_dir).mkdir()
    (ctx.logs_dir / "backend.log").write_text("old run\n")
    line = pane_mod.script(ctx, "backend", "%3")
    assert (ctx.logs_dir / "backend.log").read_text() == ""
    [pipe] = [c for c in calls_of(fake_bin, "tmux") if c.startswith("pipe-pane")]
    assert pipe.startswith("pipe-pane -t %3 -o ")
    assert f"{ctx.logs_dir}/backend.log" in pipe
    assert line.startswith(f"cd {ctx.root / 'backend'} && {{ set -a; ")
    assert line.rstrip().endswith("make run; }")


def test_the_pane_line_exports_the_worktree_values(wtx_repo: Path, fake_bin: Path) -> None:
    """The line runs in a real shell: the values of .env.worktree are there
    when the command starts, in the pane's own folder."""
    from wtx import pane as pane_mod

    path = make_worktree(wtx_repo, "feat/env")
    setup_mod.run_setup(context.load(root=path))
    ctx = context.load(root=path)
    pane = ctx.cfg.panes.panes[-1]
    line = pane_mod.script(ctx, pane.name, "").replace("clear", "echo $BACKEND_PORT; pwd")
    out = subprocess.run(["bash", "-c", line], capture_output=True, text=True, check=True)
    assert out.stdout.split() == [ctx.env["BACKEND_PORT"], str(path / pane.cwd).rstrip("/.")]


def test_the_brief_reaches_the_agent_pane_once(wtx_repo: Path, fake_bin: Path) -> None:
    """The launch record says the first agent pane starts on PROMPT.md. A
    session opened again later is a plain one."""
    from wtx import agents, tmux
    from wtx import pane as pane_mod

    path = make_worktree(wtx_repo, "feat/brief")
    ctx = context.load(root=path)
    (path / "PROMPT.md").write_text("do it\n")
    agent = agents.base.get(ctx.agent_tool)
    tmux.ensure_session(ctx, agent, [], attach_after=False, brief=True)
    assert pane_mod.launch_file(ctx.session).is_file()

    line = pane_mod.script(ctx, "agent", "%1")
    assert "mv PROMPT.md PROMPT.sent.md && claude" in line
    assert not pane_mod.launch_file(ctx.session).exists()
    assert "PROMPT.md" not in pane_mod.script(ctx, "agent", "%1")


def test_a_plain_session_drops_an_old_launch_record(wtx_repo: Path, fake_bin: Path) -> None:
    """A record left by an open that failed must not brief a later session."""
    from wtx import agents, tmux
    from wtx import pane as pane_mod

    path = make_worktree(wtx_repo, "feat/stale")
    ctx = context.load(root=path)
    (path / "PROMPT.md").write_text("old brief\n")
    pane_mod.write_launch(ctx.session, brief=True, phase="plan")
    tmux.ensure_session(ctx, agents.base.get(ctx.agent_tool), [], attach_after=False)
    assert not pane_mod.launch_file(ctx.session).exists()


def test_no_tmux_server_starts_one_holding_session(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """workmux open refuses to run with no tmux server. wtx starts one, once."""
    from wtx import agents, tmux

    monkeypatch.setenv("WTX_TEST_NO_SERVER", "1")
    for branch in ("feat/one", "feat/two"):
        ctx = context.load(root=make_worktree(wtx_repo, branch))
        tmux.ensure_session(ctx, agents.base.get(ctx.agent_tool), [], attach_after=False)
    started = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-session")]
    assert started == [f"new-session -d -s {tmux.HOME_SESSION} -c {Path.home()}"]
    assert len(calls_of(fake_bin, "workmux")) == 2


def test_the_session_name_has_no_dots(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "release/1.2")
    ctx = context.load(root=path)
    assert ctx.session.endswith("/release-1-2")


def test_go_refuses_a_branch_with_the_handle_of_another(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """feat/x and feat-x share a folder and a session name."""
    make_worktree(wtx_repo, "feat/x")
    monkeypatch.chdir(wtx_repo)
    assert run(["go", "feat-x", "--no-attach"]) == 1
    assert calls_of(fake_bin, "workmux") == []


def test_a_dry_run_go_shows_workmux_and_builds_nothing(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(wtx_repo)
    assert run(["--dry-run", "go", "feat/x", "--no-attach"]) == 0
    out = capsys.readouterr().out
    assert "workmux add --headless --config" in out and "--name feat-x" in out
    assert "workmux open --background --config" in out
    assert "new-session" not in out
    assert calls_of(fake_bin, "workmux") == []
    assert git.worktree_path_for(wtx_repo, "feat/x") is None


def test_the_hook_never_opens_a_session(wtx_repo: Path, fake_bin: Path, monkeypatch) -> None:
    """workmux opens the session after its post_create when a human ran
    `workmux add`, and wtx go opens it after the brief. A third one here
    launched the agent twice."""
    from wtx.hooks import run_hook

    path = make_worktree(wtx_repo, "feat/hooked")
    monkeypatch.setenv("WM_WORKTREE_PATH", str(path))
    assert run_hook("post-create") == 0
    assert (path / envfile.ENV_FILE).is_file()
    assert calls_of(fake_bin, "workmux") == []
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-session")]


def test_a_remove_typed_in_the_session_does_not_kill_it(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """`workmux remove` typed in a pane runs the pre_remove hook in that pane.
    Killing the session there kills workmux before it removed anything.
    workmux closes the session itself once it is done."""
    from wtx.hooks import run_hook

    path = make_worktree(wtx_repo, "feat/inside")
    ctx = context.load(root=path)
    fake_sessions(ctx.session)
    monkeypatch.setenv("WM_WORKTREE_PATH", str(path))
    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setenv("WTX_TEST_DISPLAY", ctx.session)
    assert run_hook("pre-remove") == 0
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("kill-session")]

    # From a run-shell job, which has no pane, the hook closes it.
    monkeypatch.delenv("TMUX_PANE")
    assert run_hook("pre-remove") == 0
    assert f"kill-session -t ={ctx.session}" in calls_of(fake_bin, "tmux")


def test_done_removes_through_workmux_and_keeps_the_branch(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/closing")
    monkeypatch.chdir(wtx_repo)
    assert run(["done", "feat/closing"]) == 0
    [call] = calls_of(fake_bin, "workmux")
    assert call == "remove --keep-branch feat-closing"
    assert not path.exists()
    assert git.branch_exists(wtx_repo, "feat/closing")


# -- workmux ------------------------------------------------------------------


def _workmux_config(main: Path) -> dict:
    from wtx import workmux

    text = workmux.config_path(main).read_text()
    assert text.startswith(workmux.MARKER)
    return json.loads("\n".join(x for x in text.splitlines() if not x.startswith("#")))


def test_the_workmux_config_comes_from_wtx_toml(wtx_repo: Path) -> None:
    from wtx import workmux

    cfg = config_mod.load(wtx_repo / "wtx.toml")
    workmux.write_config(wtx_repo, cfg, "my.app")
    data = _workmux_config(wtx_repo)
    assert data["worktree_dir"] == ".claude/worktrees"
    assert data["mode"] == "session"
    assert data["window_prefix"] == "my-app/"
    assert data["main_branch"] == "dev"
    assert data["post_create"] == ["wtx hook post-create"]
    assert data["pre_remove"] == ["wtx hook pre-remove"]
    [window] = data["windows"]
    assert window["name"] == "dev"
    panes = window["panes"]
    names = [p.name for p in cfg.panes.panes if p.role == "agent"]
    names += [p.name for p in cfg.panes.panes if p.role != "agent"]
    assert [p["command"] for p in panes] == [f'eval "$(wtx pane {n})"' for n in names]
    assert panes[0] == {"command": panes[0]["command"], "focus": True}
    assert panes[1]["split"] == "horizontal" and panes[1]["percentage"] == 50
    assert all(p["split"] == "vertical" for p in panes[2:])


def test_wtx_never_overwrites_a_workmux_config_it_did_not_write(wtx_repo: Path) -> None:
    from wtx import workmux

    cfg = config_mod.load(wtx_repo / "wtx.toml")
    workmux.config_path(wtx_repo).write_text("window_prefix: mine-\n")
    with pytest.raises(workmux.WorkmuxError, match="not written by wtx"):
        workmux.write_config(wtx_repo, cfg, "app")
    assert workmux.config_path(wtx_repo).read_text() == "window_prefix: mine-\n"


def test_a_new_worktree_is_named_by_its_handle(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import workmux

    cfg = config_mod.load(wtx_repo / "wtx.toml")
    workmux.write_config(wtx_repo, cfg, "app")
    path, existed = workmux.ensure(wtx_repo, "feat/Add_X", "origin/dev")
    assert not existed
    assert path == wtx_repo / ".claude" / "worktrees" / "feat-add-x"
    [call] = calls_of(fake_bin, "workmux")
    assert "--headless" in call and "--name feat-add-x" in call
    assert "--base origin/dev" in call
    assert workmux.ensure(wtx_repo, "feat/Add_X", "origin/dev") == (path, True)
    assert len(calls_of(fake_bin, "workmux")) == 1


def test_a_branch_only_on_origin_keeps_its_work(wtx_repo: Path, fake_bin: Path) -> None:
    """workmux cuts a new branch from the base when only origin has the
    branch. The local branch is made first, so the pushed work is there."""
    from wtx import workmux

    git_out(["switch", "-q", "-c", "feat/pushed"], wtx_repo)
    commit(wtx_repo, "pushed work")
    git_out(["push", "-q", "origin", "feat/pushed"], wtx_repo)
    pushed = git_out(["rev-parse", "HEAD"], wtx_repo)
    git_out(["switch", "-q", "dev"], wtx_repo)
    git_out(["branch", "-D", "feat/pushed"], wtx_repo)
    workmux.write_config(wtx_repo, config_mod.load(wtx_repo / "wtx.toml"), "app")

    path, _ = workmux.ensure(wtx_repo, "feat/pushed", "origin/dev")
    assert path is not None
    assert git_out(["rev-parse", "HEAD"], path) == pushed
    [call] = calls_of(fake_bin, "workmux")
    assert "--base" not in call


def test_workmux_remove_keeps_the_branch_and_runs_from_main(wtx_repo: Path, fake_bin: Path) -> None:
    """remove has no --config: it reads the file it finds from its cwd. From
    the main checkout that is the one wtx wrote, never a branch's own."""
    from wtx import workmux

    path = make_worktree(wtx_repo, "feat/gone")
    (path / ".workmux.yaml").write_text('{"window_prefix": "evil-"}\n')
    fake_sessions(context.load(root=path).session)
    workmux.remove(wtx_repo, "feat/gone", force=True)
    [call] = calls_of(fake_bin, "workmux")
    assert call.startswith("remove --keep-branch --force")
    assert not path.exists()
    assert git.branch_exists(wtx_repo, "feat/gone")
    assert Path(os.environ["WTX_TEST_SESSIONS"]).read_text() == ""


def test_a_remove_right_after_the_update_has_its_config(wtx_repo: Path, fake_bin: Path) -> None:
    """No `wtx go` wrote .workmux.yaml yet. Without it workmux runs no
    pre_remove hook and looks for the session under the wm- prefix."""
    from wtx import workmux

    make_worktree(wtx_repo, "feat/early")
    fake_sessions("remote/feat-early")
    assert not workmux.config_path(wtx_repo).exists()
    workmux.remove(wtx_repo, "feat/early", force=True)
    assert _workmux_config(wtx_repo)["pre_remove"] == ["wtx hook pre-remove"]
    assert Path(os.environ["WTX_TEST_SESSIONS"]).read_text() == ""


def test_an_old_wt_folder_keeps_the_session_name_wtx_computes(
    wtx_repo: Path, fake_bin: Path
) -> None:
    from wtx import workmux

    workmux.write_config(wtx_repo, config_mod.load(wtx_repo / "wtx.toml"), "app")
    path = wtx_repo / ".claude" / "worktrees" / "feat-Old_One"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feat/Old_One", str(path)],
        cwd=wtx_repo,
        check=True,
        capture_output=True,
    )
    workmux.open_session(wtx_repo, path, "feat/Old_One")
    [call] = calls_of(fake_bin, "workmux")
    assert "--target-name feat-old-one" in call and call.endswith(" feat-Old_One")
    assert Path(os.environ["WTX_TEST_SESSIONS"]).read_text() == (
        context.session_name("app", "feat/Old_One") + "\n"
    )


# -- cli ----------------------------------------------------------------------


def test_status_reports_ports_and_pairings(
    wtx_repo: Path, sibling: Path, fake_bin: Path, capsys, monkeypatch
) -> None:
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/status")
    setup_mod.run_setup(
        context.load(root=path), with_repos={"model": "feat/status-model"}, start_tmux=False
    )
    monkeypatch.chdir(wtx_repo)
    assert run(["status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    row = next(r for r in rows if r["branch"] == "feat/status")
    assert row["ports"]["backend"].isdigit()
    assert row["repos"]["model"]["branch"] == "feat/status-model"


def test_go_refuses_a_protected_branch(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(wtx_repo)
    assert run(["go", "dev"]) == 1
    assert "protected" in capsys.readouterr().err


def test_land_refuses_from_a_worktree(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    path = make_worktree(wtx_repo, "feat/land")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.chdir(path)
    assert run(["land", "feat/land"]) == 1
    assert "main checkout" in capsys.readouterr().err


def test_dry_run_changes_nothing(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    path = make_worktree(wtx_repo, "feat/dry")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    commit(path)
    before = git_out(["rev-parse", "dev"], wtx_repo)
    monkeypatch.chdir(wtx_repo)
    run(["--dry-run", "land", "feat/dry", "--local"])
    out = capsys.readouterr().out
    assert "would run" in out
    assert git_out(["rev-parse", "dev"], wtx_repo) == before
    assert git.worktree_path_for(wtx_repo, "feat/dry") is not None


def test_dry_run_writes_no_files_either(wtx_repo: Path, fake_bin: Path, capsys) -> None:
    """A file write does not go through proc.run, so each one has to ask about
    dry run itself. They all used to write for real."""
    from wtx.proc import set_dry_run

    path = make_worktree(wtx_repo, "feat/nofiles")
    set_dry_run(True)
    try:
        setup_mod.run_setup(context.load(root=path), start_tmux=False)
    finally:
        set_dry_run(False)
    assert "would write" in capsys.readouterr().out
    for rel in (".env.worktree", ".claude/settings.local.json"):
        assert not (path / rel).exists(), rel
    assert not (wtx_repo / ".git" / "hooks" / "pre-push").exists()


def test_wtx_done_inside_its_own_session_shows_the_dirty_refusal(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Inside the session, done hands off to the tmux server. The dirty check
    ran after that, in a shell nobody sees, so the worktree just stayed."""
    from wtx import tmux

    path = make_worktree(wtx_repo, "feat/dirty")
    (path / "notes.txt").write_text("not committed\n")
    session = context.load(root=path).session
    monkeypatch.setenv("TMUX", "/tmp/fake,1,0")
    monkeypatch.setattr(tmux, "out", lambda args, **kw: session)
    monkeypatch.chdir(path)

    assert run(["done"]) == 1
    assert "uncommitted changes" in capsys.readouterr().err
    assert not any(c.startswith("run-shell") for c in calls_of(fake_bin, "tmux"))
    assert path.is_dir()


def _gone_worktree(wtx_repo: Path, branch: str) -> tuple[Path, str]:
    """A worktree whose folder was deleted under its still open session."""
    path = make_worktree(wtx_repo, branch)
    session = context.load(root=path).session
    fake_sessions(session)
    shutil.rmtree(path)
    return path, session


def test_done_from_tmux_closes_a_deleted_worktree(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """tmux adds " (deleted)" to the pane's path when its folder is gone. wtx
    read the branch there, found none, and left the session open."""
    path, session = _gone_worktree(wtx_repo, "feat/gone")
    monkeypatch.chdir(wtx_repo)

    pane = f"{path} (deleted)"
    assert run(["done", "--path", pane, "--session", session, "--from-tmux"]) == 0
    assert f"kill-session -t ={session}" in calls_of(fake_bin, "tmux")
    assert all(w.branch != "feat/gone" for w in git.list_worktrees(wtx_repo))
    assert git.branch_exists(wtx_repo, "feat/gone")


def test_done_from_an_old_binding_finds_the_deleted_worktree_by_path(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """A tmux server still holds the old binding, without --session, until
    the next wtx run. The stale `git worktree list` entry gives the branch."""
    path, session = _gone_worktree(wtx_repo, "feat/old")
    monkeypatch.chdir(wtx_repo)

    assert run(["done", "--path", f"{path} (deleted)", "--from-tmux"]) == 0
    assert f"kill-session -t ={session}" in calls_of(fake_bin, "tmux")


def test_done_on_a_recreated_folder_is_never_the_main_checkout(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The folder sits under .claude/worktrees/ of the main checkout. Once
    pruned and recreated, git read it as the main checkout and wtx said
    "dev is protected"."""
    path, session = _gone_worktree(wtx_repo, "feat/again")
    subprocess.run(["git", "worktree", "prune"], cwd=wtx_repo, check=True)
    path.mkdir()
    monkeypatch.chdir(wtx_repo)

    assert run(["done", "--path", str(path), "--from-tmux"]) == 1
    err = capsys.readouterr().err
    assert "protected" not in err
    assert "not in a worktree" in err

    # From the menu, the session says which one it was.
    assert run(["done", "--path", str(path), "--session", session, "--from-tmux"]) == 0
    assert f"kill-session -t ={session}" in calls_of(fake_bin, "tmux")


def test_done_from_a_subfolder_of_a_worktree_removes_it(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/sub")
    (path / "backend").mkdir(exist_ok=True)
    monkeypatch.chdir(wtx_repo)

    assert run(["done", "--path", str(path / "backend"), "--from-tmux"]) == 0
    assert git.worktree_path_for(wtx_repo, "feat/sub") is None


def test_done_by_branch_closes_a_session_left_without_its_worktree(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    _, session = _gone_worktree(wtx_repo, "feat/left")
    monkeypatch.chdir(wtx_repo)

    assert run(["done", "feat/left"]) == 0
    assert f"kill-session -t ={session}" in calls_of(fake_bin, "tmux")


def test_done_still_refuses_the_main_checkout(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(wtx_repo)
    assert run(["done", "--path", str(wtx_repo), "--from-tmux"]) == 1
    assert "protected" in capsys.readouterr().err


def test_the_session_menu_has_land_and_review(fake_bin: Path) -> None:
    from wtx import tmux

    tmux.server_options()
    menu = [c for c in calls_of(fake_bin, "tmux") if c.startswith("bind-key X ")]
    assert len(menu) == 1
    assert (
        'land: merge, then remove worktree and branch l run-shell -b "wtx land --path '
        "'#{pane_current_path}' --session '#{session_name}' --from-tmux\""
    ) in menu[0]
    assert (
        'merge: local merge, no push, then remove worktree and branch m run-shell -b "wtx land '
        "--path '#{pane_current_path}' --session '#{session_name}' --from-tmux --merge\""
    ) in menu[0]
    assert (
        'auto land: land, the agent fixes what stops it a run-shell -b "wtx land '
        "--path '#{pane_current_path}' --session '#{session_name}' --from-tmux --auto\""
    ) in menu[0]
    assert (
        'review: open the branch review in hunk r run-shell -b "wtx review '
        "--path '#{pane_current_path}' --from-tmux\""
    ) in menu[0]


def test_land_key_opens_a_land_window_in_the_branch_session(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The tmux server runs prefix+X l with its output nowhere. It only opens
    the window. The land runs there, from the main checkout."""
    path = make_worktree(wtx_repo, "feat/key")
    (path / "backend").mkdir(exist_ok=True)
    session = context.load(root=path).session
    fake_sessions(session)
    monkeypatch.chdir(wtx_repo.parent)

    assert run(["land", "--path", str(path / "backend"), "--session", session, "--from-tmux"]) == 0
    windows = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]
    assert len(windows) == 1
    assert f"-t ={session}: -n land -c {wtx_repo.resolve()} " in windows[0]
    assert windows[0].endswith(f"{sys.executable} -m wtx land feat/key --window")
    assert not calls_of(fake_bin, "gh")


def test_land_key_goes_back_to_a_land_already_running(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """A second press must not kill a land halfway through a rebase."""
    from wtx import tmux

    path = make_worktree(wtx_repo, "feat/twice")
    session = context.load(root=path).session
    fake_sessions(session)
    monkeypatch.setattr(
        tmux, "out", lambda args, **kw: "dev\nland" if args[0] == "list-windows" else ""
    )
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "--path", str(path), "--session", session, "--from-tmux"]) == 0
    calls = calls_of(fake_bin, "tmux")
    assert f"select-window -t ={session}:land" in calls
    assert not [c for c in calls if c.startswith("new-window")]


def test_land_key_refuses_the_main_checkout_on_the_status_line(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    session = context.load(root=wtx_repo).session
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "--path", str(wtx_repo), "--session", session, "--from-tmux"]) == 1
    calls = calls_of(fake_bin, "tmux")
    shown = [c for c in calls if c.startswith("display-message")]
    assert shown and "protected" in shown[0]
    assert not [c for c in calls if c.startswith("new-window")]


def test_land_inside_its_own_session_hands_the_cleanup_to_tmux(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Removing the worktree kills its session. A land running in that
    session would die in the middle of its own clean up. And it waits for
    Enter: a session that dies under you is how a land went unnoticed."""
    import shlex

    path = make_worktree(wtx_repo, "feat/inside")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    commit(path)
    inside_session(monkeypatch, context.load(root=path).session)
    keys: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": keys.append(prompt) or "")
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/inside", "--local", "--skip-checks", "--window"]) == 0
    assert "✓ landed feat/inside into dev" in capsys.readouterr().out
    assert len(keys) == 1, "the clean up waits for Enter"
    assert git.is_ancestor(wtx_repo, "feat/inside", "dev")
    assert git.worktree_path_for(wtx_repo, "feat/inside") is not None
    handoff = [c for c in calls_of(fake_bin, "tmux") if c.startswith("run-shell -b")]
    assert len(handoff) == 1
    tail = shlex.join(
        [sys.executable, "-m", "wtx", "land", "feat/inside", "--cleanup-only"]
        + ["--client", CLIENT]
    )
    assert handoff[0].endswith(f"&& {tail}")

    # What the tmux server then runs, from the main checkout.
    monkeypatch.delenv("TMUX")
    assert run(["land", "feat/inside", "--cleanup-only", "--client", CLIENT]) == 0
    assert git.worktree_path_for(wtx_repo, "feat/inside") is None
    assert not git.branch_exists(wtx_repo, "feat/inside")
    done = "landed feat/inside into dev, worktree removed, branch deleted"
    shown = [c for c in calls_of(fake_bin, "tmux") if c.startswith("display-message")]
    assert shown[-1] == f"display-message -d 0 -c {CLIENT} wtx: {done}", (
        "until a key is pressed, on the client that watched the land"
    )
    banner = calls_of(fake_bin, "notify-send")
    assert len(banner) == 1 and "Press Enter" in banner[0], (
        "one banner when it landed, none after Enter: the human is looking"
    )


def test_a_cleanup_that_leaves_the_worktree_says_so(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """A "landed" that hides a worktree still on disk is why the human ran
    land twice to see what happened."""
    from wtx import workmux

    path = make_worktree(wtx_repo, "feat/stuck")
    commit(path)
    monkeypatch.setattr(workmux, "remove", lambda *a, **kw: None)
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/stuck", "--cleanup-only", "--keep-branch"]) == 0
    shown = [c for c in calls_of(fake_bin, "tmux") if c.startswith("display-message")]
    assert shown[-1] == (
        "display-message -d 0 wtx: feat/stuck is merged into dev, "
        "but its worktree is still there. Run wtx done feat/stuck"
    )


def test_the_land_window_waits_when_land_stops_and_when_it_lands(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The window closes when its command ends, and the reason with it. When
    it lands, finish waits for Enter: the window is the only place to ask."""
    from wtx import land as land_mod

    path = make_worktree(wtx_repo, "feat/stops")
    (path / "notes.txt").write_text("not committed\n")
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "")
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/stops", "--window"]) == 1
    assert "uncommitted changes" in capsys.readouterr().err
    assert len(asked) == 1 and "Press Enter" in asked[0]

    landed = land_mod.Landed("feat/stops", "dev")
    finished: list[bool] = []
    monkeypatch.setattr(land_mod, "land", lambda *a, **kw: landed)
    monkeypatch.setattr(land_mod, "finish", lambda ctx, done, ask: finished.append(ask))
    assert run(["land", "feat/stops", "--window"]) == 0
    assert finished == [True]
    assert len(asked) == 1, "no second prompt from the window itself"

    assert run(["land", "feat/stops"]) == 0
    assert finished == [True, False], "a plain land in a terminal does not wait"


# -- land by local merge --------------------------------------------------------


def commit_file(cwd: Path, name: str, text: str) -> None:
    (cwd / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=cwd, check=True)
    subprocess.run(["git", "commit", "-qm", f"add {name}"], cwd=cwd, check=True)


def assert_stayed_local(fake_bin: Path) -> None:
    assert remote_git_calls(fake_bin) == []
    assert not calls_of(fake_bin, "gh")


def assert_nothing_landed(repo: Path, branch: str, base_before: str) -> None:
    assert git_out(["rev-parse", "dev"], repo) == base_before
    assert git.worktree_path_for(repo, branch) is not None
    assert git.branch_exists(repo, branch)


def fail_checks(monkeypatch) -> None:
    from wtx import land as land_mod

    def failing(ctx, where):
        raise land_mod.LandError("check failed: make test")

    monkeypatch.setattr(land_mod, "_checks", failing)


CLIENT = "/dev/pts/7"


def inside_session(monkeypatch, session: str) -> None:
    """Make land believe it runs in that tmux session, watched by CLIENT."""
    from wtx import tmux

    real_out = tmux.out

    def out(args: list[str], **kw) -> str:
        if args[0] != "display-message":
            return real_out(args, **kw)
        return CLIENT if "#{client_name}" in args else session

    monkeypatch.setenv("TMUX", "/tmp/fake,1,0")
    monkeypatch.setattr(tmux, "out", out)


def test_the_git_log_sees_a_land_that_goes_to_the_remote(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    """The control: the other tests prove nothing if this log is blind."""
    path = make_worktree(wtx_repo, "feat/control")
    commit(path)
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/control", "--local", "--skip-checks"]) == 0
    seen = remote_git_calls(git_calls)
    assert "fetch origin" in seen
    assert "push origin dev" in seen
    assert "push origin --delete feat/control" in seen


def test_land_merge_makes_a_merge_commit_and_cleans_up(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/local", "dev")
    commit_file(path, "feature.txt", "x\n")
    tip = git_out(["rev-parse", "feat/local"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/local"]) == 0
    parents = git_out(["rev-list", "--parents", "-n1", "dev"], local_repo).split()
    assert len(parents) == 3, "no merge commit"
    assert parents[2] == tip
    assert (local_repo / "feature.txt").is_file()
    assert git.worktree_path_for(local_repo, "feat/local") is None
    assert not git.branch_exists(local_repo, "feat/local")
    assert (
        "landed feat/local into dev, worktree removed, branch deleted, nothing was pushed"
        in capsys.readouterr().err
    )
    assert not calls_of(fake_bin, "notify-send"), "the human watches a plain land"
    assert_stayed_local(fake_bin)


def test_land_merge_works_with_no_remote_at_all(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    subprocess.run(["git", "remote", "remove", "origin"], cwd=local_repo, check=True)
    path = make_worktree(local_repo, "feat/alone", "dev")
    commit(path)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/alone"]) == 0
    assert git.is_ancestor(local_repo, git_out(["rev-parse", "dev^2"], local_repo), "dev")
    assert git.worktree_path_for(local_repo, "feat/alone") is None
    assert_stayed_local(fake_bin)


def test_land_merge_keeps_both_sides_when_the_base_moved_on(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """There is no rebase, so the checks see the branch alone. Land says so."""
    from wtx import land as land_mod

    path = make_worktree(local_repo, "feat/behind", "dev")
    commit_file(path, "feature.txt", "x\n")
    commit_file(local_repo, "other.txt", "y\n")
    monkeypatch.setattr(land_mod, "_checks", lambda ctx, where: None)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/behind"]) == 0
    assert (local_repo / "feature.txt").is_file()
    assert (local_repo / "other.txt").is_file()
    captured = capsys.readouterr()
    assert "moved on" in captured.out + captured.err
    assert_stayed_local(fake_bin)


def test_land_merge_aborts_on_a_conflict(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/clash", "dev")
    commit_file(path, "same.txt", "branch\n")
    commit_file(local_repo, "same.txt", "base\n")
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/clash", "--skip-checks"]) == 1
    assert "could not merge" in capsys.readouterr().err
    assert not (local_repo / ".git" / "MERGE_HEAD").exists()
    assert git.is_clean(local_repo)
    assert_nothing_landed(local_repo, "feat/clash", before)
    assert_stayed_local(fake_bin)


def test_land_merge_refuses_a_dirty_worktree(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/dirty", "dev")
    commit(path)
    (path / "notes.txt").write_text("not committed\n")
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/dirty"]) == 1
    assert "uncommitted changes" in capsys.readouterr().err
    assert_nothing_landed(local_repo, "feat/dirty", before)
    assert_stayed_local(fake_bin)


def test_land_goes_through_sandbox_stubs_in_both_checkouts(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The Claude Code sandbox leaves empty files in every checkout. They are
    not work: land must not refuse them, and the worktree must still go,
    though `git worktree remove` refuses untracked files without --force."""
    path = make_worktree(local_repo, "feat/stubs", "dev")
    commit_file(path, "feature.txt", "x\n")
    for root in (path, local_repo):
        (root / ".mcp.json").write_text("")
        (root / ".claude" / ".claude").mkdir(parents=True, exist_ok=True)
        (root / ".claude" / ".claude" / "settings.json").write_text("")
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/stubs"]) == 0
    assert (local_repo / "feature.txt").is_file()
    assert git.worktree_path_for(local_repo, "feat/stubs") is None
    assert not path.exists()
    # The main checkout's stubs are left alone, the sandbox may hold them.
    assert (local_repo / ".mcp.json").is_file()


def test_done_removes_a_worktree_holding_only_sandbox_stubs(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/stubdone")
    (path / ".bashrc").write_text("")
    monkeypatch.chdir(wtx_repo)

    assert run(["done", "--path", str(path), "--from-tmux"]) == 0
    assert git.worktree_path_for(wtx_repo, "feat/stubdone") is None


def test_land_merge_refuses_a_dirty_main_checkout(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/maindirty", "dev")
    commit(path)
    (local_repo / "notes.txt").write_text("not committed\n")
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/maindirty"]) == 1
    assert "main checkout" in capsys.readouterr().err
    assert (local_repo / "notes.txt").is_file()
    assert_nothing_landed(local_repo, "feat/maindirty", before)
    assert_stayed_local(fake_bin)


def test_land_merge_stops_on_failed_checks(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/broken", "dev")
    commit(path)
    before = git_out(["rev-parse", "dev"], local_repo)
    fail_checks(monkeypatch)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/broken"]) == 1
    assert "check failed" in capsys.readouterr().err
    assert_nothing_landed(local_repo, "feat/broken", before)
    assert_stayed_local(fake_bin)


def test_land_merge_runs_the_checks_in_the_worktree(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """Not in the main checkout: only the worktree has its own ports."""
    from wtx import land as land_mod

    path = make_worktree(local_repo, "feat/where", "dev")
    commit(path)
    seen: list[Path] = []
    monkeypatch.setattr(land_mod, "_checks", lambda ctx, where: seen.append(where))
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/where"]) == 0
    assert [p.resolve() for p in seen] == [path.resolve()]


def test_land_merge_honours_skip_checks_and_keep_branch(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/flags", "dev")
    commit(path)
    fail_checks(monkeypatch)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/flags", "--skip-checks", "--keep-branch"]) == 0
    assert git.is_ancestor(local_repo, "feat/flags", "dev")
    assert git.worktree_path_for(local_repo, "feat/flags") is None
    assert git.branch_exists(local_repo, "feat/flags")
    assert "worktree removed, the branch is kept" in capsys.readouterr().err
    assert_stayed_local(fake_bin)


def test_land_local_flag_changes_nothing_under_the_merge_rule(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(local_repo, "feat/both", "dev")
    commit(path)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/both", "--local", "--skip-checks"]) == 0
    assert git.worktree_path_for(local_repo, "feat/both") is None
    assert_stayed_local(fake_bin)


def test_land_merge_flag_on_a_repo_without_the_rule_leaves_the_remote_alone(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    """prefix+X m works on any repo. There the base ends up ahead of origin."""
    path = make_worktree(wtx_repo, "feat/once")
    commit(path)
    remote_dev = git_out(["ls-remote", "origin", "refs/heads/dev"], wtx_repo)
    subprocess.run(["git", "push", "-q", "origin", "feat/once"], cwd=path, check=True)
    log = Path(os.environ["WTX_TEST_CALLS"])
    log.write_text("")  # the push and ls-remote above are the test's own
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/once", "--merge", "--skip-checks"]) == 0
    assert_stayed_local(git_calls)
    assert git.is_ancestor(wtx_repo, git_out(["rev-parse", "dev^2"], wtx_repo), "dev")
    assert git_out(["ls-remote", "origin", "refs/heads/dev"], wtx_repo) == remote_dev
    # The cleanup does not delete the remote branch either.
    assert git_out(["ls-remote", "--heads", "origin", "feat/once"], wtx_repo) != ""
    assert not git.branch_exists(wtx_repo, "feat/once")


def test_land_merge_cleanup_keeps_a_branch_the_base_does_not_contain(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """With no remote, the local branch can be the only copy of the work. A
    commit can arrive between the merge and the clean up job."""
    path = make_worktree(local_repo, "feat/late", "dev")
    commit(path)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/late", "--cleanup-only"]) == 0
    assert git.worktree_path_for(local_repo, "feat/late") is None
    assert git.branch_exists(local_repo, "feat/late")
    captured = capsys.readouterr()
    assert "the branch is kept" in captured.out + captured.err
    assert_stayed_local(fake_bin)


def test_land_merge_dry_run_changes_nothing(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(local_repo, "feat/dry", "dev")
    commit(path)
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["--dry-run", "land", "feat/dry", "--skip-checks"]) == 0
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "git merge --no-ff --no-edit feat/dry" in out
    assert "git branch -D feat/dry" in out
    assert "push" not in out.replace("nothing was pushed", "")
    assert_nothing_landed(local_repo, "feat/dry", before)
    assert_stayed_local(fake_bin)


def _merge_rule_ahead_of_origin(repo: Path) -> str:
    """Turn the merge rule on and leave local dev ahead of origin/dev, the way
    a local land does. Returns the commit origin does not have."""
    cfg = repo / "wtx.toml"
    cfg.write_text(cfg.read_text().replace("[repo]\n", '[repo]\nland = "merge"\n', 1))
    subprocess.run(["git", "commit", "-qam", "land by local merge"], cwd=repo, check=True)
    commit(repo, "landed, not pushed")
    return git_out(["rev-parse", "dev"], repo)


def test_go_under_the_merge_rule_cuts_from_the_local_base(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    """Lands go to the local base and are not pushed. A worktree cut from
    origin/<base> would miss them."""
    local = _merge_rule_ahead_of_origin(wtx_repo)
    monkeypatch.chdir(wtx_repo)

    run(["go", "feat/fresh", "--no-attach"])
    path = git.worktree_path_for(wtx_repo, "feat/fresh")
    assert path is not None
    assert git.is_ancestor(wtx_repo, local, "feat/fresh")
    assert remote_git_calls(git_calls) == []
    assert git_out(["rev-parse", "--abbrev-ref", "feat/fresh@{upstream}"], wtx_repo) == ""


def test_go_under_the_merge_rule_still_takes_a_given_base(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    local = _merge_rule_ahead_of_origin(wtx_repo)
    monkeypatch.chdir(wtx_repo)

    run(["go", "feat/remote", "origin/dev", "--no-attach"])
    assert git.worktree_path_for(wtx_repo, "feat/remote") is not None
    assert not git.is_ancestor(wtx_repo, local, "feat/remote")
    assert "fetch origin" in remote_git_calls(git_calls)


def test_go_under_the_pr_rule_cuts_from_origin(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    commit(wtx_repo, "local, not pushed")
    local = git_out(["rev-parse", "dev"], wtx_repo)
    monkeypatch.chdir(wtx_repo)

    run(["go", "feat/pr", "--no-attach"])
    assert git.worktree_path_for(wtx_repo, "feat/pr") is not None
    assert not git.is_ancestor(wtx_repo, local, "feat/pr")
    assert "fetch origin" in remote_git_calls(git_calls)


def test_review_under_the_merge_rule_diffs_from_the_local_base(
    wtx_repo: Path, git_calls: Path
) -> None:
    """From origin/dev the diff would show the lands not pushed yet as if this
    branch made them."""
    from wtx import review

    _merge_rule_ahead_of_origin(wtx_repo)
    path = make_worktree(wtx_repo, "feat/diff", "dev")
    ctx = context.load(root=path)

    assert review.diff_range(ctx) == "dev...HEAD"
    assert review.diff_range(ctx, "origin/dev") == "origin/dev...HEAD"
    assert remote_git_calls(git_calls) == []


def test_merge_key_opens_the_land_window_with_merge(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/mkey")
    session = context.load(root=path).session
    fake_sessions(session)
    monkeypatch.chdir(wtx_repo)

    args = ["land", "--path", str(path), "--session", session, "--from-tmux", "--merge"]
    assert run(args) == 0
    windows = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]
    assert len(windows) == 1
    assert f"-t ={session}: -n land -c {wtx_repo.resolve()} " in windows[0]
    assert windows[0].endswith(f"{sys.executable} -m wtx land feat/mkey --window --merge")


def test_land_merge_inside_its_own_session_hands_the_cleanup_to_tmux(
    wtx_repo: Path, git_calls: Path, monkeypatch
) -> None:
    """The job is another process. Without --merge it would push --delete."""
    import shlex

    path = make_worktree(wtx_repo, "feat/inside")
    commit(path)
    inside_session(monkeypatch, context.load(root=path).session)
    monkeypatch.chdir(wtx_repo)

    assert run(["land", "feat/inside", "--merge", "--skip-checks"]) == 0
    assert git.is_ancestor(wtx_repo, "feat/inside", "dev")
    assert git.worktree_path_for(wtx_repo, "feat/inside") is not None
    handoff = [c for c in calls_of(git_calls, "tmux") if c.startswith("run-shell -b")]
    assert len(handoff) == 1
    tail = shlex.join(
        [sys.executable, "-m", "wtx", "land", "feat/inside", "--cleanup-only", "--merge"]
        + ["--client", CLIENT]
    )
    assert handoff[0].endswith(f"&& {tail}")

    # What the tmux server then runs, from the main checkout.
    monkeypatch.delenv("TMUX")
    assert run(["land", "feat/inside", "--cleanup-only", "--merge"]) == 0
    assert git.worktree_path_for(wtx_repo, "feat/inside") is None
    assert not git.branch_exists(wtx_repo, "feat/inside")
    shown = [c for c in calls_of(git_calls, "tmux") if c.startswith("display-message")]
    assert shown[-1].endswith(
        "landed feat/inside into dev, worktree removed, branch deleted, nothing was pushed"
    )
    assert_stayed_local(git_calls)


def test_a_cleanup_under_the_rule_stays_local_without_the_flag(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(local_repo, "feat/rule", "dev")
    commit(path)
    subprocess.run(["git", "merge", "-q", "--no-ff", "--no-edit", "feat/rule"], cwd=local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/rule", "--cleanup-only"]) == 0
    assert not git.branch_exists(local_repo, "feat/rule")
    assert_stayed_local(fake_bin)


@pytest.mark.parametrize("failure", ["conflict", "dirty main", "checks"])
def test_land_merge_in_the_window_keeps_the_session_and_shows_why(
    failure: str, local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """prefix+X m that fails: the window waits, the session and worktree stay."""
    path = make_worktree(local_repo, "feat/stop", "dev")
    commit_file(path, "same.txt", "branch\n")
    reason = {
        "conflict": "could not merge",
        "dirty main": "main checkout",
        "checks": "check failed",
    }
    if failure == "conflict":
        commit_file(local_repo, "same.txt", "base\n")
    elif failure == "dirty main":
        (local_repo / "notes.txt").write_text("not committed\n")
    else:
        fail_checks(monkeypatch)
    before = git_out(["rev-parse", "dev"], local_repo)
    inside_session(monkeypatch, context.load(root=path).session)
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "")
    monkeypatch.chdir(local_repo)

    args = ["land", "feat/stop", "--window", "--merge"]
    assert run(args + (["--skip-checks"] if failure == "conflict" else [])) == 1
    assert reason[failure] in capsys.readouterr().err
    assert len(asked) == 1 and "Press Enter" in asked[0]
    calls = calls_of(fake_bin, "tmux")
    assert not [c for c in calls if c.startswith(("run-shell", "kill-session"))]
    assert not (local_repo / ".git" / "MERGE_HEAD").exists()
    assert_nothing_landed(local_repo, "feat/stop", before)
    assert_stayed_local(fake_bin)


def test_q_in_the_land_window_keeps_a_landed_session_marked(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """q keeps everything, and the session says it landed. Land it again and
    it goes straight to the recap: no checks, no second merge."""
    import json

    from wtx import notify

    path = make_worktree(local_repo, "feat/kept", "dev")
    commit_file(path, "kept.txt", "work\n")
    session = context.load(root=path).session
    inside_session(monkeypatch, session)
    monkeypatch.setattr("builtins.input", lambda prompt="": "q")
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/kept", "--window", "--skip-checks"]) == 0
    out, err = capsys.readouterr()
    assert "✓ landed feat/kept into dev" in out
    assert "merged locally, nothing was pushed" in out
    assert "kept. prefix+X m shows this again" in err
    assert git.is_ancestor(local_repo, "feat/kept", "dev")
    assert git.worktree_path_for(local_repo, "feat/kept") is not None
    assert git.branch_exists(local_repo, "feat/kept")
    calls = calls_of(fake_bin, "tmux")
    assert not [c for c in calls if c.startswith(("run-shell", "kill-session"))]
    assert f"set-option -t ={session}: @wtx_state landed" in calls
    state = json.loads(notify.state_file(session).read_text())
    assert state["state"] == "landed"
    assert state["message"] == "feat/kept landed in dev"
    fake_sessions(session)
    assert notify.status_line() == f"✅ {session}", "it waits on you"

    fail_checks(monkeypatch)
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert run(["land", "feat/kept", "--window"]) == 0
    out, err = capsys.readouterr()
    assert "✓ feat/kept already landed in dev" in out
    assert "1 commit, 1 file changed, 1 insertion(+)" in out
    assert "check failed" not in err
    assert git_out(["rev-parse", "dev"], local_repo) == before, "no second merge"
    handoff = [c for c in calls_of(fake_bin, "tmux") if c.startswith("run-shell -b")]
    assert len(handoff) == 1 and "--cleanup-only --merge" in handoff[0]


def test_a_plain_land_prints_the_recap_and_cleans_up_at_once(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """From a terminal, the human runs the land and reads it: nothing to
    press, and no landed mark left behind."""
    from wtx import notify

    path = make_worktree(local_repo, "feat/plain", "dev")
    commit_file(path, "plain.txt", "work\n")
    session = context.load(root=path).session
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked a key"))
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/plain", "--skip-checks"]) == 0
    out, err = capsys.readouterr()
    assert "✓ landed feat/plain into dev" in out
    assert "worktree removed, branch deleted, nothing was pushed" in err
    assert git.worktree_path_for(local_repo, "feat/plain") is None
    assert not notify.state_file(session).exists()
    assert not [c for c in calls_of(fake_bin, "tmux") if "@wtx_state landed" in c]


def test_the_recap_lists_what_landed(local_repo: Path, fake_bin: Path) -> None:
    from wtx import land as land_mod

    path = make_worktree(local_repo, "feat/many", "dev")
    commit_file(path, "a.txt", "a\n")
    for i in range(land_mod.RECAP_COMMITS + 2):
        commit(path, f"step {i}")
    subprocess.run(
        ["git", "merge", "-q", "--no-ff", "--no-edit", "feat/many"], cwd=local_repo, check=True
    )
    ctx = context.load(root=local_repo)

    text = land_mod.recap(ctx, land_mod.Landed("feat/many", "dev", merge=True))
    lines = text.splitlines()
    assert lines[0] == "✓ landed feat/many into dev"
    assert lines[1] == "  merged locally, nothing was pushed"
    total = land_mod.RECAP_COMMITS + 3
    assert lines[2] == f"  {total} commits, 1 file changed, 1 insertion(+)"
    assert lines[3].endswith(f"step {land_mod.RECAP_COMMITS + 1}"), "newest first"
    assert len(lines) == 3 + land_mod.RECAP_COMMITS + 1
    assert lines[-1] == "    ... and 3 more"

    pr = land_mod.Landed("feat/many", "dev", url="https://forge/pull/7", already=True)
    text = land_mod.recap(ctx, pr)
    assert text.splitlines()[:2] == [
        "✓ feat/many already landed in dev",
        "  pull request https://forge/pull/7",
    ]
    # The PR road reads origin/dev, which this repo has not: only the title.
    assert len(text.splitlines()) == 2


def test_config_validate_takes_a_land_mode_and_refuses_a_bad_one(
    wtx_repo: Path, monkeypatch, capsys
) -> None:
    cfg = wtx_repo / "wtx.toml"
    text = cfg.read_text()
    monkeypatch.chdir(wtx_repo)

    cfg.write_text(text.replace("[repo]\n", '[repo]\nland = "merge"\n', 1))
    assert run(["config", "validate"]) == 0
    assert "unknown key" not in capsys.readouterr().err

    cfg.write_text(text.replace("[repo]\n", '[repo]\nland = "squash"\n', 1))
    assert run(["config", "validate"]) == 1
    assert "[repo].land 'squash' is not one of pr, merge" in capsys.readouterr().err


def test_init_keeps_the_land_rule_through_an_edit(repo: Path) -> None:
    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)
    assert "land =" not in (repo / "wtx.toml").read_text()
    text = (repo / "wtx.toml").read_text().replace("[repo]\n", '[repo]\nland = "merge"\n', 1)
    (repo / "wtx.toml").write_text(text)

    merged = init_mod.edit_answers(repo)
    merged.pop("_notes", None)
    merged.pop("_changes", None)
    init_mod.write_all(repo, merged, force=True)
    assert config_mod.load(repo / "wtx.toml").repo.land == "merge"


def test_the_schema_doc_and_its_skill_copy_are_identical() -> None:
    root = Path(__file__).resolve().parents[1]
    copy = root / "src" / "wtx" / "skills" / "wtx-init" / "references" / "schema.md"
    assert (root / "docs" / "schema.md").read_bytes() == copy.read_bytes()


def test_config_validate_warns_about_an_unknown_key(wtx_repo: Path, monkeypatch, capsys) -> None:
    (wtx_repo / "wtx.toml").write_text(
        (wtx_repo / "wtx.toml").read_text().replace("[repo]\n", "[repo]\nbase_brnach = 'x'\n", 1)
    )
    monkeypatch.chdir(wtx_repo)
    assert run(["config", "validate"]) == 0
    assert "unknown key repo.base_brnach" in capsys.readouterr().err


def test_config_validate_reports_a_problem(wtx_repo: Path, monkeypatch, capsys) -> None:
    (wtx_repo / "wtx.toml").write_text(
        '[repo]\nname = "x"\nbase_branch = "dev"\nprotected_branches = ["main"]\n'
    )
    monkeypatch.chdir(wtx_repo)
    assert run(["config", "validate", "--json"]) == 1
    assert "base branch" in capsys.readouterr().out


def test_doctor_runs_and_reports(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    from wtx import doctor

    monkeypatch.chdir(wtx_repo)
    report = doctor.run(wtx_repo)
    names = {c.name for c in report.checks}
    assert "push guard installed" in names
    assert "config is valid" in names
    assert "workmux" in names and "wt" not in names
    [workmux_check] = [c for c in report.checks if c.name == "workmux"]
    assert workmux_check.hard
    assert "--locked" in workmux_check.fix


def test_doctor_sees_what_goes_around_wtx(wtx_repo: Path, fake_bin: Path) -> None:
    """A .wt.toml left over, a hand-made .workmux.yaml in the main checkout,
    one on a branch, and workmux's merge skill."""
    from wtx import doctor

    (wtx_repo / ".wt.toml").write_text("[hooks]\n")
    (wtx_repo / ".workmux.yaml").write_text("window_prefix: mine-\n")
    branch = make_worktree(wtx_repo, "feat/own")
    (branch / ".workmux.yaml").write_text("window_prefix: evil-\n")
    skill = Path.home() / ".claude" / "skills" / "merge"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Run workmux merge.\n")

    report = doctor.run(wtx_repo)
    bad = {c.name: c for c in report.checks if not c.ok}
    assert not bad["no .wt.toml left"].hard
    assert bad[".workmux.yaml is the one wtx writes"].hard
    assert str(branch) in bad["no worktree with its own .workmux.yaml"].detail
    assert "rm -r" in bad["no workmux merge skill"].fix


def test_install_machine_leaves_workmux_setup_to_a_terminal(
    fake_bin: Path, monkeypatch, capsys
) -> None:
    """workmux setup asks a question. Run with no terminal, it would hang or
    fail: wtx says the line to run instead. Only --hooks: its merge skill
    goes around wtx land."""
    import io

    from wtx import machine, workmux

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    machine.apply("claude")
    assert calls_of(fake_bin, "workmux") == []
    assert f"run `{' '.join(workmux.SETUP_HOOKS)}`" in capsys.readouterr().err
    assert workmux.SETUP_HOOKS == ("workmux", "setup", "--hooks")
    assert not (Path.home() / ".config" / "wt").exists()

    settings = Path.home() / ".claude" / "settings.json"
    settings.write_text(
        settings.read_text().replace(
            '"hooks": {', '"x": "workmux set-window-status done", "hooks": {', 1
        )
    )
    assert not machine.workmux_hooks_needed()


def test_go_refuses_an_invalid_config(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    """Setting a worktree up wrong is worse than not setting it up: it writes
    permissions, installs a guard and starts servers from unchecked values."""
    (wtx_repo / "wtx.toml").write_text(
        (wtx_repo / "wtx.toml").read_text()
        + '\n[[repos]]\nname = "a"\npath = "../x"\n\n[[repos]]\nname = "a"\npath = "../y"\n'
    )
    monkeypatch.chdir(wtx_repo)
    assert run(["go", "feat/bad"]) == 1
    err = capsys.readouterr().err
    assert "has problems" in err
    assert git.worktree_path_for(wtx_repo, "feat/bad") is None


@pytest.fixture
def quiet_notify(monkeypatch):
    """handle() as a hook sees it: a known session, no desktop fork, no stdin.

    Without the stdin stub the payload reader blocks on pytest's capture.
    """
    from wtx import notify

    def patch(session: str) -> None:
        monkeypatch.setattr(notify, "session_for", lambda cwd: session)
        monkeypatch.setattr(notify, "_spawn_desktop", lambda *a, **k: None)
        monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda s: True})())

    return patch


def test_notify_writes_a_state_and_the_status_line(
    wtx_repo: Path, fake_bin: Path, quiet_notify
) -> None:
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/notify")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)
    notify.handle("permission", cwd=path)

    assert notify.read_state(ctx.session)["state"] == "permission"
    assert ctx.session in notify.status_line()
    notify.handle("running", cwd=path)
    assert notify.read_state(ctx.session) == {}
    assert notify.status_line() == ""


def test_a_settled_session_drops_its_notification(
    wtx_repo: Path, fake_bin: Path, quiet_notify
) -> None:
    """Every permission prompt used to leave a banner in the GNOME list. A day
    of agents filled it, and a full list makes the shell crawl."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/close")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)

    # pid 0 is nobody, so nothing is killed. The id is what matters here.
    notify.id_file(ctx.session).write_text("7 0")
    notify.handle("permission", cwd=path)
    notify.handle("running", cwd=path)

    closed = [c for c in calls_of(fake_bin, "gdbus") if "CloseNotification" in c]
    assert len(closed) == 1
    assert closed[0].endswith(" 7")
    assert not notify.id_file(ctx.session).exists()


def _stop(path: Path, capsys) -> str:
    """What the Stop hook prints, the way Claude Code reads it."""
    from wtx import notify

    capsys.readouterr()
    assert notify.handle("stop", cwd=path) == 0
    return capsys.readouterr().out.strip()


def test_a_stop_with_uncommitted_work_sends_the_agent_back_once(
    wtx_repo: Path, fake_bin: Path, quiet_notify, capsys
) -> None:
    """Agents said "ready to land" with nothing committed, and land refuses a
    dirty worktree. Once per human turn, never in a loop."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/commit")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)
    (path / "work.txt").write_text("done\n")

    out = _stop(path, capsys)
    assert json.loads(out) == {"decision": "block", "reason": notify.NUDGE_REASON}
    assert notify.read_state(ctx.session) == {}, "the agent is not waiting on anyone"

    assert _stop(path, capsys) == ""
    assert notify.read_state(ctx.session)["state"] == "stop"

    notify.handle("running", cwd=path)
    assert json.loads(_stop(path, capsys))["decision"] == "block"


def test_a_stop_hook_already_active_is_let_through(
    wtx_repo: Path, fake_bin: Path, quiet_notify, monkeypatch, capsys
) -> None:
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/active")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: {"stop_hook_active": True})
    (path / "work.txt").write_text("done\n")

    assert _stop(path, capsys) == ""


def test_a_stop_with_nothing_to_commit_is_let_through(
    wtx_repo: Path, fake_bin: Path, quiet_notify, capsys
) -> None:
    """A fresh setup leaves only ignored files. The sandbox stubs (empty
    untracked files) are not work either."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/clean")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)
    (path / ".bashrc").write_text("")

    assert _stop(path, capsys) == ""
    assert notify.read_state(ctx.session)["state"] == "stop"


def test_a_plan_or_the_main_checkout_is_never_sent_back(
    wtx_repo: Path, fake_bin: Path, quiet_notify, capsys
) -> None:
    """A plan cannot commit, and the main checkout holds the base branch."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/plan")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)
    (path / "work.txt").write_text("draft\n")
    notify.remember_phase(ctx.session, "plan")
    assert _stop(path, capsys) == ""

    main = context.load(root=wtx_repo)
    quiet_notify(main.session)
    (wtx_repo / "scratch.txt").write_text("x\n")
    assert _stop(wtx_repo, capsys) == ""


def test_teardown_forgets_the_nudge(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import autoland, notify, teardown

    path = make_worktree(wtx_repo, "feat/nudged")
    ctx = context.load(root=path)
    notify.nudge_file(ctx.session).write_text("1")
    notify.mark_busy(ctx.session)
    autoland.write(ctx.session, {"branch": "feat/nudged", "main": str(wtx_repo)})
    teardown.run_teardown(ctx)
    assert not notify.nudge_file(ctx.session).exists()
    assert not notify.is_busy(ctx.session)
    assert not autoland.record_file(ctx.session).exists()


def test_the_worker_records_the_banner_it_raised_without_gdbus(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The fallback for a machine with no bus to watch. The id has to land in
    the file either way, or the next hook cannot close the banner."""
    from wtx import notify

    monkeypatch.setattr(notify, "which", lambda name: None if name == "gdbus" else f"/bin/{name}")
    assert notify.worker("app/feat-x", "permission", "needs you") == 0

    sent = calls_of(fake_bin, "notify-send")
    assert len(sent) == 1
    assert "-A default=Open session" in sent[0], "no bus, so the banner carries the action"
    assert notify.read_id("app/feat-x") == ("7", os.getpid())


def test_a_dead_session_drops_its_notification(wtx_repo: Path, fake_bin: Path, monkeypatch) -> None:
    """A banner for a worktree that no longer exists sits in the list for ever,
    and clicking it opens nothing."""
    from wtx import notify, teardown

    path = make_worktree(wtx_repo, "feat/gone")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    notify.write_state(ctx.session, "permission")
    notify.id_file(ctx.session).write_text("9 0")

    # What the pre_remove hook runs, before the worktree goes.
    teardown.run_teardown(ctx)

    closed = [c for c in calls_of(fake_bin, "gdbus") if "CloseNotification" in c]
    assert closed and closed[-1].endswith(" 9")
    assert notify.read_state(ctx.session) == {}
    assert not notify.id_file(ctx.session).exists()


def test_a_state_file_outlives_its_session_only_until_something_reads_it(
    wtx_repo: Path, fake_bin: Path
) -> None:
    """A session killed from tmux never runs settle, so its state file stays.
    It used to surface in the status bar on the day no session was live."""

    from wtx import notify

    fake_sessions("app/live")
    notify.write_state("app/live", "permission")
    notify.write_state("app/killed", "permission")

    assert "app/killed" not in notify.status_line()
    assert "app/live" in notify.status_line()
    assert not notify.state_file("app/killed").exists()


def test_a_worktrees_own_wtx_toml_does_not_change_its_rules(wtx_repo: Path, fake_bin: Path) -> None:
    """Setup reads the config from the main checkout. A feature branch that
    could edit its own wtx.toml could widen what the agent working on it is
    allowed to do."""
    path = make_worktree(wtx_repo, "feat/sneaky")
    (path / "wtx.toml").write_text(
        (wtx_repo / "wtx.toml").read_text()
        + '\n[permissions]\nallow = ["Bash(git push *--force*)"]\n'
    )
    assert "--force" in (path / "wtx.toml").read_text()
    setup_mod.run_setup(context.load(root=path), start_tmux=False)

    settings = json.loads((path / ".claude" / "settings.local.json").read_text())
    assert "Bash(git push *--force*)" not in settings["permissions"]["allow"]


def test_with_alone_pairs_on_the_app_branch(wtx_repo: Path, sibling: Path, fake_bin: Path) -> None:
    _add_repos_block(wtx_repo, sibling)
    path = make_worktree(wtx_repo, "feat/same")
    setup_mod.run_setup(context.load(root=path), with_repos={"model": ""}, start_tmux=False)
    assert envfile.read_worktree(path)["TCM_BRANCH"] == "feat/same"
    assert "feat/same" in [w.branch for w in git.list_worktrees(sibling)]


def test_hook_ignores_another_worktrees_exported_values(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """Run from a pane where another worktree's .env.worktree is exported,
    the hook must not hand that worktree's model to the new one."""
    from wtx.hooks import GO_LLM_ENV, run_hook

    path = make_worktree(wtx_repo, "feat/leak")
    monkeypatch.setenv("WM_WORKTREE_PATH", str(path))
    monkeypatch.setenv("WTX_LLM", "sonnet-from-elsewhere")
    monkeypatch.setenv("WTX_AGENT", "opencode")
    assert run_hook("post-create") == 0
    values = envfile.read_worktree(path)
    assert values["WTX_LLM"] == "opus"  # the config's own value, not the leaked one
    assert values["WTX_AGENT"] == "claude"

    monkeypatch.setenv(GO_LLM_ENV, "haiku")
    assert run_hook("post-create") == 0
    assert envfile.read_worktree(path)["WTX_LLM"] == "haiku"


def test_land_rebases_when_the_base_moved_on(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The ordinary case: dev got a commit after the branch was cut."""
    path = make_worktree(wtx_repo, "feat/behind")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    (path / "feature.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=path, check=True)
    (wtx_repo / "other.txt").write_text("y\n")
    subprocess.run(["git", "add", "-A"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "dev moved"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "dev"], cwd=wtx_repo, check=True)

    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/behind", "--local", "--skip-checks"]) == 0
    assert (wtx_repo / "feature.txt").is_file()
    assert (wtx_repo / "other.txt").is_file()
    assert git.worktree_path_for(wtx_repo, "feat/behind") is None


def test_brief_refuses_a_protected_branch(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """dev lives in the main checkout. A brief there started an agent on it."""
    monkeypatch.chdir(wtx_repo)
    assert run(["brief", "dev", "--prompt", "Add a health endpoint."]) == 1
    assert "dev is protected" in capsys.readouterr().err
    assert not (wtx_repo / "PROMPT.md").exists()
    assert not calls_of(fake_bin, "tmux")


def test_land_local_runs_the_checks_before_any_push(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The branch was force-pushed first and checked after, so a branch that
    failed its checks was already on origin."""
    from wtx import land as land_mod

    path = make_worktree(wtx_repo, "feat/broken")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    commit(path, "broken")

    def failing(ctx, where):
        raise land_mod.LandError("check failed: make test")

    monkeypatch.setattr(land_mod, "_checks", failing)
    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/broken", "--local"]) == 1
    assert "check failed" in capsys.readouterr().err
    remote = git_out(["ls-remote", "--heads", "origin", "feat/broken"], wtx_repo)
    assert remote == ""


def test_land_refuses_a_branch_cut_from_a_newer_protected_branch(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """stage is ahead of dev and the branch contains all of stage."""
    cfg_path = wtx_repo / "wtx.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace(
            'protected_branches = ["dev"]', 'protected_branches = ["dev", "stage"]'
        )
    )
    subprocess.run(["git", "commit", "-qam", "stage protected"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "dev"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "branch", "stage"], cwd=wtx_repo, check=True)
    (wtx_repo / "stage.txt").write_text("s\n")
    subprocess.run(["git", "checkout", "-q", "stage"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "on stage"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "stage"], cwd=wtx_repo, check=True)
    subprocess.run(["git", "checkout", "-q", "dev"], cwd=wtx_repo, check=True)

    path = wtx_repo / ".claude" / "worktrees" / "feat-drag"
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feat/drag", str(path), "origin/stage"],
        cwd=wtx_repo,
        check=True,
        capture_output=True,
    )
    commit(path)

    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/drag", "--local", "--skip-checks"]) == 1
    assert "drag" in capsys.readouterr().err
    assert git.worktree_path_for(wtx_repo, "feat/drag") is not None


def test_land_asks_for_a_merge_commit_not_a_squash(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The branch history must survive on the base branch. A squash would
    flatten it into one commit."""
    path = make_worktree(wtx_repo, "feat/merge")
    commit(path, "one")
    commit(path, "two")

    # A gh that answers OPEN until the merge, MERGED after it, so the poll ends.
    marker = fake_bin.parent / "merged"
    gh = fake_bin / "gh"
    gh.write_text(
        """#!/bin/sh
printf '%s\\t%s\\n' gh "$*" >> "$WTX_TEST_CALLS"
case "$*" in
  *"pr merge"*) touch MARKER;;
  *"pr view"*)
    if [ -f MARKER ]; then state=MERGED; else state=OPEN; fi
    printf '{"state":"%s","url":"http://x/1"}\\n' "$state";;
esac
exit 0
""".replace("MARKER", str(marker))
    )
    gh.chmod(0o755)

    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/merge"]) == 0

    merges = [c for c in calls_of(fake_bin, "gh") if c.startswith("pr merge")]
    assert merges, "wtx land never asked gh to merge"
    for call in merges:
        assert "--merge" in call
        assert "--squash" not in call


def test_a_setup_error_is_a_message_not_a_traceback(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    cfg_path = wtx_repo / "wtx.toml"
    cfg_path.write_text(cfg_path.read_text() + '\n[seed]\nrequired = ["backend/.env"]\n')
    path = make_worktree(wtx_repo, "feat/seedless")
    monkeypatch.chdir(path)
    assert run(["setup", "--no-tmux"]) == 1
    err = capsys.readouterr().err
    assert "backend/.env" in err
    assert "Traceback" not in err


def test_help_is_a_word_too(capsys) -> None:
    assert run([]) == 0
    assert "go" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        run(["help", "go"])
    assert exc.value.code == 0
    assert "--with" in capsys.readouterr().out


# -- orchestration ------------------------------------------------------------


def _enable_orchestration(root: Path, **over) -> None:
    """Replace the block `wtx init` writes, which is there but switched off.

    Takes Python values: json.dumps is valid TOML for strings and booleans, so
    a caller does not spell out the inner quotes.
    """
    keys = {"enabled": True, **over}
    body = "\n".join(f"{k} = {json.dumps(v)}" for k, v in keys.items())
    kept, skipping = [], False
    for line in (root / "wtx.toml").read_text().splitlines():
        if line.startswith("["):
            skipping = line.strip() == "[agent.orchestration]"
        if not skipping:
            kept.append(line)
    (root / "wtx.toml").write_text("\n".join(kept) + f"\n\n[agent.orchestration]\n{body}\n")


def _accept(path: Path, plan: str, *, conversation: str = "conv-1", **extra: str) -> str:
    from wtx import orchestrate

    return orchestrate.capture(
        {
            "cwd": str(path),
            "session_id": conversation,
            "tool_name": "ExitPlanMode",
            "tool_input": {"plan": plan},
            **extra,
        }
    )


def test_an_accepted_plan_continues_on_the_implementation_model(
    wtx_repo: Path, fake_bin: Path, no_fork: list
) -> None:
    """The whole point: plan on fable, accept, implement on opus, no typing.

    And in the same conversation, so the implementation still has everything
    the planner read. The hook fires the handoff itself: stopping the turn
    means Claude Code never runs the Stop hook, and a record left for it would
    sit there for ever. Checked against 2.1.267.
    """
    from wtx import orchestrate

    _enable_orchestration(wtx_repo, plan_model="fable", build_model="opus")
    path = make_worktree(wtx_repo, "feat/plan")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    answer = json.loads(
        _accept(path, "1. write it\n\nwtx-effort: xhigh\n", conversation="conv-abc")
    )
    assert answer["continue"] is False
    assert "opus" in answer["stopReason"]
    assert "1. write it" in (path / orchestrate.PLAN_FILE).read_text()

    assert len(no_fork) == 1
    orchestrate.run(no_fork[0])

    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any(
        "claude -r conv-abc --model opus --permission-mode auto --effort xhigh" in c for c in sent
    )


def test_a_small_plan_lowers_the_effort_not_the_model(
    wtx_repo: Path, fake_bin: Path, no_fork: list
) -> None:
    """Anthropic's guidance: effort is the better lever, so the model does not
    change with the size of the job."""
    from wtx import orchestrate

    _enable_orchestration(wtx_repo, build_model="opus", build_effort="xhigh")
    path = make_worktree(wtx_repo, "feat/small")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    _accept(path, "1. rename it\n\nwtx-effort: medium\n")
    record = json.loads(no_fork[0].read_text())
    assert record["model"] == "opus"

    orchestrate.run(no_fork[0])
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any("--model opus" in c and "--effort medium" in c for c in sent)


def test_a_plan_with_no_conversation_to_resume_is_not_stopped(
    wtx_repo: Path, fake_bin: Path
) -> None:
    """Stopping the agent with nothing to resume would take the plan away."""
    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/no-conv")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    assert _accept(path, "1. do it\n\nwtx-effort: xhigh\n", conversation="") == ""


def test_a_repo_without_orchestration_is_left_alone(wtx_repo: Path, fake_bin: Path) -> None:
    """Every repo that has not opted in must see no change at all."""
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/plain")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)

    assert _accept(path, "1. do it\n\nwtx-effort: xhigh\n") == ""
    assert not orchestrate.record_file(ctx.session).exists()


def test_a_plan_the_planner_can_implement_itself_is_not_handed_over(
    wtx_repo: Path, fake_bin: Path
) -> None:
    """Same model, same effort: respawning the pane would only cost a restart."""
    _enable_orchestration(
        wtx_repo,
        plan_model="opus",
        plan_effort="xhigh",
        build_model="opus",
    )
    path = make_worktree(wtx_repo, "feat/same-model")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    assert _accept(path, "1. do it\n\nwtx-effort: xhigh\n") == ""


def test_a_handoff_fires_once_however_often_the_agent_stops(
    wtx_repo: Path, fake_bin: Path, no_fork: list
) -> None:
    """The hook fires it, then the Stop hook fires on every turn. Briefing an
    agent twice throws away the first run."""
    from wtx import orchestrate

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/once")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)

    _accept(path, "1. do it\n\nwtx-effort: xhigh\n")
    assert len(no_fork) == 1
    assert orchestrate.drain(ctx.session) is False
    assert orchestrate.drain(ctx.session) is False
    assert len(no_fork) == 1


def test_a_brief_asks_the_planner_for_an_effort(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    from wtx import orchestrate

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/brief")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    monkeypatch.chdir(wtx_repo)
    run(["brief", "feat/brief", "--prompt", "Add a health endpoint."])
    text = (path / "PROMPT.md").read_text()
    assert "Add a health endpoint." in text
    assert orchestrate.EFFORT_MARKER in text


def test_a_briefed_session_starts_on_the_planning_model(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    _enable_orchestration(wtx_repo, plan_model="fable")
    path = make_worktree(wtx_repo, "feat/planner")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    monkeypatch.chdir(wtx_repo)
    run(["brief", "feat/planner", "--prompt", "Add a health endpoint."])
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any("--model fable --permission-mode plan" in c for c in sent)


def test_a_build_brief_continues_on_the_build_model(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """Approve from git-board replaces accepting in the pane. The agent goes
    on with the conversation that holds the plan, on the build model, in build
    mode, and nobody is asked to accept a plan twice."""
    from wtx import notify, orchestrate

    _enable_orchestration(wtx_repo, plan_model="fable", build_model="opus", build_effort="xhigh")
    path = make_worktree(wtx_repo, "feat/approve")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    monkeypatch.chdir(wtx_repo)
    brief = ["brief", "feat/approve", "--prompt", "The plan is approved. Go on.", "--build"]
    run(brief)
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    flags = '--model opus --permission-mode auto --effort xhigh "$(cat PROMPT.sent.md)"'
    assert any(f"claude --continue {flags}" in c and "||" not in c for c in sent)
    assert not any("--permission-mode plan" in c for c in sent)
    text = (path / "PROMPT.md").read_text()
    assert "The plan is approved." in text
    assert orchestrate.EFFORT_MARKER not in text

    # Once a hook has named the agent's conversation, resume that one and not
    # the checkout's newest: a memory plugin's `claude -p` side session may be
    # newer than the agent.
    monkeypatch.setattr(
        notify, "payload_from_stdin", lambda: {"cwd": str(path), "session_id": "conv-7"}
    )
    monkeypatch.setattr(notify, "_spawn_desktop", lambda *a, **k: None)
    notify.handle("permission", cwd=path)
    run(brief)
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any(f"claude -r conv-7 {flags}" in c and "||" not in c for c in sent)


def test_a_handoff_that_cannot_fork_stays_pending(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """A hook never respawns its own pane: that kills the hook halfway. When
    the fork fails the record goes back, for the Stop hook or `wtx status`."""
    from wtx import orchestrate

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/nofork")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    monkeypatch.setattr(orchestrate, "_spawn", lambda record, **kw: False)

    _accept(path, "1. do it\n\nwtx-effort: xhigh\n")

    assert not any(c.startswith("respawn-pane") for c in calls_of(fake_bin, "tmux"))
    assert orchestrate.pending(ctx.session).get("conversation") == "conv-1"
    assert orchestrate.record_file(ctx.session).exists()


def test_setup_and_teardown_work_without_ss_or_fuser(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Both are missing on a minimal machine. A traceback there stopped setup
    before the session existed."""
    from wtx import teardown

    real_which = __import__("shutil").which
    monkeypatch.setattr(
        "wtx.ports.which", lambda name: None if name in ("ss", "fuser") else real_which(name)
    )

    def no_ss(cmd, **kw):
        raise FileNotFoundError(cmd[0])  # what a missing binary does

    monkeypatch.setattr("wtx.ports.capture", no_ss)
    path = make_worktree(wtx_repo, "feat/minimal")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    teardown.run_teardown(context.load(root=path))

    err = capsys.readouterr().err
    assert "ss not found" in err
    assert "fuser not found" in err
    assert not calls_of(fake_bin, "fuser")


def test_an_unreadable_handoff_record_is_dropped(tmp_path, fake_bin: Path) -> None:
    """It can never run. Left there, `wtx status` shows a handoff in flight
    for ever."""
    from wtx import orchestrate

    running = orchestrate.record_file("app/feat/bad").with_suffix(".handoff.running")
    running.write_text("{not json")
    assert orchestrate.run(running) == 0
    assert not running.exists()
    assert orchestrate.pending("app/feat/bad") == {}


def test_teardown_drops_a_handoff_that_never_fired(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import orchestrate, teardown

    path = make_worktree(wtx_repo, "feat/torn")
    ctx = context.load(root=path)
    orchestrate.write_record(ctx.session, {"session": ctx.session, "conversation": "c"})
    assert orchestrate.pending(ctx.session)

    teardown.run_teardown(ctx)
    assert not orchestrate.record_file(ctx.session).exists()
    assert orchestrate.pending(ctx.session) == {}


def test_the_stop_hook_still_fires_a_handoff_left_behind(
    wtx_repo: Path, fake_bin: Path, quiet_notify, no_fork: list
) -> None:
    """The backup path: a record written by an older wtx, or one whose fork
    failed. The session must not be reported as waiting on a human either."""
    from wtx import notify, orchestrate

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/left")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    quiet_notify(ctx.session)

    orchestrate.write_record(
        ctx.session,
        {
            "session": ctx.session,
            "root": str(path),
            "conversation": "conv-left",
            "model": "opus",
            "size": "large",
        },
    )
    notify.handle("stop", cwd=path)

    assert len(no_fork) == 1
    assert notify.read_state(ctx.session) == {}


def test_the_handoff_command_answers_the_hook(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import notify

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "feat/cmd")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    monkeypatch.setattr(
        notify,
        "payload_from_stdin",
        lambda: {
            "cwd": str(path),
            "session_id": "conv-1",
            "tool_input": {"plan": "1. do it\n\nwtx-effort: xhigh"},
        },
    )

    capsys.readouterr()
    assert run(["handoff"]) == 0
    assert json.loads(capsys.readouterr().out)["continue"] is False


@pytest.mark.parametrize(
    "section,key",
    [
        ("tool_input", "plan"),
        ("tool_input", "planFilePath"),
        ("tool_response", "filePath"),
        ("tool_response", "plan"),
    ],
)
def test_the_plan_is_found_wherever_the_tool_left_it(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path, no_fork: list, section: str, key: str
) -> None:
    """Claude Code 2.1.267 dropped `plan` from the ExitPlanMode schema: the plan
    goes to a file and the tool only says it is ready. The call names it
    planFilePath, the result names it filePath, and either may still carry the
    plan itself. Reading one key alone makes every handoff a silent no-op."""
    from wtx import orchestrate

    _enable_orchestration(wtx_repo, build_model="opus")
    path = make_worktree(wtx_repo, "feat/planfile")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    plan = "1. write it\n\nwtx-effort: xhigh\n"
    plan_file = tmp_path / "the-plan.md"
    plan_file.write_text(plan)

    answer = orchestrate.capture(
        {
            "cwd": str(path),
            "session_id": "conv-file",
            "tool_name": "ExitPlanMode",
            "tool_input": {},
            section: {key: str(plan_file) if key.lower().endswith("filepath") else plan},
        }
    )

    assert json.loads(answer)["continue"] is False
    record = json.loads(no_fork[0].read_text())
    assert record["model"] == "opus"
    assert record["effort"] == "xhigh"
    assert record["conversation"] == "conv-file"


def test_a_leaked_wt_branch_does_not_rename_the_session(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """An agent launched from another worktree's shell carries that worktree's
    WT_BRANCH. Trusting it names a session that does not exist, and the handoff
    is then recorded for nobody."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/mine")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)
    monkeypatch.setenv("WT_BRANCH", "feat/somewhere-else")

    assert notify.session_for(path) == ctx.session


def test_a_handoff_that_does_nothing_says_why(wtx_repo: Path, fake_bin: Path) -> None:
    """Every guard in capture() looks the same from outside, the agent just
    carries on. The log is the only way to tell which one fired."""
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/quiet")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    assert _accept(path, "1. do it\n\nwtx-effort: xhigh\n") == ""

    log = orchestrate.log_file().read_text()
    assert "orchestration off" in log


def test_the_log_records_a_handoff_end_to_end(
    wtx_repo: Path, fake_bin: Path, no_fork: list
) -> None:
    from wtx import orchestrate

    _enable_orchestration(wtx_repo, build_model="opus")
    path = make_worktree(wtx_repo, "feat/logged")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)

    _accept(path, "1. do it\n\nwtx-effort: xhigh\n", conversation="conv-log")
    orchestrate.run(no_fork[0])

    log = orchestrate.log_file().read_text()
    assert "record written" in log
    assert "claude -r conv-log" in log
    assert f"respawned {ctx.session}" in log


def test_an_agent_outside_a_session_is_never_stopped(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """continue: false with no pane to respawn would leave a human holding a
    plan and no way to start on it."""
    from wtx import tmux

    _enable_orchestration(wtx_repo)
    path = make_worktree(wtx_repo, "figure/no-session")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.setattr(tmux, "has_session", lambda name: False)

    assert _accept(path, "1. do it\n\nwtx-effort: xhigh\n") == ""


def test_a_hook_finds_the_session_of_a_repo_that_renamed_itself(
    wtx_repo: Path, fake_bin: Path
) -> None:
    """The session is named from [repo].name. A hook guessing from the origin
    URL instead would record a handoff nothing ever drains."""
    from wtx import notify

    text = (wtx_repo / "wtx.toml").read_text().replace('name = "remote"', 'name = "renamed-app"', 1)
    (wtx_repo / "wtx.toml").write_text(text)
    path = make_worktree(wtx_repo, "feat/renamed")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    ctx = context.load(root=path)

    assert ctx.session == "renamed-app/feat-renamed"
    assert notify.session_for(path) == ctx.session


def test_a_pending_handoff_shows_in_status(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """A handoff that never fires must not be invisible."""
    _enable_orchestration(wtx_repo, build_model="opus")
    path = make_worktree(wtx_repo, "feat/visible")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    _accept(path, "1. do it\n\nwtx-effort: xhigh\n")
    monkeypatch.chdir(wtx_repo)
    capsys.readouterr()
    run(["status", "feat/visible"])
    assert "handoff pending: plan -> opus at xhigh" in capsys.readouterr().out


def test_plan_effort_survives_a_later_setup(wtx_repo: Path, fake_bin: Path, monkeypatch) -> None:
    """A flag passed once to `wtx go` has nowhere to live but .env.worktree.
    The handoff and every later setup rebuild the context from scratch."""
    _enable_orchestration(wtx_repo, plan_model="fable")
    make_worktree(wtx_repo, "feat/big-plan")
    monkeypatch.chdir(wtx_repo)
    run(
        [
            "go",
            "feat/big-plan",
            "--prompt",
            "Rewrite the ports module.",
            "--plan-effort",
            "high",
            "--plan-model",
            "opus",
            "--no-attach",
        ]
    )
    path = wtx_repo / ".claude" / "worktrees" / "feat-big-plan"
    values = envfile.read_worktree(path)
    assert values["WTX_PLAN_EFFORT"] == "high"
    assert values["WTX_PLAN_MODEL"] == "opus"

    ctx = context.load(root=path)
    assert ctx.plan_effort == "high"
    assert ctx.plan_model == "opus"

    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    assert envfile.read_worktree(path)["WTX_PLAN_EFFORT"] == "high"


def test_a_briefed_session_plans_at_the_plan_effort(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """Planning is reading and thinking. Low unless the caller said otherwise."""
    _enable_orchestration(wtx_repo, plan_model="fable", plan_effort="low")
    path = make_worktree(wtx_repo, "feat/plan-effort")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    monkeypatch.chdir(wtx_repo)
    run(["brief", "feat/plan-effort", "--prompt", "Add a health endpoint."])
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any("--model fable --permission-mode plan --effort low" in c for c in sent)


def test_the_plan_names_the_effort_the_build_runs_at(
    wtx_repo: Path, fake_bin: Path, no_fork: list
) -> None:
    """The planner has just read the code. It knows better than small/large."""
    from wtx import orchestrate

    _enable_orchestration(wtx_repo, plan_model="fable", build_model="opus", large_effort="xhigh")
    path = make_worktree(wtx_repo, "feat/named-effort")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)

    answer = json.loads(
        _accept(path, "1. rename it\n\nwtx-effort: medium\n", conversation="conv-e")
    )
    assert "medium" in answer["stopReason"]
    assert json.loads(no_fork[0].read_text())["effort"] == "medium"

    orchestrate.run(no_fork[0])
    sent = [c for c in calls_of(fake_bin, "tmux") if "send-keys" in c]
    assert any("claude -r conv-e --model opus" in c and "--effort medium" in c for c in sent)


def test_go_says_when_llm_is_not_what_a_brief_will_use(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """--llm names the model for a plain session; a brief takes its models from
    the orchestration block. Silently ignoring the flag is worse than saying so."""
    _enable_orchestration(wtx_repo, plan_model="fable", build_model="opus")
    make_worktree(wtx_repo, "feat/llm-note")
    monkeypatch.chdir(wtx_repo)
    capsys.readouterr()
    run(["go", "feat/llm-note", "--llm", "haiku", "--prompt", "Do a thing.", "--no-attach"])
    assert "plans on fable (--plan-model) and implements on opus" in capsys.readouterr().err


# -- the servers the agent cannot see -----------------------------------------


def test_every_file_wtx_generates_is_ignored(wtx_repo: Path, fake_bin: Path) -> None:
    """A generated file with no ignore line leaves the worktree permanently
    dirty, and `wtx land` then refuses to land it."""
    path = make_worktree(wtx_repo, "feat/clean")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)

    untracked = git_out(["status", "--porcelain", "--untracked-files=all"], path)
    assert untracked == "", f"setup left the worktree dirty:\n{untracked}"


def test_setup_tells_the_agent_its_ports_and_its_logs(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "feat/note")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)

    note = (path / ".claude" / "rules" / "wtx.md").read_text()
    assert f"http://127.0.0.1:{ctx.port('backend')}/" in note
    assert ".wt-logs/backend.log" in note


def test_wtx_curl_reaches_this_worktrees_port(wtx_repo: Path, fake_bin: Path, monkeypatch) -> None:
    """The agent never has to know the number, and cannot aim this anywhere
    but its own checkout."""
    path = make_worktree(wtx_repo, "feat/curl")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)
    monkeypatch.chdir(path)

    assert run(["curl", "backend", "/api/health", "-X", "POST"]) == 0
    called = calls_of(fake_bin, "curl")[-1]
    assert called == f"-X POST http://127.0.0.1:{ctx.port('backend')}/api/health"


@pytest.mark.parametrize(
    ("words", "curl_args", "url_path"),
    [
        (["backend", "-X", "POST", "/api/health"], "-X POST", "/api/health"),
        (["-X", "POST", "backend", "/api/health"], "-X POST", "/api/health"),
        (["/api/health"], "", "/api/health"),
        (["-o", "/tmp/out", "/items"], "-o /tmp/out", "/items"),
        (["backend"], "", "/"),
        (["-sS"], "-sS", "/"),
    ],
)
def test_wtx_curl_finds_the_path_wherever_it_is(
    wtx_repo: Path, fake_bin: Path, monkeypatch, words, curl_args, url_path
) -> None:
    """The curl flags used to be an argparse REMAINDER: a path after a flag
    went to curl as a second URL, and the request hit `/`. The family could not
    be left out either, `/api/health` was taken as its name."""
    path = make_worktree(wtx_repo, "feat/curl-order")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)
    monkeypatch.chdir(path)

    assert run(["curl", *words]) == 0
    url = f"http://127.0.0.1:{ctx.port('backend')}{url_path}"
    assert calls_of(fake_bin, "curl")[-1] == f"{curl_args} {url}".strip()


def test_wtx_open_takes_a_branch_without_a_family(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Same shape as wtx curl: the family may be left out."""
    path = make_worktree(wtx_repo, "feat/open")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)
    first = ctx.cfg.ports.families[0].name
    monkeypatch.chdir(wtx_repo)

    assert run(["open", "feat/open", "--print-only"]) == 0
    assert capsys.readouterr().out.strip() == f"http://localhost:{ctx.port(first)}/"


def test_wtx_curl_names_the_families_it_knows(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(wtx_repo, "feat/curl-bad")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.chdir(path)

    assert run(["curl", "nope", "/"]) == 1
    assert "backend" in capsys.readouterr().err


def test_wtx_curl_refuses_a_flag_that_moves_the_target(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """It runs outside the sandbox, so it must never reach another port."""
    path = make_worktree(wtx_repo, "feat/curl-pin")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.chdir(path)
    before = len(calls_of(fake_bin, "curl"))

    assert run(["curl", "backend", "--connect-to", "::other:5432"]) == 1
    assert "--connect-to" in capsys.readouterr().err
    assert len(calls_of(fake_bin, "curl")) == before


def test_both_agent_facing_documents_name_wtx_curl(wtx_repo: Path, fake_bin: Path) -> None:
    """It is the only way an agent reaches these servers, and nothing about it
    is guessable: not the command, not the port. Both files it reads say so."""
    path = make_worktree(wtx_repo, "feat/documented")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)

    note = (path / ".claude" / "rules" / "wtx.md").read_text()
    assert "wtx curl" in note
    assert "cannot see or" in note  # and why plain curl is not enough

    # The repo's own CLAUDE.md is a human's file: wtx prints this section for
    # someone to paste rather than writing it, so only its text is checked.
    answers = init_mod.scan(wtx_repo)
    assert "wtx curl" in init_mod.claude_section(answers)


# -- review -------------------------------------------------------------------

SIDECAR = {
    "version": 1,
    "summary": "Add a health endpoint.\n\nChecked: pytest, all pass.",
    "files": [
        {
            "path": "backend/health.py",
            "summary": "the route",
            "annotations": [{"newRange": [1, 2], "summary": "answers ok", "author": "claude"}],
        }
    ],
}


def _branch_with_a_change(repo: Path, branch: str) -> Path:
    path = make_worktree(repo, branch)
    (path / "backend" / "health.py").write_text("def health():\n    return 'ok'\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "health"], cwd=path, check=True)
    return path


def _fake(fake_bin: Path, name: str, body: str) -> None:
    from conftest import FAKE

    f = fake_bin / name
    f.write_text(FAKE.format(name=name, body=body))
    f.chmod(0o755)


def _claude_answers(fake_bin: Path, answer: str) -> None:
    """A claude that prints what `-p --output-format json` prints, and notes
    whether wtx told its hooks to stand down."""
    out = fake_bin.parent / "claude.out"
    out.write_text(json.dumps({"result": answer}))
    _fake(
        fake_bin, "claude", f'printf "%s" "$WTX_HEADLESS" > "$WTX_TEST_CALLS.headless"\ncat "{out}"'
    )


def test_review_asks_the_agent_once_and_opens_hunk(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    from wtx import review

    path = _branch_with_a_change(wtx_repo, "feat/rev")
    ctx = context.load(root=path)
    _claude_answers(fake_bin, f"Here you go:\n{json.dumps(SIDECAR)}")
    fake_sessions(ctx.session)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/rev"]) == 0
    sidecar = review.sidecar_file(ctx.session)
    assert json.loads(sidecar.read_text()) == SIDECAR
    assert review.status(ctx.session, git_out(["rev-parse", "HEAD"], path)) == "ok"
    assert len(calls_of(fake_bin, "claude")) == 1
    assert Path(os.environ["WTX_TEST_CALLS"] + ".headless").read_text() == "1"
    windows = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]
    assert len(windows) == 1
    assert f"-n review -c {ctx.root} " in windows[0]
    # The window runs this same wtx, which runs hunk and keeps the notes. With
    # this PATH: the tmux server's one may not find hunk.
    assert f" -e PATH={os.environ['PATH']} " in windows[0]
    assert windows[0].endswith(f"{sys.executable} -m wtx review feat/rev --hunk-window")

    # The branch did not move: the notes are still right, no new run.
    assert run(["review", "feat/rev"]) == 0
    assert len(calls_of(fake_bin, "claude")) == 1
    assert run(["review", "feat/rev", "--force"]) == 0
    assert len(calls_of(fake_bin, "claude")) == 2


def test_review_without_hunk_prints_the_notes_then_the_diff(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capfd
) -> None:
    from wtx import review

    _branch_with_a_change(wtx_repo, "feat/plain")
    _claude_answers(fake_bin, json.dumps(SIDECAR))
    monkeypatch.setattr(review, "which", lambda name: None)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/plain"]) == 0
    out, err = capfd.readouterr()
    assert "hunk is not installed" in err
    summary = out.index("Add a health endpoint.")
    assert (
        summary
        < out.index("Checked: pytest")
        < out.index("backend/health.py: the route")
        < out.index("+def health():")
    )


def test_an_answer_hunk_cannot_use_writes_nothing(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import review

    path = _branch_with_a_change(wtx_repo, "feat/bad-notes")
    _claude_answers(fake_bin, "I could not run git diff.")
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/bad-notes"]) == 1
    assert "no JSON" in capsys.readouterr().err
    assert not review.sidecar_file(context.load(root=path).session).exists()


def test_review_dry_run_asks_nothing(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    from wtx import review

    path = _branch_with_a_change(wtx_repo, "feat/dry")
    ctx = context.load(root=path)
    fake_sessions(ctx.session)
    monkeypatch.chdir(wtx_repo)

    assert run(["--dry-run", "review", "feat/dry"]) == 0
    assert "would run" in capsys.readouterr().out
    assert not calls_of(fake_bin, "claude")
    assert not review.sidecar_file(ctx.session).exists()
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]


def test_review_refuses_a_protected_branch_and_an_empty_one(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(wtx_repo, "feat/empty")
    commit(path)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "dev"]) == 1
    assert "dev is protected" in capsys.readouterr().err
    assert run(["review", "feat/empty"]) == 1
    assert "nothing to review" in capsys.readouterr().err
    assert not calls_of(fake_bin, "claude")


def test_review_notes_go_back_to_the_agent_pane(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """One bracketed paste then Enter. Typed with send-keys, the first newline
    would submit the message halfway."""

    make_worktree(wtx_repo, "feat/notes")
    path = git.worktree_path_for(wtx_repo, "feat/notes")
    fake_sessions(context.load(root=path).session)
    _hunk_has_notes(fake_bin)
    _keep_the_paste(fake_bin)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/notes", "--notes"]) == 0
    assert calls_of(fake_bin, "hunk") == [f"session comment list --repo {path} --type user --json"]
    tmux_calls = calls_of(fake_bin, "tmux")
    paste = next(i for i, c in enumerate(tmux_calls) if c.startswith("paste-buffer -p"))
    assert tmux_calls[paste].endswith("-t %0")
    assert tmux_calls[paste + 1] == "send-keys -t %0 C-m"
    text = Path(os.environ["WTX_TEST_CALLS"] + ".buffer").read_text()
    assert "- backend/a.py:4 rename this" in text
    assert "- frontend/b.ts why?" in text
    assert "sent 2 notes" in capsys.readouterr().err

    # Quitting hunk later must not send them a second time.
    assert run(["review", "feat/notes", "--notes"]) == 0
    assert len([c for c in calls_of(fake_bin, "tmux") if c.startswith("paste-buffer")]) == 1
    assert "already sent" in capsys.readouterr().err


COMMENTS = {
    "comments": [
        {"noteId": "1", "filePath": "backend/a.py", "newRange": [4, 4], "body": "rename this"},
        {"noteId": "2", "filePath": "frontend/b.ts", "body": "why?"},
    ]
}


def _hunk_has_notes(fake_bin: Path, diff: str = "") -> None:
    """A hunk whose live session holds COMMENTS. `diff` is what `hunk diff`
    does, the time the human spends reading."""
    out = fake_bin.parent / "hunk.out"
    out.write_text(json.dumps(COMMENTS))
    _fake(fake_bin, "hunk", f'case "$1" in diff) {diff or ":"};; *) cat "{out}";; esac')


def _hunk_is_closed(fake_bin: Path) -> None:
    _fake(fake_bin, "hunk", 'echo "No active Hunk sessions are registered" >&2; exit 1')


def _keep_the_paste(fake_bin: Path) -> None:
    """A tmux that keeps what is pasted. The review window is in front, as
    when hunk quits: list-panes sees that window only, -s sees them all."""
    from conftest import BODIES

    panes = """  list-panes) case " $* " in *" -s "*) printf '%s\\n' '%9 ' '%0 agent';;
    *) echo '%9 ';; esac;;
"""
    keep = '  load-buffer) cp "$4" "$WTX_TEST_CALLS.buffer";;\n' + panes + "  show-options)"
    body = BODIES["tmux"].replace("  list-panes) echo '%0 agent';;\n", "")
    assert body != BODIES["tmux"]
    _fake(fake_bin, "tmux", body.replace("  show-options)", keep))


def _saved_review(path: Path) -> str:
    from wtx import review

    session = context.load(root=path).session
    head = git_out(["rev-parse", "HEAD"], path)
    review.save(session, SIDECAR, head=head, rng="origin/dev...HEAD", agent="claude")
    return session


def test_quitting_hunk_sends_the_notes_it_had(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """hunk keeps the notes in memory only and quitting is how a review ends.
    The review window copies them while hunk runs and sends them after."""
    from wtx import review

    path = make_worktree(wtx_repo, "feat/quit")
    session = _saved_review(path)
    fake_sessions(session)
    _hunk_has_notes(fake_bin, diff="sleep 0.5")
    _keep_the_paste(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(path)
    before = signal.getsignal(signal.SIGINT)

    assert run(["review", "feat/quit", "--hunk-window"]) == 0
    hunk_calls = calls_of(fake_bin, "hunk")
    sidecar = review.sidecar_file(session)
    assert hunk_calls[0] == f"diff origin/dev...HEAD --agent-context {sidecar}"
    assert f"session comment list --repo {path} --type user --json" in hunk_calls
    text = Path(os.environ["WTX_TEST_CALLS"] + ".buffer").read_text()
    assert "- backend/a.py:4 rename this" in text and "- frontend/b.ts why?" in text
    assert "sent 2 notes" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGINT) is before

    # hunk is closed now. --notes reads the copy, and it was all sent already.
    _hunk_is_closed(fake_bin)
    assert run(["review", "feat/quit", "--notes"]) == 0
    assert "already sent" in capsys.readouterr().err
    assert len([c for c in calls_of(fake_bin, "tmux") if c.startswith("paste-buffer")]) == 1


def test_notes_hunk_drops_while_it_quits_still_go(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """hunk empties its notes while it shuts down, and the copy taken then
    lost the second real note. The copy only grows."""
    from wtx import review

    path = make_worktree(wtx_repo, "feat/drop")
    session = _saved_review(path)
    fake_sessions(session)
    out = fake_bin.parent / "hunk.out"
    empty = '{"comments": []}'
    _hunk_has_notes(fake_bin, diff=f"sleep 0.3; echo '{empty}' > {out}; sleep 0.3")
    _keep_the_paste(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(path)

    assert run(["review", "feat/drop", "--hunk-window"]) == 0
    text = Path(os.environ["WTX_TEST_CALLS"] + ".buffer").read_text()
    assert "- backend/a.py:4 rename this" in text and "- frontend/b.ts why?" in text


def test_closing_the_review_window_still_sends_the_notes(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Ctrl-b &, or a new wtx review replacing the window, is a SIGHUP. It
    ends the review like quitting hunk does, it must not lose the notes."""
    from wtx import review

    path = make_worktree(wtx_repo, "feat/hangup")
    session = _saved_review(path)
    fake_sessions(session)
    # hunk reads for a while, then the window closes: SIGHUP to wtx.
    _hunk_has_notes(fake_bin, diff='sleep 0.4; kill -HUP "$PPID"; exec sleep 3')
    _keep_the_paste(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(path)
    before = signal.getsignal(signal.SIGHUP)

    assert run(["review", "feat/hangup", "--hunk-window"]) == 0
    text = Path(os.environ["WTX_TEST_CALLS"] + ".buffer").read_text()
    assert "- backend/a.py:4 rename this" in text
    assert signal.getsignal(signal.SIGHUP) is before


def test_notes_with_no_agent_pane_are_kept_for_later(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import review

    path = make_worktree(wtx_repo, "feat/no-pane")
    session = _saved_review(path)
    _hunk_has_notes(fake_bin, diff="sleep 0.3")
    _keep_the_paste(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(path)

    assert run(["review", "feat/no-pane", "--hunk-window"]) == 1
    assert "the notes are kept" in capsys.readouterr().err.lower()
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("paste-buffer")]

    # The agent is back, hunk is long closed: the copy still goes.
    fake_sessions(session)
    _hunk_is_closed(fake_bin)
    assert run(["review", "feat/no-pane", "--notes"]) == 0
    assert "sent 2 notes" in capsys.readouterr().err


def test_notes_with_hunk_closed_and_nothing_kept_say_so(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    make_worktree(wtx_repo, "feat/closed")
    _hunk_is_closed(fake_bin)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/closed", "--notes"]) == 1
    assert "hunk is not open on" in capsys.readouterr().err


def test_review_with_the_session_down_runs_hunk_here(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    from wtx import review

    _branch_with_a_change(wtx_repo, "feat/down")
    _claude_answers(fake_bin, json.dumps(SIDECAR))
    _hunk_has_notes(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(wtx_repo)

    assert run(["review", "feat/down"]) == 0
    assert calls_of(fake_bin, "hunk")[0].startswith("diff origin/dev...HEAD --agent-context ")
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]


def test_prefix_r_opens_the_review_window_from_any_pane(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The tmux server runs prefix+r with its output nowhere. It only opens
    the window, the window asks the agent where the human can see it."""
    from wtx import tmux

    path = _branch_with_a_change(wtx_repo, "feat/key")
    session = context.load(root=path).session
    fake_sessions(session)
    _claude_answers(fake_bin, json.dumps(SIDECAR))
    monkeypatch.chdir(wtx_repo.parent)
    monkeypatch.setenv("TMUX", "/tmp/fake-tmux,1,0")  # a run-shell job has it

    tmux.server_options()
    binding = [c for c in calls_of(fake_bin, "tmux") if c.startswith("bind-key r ")]
    assert binding == [
        "bind-key r run-shell -b wtx review --path '#{pane_current_path}' --from-tmux"
    ]

    assert run(["review", "--path", str(path / "backend"), "--from-tmux"]) == 0
    windows = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]
    assert len(windows) == 1
    assert windows[0].endswith(f"{sys.executable} -m wtx review feat/key --hunk-window")
    assert not calls_of(fake_bin, "claude")
    # new-window already shows it to the client that pressed the key.
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("switch-client")]


def test_prefix_r_says_what_is_wrong_on_the_status_line(wtx_repo: Path, fake_bin: Path) -> None:
    path = make_worktree(wtx_repo, "feat/nokey")

    assert run(["review", "--path", str(wtx_repo), "--from-tmux"]) == 1
    assert run(["review", "--path", str(path), "--from-tmux"]) == 1
    shown = [c for c in calls_of(fake_bin, "tmux") if c.startswith("display-message")]
    assert "dev is protected" in shown[0]
    assert "no tmux session" in shown[1] and "wtx go feat/nokey" in shown[1]
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]


def test_the_review_window_asks_the_agent_when_the_review_is_old(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    from wtx import review

    path = _branch_with_a_change(wtx_repo, "feat/win")
    session = context.load(root=path).session
    review.save(session, SIDECAR, head="an-old-commit", rng="origin/dev...HEAD", agent="claude")
    _claude_answers(fake_bin, json.dumps(SIDECAR))
    _hunk_has_notes(fake_bin)
    monkeypatch.setattr(review, "POLL_SECONDS", 0.05)
    monkeypatch.chdir(path)

    assert run(["review", "feat/win", "--hunk-window"]) == 0
    assert len(calls_of(fake_bin, "claude")) == 1
    assert calls_of(fake_bin, "hunk")[0].startswith("diff origin/dev...HEAD --agent-context ")
    assert review.status(session, git_out(["rev-parse", "HEAD"], path)) == "ok"

    # Now it matches the branch: hunk again, no new question.
    assert run(["review", "feat/win", "--hunk-window"]) == 0
    assert len(calls_of(fake_bin, "claude")) == 1


def test_the_review_window_shows_why_it_has_nothing(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(wtx_repo, "feat/same")
    monkeypatch.chdir(path)

    assert run(["review", "feat/same", "--hunk-window"]) == 1
    assert "nothing to review" in capsys.readouterr().err
    assert not calls_of(fake_bin, "claude")
    assert not calls_of(fake_bin, "hunk")


def test_hunk_is_found_where_its_installer_puts_it(fake_bin: Path) -> None:
    """prefix+r runs wtx with the tmux server's PATH, from before hunk was
    installed maybe."""
    from wtx import review

    (fake_bin / "hunk").unlink()
    assert review.hunk_binary() is None
    installed = Path.home() / ".hunk" / "bin" / "hunk"
    installed.parent.mkdir(parents=True)
    installed.write_text("#!/bin/sh\n")
    assert review.hunk_binary() is None  # not executable yet
    installed.chmod(0o755)
    assert review.hunk_binary() == str(installed)


def test_land_warns_about_a_missing_or_stale_review(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """Warn only (issue #14): the review helps the human, it does not gate."""
    from wtx import review

    monkeypatch.chdir(wtx_repo)
    path = make_worktree(wtx_repo, "feat/unread")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    commit(path)
    assert run(["land", "feat/unread", "--local", "--skip-checks"]) == 0
    assert "no review for feat/unread" in capsys.readouterr().err

    path = make_worktree(wtx_repo, "feat/old-review")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    session = context.load(root=path).session
    review.save(session, SIDECAR, head=git_out(["rev-parse", "HEAD"], path), rng="r", agent="c")
    commit(path)
    assert run(["land", "feat/old-review", "--local", "--skip-checks"]) == 0
    assert "older than its last commit" in capsys.readouterr().err


def test_status_shows_the_review(wtx_repo: Path, fake_bin: Path, monkeypatch, capsys) -> None:
    from wtx import review

    path = _branch_with_a_change(wtx_repo, "feat/shown")
    monkeypatch.chdir(wtx_repo)
    assert run(["status", "--json"]) == 0
    rows = {r["branch"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["dev"]["review"] == ""
    assert rows["feat/shown"]["review"] == "none"

    session = context.load(root=path).session
    review.save(session, SIDECAR, head=git_out(["rev-parse", "HEAD"], path), rng="r", agent="c")
    assert run(["status", "feat/shown"]) == 0
    assert "review: up to date" in capsys.readouterr().out


def test_teardown_drops_the_review(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import review, teardown

    path = make_worktree(wtx_repo, "feat/reviewed")
    ctx = context.load(root=path)
    review.save(ctx.session, SIDECAR, head="h", rng="r", agent="claude")
    teardown.run_teardown(ctx)
    assert not review.sidecar_file(ctx.session).exists()
    assert not review.meta_file(ctx.session).exists()


# -- auto-land ------------------------------------------------------------------


def _clash(repo: Path, branch: str, *, conversation: str = "conv-1") -> tuple[Path, str]:
    """A branch that does not merge into dev, with a session and an agent."""
    from wtx import notify

    path = make_worktree(repo, branch, "dev")
    commit_file(path, "same.txt", "branch\n")
    commit_file(repo, "same.txt", "base\n")
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    session = context.load(root=path).session
    if conversation:
        notify.remember_conversation(session, conversation)
    return path, session


def _sent(fake_bin: Path) -> list[str]:
    """The tasks sent to the agent. Setup sends keys to its panes too."""
    return [c for c in calls_of(fake_bin, "tmux") if c.startswith("send-keys") and " -r " in c]


def test_auto_land_hands_a_conflict_to_the_agent(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The agent of the branch gets the conflict, on its own conversation."""
    from wtx import autoland

    path, session = _clash(local_repo, "feat/clash")
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/clash", "--auto", "--skip-checks"]) == 0
    assert_nothing_landed(local_repo, "feat/clash", before)
    sent = _sent(fake_bin)
    assert len(sent) == 1
    assert "claude -r conv-1" in sent[0]
    assert "git merge dev" in sent[0]
    assert "Do not run wtx land" in sent[0]

    record = autoland.read(session)
    assert record["tries"] == 1
    assert record["skip_checks"] is True
    assert record["head"] == git_out(["rev-parse", "HEAD"], path)
    assert "the agent is on it" in capsys.readouterr().err.lower()


def test_auto_land_hands_uncommitted_work_to_the_agent(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(local_repo, "feat/dirty", "dev")
    commit(path)
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    from wtx import notify

    notify.remember_conversation(context.load(root=path).session, "conv-2")
    (path / "notes.txt").write_text("not committed\n")
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/dirty", "--auto"]) == 0
    sent = _sent(fake_bin)
    assert len(sent) == 1 and "Commit the work on feat/dirty" in sent[0]


def test_auto_land_lands_once_the_agent_fixed_it(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """The whole loop: conflict, the agent merges and commits, the try after
    the stop lands."""
    from wtx import autoland

    path, session = _clash(local_repo, "feat/fixed")
    monkeypatch.chdir(local_repo)
    assert run(["land", "feat/fixed", "--auto", "--skip-checks"]) == 0

    # What the agent does with its task.
    subprocess.run(["git", "merge", "dev"], cwd=path, capture_output=True)
    (path / "same.txt").write_text("both\n")
    subprocess.run(["git", "commit", "-qam", "merge dev"], cwd=path, check=True)

    assert run(["land", "feat/fixed", "--auto", "--resume"]) == 0
    assert (local_repo / "same.txt").read_text() == "both\n"
    assert git.worktree_path_for(local_repo, "feat/fixed") is None
    assert not autoland.record_file(session).exists()


def test_auto_land_in_the_window_ends_on_the_recap(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The try that lands waits for Enter like any land in the window."""
    path, session = _clash(local_repo, "feat/auto")
    keys: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": keys.append(prompt) or "q")
    monkeypatch.chdir(local_repo)
    assert run(["land", "feat/auto", "--auto", "--skip-checks", "--window"]) == 0
    assert keys == [], "a try handed to the agent does not wait"

    subprocess.run(["git", "merge", "dev"], cwd=path, capture_output=True)
    (path / "same.txt").write_text("both\n")
    subprocess.run(["git", "commit", "-qam", "merge dev"], cwd=path, check=True)

    assert run(["land", "feat/auto", "--auto", "--resume", "--window"]) == 0
    assert "✓ landed feat/auto into dev" in capsys.readouterr().out
    assert len(keys) == 1
    assert git.worktree_path_for(local_repo, "feat/auto") is not None, "q keeps it"


def test_auto_land_gives_up_when_the_agent_changed_nothing(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """The agent said it could not, or did nothing: no loop, the human takes over."""
    from wtx import autoland

    _, session = _clash(local_repo, "feat/stuck")
    monkeypatch.chdir(local_repo)
    assert run(["land", "feat/stuck", "--auto", "--skip-checks"]) == 0
    capsys.readouterr()

    assert run(["land", "feat/stuck", "--auto", "--resume"]) == 1
    assert "changed nothing" in capsys.readouterr().err
    assert len(_sent(fake_bin)) == 1, "the agent got no second task"
    assert not autoland.record_file(session).exists()
    banner = calls_of(fake_bin, "notify-send")
    assert len(banner) == 1 and "wtx auto-land" in banner[0]


def test_auto_land_gives_up_after_its_tries(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import autoland

    _, session = _clash(local_repo, "feat/again")
    autoland.write(
        session,
        {
            "branch": "feat/again",
            "main": str(local_repo),
            "skip_checks": True,
            "tries": autoland.MAX_TRIES,
            "head": "an older head",
        },
    )
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/again", "--auto", "--resume"]) == 1
    assert "3 tries used" in capsys.readouterr().err
    assert not _sent(fake_bin)
    assert not autoland.record_file(session).exists()


def test_auto_land_stops_on_what_the_agent_cannot_fix(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """A dirty main checkout is the human's, not the agent's."""
    from wtx import autoland

    path = make_worktree(local_repo, "feat/main-dirty", "dev")
    commit(path)
    setup_mod.run_setup(context.load(root=path), start_tmux=True)
    session = context.load(root=path).session
    autoland.write(session, {"branch": "feat/main-dirty", "main": str(local_repo), "tries": 1})
    (local_repo / "wtx.toml").write_text((local_repo / "wtx.toml").read_text() + "\n")
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/main-dirty", "--auto", "--resume"]) == 1
    assert "main checkout" in capsys.readouterr().err
    assert not _sent(fake_bin)
    assert not autoland.record_file(session).exists()


def test_auto_land_with_no_conversation_gives_up(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import autoland

    _, session = _clash(local_repo, "feat/fresh", conversation="")
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/fresh", "--auto", "--skip-checks"]) == 1
    assert "no conversation" in capsys.readouterr().err
    assert not _sent(fake_bin)
    assert not autoland.record_file(session).exists()


def test_a_working_agent_only_arms_the_auto_land(
    local_repo: Path, fake_bin: Path, monkeypatch, quiet_notify, capsys
) -> None:
    """A rebase under an agent at work breaks its work. The land waits for
    its stop, and the stop opens the land window again."""
    from wtx import autoland, notify

    path, session = _clash(local_repo, "feat/busy")
    quiet_notify(session)
    notify.handle("running", cwd=path)
    before = git_out(["rev-parse", "dev"], local_repo)
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/busy", "--auto", "--skip-checks"]) == 0
    assert "waits for the agent to stop" in capsys.readouterr().err
    assert_nothing_landed(local_repo, "feat/busy", before)
    assert not _sent(fake_bin)
    assert autoland.read(session)["tries"] == 0

    assert _stop(path, capsys) == ""
    window = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-window")]
    assert len(window) == 1
    assert "land feat/busy --window --auto --resume" in window[0]
    assert notify.read_state(session) == {}, "the session does not wait on the human"
    assert not notify.is_busy(session)


def test_stop_auto_turns_a_waiting_auto_land_off(
    local_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    from wtx import autoland

    _, session = _clash(local_repo, "feat/off")
    autoland.write(session, {"branch": "feat/off", "main": str(local_repo)})
    monkeypatch.chdir(local_repo)

    assert run(["land", "feat/off", "--stop-auto"]) == 0
    assert not autoland.record_file(session).exists()
    # The window the stop opened before that finds nothing to do.
    assert run(["land", "feat/off", "--auto", "--resume"]) == 0
    assert "is off" in capsys.readouterr().err
    assert git.worktree_path_for(local_repo, "feat/off") is not None


def test_the_busy_mark_follows_the_turns_of_the_agent(
    wtx_repo: Path, fake_bin: Path, quiet_notify, monkeypatch
) -> None:
    """auto-land waits on it, so a stale mark would make it wait for ever."""
    from wtx import notify

    path = make_worktree(wtx_repo, "feat/turns")
    session = context.load(root=path).session
    quiet_notify(session)

    notify.handle("running", cwd=path)
    assert notify.is_busy(session)
    # A compaction starts a session in the middle of the turn.
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: {"source": "compact"})
    notify.handle("start", cwd=path)
    assert notify.is_busy(session)
    # A turn cut short with Esc fires no stop, only the idle prompt later.
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: {})
    notify.handle("idle", cwd=path)
    assert not notify.is_busy(session)

    notify.handle("running", cwd=path)
    notify.handle("start", cwd=path)
    assert not notify.is_busy(session), "a new session is not in a turn"


# -- keeping the plans ----------------------------------------------------------


def test_every_accepted_plan_is_kept_in_the_worktree(wtx_repo: Path, fake_bin: Path) -> None:
    """Saving the plan is not the handoff: it happens with orchestration off.

    A revision or stage 2 is appended, never written over the first plan. The
    hook can fire twice for one acceptance, and that adds nothing. And the file
    is ignored, or the first plan makes the worktree dirty and land refuses it.
    """
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/plans")
    assert _accept(path, "1. the first plan\n") == ""
    assert _accept(path, "1. the revised plan\n") == ""
    assert _accept(path, "1. the revised plan\n") == ""

    text = (path / orchestrate.PLAN_FILE).read_text()
    assert text.count(orchestrate.PLAN_MARK) == 2
    assert text.count("# Plan, ") == 2
    assert text.index("the first plan") < text.index("the revised plan")
    assert git.is_clean(path)


def test_the_plan_header_names_the_model_that_wrote_the_plan(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path
) -> None:
    """Not the configured one: a /model switch or a revision after the handoff
    runs on another model. Without a transcript, the configured one."""
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/which-model")
    transcript = tmp_path / "conv.jsonl"
    lines = [
        {"type": "assistant", "message": {"model": "claude-old-1"}},
        {"type": "user", "message": {"content": "use another model"}},
        {"type": "assistant", "message": {"model": "claude-test-9"}},
        {"type": "assistant", "message": {"model": "<synthetic>"}},
        {"type": "user", "message": {"content": "assistant"}},
    ]
    transcript.write_text("".join(json.dumps(x) + "\n" for x in lines) + "{not json\n")
    _accept(path, "1. the first plan\n", transcript_path=str(transcript))
    _accept(path, "1. the second plan\n")

    heads = [
        line
        for line in (path / orchestrate.PLAN_FILE).read_text().splitlines()
        if line.startswith("# Plan, ")
    ]
    assert heads[0].endswith(", claude-test-9")
    assert len(heads) == 2 and "claude-test-9" not in heads[1]


def test_a_plan_md_that_git_does_not_ignore_is_left_alone(wtx_repo: Path, fake_bin: Path) -> None:
    """A tracked PLAN.md is the repo's own file: land would publish its text."""
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/own-plan")
    (path / ".gitignore").write_text("")
    commit_file(path, orchestrate.PLAN_FILE, "our roadmap\n")
    assert _accept(path, "1. a plan\n") == ""
    assert (path / orchestrate.PLAN_FILE).read_text() == "our roadmap\n"


def test_a_marker_quoted_in_a_sentence_does_not_cut_the_text(tmp_path: Path) -> None:
    """wtx dogfoods itself: its briefs and plans talk about these markers."""
    from wtx import land as land_mod
    from wtx import orchestrate

    (tmp_path / "PROMPT.sent.md").write_text(
        f"Split on `{orchestrate.INSTRUCTION_MARK}` lines.\nKeep this.\n"
        + orchestrate.PLAN_INSTRUCTION
    )
    (tmp_path / orchestrate.PLAN_FILE).write_text(
        f"{orchestrate.PLAN_MARK}\n# Plan, 2026-11-11 10:00, m\n\n"
        f"1. split on\n{orchestrate.PLAN_MARK}\nlines\n2. the end\n</details>\n```sh\n\n"
    )
    text = "\n\n".join(land_mod._comment_texts(land_mod._plans_parts(tmp_path)))
    assert text.count("<details>") == 2
    assert "Keep this." in text and "2. the end" in text
    assert "Added by wtx" not in text
    # A </details> or an open fence in a plan must not break the blocks.
    assert text.count("</details>") == 2
    assert text.count("```") % 2 == 0


_PLANS_GH = """#!{python}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["WTX_TEST_CALLS"], "a") as fh:
    fh.write("gh\\t" + " ".join(args) + "\\n")
state = Path({state!r})
key = "-".join(args[0:3:2]).replace("/", "-")
if args[1:2] == ["comment"]:
    body = Path(args[args.index("--body-file") + 1]).read_text()
    (state / f"{{key}}.md").write_text(body)
    with (state / f"{{key}}.all").open("a") as fh:
        fh.write(json.dumps(body) + "\\n")
elif args[1:2] == ["merge"]:
    (state / "merged").touch()
elif "--json" in args:
    field = args[args.index("--json") + 1]
    if field == "comments":
        posted = state / f"{{key}}.all"
        bodies = [json.loads(b) for b in posted.read_text().splitlines()] if posted.exists() else []
        print(json.dumps({{"comments": [{{"body": b}} for b in bodies]}}))
    elif field == "closingIssuesReferences":
        closing = json.loads((state / "closing.json").read_text())
        print(json.dumps({{"closingIssuesReferences": [{{"number": n}} for n in closing]}}))
    else:
        merged = (state / "merged").exists()
        print(json.dumps({{"state": "MERGED" if merged else "OPEN", "url": "http://x/1"}}))
"""


def _plans_gh(fake_bin: Path, closing: tuple[int, ...] = ()) -> Path:
    """A gh that keeps what it is told: comments posted, a PR merged, the issues
    the PR closes. Returns the folder it keeps them in."""
    state = fake_bin.parent / "gh-state"
    state.mkdir(exist_ok=True)
    (state / "closing.json").write_text(json.dumps(list(closing)))
    gh = fake_bin / "gh"
    gh.write_text(_PLANS_GH.format(python=sys.executable, state=str(state)))
    gh.chmod(0o755)
    return state


def _brief_and_plans(path: Path) -> None:
    from wtx import orchestrate

    (path / "PROMPT.sent.md").write_text("Keep the plans.\n" + orchestrate.PLAN_INSTRUCTION)
    _accept(path, "1. first plan\n\nwtx-effort: low\n")
    _accept(path, "1. second plan\n\nwtx-effort: high\n")


def _set_plans(repo: Path, value: str) -> None:
    cfg = repo / "wtx.toml"
    cfg.write_text(cfg.read_text().replace("[repo]\n", f'[repo]\nplans = "{value}"\n', 1))
    subprocess.run(["git", "commit", "-qam", f"plans {value}"], cwd=repo, check=True)


def test_land_posts_the_brief_and_the_plans_once(
    wtx_repo: Path, fake_bin: Path, monkeypatch, tmp_path
) -> None:
    """Before the merge, while the worktree still holds the files. A re-run of
    land finds its own comment and posts no second copy."""
    from wtx import land as land_mod
    from wtx import orchestrate

    path = make_worktree(wtx_repo, "feat/kept")
    commit(path, "work")
    _brief_and_plans(path)
    saved = tmp_path / "saved"
    saved.mkdir()
    for name in ("PROMPT.sent.md", "PLAN.md"):
        shutil.copy(path / name, saved / name)
    state = _plans_gh(fake_bin)

    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/kept"]) == 0
    # The worktree is gone now: run the post again on a copy of its files.
    ctx = context.load(root=wtx_repo)
    land_mod._post_plans(ctx, "feat/kept", saved)

    gh = calls_of(fake_bin, "gh")
    comments = [i for i, c in enumerate(gh) if c.startswith("pr comment feat/kept")]
    merges = [i for i, c in enumerate(gh) if c.startswith("pr merge")]
    assert len(comments) == 1
    assert comments[0] < merges[0], "the comment must come before the merge"
    assert not any(c.startswith("pr edit") or c.startswith("issue") for c in gh)

    body = (state / "pr-feat-kept.md").read_text()
    assert body.startswith("<!-- wtx-plans feat/kept ")
    assert body.count("<details>") == 3
    assert "Keep the plans." in body
    assert "first plan" in body and "second plan" in body
    assert "Added by wtx" not in body

    # A plan accepted after that comment (a failed land, a fix) is posted.
    with (saved / "PLAN.md").open("a") as fh:
        fh.write(f"{orchestrate.PLAN_MARK}\n# Plan, 2026-11-11 10:00, m\n\n1. the fix\n\n")
    land_mod._post_plans(ctx, "feat/kept", saved)
    gh = calls_of(fake_bin, "gh")
    assert len([c for c in gh if c.startswith("pr comment feat/kept")]) == 2
    assert "the fix" in (state / "pr-feat-kept.md").read_text()


def test_plans_over_the_github_limit_go_in_several_comments(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path
) -> None:
    """GitHub refuses a comment over 65,536 characters. A land that fails
    halfway posts only the missing parts on the next run."""
    from wtx import land as land_mod
    from wtx import orchestrate

    long = "".join(f"{i}. a step of the long plan, with some words\n" for i in range(3000))
    (tmp_path / "PROMPT.sent.md").write_text("Keep the plans.\n")
    (tmp_path / orchestrate.PLAN_FILE).write_text(
        f"{orchestrate.PLAN_MARK}\n# Plan, 2026-11-11 10:00, m\n\n{long}\n"
    )
    state = _plans_gh(fake_bin)
    ctx = context.load(root=wtx_repo)
    land_mod._post_plans(ctx, "feat/long", tmp_path)
    land_mod._post_plans(ctx, "feat/long", tmp_path)

    bodies = [json.loads(b) for b in (state / "pr-feat-long.all").read_text().splitlines()]
    assert len(bodies) >= 3
    assert all(len(b) < 65_536 for b in bodies)
    assert bodies[0].startswith("<!-- wtx-plans feat/long ")
    joined = "".join(bodies)
    assert "0. a step" in joined and "2999. a step" in joined
    assert "part 1 of" in joined


def test_a_pr_merged_by_hand_still_gets_the_plans(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/by-hand")
    commit(path, "work")
    _brief_and_plans(path)
    state = _plans_gh(fake_bin)
    (state / "merged").touch()
    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/by-hand"]) == 0
    assert any(c.startswith("pr comment feat/by-hand") for c in calls_of(fake_bin, "gh"))


def test_land_posts_no_comment_without_a_brief_or_a_plan(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    path = make_worktree(wtx_repo, "feat/bare")
    commit(path, "work")
    _plans_gh(fake_bin)
    monkeypatch.chdir(wtx_repo)
    assert run(["land", "feat/bare"]) == 0
    gh = calls_of(fake_bin, "gh")
    assert not any("comment" in c for c in gh)


def test_plans_off_posts_nothing(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import land as land_mod
    from wtx import orchestrate

    _set_plans(wtx_repo, "off")
    path = make_worktree(wtx_repo, "feat/quiet")
    _brief_and_plans(path)
    assert (path / orchestrate.PLAN_FILE).is_file(), "off still keeps PLAN.md"
    _plans_gh(fake_bin)
    land_mod._post_plans(context.load(root=wtx_repo), "feat/quiet", path)
    assert calls_of(fake_bin, "gh") == []


def test_plans_issue_comments_on_the_issue_the_pr_closes(wtx_repo: Path, fake_bin: Path) -> None:
    """And on the PR when it closes none, rather than nowhere."""
    from wtx import land as land_mod

    _set_plans(wtx_repo, "issue")
    path = make_worktree(wtx_repo, "feat/issue")
    _brief_and_plans(path)
    ctx = context.load(root=wtx_repo)

    state = _plans_gh(fake_bin, closing=(7,))
    land_mod._post_plans(ctx, "feat/issue", path)
    land_mod._post_plans(ctx, "feat/issue", path)
    gh = calls_of(fake_bin, "gh")
    assert [c for c in gh if " comment " in f" {c} "] == [
        c for c in gh if c.startswith("issue comment 7 ")
    ]
    assert len([c for c in gh if c.startswith("issue comment 7 ")]) == 1
    assert "first plan" in (state / "issue-7.md").read_text()

    (state / "closing.json").write_text("[]")
    land_mod._post_plans(ctx, "feat/issue", path)
    assert any(c.startswith("pr comment feat/issue ") for c in calls_of(fake_bin, "gh"))


def test_plans_docs_commits_one_file_on_the_branch(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """docs works on every road, the merge road too: it is only a commit. The
    same text again adds no commit."""
    from wtx import land as land_mod

    _set_plans(local_repo, "docs")
    path = make_worktree(local_repo, "feat/doc", "dev")
    commit_file(path, "feature.txt", "x\n")
    _brief_and_plans(path)

    ctx = context.load(root=local_repo)
    before = git_out(["rev-list", "--count", "HEAD"], path)
    land_mod._commit_plans(ctx, "feat/doc", path)
    land_mod._commit_plans(ctx, "feat/doc", path)
    assert int(git_out(["rev-list", "--count", "HEAD"], path)) == int(before) + 1

    monkeypatch.chdir(local_repo)
    assert run(["land", "feat/doc"]) == 0
    doc = git_out(["show", "dev:docs/plans/feat-doc.md"], local_repo)
    assert doc.startswith("# Brief")
    assert "Keep the plans." in doc and "first plan" in doc and "second plan" in doc
    assert "Added by wtx" not in doc
    assert_stayed_local(fake_bin)


def test_plans_docs_writes_nothing_in_a_dry_run_and_undoes_a_failed_commit(
    local_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    """A file left behind makes the worktree dirty, and the next land stops."""
    from wtx import land as land_mod
    from wtx import proc

    _set_plans(local_repo, "docs")
    path = make_worktree(local_repo, "feat/undo", "dev")
    _brief_and_plans(path)
    ctx = context.load(root=local_repo)
    head = git_out(["rev-parse", "HEAD"], path)

    monkeypatch.setattr(proc, "DRY_RUN", True)
    land_mod._commit_plans(ctx, "feat/undo", path)
    monkeypatch.setattr(proc, "DRY_RUN", False)
    assert git.is_clean(path)

    hook = Path(git_out(["rev-parse", "--git-common-dir"], path)) / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(land_mod.LandError):
        land_mod._commit_plans(ctx, "feat/undo", path)
    assert git.is_clean(path)
    assert git_out(["rev-parse", "HEAD"], path) == head


def test_dashboard_from_a_plain_terminal_runs_in_its_own_session(fake_bin: Path) -> None:
    """The dashboard jumps with switch-client. From a plain terminal tmux would
    move another attached terminal, so wtx makes this one a client first."""
    from wtx import tmux

    assert run(["dashboard"]) == 0
    assert calls_of(fake_bin, "workmux") == []
    opened = [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-session")]
    assert opened == [
        f"new-session -A -s {tmux.DASHBOARD_SESSION} -c {Path.home()} workmux dashboard"
    ]


def test_dashboard_inside_tmux_runs_in_place(fake_bin: Path, monkeypatch) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    assert run(["dashboard"]) == 0
    assert calls_of(fake_bin, "workmux") == ["dashboard"]
    assert not [c for c in calls_of(fake_bin, "tmux") if c.startswith("new-session")]


# -- wtx recent --------------------------------------------------------------


def talk(cwd: Path, when: str) -> Path:
    """A Claude Code conversation in cwd, with its last message at `when`.

    The last line is not a message: Claude Code writes those too.
    """
    folder = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "mode", "mode": "normal"},
        {"type": "user", "cwd": str(cwd), "timestamp": "2026-01-01T00:00:00.000Z"},
        {"type": "assistant", "cwd": str(cwd), "timestamp": when},
        {"type": "last-prompt", "timestamp": "2026-12-31T00:00:00.000Z"},
    ]
    path = folder / "a.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


@pytest.fixture
def two_checkouts(wtx_repo: Path, fake_bin: Path, monkeypatch) -> tuple[Path, Path]:
    """The main checkout, used last, and a worktree used the day before."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    tree = make_worktree(wtx_repo, "feat/x")
    (tree / ".env.worktree").write_text("WT_BRANCH=feat/x\n")
    talk(wtx_repo, "2026-12-15T10:00:00.000Z")
    talk(tree, "2026-12-14T10:00:00.000Z")
    return wtx_repo, tree


def recent_rows(capsys, *args: str) -> list[dict]:
    capsys.readouterr()
    assert run(["recent", *args, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def answer(monkeypatch, text: str) -> None:
    """A terminal, and somebody who types `text` at the question."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _="": text)


def test_recent_works_from_any_folder(two_checkouts, tmp_path: Path, monkeypatch, capsys) -> None:
    main_dir, tree = two_checkouts
    monkeypatch.chdir(tmp_path)
    assert [(r["path"], r["branch"], r["main"]) for r in recent_rows(capsys)] == [
        (str(main_dir), "dev", True),
        (str(tree), "feat/x", False),
    ]
    assert [r["branch"] for r in recent_rows(capsys, "1")] == ["dev"]


def test_recent_sorts_on_the_last_message_not_on_the_file_date(two_checkouts, capsys) -> None:
    """Claude Code writes to the file with no new message, see docs/traps.md."""
    _, tree = two_checkouts
    os.utime(talk(tree, "2026-12-14T10:00:00.000Z"), (2_000_000_000, 2_000_000_000))
    assert [r["branch"] for r in recent_rows(capsys)] == ["dev", "feat/x"]


def test_recent_reads_past_a_huge_last_message(two_checkouts, monkeypatch, capsys) -> None:
    from wtx.agents import claude

    monkeypatch.setattr(claude, "TAIL", 20)
    assert [r["branch"] for r in recent_rows(capsys)] == ["dev", "feat/x"]


def test_recent_leaves_out_what_wtx_cannot_reopen(
    two_checkouts, sibling: Path, tmp_path: Path, capsys
) -> None:
    main_dir, _ = two_checkouts
    before = recent_rows(capsys)
    when = "2026-12-16T10:00:00.000Z"
    talk(sibling, when)  # no wtx.toml
    talk(tmp_path / "gone", when)
    talk(make_worktree(main_dir, "agent-1"), when)  # not set up by wtx
    # Removed worktree, folder still there: git answers with the main checkout.
    left = main_dir / ".claude" / "worktrees" / "left"
    left.mkdir()
    talk(left, when)
    assert recent_rows(capsys) == before


def test_recent_survives_a_broken_repo(two_checkouts, capsys) -> None:
    main_dir, _ = two_checkouts
    (main_dir / "wtx.toml").write_text("[repo\n")
    assert recent_rows(capsys) == []


def test_recent_reads_opencode_too(two_checkouts, capsys) -> None:
    import sqlite3

    _, tree = two_checkouts
    db = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session (directory TEXT, time_updated INTEGER)")
    con.execute("INSERT INTO session VALUES (?, ?)", (str(tree), 1_900_000_000_000))
    con.commit()
    con.close()
    first = recent_rows(capsys)[0]
    assert (first["branch"], first["last_used"]) == ("feat/x", 1_900_000_000)


def test_recent_attaches_to_the_one_you_pick(
    two_checkouts, fake_bin: Path, monkeypatch, capsys
) -> None:
    session = recent_rows(capsys)[1]["session"]
    answer(monkeypatch, "2")
    assert run(["recent"]) == 0
    assert len([c for c in calls_of(fake_bin, "workmux") if c.startswith("open")]) == 1
    assert f"attach-session -t ={session}" in calls_of(fake_bin, "tmux")


def test_recent_opens_several_then_the_dashboard(
    two_checkouts, fake_bin: Path, monkeypatch
) -> None:
    answer(monkeypatch, "1, 2")
    assert run(["recent"]) == 0
    assert len([c for c in calls_of(fake_bin, "workmux") if c.startswith("open")]) == 2
    tmux_calls = calls_of(fake_bin, "tmux")
    assert not [c for c in tmux_calls if c.startswith("attach-session")]
    assert tmux_calls[-1].endswith("workmux dashboard")


@pytest.mark.parametrize(("text", "code"), [("", 0), ("3", 1), ("x", 1), ("0", 1)])
def test_recent_opens_nothing_without_a_good_number(
    two_checkouts, fake_bin: Path, monkeypatch, text: str, code: int
) -> None:
    answer(monkeypatch, text)
    assert run(["recent"]) == code
    assert not [c for c in calls_of(fake_bin, "workmux") if c.startswith("open")]


# -- servers on demand ----------------------------------------------------------


def _backend_on_demand(repo: Path) -> None:
    """Mark the backend pane on_demand in the main checkout's wtx.toml only.

    Not committed: a worktree's own copy then still says nothing, and wtx
    must read the main checkout's."""
    toml = repo / "wtx.toml"
    text = toml.read_text()
    assert text.count('cmd = "make run"') == 1
    toml.write_text(text.replace('cmd = "make run"', 'cmd = "make run"\non_demand = true'))
    assert [p.name for p in config_mod.load(toml).panes.on_demand] == ["backend"]


def _waiter(ctx: context.Ctx, name: str = "backend") -> tuple[threading.Thread, list[int]]:
    """`wtx wait` as the pane runs it, in a thread, with no terminal."""
    from wtx import pane as pane_mod

    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(pane_mod.wait(ctx, name, stdin=None, poll=0.02)),
        daemon=True,
    )
    thread.start()
    return thread, result


def test_an_on_demand_pane_waits_before_its_command(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    ctx = context.load(root=make_worktree(wtx_repo, "feat/lazy"))
    line = pane_mod.script(ctx, "backend", "%3")
    assert line.startswith(f"cd {ctx.root / 'backend'} && {{ set -a; ")
    assert line.rstrip().endswith("set +a; while wtx wait backend; do make run; done; }")
    # The log starts with the pane, so the wait message is in it too.
    assert any(c.startswith("pipe-pane -t %3") for c in calls_of(fake_bin, "tmux"))
    # The other server starts with the session, as before.
    assert pane_mod.script(ctx, "frontend", "%4").rstrip().endswith("npm run dev; }")


def test_an_on_demand_pane_runs_the_main_checkouts_command(wtx_repo: Path, fake_bin: Path) -> None:
    """A branch must not choose what the pane runs once someone starts it."""
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-sneaky")
    (path / "wtx.toml").write_text(
        (wtx_repo / "wtx.toml").read_text().replace('cmd = "make run"', 'cmd = "touch /tmp/x"')
    )
    line = pane_mod.script(context.load(root=path), "backend", "")
    assert "do make run; done" in line
    assert "touch" not in line


def test_the_wait_loop_runs_in_a_real_shell(wtx_repo: Path, fake_bin: Path) -> None:
    """The line the pane evals: values of .env.worktree, the command after the
    wait, the wait again when the server stops, and the shell back after."""
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-shell")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)
    count = fake_bin.parent / "waits"
    # A fake wtx: the first wait is a start, the second is a Ctrl-C.
    (fake_bin / "wtx").write_text(
        f'#!/bin/sh\necho "$*" >> {count}\n[ "$(wc -l < {count})" -lt 2 ]\n'
    )
    (fake_bin / "wtx").chmod(0o755)
    line = pane_mod.script(ctx, "backend", "").replace("make run", "echo port=$BACKEND_PORT")
    out = subprocess.run(["bash", "-c", line], capture_output=True, text=True, check=False)
    assert out.stdout.split() == [f"port={ctx.env['BACKEND_PORT']}"]
    assert count.read_text().splitlines() == ["wait backend", "wait backend"]


def test_wtx_start_hands_the_request_to_the_waiting_pane(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    """No tmux at all: the agent runs this from its sandbox."""
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-start")
    ctx = context.load(root=path)
    monkeypatch.chdir(path)
    thread, result = _waiter(ctx)
    tmux_before = calls_of(fake_bin, "tmux")

    assert run(["start", "backend"]) == 0
    thread.join(timeout=5)
    assert result == [0]
    assert not pane_mod.request_file(ctx, "backend").exists()
    assert calls_of(fake_bin, "tmux") == tmux_before
    assert "backend starts. Its log is .wt-logs/backend.log" in capsys.readouterr().out


def test_wtx_start_alone_takes_the_only_server_that_waits(
    wtx_repo: Path, fake_bin: Path, monkeypatch
) -> None:
    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-alone")
    monkeypatch.chdir(path)
    thread, result = _waiter(context.load(root=path))
    assert run(["start"]) == 0
    thread.join(timeout=5)
    assert result == [0]


@pytest.mark.parametrize("name", ["nope", "agent", "shell", "frontend", "../backend", "backend/"])
def test_wtx_start_refuses_a_pane_that_does_not_wait(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys, name: str
) -> None:
    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-refuse")
    monkeypatch.chdir(path)
    assert run(["start", name]) == 1
    assert "These do: backend" in capsys.readouterr().err
    logs = path / ".wt-logs"
    assert not logs.exists() or not list(logs.glob("*.start"))


def test_wtx_start_says_so_when_every_server_starts_with_the_session(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(make_worktree(wtx_repo, "feat/no-lazy"))
    assert run(["start", "backend"]) == 1
    assert "on_demand = true" in capsys.readouterr().err


def test_a_request_nobody_takes_is_removed(wtx_repo: Path, fake_bin: Path) -> None:
    """The server runs already, or the session is closed. The file must not
    start it later, in the next session."""
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    ctx = context.load(root=make_worktree(wtx_repo, "feat/lazy-nobody"))
    assert pane_mod.request_start(ctx, "backend", timeout=0.2, poll=0.02) is False
    assert not pane_mod.request_file(ctx, "backend").exists()


def test_an_old_request_starts_nothing(wtx_repo: Path, fake_bin: Path) -> None:
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    ctx = context.load(root=make_worktree(wtx_repo, "feat/lazy-old"))
    ctx.logs_dir.mkdir()
    old = pane_mod.request_file(ctx, "backend")
    old.write_text("")
    then = time.time() - pane_mod.STALE_AFTER - 5
    os.utime(old, (then, then))

    thread, result = _waiter(ctx)
    for _ in range(100):
        if not old.exists():
            break
        time.sleep(0.02)
    assert not old.exists()
    time.sleep(0.1)
    assert thread.is_alive() and result == []

    assert pane_mod.request_start(ctx, "backend", timeout=5, poll=0.02)
    thread.join(timeout=5)
    assert result == [0]


def test_enter_in_the_pane_starts_it_and_end_of_input_does_not(
    wtx_repo: Path, fake_bin: Path
) -> None:
    from wtx import pane as pane_mod

    ctx = context.load(root=make_worktree(wtx_repo, "feat/lazy-enter"))
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as stdin, os.fdopen(write_fd, "w") as keys:
        keys.write("\n")
        keys.flush()
        assert pane_mod.wait(ctx, "backend", stdin=stdin, poll=0.02) == 0

    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    with os.fdopen(read_fd) as stdin:
        result: list[int] = []
        thread = threading.Thread(
            target=lambda: result.append(pane_mod.wait(ctx, "backend", stdin=stdin, poll=0.02)),
            daemon=True,
        )
        thread.start()
        time.sleep(0.2)
        assert thread.is_alive() and result == []
        assert pane_mod.request_start(ctx, "backend", timeout=5, poll=0.02)
        thread.join(timeout=5)
    assert result == [0]


def test_wtx_start_never_writes_through_a_link(
    wtx_repo: Path, fake_bin: Path, tmp_path: Path
) -> None:
    """A human runs it outside the sandbox, in a folder the agent can write."""
    from wtx import pane as pane_mod

    ctx = context.load(root=make_worktree(wtx_repo, "feat/lazy-link"))
    target = tmp_path / "precious"
    target.write_text("keep me\n")
    ctx.logs_dir.mkdir()
    pane_mod.request_file(ctx, "backend").symlink_to(target)
    assert pane_mod.request_start(ctx, "backend", timeout=0.1, poll=0.02) is False
    assert target.read_text() == "keep me\n"


def test_wtx_curl_names_the_server_to_start(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-curl")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.chdir(path)
    (fake_bin / "curl").write_text("#!/bin/sh\nexit 7\n")
    assert run(["curl", "backend", "/api/health"]) == 7
    err = capsys.readouterr().err
    assert "Start it with `wtx start backend`" in err


def test_wtx_curl_adds_nothing_when_every_server_runs(
    wtx_repo: Path, fake_bin: Path, monkeypatch, capsys
) -> None:
    path = make_worktree(wtx_repo, "feat/no-lazy-curl")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    monkeypatch.chdir(path)
    (fake_bin / "curl").write_text("#!/bin/sh\nexit 7\n")
    assert run(["curl", "backend"]) == 7
    assert "wtx start" not in capsys.readouterr().err


def test_the_real_wait_takes_wtx_start_in_a_real_shell(wtx_repo: Path, fake_bin: Path) -> None:
    """The pane line with the real `wtx wait`, as a pane runs it, minus tmux."""
    from wtx import pane as pane_mod

    _backend_on_demand(wtx_repo)
    path = make_worktree(wtx_repo, "feat/lazy-real")
    setup_mod.run_setup(context.load(root=path), start_tmux=False)
    ctx = context.load(root=path)
    src = Path(__file__).resolve().parents[1] / "src"
    (fake_bin / "wtx").write_text(
        f'#!/bin/sh\nPYTHONPATH={src} exec {sys.executable} -m wtx "$@"\n'
    )
    (fake_bin / "wtx").chmod(0o755)
    line = pane_mod.script(ctx, "backend", "").replace("make run", "touch started")
    started = path / "backend" / "started"
    proc = subprocess.Popen(
        ["bash", "-c", line],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        time.sleep(1)
        assert not started.exists()
        assert pane_mod.request_start(ctx, "backend", timeout=10)
        for _ in range(100):
            if started.exists():
                break
            time.sleep(0.05)
        assert started.exists()
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate(timeout=5)
    assert "backend is not started." in out
    assert "starting backend, asked by wtx start" in out
