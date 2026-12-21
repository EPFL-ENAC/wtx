"""Unit tests for the parts with no side effects."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from wtx import config, envfile, guard, orchestrate
from wtx.agents.base import RenderContext
from wtx.agents.claude import ClaudeAgent, protected_branch_rules
from wtx.cli import UserError, _split_curl_args
from wtx.config import default_base, parse, validate
from wtx.context import ContextError, handle, session_name
from wtx.ports import cksum
from wtx.repos import parse_with
from wtx.workmux import _split_percent

# -- ports -------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "a", "speed-to-zero/feat/x", "resslab-hub/dev", "x" * 300])
def test_cksum_matches_the_posix_tool(text: str) -> None:
    """Ports must land where the bash version put them, or every live worktree
    moves the first time it is set up again."""
    real = subprocess.run(
        ["cksum"], input=text.encode(), capture_output=True, check=True
    ).stdout.split()[0]
    assert cksum(text.encode()) == int(real)


def test_ports_reproduce_a_live_worktree() -> None:
    """Two ports taken from a real checkout before wtx existed."""
    assert 18000 + cksum(b"leure-speed-to-zero/feat/tcaf-deployment") % 500 == 18065
    assert 18000 + cksum(b"leure-speed-to-zero/feat/add-negawatt-database-levers") % 500 == 18387


# -- session names -----------------------------------------------------------


def test_session_name_drops_characters_tmux_refuses() -> None:
    assert session_name("repo", "feat/x") == "repo/feat-x"
    assert session_name("repo", "release-1.2") == "repo/release-1-2"
    assert session_name("repo", "a:b") == "repo/a-b"
    assert session_name("my.repo", "x") == "my-repo/x"


def test_the_handle_is_what_workmux_slugify_gives_back() -> None:
    # workmux slugifies --name: a handle it would change is a session name
    # wtx would never find.
    assert handle("feat/Add_X") == "feat-add-x"
    assert handle("--feat//x..y--") == "feat-x-y"
    assert handle("fix/été") == "fix-t"
    for name in ("feat/Add_X", "release-1.2", "a:b", "x"):
        assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", handle(name))


def test_feat_slash_x_and_feat_dash_x_share_a_handle() -> None:
    assert handle("feat/x") == handle("feat-x") == "feat-x"


def test_a_branch_with_no_letter_has_no_handle() -> None:
    with pytest.raises(ContextError):
        handle("///")


def test_split_percent_matches_the_old_layout() -> None:
    assert [50, _split_percent(2, 3), _split_percent(3, 3)] == [50, 67, 50]


# -- env file ----------------------------------------------------------------


def test_write_keeps_keys_wtx_does_not_own(tmp_path) -> None:
    """The bug that motivated the rewrite: a hand-added key was dropped on
    every setup run, including the automatic one."""
    f = tmp_path / ".env.worktree"
    f.write_text("WT_BRANCH=old\nBACKEND_PORT=18000\n# mine\nMODEL_PROFILE=tcaf\n")
    envfile.write(
        f,
        {"WT_BRANCH": "new", "BACKEND_PORT": "18001"},
        ["WT_BRANCH", "BACKEND_PORT"],
    )
    values = envfile.read(f)
    assert values["WT_BRANCH"] == "new"
    assert values["MODEL_PROFILE"] == "tcaf"
    assert "# mine" in f.read_text()


def test_write_is_stable_across_runs(tmp_path) -> None:
    f = tmp_path / ".env.worktree"
    owned = {"WT_BRANCH": "b", "BACKEND_PORT": "1"}
    keys = ["WT_BRANCH", "BACKEND_PORT"]
    envfile.write(f, owned, keys)
    f.write_text(f.read_text() + "EXTRA=1\n")
    envfile.write(f, owned, keys)
    settled = f.read_text()
    envfile.write(f, owned, keys)
    envfile.write(f, owned, keys)
    assert f.read_text() == settled
    assert envfile.read(f)["EXTRA"] == "1"


def test_values_with_spaces_survive(tmp_path) -> None:
    f = tmp_path / ".env.worktree"
    envfile.write(f, {"WT_BRANCH": "a b/c"}, ["WT_BRANCH"])
    assert envfile.read(f)["WT_BRANCH"] == "a b/c"


def test_load_snippet_unsets_when_there_is_no_file() -> None:
    snippet = envfile.load_snippet(["A", "B"])
    assert "unset A B" in snippet
    assert snippet.startswith("set -a")


# -- config ------------------------------------------------------------------


def test_uv_no_sync_is_added_when_a_repo_installs_editable() -> None:
    cfg = parse(
        {
            "repos": [
                {
                    "name": "m",
                    "path": "../m",
                    "access": "pair",
                    "editable_install": {"run": "uv pip install -e {path}"},
                }
            ]
        }
    )
    assert cfg.env_extra["UV_NO_SYNC"] == "1"


def test_lab_and_repo_are_expanded_in_paths() -> None:
    cfg = parse(
        {
            "repo": {"name": "speed-to-zero", "lab": "leure"},
            "repos": [{"name": "k8s", "path": "~/k/epfl-{lab}/{repo}"}],
        }
    )
    assert cfg.repos[0].path == "~/k/epfl-leure/speed-to-zero"


def test_validate_catches_lab_used_but_empty() -> None:
    """The path is expanded at parse time. validate must still see {lab}, or an
    empty lab turns the path into `epfl-` with no word about it."""
    cfg = parse(
        {
            "repo": {"name": "app", "lab": ""},
            "repos": [{"name": "k8s", "path": "~/k/epfl-{lab}/{repo}"}],
        }
    )
    assert any("[repo].lab is empty" in p for p in validate(cfg))
    cfg = parse({"repo": {"name": "app"}, "repos": [{"name": "k8s", "path": "~/k/{repo}"}]})
    assert not any("[repo].lab" in p for p in validate(cfg))


@pytest.mark.parametrize("value", ["false", "true", 0, 1])
def test_a_bool_key_must_be_a_real_bool(value) -> None:
    """bool("false") is True: a quoted false turned orchestration on."""
    with pytest.raises(config.ConfigError, match="true or false"):
        parse({"agent": {"orchestration": {"enabled": value}}})
    assert (
        parse({"agent": {"orchestration": {"enabled": False}}}).agent.orchestration.enabled is False
    )


def test_every_effort_level_is_one_the_planner_is_told_about() -> None:
    """ultracode was accepted but never listed in PLAN_INSTRUCTION, so no plan
    could pick it and a config that named it launched an agent that refused."""
    for level in config.EFFORT_LEVELS:
        assert f"`{level}`" in orchestrate.PLAN_INSTRUCTION, level
    cfg = parse({"agent": {"effort": "ultracode"}})
    assert any("[agent].effort 'ultracode'" in p for p in validate(cfg))


def test_validate_catches_a_port_step_that_is_not_positive() -> None:
    assert any("[ports].step" in p for p in validate(parse({"ports": {"step": 0}})))
    assert not any("[ports].step" in p for p in validate(parse({})))


def test_unknown_keys_are_listed_and_still_load() -> None:
    """A typo used to be ignored without a word. It is a warning, not an
    error: an old wtx.toml with a key wtx dropped must still load."""
    data = {
        "repo": {"name": "app", "typo": 1},
        "panes": {"layout": "agent-left-half", "pane": [{"name": "a", "role": "agent", "x": 1}]},
        "agent": {"orchestration": {"enabld": True}},
        "repos": [{"name": "k", "path": "../k", "raw_path": "x"}],
        "env": {"extra": {"ANY_KEY": "1"}, "nope": 1},
        "toplevel": 1,
    }
    parse(data)
    assert config.unknown_keys(data) == [
        "repo.typo",
        "panes.layout",
        "panes.pane.x",
        "agent.orchestration.enabld",
        "repos.raw_path",
        "env.nope",
        "toplevel",
    ]


def test_init_writes_no_unknown_key(repo: Path) -> None:
    from wtx import init as init_mod

    answers = init_mod.scan(repo)
    answers.pop("_notes", None)
    init_mod.write_all(repo, answers)
    assert config.unknown_keys(tomllib.loads((repo / "wtx.toml").read_text())) == []


def test_the_land_rule_defaults_to_pr_and_refuses_a_typo() -> None:
    """A typo must not fall back to pr: that sends a local repo to its remote."""
    assert parse({}).repo.land == "pr"
    assert validate(parse({"repo": {"name": "x"}})) == []

    data = {"repo": {"name": "x", "land": "merge"}}
    assert parse(data).repo.land == "merge"
    assert validate(parse(data)) == []
    assert config.unknown_keys(data) == []

    assert any("[repo].land 'mrege'" in p for p in validate(parse({"repo": {"land": "mrege"}})))


def test_the_plans_rule_defaults_to_pr_and_refuses_a_typo() -> None:
    """A typo must not fall back to a comment: that publishes a brief the repo
    meant to keep to itself."""
    assert parse({}).repo.plans == "pr"
    for value in ("issue", "docs", "off"):
        data = {"repo": {"name": "x", "plans": value}}
        assert validate(parse(data)) == []
        assert config.unknown_keys(data) == []
    assert any("[repo].plans 'isue'" in p for p in validate(parse({"repo": {"plans": "isue"}})))
    outside = {"repo": {"plans": "docs", "plans_dir": "../elsewhere"}}
    assert any("[repo].plans_dir" in p for p in validate(parse(outside)))


def test_default_base_is_local_only_under_the_merge_rule() -> None:
    pr = parse({"repo": {"base_branch": "dev", "protected_branches": ["dev"]}})
    assert default_base(pr) == "origin/dev"
    merge = parse({"repo": {"base_branch": "dev", "protected_branches": ["dev"], "land": "merge"}})
    assert default_base(merge) == "dev"


def test_validate_catches_a_base_branch_left_unprotected() -> None:
    cfg = parse({"repo": {"base_branch": "dev", "protected_branches": ["main"]}})
    assert any("base branch" in p for p in validate(cfg))


def test_validate_catches_a_missing_agent_pane() -> None:
    cfg = parse({"panes": {"pane": [{"name": "shell", "role": "shell"}]}})
    assert any('role = "agent"' in p for p in validate(cfg))


def test_validate_catches_two_families_on_one_env_key() -> None:
    cfg = parse(
        {
            "ports": {
                "family": [
                    {"name": "a", "main": 1, "env": "P"},
                    {"name": "b", "main": 2, "env": "P"},
                ]
            }
        }
    )
    assert any("same env key" in p for p in validate(cfg))


def test_env_prefix_names_the_keys() -> None:
    cfg = parse({"repos": [{"name": "model", "path": "../m", "env_prefix": "TCM"}]})
    assert cfg.repos[0].path_key == "TCM_PATH"
    assert cfg.repos[0].branch_key == "TCM_BRANCH"
    plain = parse({"repos": [{"name": "my-repo", "path": "../m"}]})
    assert plain.repos[0].path_key == "WTX_REPO_MY_REPO_PATH"


# -- permissions -------------------------------------------------------------


def test_protected_branch_rules_cover_both_push_spellings() -> None:
    rules = protected_branch_rules(("dev",))
    assert "Bash(git push * dev)" in rules
    assert "Bash(git push *:dev)" in rules


def test_no_ask_rule_catches_an_ordinary_edit_or_test_run() -> None:
    """An ask rule beats everything, even auto mode, and no allow overrides it.
    One that matches how an agent writes files would prompt on every edit.

    Matched the way the rules are, as globs over the whole command text, so a
    rule like `python3 -*` is caught however it is spelled."""
    from fnmatch import fnmatch

    from wtx.agents.claude import _baseline

    ordinary = (
        "python3 - <<'EOF'",
        "python3 -m pytest tests/ -q",
        'node -e "console.log(1)"',
        "cat > src/x.py <<'EOF'",
        "sh -c 'ls'",
        "uv run pytest -q",
        "git commit -m x",
    )
    ask = [r.removeprefix("Bash(").removesuffix(")") for r in _baseline()["permissions"]["ask"]]
    for cmd in ordinary:
        caught = [r for r in ask if fnmatch(cmd, r)]
        assert not caught, f"{cmd!r} would prompt, caught by {caught}"


@pytest.mark.parametrize(
    "command",
    [
        "git push --force origin feat/x",
        "git push --force-with-lease origin feat/x",
        "git push origin feat/x --force",
        "git push -u origin feat/x --force-with-lease",
    ],
)
def test_both_baselines_deny_a_force_push_wherever_the_flag_is(command) -> None:
    """`git push --force*` missed the flag after the remote, and
    `git push * --force*` missed it in first place: the `*-d *` rule."""
    from wtx.agents.claude import _baseline

    claude = [r.removeprefix("Bash(").removesuffix(")") for r in _baseline()["permissions"]["deny"]]
    assert any(fnmatch.fnmatchcase(command, r) for r in claude)
    path = (
        Path(__file__).resolve().parents[1] / "src/wtx/templates/opencode/permission.baseline.json"
    )
    bash = json.loads(path.read_text())["bash"]
    assert any(fnmatch.fnmatchcase(command, r) for r, v in bash.items() if v == "deny")


def test_a_repo_cannot_remove_a_baseline_rule() -> None:
    """wtx.toml appends. If it could subtract, one typo reopens force pushes."""
    cfg = parse(
        {
            "repo": {"base_branch": "dev", "protected_branches": ["dev"]},
            "permissions": {"allow": ["Bash(git push *--force*)"]},
        }
    )
    settings = ClaudeAgent().build_settings(_rctx(cfg))
    assert "Bash(git push *--force*)" in settings["permissions"]["deny"]


# -- guard -------------------------------------------------------------------


def test_guard_hook_is_valid_shell_and_names_the_branches(tmp_path) -> None:
    cfg = parse({"repo": {"base_branch": "dev", "protected_branches": ["dev", "main"]}})
    body = guard.render_hook(cfg)
    f = tmp_path / "pre-push"
    f.write_text(body)
    subprocess.run(["sh", "-n", str(f)], check=True)
    assert "dev main" in body
    assert guard.MARKER in body
    assert guard.REENTRY_VAR in body


def test_guard_hook_exits_at_once_when_reentered(tmp_path) -> None:
    """A second guard in the same push (lefthook running pre-push.old) must
    stop before it reads stdin or chains anything, or the push loops."""
    cfg = parse({"repo": {"protected_branches": ["main"]}})
    f = tmp_path / "pre-push"
    f.write_text(guard.render_hook(cfg))
    (tmp_path / guard.PREVIOUS).write_text("#!/bin/sh\necho CHAINED >&2\n")
    (tmp_path / guard.PREVIOUS).chmod(0o755)
    env = {**os.environ, guard.REENTRY_VAR: "1"}
    result = subprocess.run(
        ["sh", str(f), "origin", "url"],
        input="refs/heads/x abc refs/heads/main def\n",
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    assert result.stderr == ""


def test_guard_does_not_read_a_file_from_the_repo() -> None:
    """The old guard sourced a script from the checkout. A branch cut before it
    existed had no guard at all."""
    cfg = parse({"repo": {"protected_branches": ["main"]}})
    assert "scripts/" not in guard.render_hook(cfg)


# -- with ---------------------------------------------------------------------


def test_parse_with_separates_access_from_pairing() -> None:
    assert parse_with(["k8s"]) == {"k8s": ""}
    assert parse_with(["model=feat/x"]) == {"model": "feat/x"}
    assert parse_with(["a", "b=c"]) == {"a": "", "b": "c"}


def test_no_module_reads_wt_main() -> None:
    """wt calls "main" whichever worktree holds the default branch, so the
    variable it exports lies. Everything resolves through git-common-dir."""
    import pathlib
    import re

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "wtx"
    # Every way a module could read it, not just os.environ["WT_MAIN"].
    reads = re.compile(
        r"""environ(?:\.get\(|\[)\s*['"]WT_MAIN"""
        r"""|getenv\(\s*['"]WT_MAIN"""
        r"""|['"]WT_MAIN['"]\s+in\s+os\.environ"""
    )
    hits = [f.name for f in src.rglob("*.py") if reads.search(f.read_text())]
    assert hits == [], f"WT_MAIN is read in {hits}"


def test_no_module_copies_the_dry_run_flag() -> None:
    """`from .proc import DRY_RUN` copies the value at import time, so a later
    set_dry_run never reaches that module and a dry run removes things for
    real. Every caller asks proc.is_dry_run()."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "wtx"
    hits = [f.name for f in src.rglob("*.py") if f.name != "proc.py" and "DRY_RUN" in f.read_text()]
    assert hits == [], f"DRY_RUN is copied in {hits}"


def test_repo_placeholder_survives_a_missing_name(tmp_path) -> None:
    """With no [repo].name, {repo} was expanded to nothing and the k8s path
    became the whole lab folder."""
    d = tmp_path / "speed-to-zero"
    d.mkdir()
    (d / "wtx.toml").write_text(
        '[repo]\nlab = "leure"\n[[repos]]\nname = "k8s"\npath = "~/k/epfl-{lab}/{repo}"\n'
    )
    cfg = config.load(d / "wtx.toml")
    assert cfg.repo.name == "speed-to-zero"
    assert cfg.repos[0].path == "~/k/epfl-leure/speed-to-zero"


def test_min_wtx_version_refuses_an_old_wtx() -> None:
    assert not validate(parse({"repo": {"name": "x"}, "min_wtx_version": "0.0.1"}))
    problems = validate(parse({"repo": {"name": "x"}, "min_wtx_version": "999.0"}))
    assert any("uv tool upgrade" in p for p in problems)


def test_marker_is_always_written_and_a_key_under_it_survives(tmp_path) -> None:
    f = tmp_path / ".env.worktree"
    owned = {"WT_BRANCH": "b"}
    envfile.write(f, owned, ["WT_BRANCH"])
    assert envfile.FOREIGN_MARKER in f.read_text()
    f.write_text(f.read_text() + "MINE=1\n")
    envfile.write(f, owned, ["WT_BRANCH"])
    assert envfile.read(f)["MINE"] == "1"


def _settings(tmp_path: Path, **events: list[tuple[str, str]]) -> Path:
    """A settings.json carrying these hooks: event -> [(matcher, command)]."""
    hooks = {
        event: [
            {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
            for matcher, command in entries
        ]
        for event, entries in events.items()
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": hooks}))
    return path


def _wtx_fragment() -> dict:
    from wtx import machine

    return json.loads(machine.planned("claude")[-1].body)["hooks"]


def test_install_machine_replaces_the_old_notify_hooks_and_keeps_others(tmp_path) -> None:
    from wtx import machine

    settings = _settings(
        tmp_path,
        Stop=[("", "/x/persist.sh"), ("*", "/x/claude-notify stop")],
        Notification=[("permission_prompt", "/x/claude-notify permission")],
    )
    fragment = _wtx_fragment()
    assert machine._merge_hooks(settings, fragment)
    hooks = json.loads(settings.read_text())["hooks"]
    text = json.dumps(hooks)
    assert "claude-notify" not in text
    assert "/x/persist.sh" in text
    assert sum(1 for e in hooks["Stop"] if e["matcher"] == "*") == 1
    assert machine._merge_hooks(settings, fragment) is False  # second run: nothing to do


def test_install_machine_drops_an_old_hook_sitting_next_to_ours(tmp_path) -> None:
    """The first wtx build appended its hooks next to claude-notify's. A later
    run must still remove the old ones, even though ours are already there."""
    from wtx import machine

    settings = _settings(tmp_path, Stop=[("*", "/x/claude-notify stop"), ("*", "wtx notify stop")])
    fragment = _wtx_fragment()
    assert machine._merge_hooks(settings, fragment)
    text = json.dumps(json.loads(settings.read_text()))
    assert "claude-notify" not in text
    assert text.count("wtx notify stop") == 1


def test_install_machine_says_already_there_once_the_hooks_are_in(tmp_path) -> None:
    """The settings.json line used to say "needed" on every run, even right
    after `--apply`, so it could never be told apart from a real gap."""
    from wtx import machine

    change = machine.planned("claude")[-1]
    change.path = _settings(tmp_path, Stop=[("", "/x/persist.sh")])
    assert change.needed()
    before = change.path.read_text()
    assert change.needed()
    assert change.path.read_text() == before  # asking writes nothing
    machine._merge_settings(change.path, json.loads(change.body))
    assert not change.needed()


def test_install_machine_sets_the_status_line_and_keeps_a_users_own(tmp_path) -> None:
    """The wtx status line goes in once. A status line the user wrote stays:
    it is theirs, and show() says so."""
    from wtx import machine

    body = json.loads(machine.planned("claude")[-1].body)
    settings = _settings(tmp_path, Stop=[("", "/x/persist.sh")])
    assert machine._merge_settings(settings, body)
    data = json.loads(settings.read_text())
    assert data["statusLine"]["command"] == "wtx statusline"
    assert data["env"]["FORCE_HYPERLINK"] == "1"
    assert machine._merge_settings(settings, body) is False  # second run: nothing to do

    data["statusLine"] = {"type": "command", "command": "~/my-line.sh"}
    data["env"]["FORCE_HYPERLINK"] = "0"
    settings.write_text(json.dumps(data))
    assert machine._merge_settings(settings, body) is False
    data = json.loads(settings.read_text())
    assert data["statusLine"]["command"] == "~/my-line.sh"
    assert data["env"]["FORCE_HYPERLINK"] == "0"


def test_tmux_lets_links_through_from_3_4(tmp_path, monkeypatch) -> None:
    from wtx import machine

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(machine, "tmux_version", lambda: (3, 4))
    assert any(machine.HYPERLINKS_LINE in c.body for c in machine.planned("claude"))
    monkeypatch.setattr(machine, "tmux_version", lambda: (3, 3))
    assert not any(machine.HYPERLINKS_LINE in c.body for c in machine.planned("claude"))


def test_install_machine_installs_every_shipped_skill(tmp_path) -> None:
    """A skill that ships with wtx but is never copied is a skill nobody has."""
    from wtx import machine

    assert machine.shipped_skills() == list(machine.SKILL_NAMES)
    assert machine.install_skill(tmp_path) == list(machine.SKILL_NAMES)
    for name in machine.SKILL_NAMES:
        assert (tmp_path / name / "SKILL.md").is_file()
    # Idempotent: install-machine runs more than once.
    assert machine.install_skill(tmp_path) == list(machine.SKILL_NAMES)


def _clipboard_change(tmp_path, monkeypatch, env: dict, tools: list[str], version=(3, 6)):
    """The planned copy-command change, with a fake HOME, env and PATH."""
    from wtx import machine

    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("WAYLAND_DISPLAY", "DISPLAY"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(machine.shutil, "which", lambda t: f"/usr/bin/{t}" if t in tools else None)
    monkeypatch.setattr(machine, "tmux_version", lambda: version)
    found = [c for c in machine.planned("claude") if "copy-command" in c.body]
    return found[0] if found else None


def test_a_mouse_selection_goes_to_the_wayland_clipboard(tmp_path, monkeypatch) -> None:
    """VTE terminals ignore OSC 52, so without copy-command a drag only fills a
    tmux buffer. On Wayland, xclip through Xwayland is not the right one."""
    change = _clipboard_change(
        tmp_path,
        monkeypatch,
        {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
        ["wl-copy", "xclip"],
    )
    assert "set -s copy-command 'wl-copy'" in change.body
    assert change.path == tmp_path / ".tmux.conf"


def test_a_mouse_selection_goes_to_the_x11_clipboard(tmp_path, monkeypatch) -> None:
    change = _clipboard_change(tmp_path, monkeypatch, {"DISPLAY": ":0"}, ["wl-copy", "xclip"])
    assert "set -s copy-command 'xclip -selection clipboard -in'" in change.body


def test_a_mac_with_xquartz_still_uses_pbcopy(tmp_path, monkeypatch) -> None:
    """XQuartz sets DISPLAY, brew can bring xclip. That copy stays in XQuartz."""
    change = _clipboard_change(tmp_path, monkeypatch, {"DISPLAY": ":0"}, ["pbcopy", "xclip"])
    assert "set -s copy-command 'pbcopy'" in change.body


def test_no_copy_command_on_a_tmux_older_than_3_2(tmp_path, monkeypatch) -> None:
    """The option does not exist there, and tmux complains on every config load."""
    env = {"WAYLAND_DISPLAY": "wayland-0"}
    assert _clipboard_change(tmp_path, monkeypatch, env, ["wl-copy"], version=(3, 1)) is None
    assert _clipboard_change(tmp_path, monkeypatch, env, ["wl-copy"], version=None) is None


def test_the_tmux_version_is_read_from_every_known_shape(monkeypatch) -> None:
    from wtx import machine

    for out, want in [("tmux 3.6\n", (3, 6)), ("tmux 3.3a\n", (3, 3)), ("tmux next-3.7\n", (3, 7))]:
        fake = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        monkeypatch.setattr(subprocess, "run", lambda *a, _f=fake, **k: _f)
        assert machine.tmux_version() == want


def test_no_copy_command_without_a_clipboard_tool(tmp_path, monkeypatch) -> None:
    """Over ssh there is nothing to pipe to. tmux keeps its OSC 52 then."""
    assert _clipboard_change(tmp_path, monkeypatch, {"DISPLAY": ":0"}, []) is None


def test_the_users_own_copy_command_wins(tmp_path, monkeypatch) -> None:
    (tmp_path / ".tmux.conf").write_text("set -g copy-command 'my-clip'\n")
    env = {"WAYLAND_DISPLAY": "wayland-0"}
    assert _clipboard_change(tmp_path, monkeypatch, env, ["wl-copy"]) is None
    # Ours, once applied, still shows as "already there" on the next run.
    (tmp_path / ".tmux.conf").write_text("set -s copy-command 'wl-copy'\n")
    change = _clipboard_change(tmp_path, monkeypatch, env, ["wl-copy"])
    assert change is not None and not change.needed()


def test_install_machine_comments_out_the_old_bashrc_line(tmp_path) -> None:
    from wtx import machine

    rc = tmp_path / ".bashrc"
    rc.write_text("export A=1\nsource ~/code/resslab-hub/scripts/wt-go.bash\n")
    change = machine.Change(
        rc, "shell", f"\n# wtx\n{machine.BASHRC_LINE}\n", stale=machine._is_old_bashrc
    )
    assert change.needed()
    assert change.comment_out_stale() == 1
    text = rc.read_text()
    assert "# replaced by wtx: source ~/code/resslab-hub/scripts/wt-go.bash" in text
    assert "export A=1" in text


# -- orchestration -----------------------------------------------------------


def _orchestrated(**over) -> config.WtxConfig:
    orch = {"enabled": True, **over}
    return parse(
        {
            "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
            "agent": {"llm": "opus", "orchestration": orch},
        }
    )


def _rctx(cfg: config.WtxConfig) -> RenderContext:
    """What tmux.render_ctx builds: the plan keys arrive already resolved, the
    way context.Ctx resolves them from .env.worktree and the config."""
    orch = cfg.agent.orchestration
    return RenderContext(
        root=Path("/w"),
        main=Path("/m"),
        branch="feat/x",
        session="app/feat-x",
        cfg=cfg,
        plan_model=orch.plan_model,
        plan_effort=orch.plan_effort,
    )


@pytest.mark.parametrize(
    "line",
    [
        "wtx-effort: high",
        "- wtx-effort: high",
        "**wtx-effort:** high",
        "WTX-EFFORT: High",
    ],
)
def test_the_planner_names_the_effort_it_wants(line: str) -> None:
    assert orchestrate.effort_of(f"step one\nstep two\n\n{line}\n") == "high"


def test_the_marker_is_only_read_from_a_line_of_its_own() -> None:
    """A plan that quotes the instruction must not be read as marking itself."""
    assert orchestrate.effort_of("I will end with the wtx-effort: low line.") == ""


def test_an_effort_the_agent_does_not_know_is_ignored() -> None:
    """A made-up level on the command line is a failed launch, not a slow one."""
    assert orchestrate.effort_of("do it\n\nwtx-effort: turbo\n") == ""
    assert orchestrate.effort_of("do it\n") == ""


def test_the_build_runs_at_the_effort_the_plan_asked_for() -> None:
    """build_effort is only what an unmarked plan falls back to."""
    cfg = _orchestrated(build_effort="xhigh")
    build = replace(_rctx(cfg), phase="build", llm="opus")
    assert orchestrate.effort_of("do it\n\nwtx-effort: low\n") == "low"
    assert replace(build, effort_override="low").effort == "low"


def test_a_plan_brief_works_less_hard_than_the_build() -> None:
    """Planning is reading and thinking. The build is where the effort goes."""
    cfg = _orchestrated(plan_effort="low")
    ctx = _rctx(cfg)
    assert replace(ctx, phase="plan").effort == "low"
    assert replace(ctx, phase="plan", plan_effort="high").effort == "high"
    assert replace(ctx, phase="build", llm="opus", effort_override="xhigh").effort == "xhigh"


def test_a_worktree_can_name_its_own_planning_model() -> None:
    ctx = _rctx(_orchestrated(plan_model="fable"))
    assert replace(ctx, phase="plan").model == "fable"
    assert replace(ctx, phase="plan", plan_model="opus").model == "opus"


def test_the_settings_effort_is_the_one_the_pane_runs_at() -> None:
    """The file and the --effort flag must say the same thing, or a `claude`
    started by hand in the worktree runs at another level than the pane."""
    cfg = parse(
        {
            "repo": {"name": "app", "base_branch": "dev"},
            "agent": {"llm": "opus", "effort": "high"},
        }
    )
    ctx = _rctx(cfg)
    assert ClaudeAgent().build_settings(ctx)["effortLevel"] == ctx.effort == "high"


def test_a_plan_brief_runs_on_the_planning_model_the_settings_do_not() -> None:
    """The worktree keeps its own model. Only the two phases are redirected,
    or a later `claude --continue` would come back on the planner."""
    ctx = _rctx(_orchestrated(plan_model="fable", build_model="sonnet", build_effort="xhigh"))
    assert ctx.model == "opus"
    assert replace(ctx, phase="plan").model == "fable"
    build = replace(ctx, phase="build")
    assert build.model == "sonnet"
    assert build.effort == "xhigh"
    assert replace(build, effort_override="low").effort == "low"
    assert ClaudeAgent().build_settings(ctx)["model"] == "opus"


def test_a_build_brief_resumes_the_agents_own_conversation() -> None:
    """`--continue` takes the checkout's newest conversation, and a memory
    plugin's `claude -p` side session may be that. A known id wins. Nothing
    follows `||`: a failed resume must not send the brief a second time."""
    build = replace(_rctx(_orchestrated(build_model="sonnet")), phase="build")
    blind = ClaudeAgent().launch_cmd(build, brief=True)
    assert "claude --continue --model sonnet" in blind and "||" not in blind
    known = ClaudeAgent().launch_cmd(replace(build, conversation="c-1"), brief=True)
    assert "claude -r c-1 --model sonnet" in known and "||" not in known
    assert known.endswith('"$(cat PROMPT.sent.md)"')


def test_a_build_starts_in_auto_mode_by_default() -> None:
    """The human has just read the plan and said yes. Asking again about every
    edit and command hands them back a job they thought they were done with."""
    build = replace(_rctx(_orchestrated()), phase="build", llm="opus", effort_override="xhigh")
    assert build.permission_mode == "auto"
    assert "--permission-mode auto" in ClaudeAgent().handoff_cmd(
        build, session="abc-123", prompt="go"
    )


def test_each_phase_starts_in_its_own_permission_mode() -> None:
    base = _rctx(_orchestrated(build_permission_mode="acceptEdits"))  # not the default
    agent = ClaudeAgent()
    plan = agent.launch_cmd(replace(base, phase="plan"), brief=True)
    build = agent.handoff_cmd(
        replace(base, phase="build", llm="opus", effort_override="xhigh"),
        session="abc-123",
        prompt="go",
    )
    assert "--model fable --permission-mode plan" in plan
    assert "--model opus --permission-mode acceptEdits --effort xhigh" in build


def test_the_handoff_resumes_the_planning_conversation() -> None:
    """Not a fresh one: everything the planner read is most of what the
    implementation needs, and Claude Code's own opusplan switches this way."""
    cmd = ClaudeAgent().handoff_cmd(
        replace(_rctx(_orchestrated()), phase="build", llm="opus", effort_override="xhigh"),
        session="abc 123",
        prompt="Implement it.",
    )
    assert cmd.startswith("claude -r 'abc 123' ")
    assert cmd.endswith("'Implement it.'")


def test_opencode_cannot_be_handed_a_conversation() -> None:
    from wtx.agents.opencode import OpencodeAgent

    ctx = _rctx(_orchestrated())
    assert OpencodeAgent().handoff_cmd(ctx, session="x", prompt="go") == ""


def _oc_orchestrated() -> config.WtxConfig:
    return parse(
        {
            "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
            "agent": {
                "tool": "opencode",
                "llm": "qwen",
                "orchestration": {"enabled": True, "plan_model": "planner"},
                "opencode": {"provider": "rcp"},
            },
        }
    )


def test_opencode_splits_the_models_per_agent_in_its_config() -> None:
    """When the plan is accepted the TUI switches to the build agent and the
    model follows it. There is no respawn to pass --model to, so the build
    model has to ride the file. The top level model keeps the worktree's own
    one, or a later session would come back on the planner."""
    from wtx.agents.opencode import OpencodeAgent

    settings = OpencodeAgent().build_settings(_rctx(_oc_orchestrated()))
    assert settings["model"] == "rcp/qwen"
    assert settings["agent"] == {
        "plan": {"model": "rcp/planner"},
        "build": {"model": "rcp/opus"},
    }


def test_opencode_models_are_not_under_the_deprecated_mode_key() -> None:
    """opencode's schema says `mode` is deprecated, use `agent`. It still
    loads today, and the whole handoff rests on this one key."""
    from wtx.agents.opencode import OpencodeAgent

    assert "mode" not in OpencodeAgent().build_settings(_rctx(_oc_orchestrated()))


def test_opencode_orchestration_passes_no_model_on_the_command_line() -> None:
    """`-m` is the first thing opencode reads when it picks a model, ahead of
    the config. A planner passed there would stay the model for the whole
    session, and accepting the plan would switch the agent and nothing else."""
    from wtx.agents.opencode import OpencodeAgent

    cfg = _oc_orchestrated()
    agent = OpencodeAgent()
    for phase in ("", "plan", "build"):
        ctx = replace(_rctx(cfg), phase=phase)
        for brief in (True, False):
            assert " -m " not in agent.launch_cmd(ctx, brief=brief), (phase, brief)


def test_opencode_briefs_run_at_the_effort_the_phase_asks_for() -> None:
    """--variant is opencode's effort. Reading the repo default here threw away
    --plan-effort and whatever the planner asked the build for."""
    from wtx.agents.opencode import OpencodeAgent

    cfg = _oc_orchestrated()
    agent = OpencodeAgent()
    plan = replace(_rctx(cfg), phase="plan", plan_effort="high")
    build = replace(_rctx(cfg), phase="build", effort_override="max")
    assert " --variant high" in agent.launch_cmd(plan, brief=True)
    assert " --variant max" in agent.launch_cmd(build, brief=True)


def test_an_opencode_build_brief_continues_the_last_session() -> None:
    """The session that holds the plan goes on. Nothing after `||`: a failed
    resume must not send the brief a second time."""
    from wtx.agents.opencode import OpencodeAgent

    agent = OpencodeAgent()
    plan = agent.launch_cmd(replace(_rctx(_oc_orchestrated()), phase="plan"), brief=True)
    build = agent.launch_cmd(replace(_rctx(_oc_orchestrated()), phase="build"), brief=True)
    assert "opencode run --agent plan" in plan and "run -c" not in plan
    assert "opencode run -c --agent build" in build and "||" not in build


def test_every_generated_file_is_in_both_ignore_lists() -> None:
    """A file wtx writes into a checkout and git does not ignore makes the
    worktree dirty, and `wtx land` then refuses to land it."""
    from wtx import init, machine

    assert [f"**/{line}" for line in init.GITIGNORE_LINES] == machine.GIT_IGNORE_LINES
    for name in (".env.worktree", "PROMPT.md", "PROMPT.sent.md", "PLAN.md", "opencode.json"):
        assert name in init.GITIGNORE_LINES


def test_opencode_without_orchestration_still_gets_its_model_flag() -> None:
    """Nothing else picks the model then, so the flag has to stay."""
    from wtx.agents.opencode import OpencodeAgent

    cfg = parse(
        {
            "repo": {"name": "app", "base_branch": "dev"},
            "agent": {"tool": "opencode", "llm": "qwen"},
        }
    )
    settings = OpencodeAgent().build_settings(_rctx(cfg))
    assert settings["agent"] == {"plan": {"model": "qwen"}, "build": {"model": "qwen"}}
    assert " -m qwen" in OpencodeAgent().launch_cmd(_rctx(cfg), brief=True)


def test_the_accepted_plan_hook_is_part_of_the_machine_setup() -> None:
    """Without it nothing ever hands a plan over."""
    fragment = ClaudeAgent().hook_fragment()
    entry = fragment["PostToolUse"][0]
    assert entry["matcher"] == "ExitPlanMode"
    assert entry["hooks"][0]["command"] == "wtx handoff"


def test_validate_catches_a_permission_mode_that_does_not_exist() -> None:
    cfg = parse({"agent": {"brief_permission_mode": "planning"}})
    assert any("brief_permission_mode" in e for e in validate(cfg))


def test_validate_catches_orchestration_with_nothing_to_hand_to() -> None:
    cfg = _orchestrated(build_model="")
    assert any("orchestration" in e for e in validate(cfg))


def test_validate_catches_an_effort_level_that_does_not_exist() -> None:
    cfg = _orchestrated(build_effort="maximum")
    assert any("build_effort" in e for e in validate(cfg))
    assert any("effort" in e for e in validate(parse({"agent": {"effort": "huge"}})))
    assert any("plan_effort" in e for e in validate(_orchestrated(plan_effort="turbo")))


def test_orchestration_works_for_both_agent_tools() -> None:
    """Claude fires the handoff from its ExitPlanMode hook. opencode switches
    agents itself when the plan is accepted and reads the models from its own
    config, so nothing is gated on the tool any more."""
    assert validate(_orchestrated()) == []
    oc = parse(
        {
            "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
            "agent": {"tool": "opencode", "orchestration": {"enabled": True}},
        }
    )
    assert validate(oc) == []


# -- reaching the worktree's own servers --------------------------------------


def _served() -> config.WtxConfig:
    return parse(
        {
            "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
            "ports": {"family": [{"name": "backend", "main": 8000}]},
            "panes": {
                "pane": [
                    {"name": "agent", "role": "agent"},
                    {"name": "backend", "role": "server", "cmd": "run", "log": True},
                ]
            },
        }
    )


def _bash_rules(rules: list[str]) -> list[str]:
    return [r[len("Bash(") : -1] for r in rules if r.startswith("Bash(")]


def _matches(command: str, rules: list[str]) -> bool:
    """A rule is a glob over the whole command text, `*` matching any run of
    characters including none."""
    return any(fnmatch.fnmatchcase(command, rule) for rule in rules)


def test_the_agent_may_curl_its_own_server_with_any_method() -> None:
    """An ask rule beats every allow rule, so `curl -X POST` at the worktree's
    own backend prompts however the allow list is written. `wtx curl` builds
    the URL itself and matches no ask rule, whatever flags follow."""
    perms = ClaudeAgent().build_settings(_rctx(_served()))["permissions"]
    command = "wtx curl backend /items -X POST -d @body.json"
    assert _matches(command, _bash_rules(perms["allow"]))
    assert not _matches(command, _bash_rules(perms["ask"]))


def test_a_read_goes_anywhere_and_a_write_prompts() -> None:
    """Reading the docs is the agent's own business, writing is not.

    `*` matches the empty string, so a rule that names a flag is written
    `*-d *`. Written `* -d *` it needs a literal space before the flag and
    misses `curl -d body url`, where the flag comes first and nothing
    precedes it.
    """
    perms = ClaudeAgent().build_settings(_rctx(_served()))["permissions"]
    allow, ask = _bash_rules(perms["allow"]), _bash_rules(perms["ask"])
    for read in ("curl https://docs.rs/tokio", "curl -sSL https://example.com/x"):
        assert _matches(read, allow), read
        assert not _matches(read, ask), read
    for write in (
        "curl -d @body.json https://example.com/api",
        "curl -X POST https://example.com/api",
        "curl --json '{}' https://example.com/api",
        "curl -T f.txt https://example.com/up",
        "curl -F f=@x https://example.com/up",
        "gh api -X POST /repos/o/r/issues",
        "gh api -f title=x /repos/o/r/issues",
        "wget --post-data=x https://example.com/",
    ):
        assert _matches(write, ask), write


def test_wtx_curl_is_the_only_command_outside_the_sandbox() -> None:
    """The Linux sandbox cannot reach loopback, so a sandboxed wtx curl would
    never reach the worktree's own servers. Plain `curl *` and `docker *` were
    excluded too, and reached every other worktree and every local DB."""
    settings = ClaudeAgent().build_settings(_rctx(_served()))
    assert settings["sandbox"]["excludedCommands"] == ["wtx curl *"]


def test_the_agent_cannot_read_secrets_or_other_worktrees() -> None:
    """Its own worktree lives under <main>/.claude/worktrees, so it is allowed
    back. The Read rules cover the Read tool, which skips the sandbox."""
    settings = ClaudeAgent().build_settings(_rctx(_served()))
    fs = settings["sandbox"]["filesystem"]
    assert fs["denyRead"] == ["/m/secrets", "/m/.claude/worktrees"]
    assert fs["allowRead"] == ["."]
    deny = settings["permissions"]["deny"]
    assert "Read(//m/secrets/**)" in deny
    assert "Read(//m/.claude/worktrees/*/secrets/**)" in deny


@pytest.mark.parametrize(
    "words",
    [
        ["/a", "/b"],
        ["backend", "/a", "backend"],
        ["backend", "http://evil.example"],
        ["backend", "evil.example"],
        ["--connect-to", "x"],
        ["--connect-to=x"],
        ["--resolve", "x"],
        ["-x", "p"],
        ["--proxy", "p"],
        ["-K", "f"],
        ["--config", "f"],
        ["-:"],
        ["--next"],
        ["--url", "u"],
        ["--url=u"],
        ["--unix-socket", "s"],
        ["-L"],
        ["-Ls"],
        ["-sx"],
        ["-X"],
    ],
)
def test_wtx_curl_refuses_anything_that_moves_the_target(words: list[str]) -> None:
    """wtx curl runs outside the sandbox. An extra word reaches curl as a
    second URL, and these flags send the request somewhere else."""
    with pytest.raises(UserError, match="wtx curl|extra word|needs a value"):
        _split_curl_args(words, ["backend", "frontend"])


@pytest.mark.parametrize(
    ("words", "rest", "path"),
    [
        (["-sS"], ["-sS"], "/"),
        (["-X", "POST", "-d", "@x", "/items"], ["-X", "POST", "-d", "@x"], "/items"),
        (["-H", "a: 1", "-H", "b: 2"], ["-H", "a: 1", "-H", "b: 2"], "/"),
        (["--data=x", "/items"], ["--data=x"], "/items"),
        (["-o", "/tmp/out", "/items"], ["-o", "/tmp/out"], "/items"),
        (["frontend", "--silent", "-i"], ["--silent", "-i"], "/"),
    ],
)
def test_wtx_curl_keeps_the_flags_it_allows(words: list[str], rest: list[str], path: str) -> None:
    name, got_path, got_rest = _split_curl_args(words, ["backend", "frontend"])
    assert (got_path, got_rest) == (path, rest)
    assert name == ("frontend" if "frontend" in words else "backend")


def test_the_sandbox_lets_tests_bind_a_local_port() -> None:
    """Go's httptest and every test that serves on 127.0.0.1:0 got "bind:
    operation not permitted" on macOS, so the agent could not run the checks."""
    settings = ClaudeAgent().build_settings(_rctx(_served()))
    assert settings["sandbox"]["network"]["allowLocalBinding"] is True


def _git_config(repo: Path, values: dict[str, str]) -> None:
    """Every key set in the repo itself: the developer's own ~/.gitconfig
    must not decide what a test sees."""
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, value in values.items():
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def _sockets(main: Path) -> list[str] | None:
    ctx = replace(_rctx(_served()), main=main)
    return ClaudeAgent().build_settings(ctx)["sandbox"]["network"].get("allowUnixSockets")


def test_a_repo_signing_with_ssh_reaches_the_ssh_agent(tmp_path, monkeypatch) -> None:
    """The sandbox refuses unix sockets it is not told about, so a repo that
    signs its commits could not commit from the agent at all."""
    _git_config(tmp_path, {"commit.gpgsign": "true", "gpg.format": "ssh"})
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    assert str(tmp_path / "agent.sock") in _sockets(tmp_path)


def test_a_repo_signing_with_gpg_reaches_the_gpg_agent(tmp_path, monkeypatch) -> None:
    repo, bindir = tmp_path / "repo", tmp_path / "bin"
    _git_config(repo, {"commit.gpgsign": "true", "gpg.format": "openpgp"})
    bindir.mkdir()
    gpgconf = bindir / "gpgconf"
    gpgconf.write_text("#!/bin/sh\necho /run/user/1000/gnupg/S.gpg-agent\n")
    gpgconf.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    assert _sockets(repo) == ["/run/user/1000/gnupg/S.gpg-agent"]


def test_a_repo_that_does_not_sign_opens_no_socket(tmp_path, monkeypatch) -> None:
    _git_config(tmp_path, {"commit.gpgsign": "false", "gpg.format": "ssh"})
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    assert _sockets(tmp_path) is None


def test_the_worktree_note_names_the_ports_and_the_logs(tmp_path) -> None:
    """The agent cannot work either out: the ports are picked per worktree and
    the servers run in panes it cannot reach."""
    from wtx import envfile
    from wtx.agents.claude import worktree_rules

    envfile.write_worktree(tmp_path, {"BACKEND_PORT": "18042"}, ["BACKEND_PORT"])
    ctx = replace(_rctx(_served()), root=tmp_path)
    text = worktree_rules(ctx)

    assert "http://127.0.0.1:18042/" in text
    assert ".wt-logs/backend.log" in text
    assert "wtx curl backend" in text
    assert "tail -f" in text  # named as the thing not to do


def test_the_worktree_note_never_says_the_browser_is_no_use(tmp_path) -> None:
    """It used to say Claude in Chrome could not open localhost. That stopped
    being true, the line stayed, and ten worktrees in a row read it and decided
    they had no way to look at their own frontend."""
    from wtx import envfile
    from wtx.agents.claude import worktree_rules

    envfile.write_worktree(tmp_path, {"BACKEND_PORT": "18042"}, ["BACKEND_PORT"])
    ctx = replace(_rctx(_served()), root=tmp_path)
    lines = [
        ln for ln in worktree_rules(ctx).splitlines() if "browser" in ln.lower() or "Chrome" in ln
    ]
    assert lines, "the note has to say the browser works, or nobody tries it"
    for line in lines:
        assert "cannot" not in line and "not a way" not in line, line


def test_the_worktree_note_says_to_read_the_page_and_click_by_ref(tmp_path) -> None:
    """A screenshot and a click at a screen position is slow and misses. The
    note sends the agent to the page tree and to element refs first."""
    from wtx import envfile
    from wtx.agents.claude import worktree_rules

    envfile.write_worktree(tmp_path, {"BACKEND_PORT": "18042"}, ["BACKEND_PORT"])
    ctx = replace(_rctx(_served()), root=tmp_path)
    text = worktree_rules(ctx)

    assert "`read_page`" in text and "`find`" in text
    assert "element ref" in text
    assert "click through the page" not in text


def test_a_worktree_with_no_servers_is_still_told_to_commit(tmp_path) -> None:
    """Agents said "ready to land" with nothing committed, and land refuses a
    dirty worktree. wtx itself has no servers, and its agents did it too."""
    from wtx.agents.claude import worktree_rules

    ctx = replace(_rctx(parse({"repo": {"name": "app"}})), root=tmp_path)
    text = worktree_rules(ctx)
    assert "## Finishing" in text
    assert "commit it on `feat/x`" in text
    assert "## Testing the app" not in text


def test_the_main_checkout_with_no_servers_gets_no_note(tmp_path) -> None:
    """Nothing lands from the main checkout, and nothing to say is better than
    a section saying nothing."""
    from wtx.agents.claude import worktree_rules

    rctx = _rctx(parse({"repo": {"name": "app"}}))
    ctx = replace(rctx, root=tmp_path, main=tmp_path, branch="dev")
    assert worktree_rules(ctx) == ""


def test_every_text_that_says_ready_also_says_commit() -> None:
    from wtx import init as init_mod

    assert "commit the work" in orchestrate.HANDOFF_PROMPT
    assert "commit it and say so" in init_mod.CLAUDE_SECTION


# -- tmux.conf ---------------------------------------------------------------


def test_the_old_picker_and_grid_bindings_are_commented_out() -> None:
    """The monitor is gone, and so is the wtx picker: prefix+s is tmux's own
    again. A `bind s` of the user's own, with no wtx state in it, stays."""
    from wtx import machine

    old_wtx = (
        "bind s choose-tree -wZ -O name -F '#{session_name} #{?#{@wtx_state},[#{@wtx_state}],}'"
    )
    assert machine._is_old_tmux(old_wtx)
    assert machine._is_old_tmux("bind s choose-tree -sZ -O name -F '#{?#{@wtx_state},x,}'")
    assert machine._is_old_tmux("bind g run-shell -b 'wtx monitor --grid'")
    assert not machine._is_old_tmux("bind s choose-tree -wZ -O name")
    for line in machine.TMUX_LINES:
        assert not machine._is_old_tmux(line), line
        assert "bind" not in line
    assert not machine._is_old_tmux(f"# replaced by wtx: {old_wtx}")
    assert not machine._is_old_tmux("bind g display-popup -E htop")


# -- shell completion --------------------------------------------------------

_BASH = Path(__file__).resolve().parents[1] / "src" / "wtx" / "shell" / "wtx.bash"


def _protected_from_completion(tmp_path: Path, toml: str) -> list[str]:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "wtx.toml").write_text(toml)
    out = subprocess.run(
        ["bash", "-c", f"source {_BASH} && _wtx_protected"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


@pytest.mark.parametrize(
    ("toml", "expected"),
    [
        ('[repo]\nprotected_branches = ["main", "dev"]\n', ["main", "dev"]),
        ('[repo]\nprotected_branches = [\n  "main",\n  "dev",\n]\n', ["main", "dev"]),
        ('[repo]\nbase_branch = "dev"\n', ["dev"]),
        ('[repo]\nname = "app"\n', ["main"]),
        ('[repo]\nname = "app"\n[other]\nprotected_branches = ["x"]\n', ["main"]),
    ],
)
def test_completion_reads_protected_branches_like_wtx(tmp_path, toml, expected) -> None:
    """The sed only read a one-line array and had no default, so a wtx.toml
    written over several lines, or with no key at all, offered protected
    branches to wtgo."""
    assert _protected_from_completion(tmp_path, toml) == expected
    assert list(parse(tomllib.loads(toml)).repo.protected_branches) == expected


def test_completion_offers_with_to_go_only(tmp_path) -> None:
    """wtx brief has no --with, so its completion must not offer repo names."""
    _protected_from_completion(tmp_path, '[[repos]]\nname = "k8s"\npath = "../k"\n')

    def complete(*words: str) -> list[str]:
        line = " ".join(f'"{w}"' for w in words)
        script = (
            f"source {_BASH} && COMP_WORDS=({line}) && COMP_CWORD={len(words) - 1}"
            ' && _wtx && printf "%s\\n" "${COMPREPLY[@]}"'
        )
        out = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)
        return out.stdout.split()

    assert complete("wtx", "go", "--with", "") == ["k8s"]
    assert "k8s" not in complete("wtx", "brief", "--with", "")


def test_completion_knows_every_subcommand() -> None:
    import argparse

    from wtx import cli

    action = next(
        a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    text = _BASH.read_text()
    subs = next(ln for ln in text.splitlines() if "local subs=" in ln)
    assert set(action.choices) <= set(subs.split('"')[1].split())


# -- the state files ---------------------------------------------------------


def test_the_state_dir_is_private_without_a_runtime_dir(tmp_path, monkeypatch) -> None:
    """The old fallback was one /tmp/wtx for every user on the machine."""
    import stat
    import tempfile

    from wtx import notify

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)  # forget the cached value
    d = notify.state_dir()
    assert d == tmp_path / f"wtx-{os.getuid()}"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700


def test_two_sessions_never_share_a_state_file(tmp_path, monkeypatch) -> None:
    """`/` and `-` both became `-`, so feat/login and feat-login wrote the same
    file and one session showed the other's state."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    a, b = "app/feat/login", "app/feat-login"
    assert notify.safe_name(a) != notify.safe_name(b)
    notify.write_state(a, "permission")
    notify.write_state(b, "idle")
    assert notify.read_state(a)["state"] == "permission"
    assert notify.read_state(b)["state"] == "idle"
    assert set(notify.all_states()) == {a, b}


def test_a_state_file_from_an_older_wtx_is_read_and_cleared(tmp_path, monkeypatch) -> None:
    """After an upgrade, a waiting session must not stay waiting for ever
    because its file has the old name."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    old = notify.state_dir() / "app-feat-login.json"
    old.write_text(json.dumps({"session": "app/feat/login", "state": "permission"}))
    assert notify.read_state("app/feat/login")["state"] == "permission"
    assert notify.read_state("app/feat-login") == {}  # not its file
    notify.clear_state("app/feat-login")
    assert old.exists()
    notify.clear_state("app/feat/login")
    assert not old.exists()


# -- the desktop notification ------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "/org/freedesktop/Notifications: org.freedesktop.Notifications"
            ".NotificationClosed (uint32 7, uint32 2)",
            2,
        ),
        (
            "/org/freedesktop/Notifications: org.freedesktop.Notifications"
            ".NotificationClosed (uint32 7, uint32 3)",
            3,
        ),
        (
            "/org/freedesktop/Notifications: org.freedesktop.Notifications"
            ".NotificationClosed (uint32 8, uint32 2)",
            0,
        ),
        (
            "/org/freedesktop/Notifications: org.freedesktop.Notifications"
            ".ActionInvoked (uint32 7, 'default')",
            0,
        ),
        ("", 0),
    ],
)
def test_the_close_reason_is_read_from_the_bus(line: str, expected: int) -> None:
    from wtx import notify

    assert notify.closed_reason(line, "7") == expected


def test_only_a_click_counts_as_a_click() -> None:
    """Reason 3 is wtx closing the notification itself. Acting on it would
    send the client to a session the moment the agent starts working again."""
    from wtx import notify

    assert notify.CLOSED_BY_USER == 2


def test_the_desktop_entry_can_be_forced(monkeypatch) -> None:
    """The guess reads PATH, which is wrong on a machine with two terminals."""
    from wtx import notify

    monkeypatch.setenv("WTX_DESKTOP_ENTRY", "com.mitchellh.ghostty")
    assert notify._desktop_entry() == "com.mitchellh.ghostty"
    monkeypatch.setenv("WTX_DESKTOP_ENTRY", "  ")
    monkeypatch.setattr(notify, "which", lambda name: "/usr/bin/x" if name == "kitty" else None)
    assert notify._desktop_entry() == "kitty"
    monkeypatch.setattr(notify, "which", lambda name: None)
    assert notify._desktop_entry() == ""


def test_the_banner_carries_no_action(monkeypatch) -> None:
    """A notification with a default action makes GNOME emit ActionInvoked and
    nothing else. Without one it raises the app named by desktop-entry, which
    is the whole point: the right workspace, not just the right session."""
    from wtx import notify

    seen: list[list[str]] = []

    class Done:
        stdout = "12\n"

    monkeypatch.setattr(notify, "_desktop_entry", lambda: "org.gnome.Terminal")
    monkeypatch.setattr(notify.subprocess, "run", lambda args, **kw: seen.append(args) or Done())
    assert notify._send("app/feat-x", "permission", "", "") == ("12", "12\n")
    args = seen[0]
    assert "-A" not in args
    assert "string:desktop-entry:org.gnome.Terminal" in args
    assert "-e" not in args, "a waiting session belongs in the list"

    # The fallback for a machine with no bus to watch is the one that asks for
    # an action, and it pays for it with the focus.
    notify._send("app/feat-x", "permission", "", "", action=True)
    assert "-A" in seen[1]

    seen.clear()
    notify._send("app/feat-x", "stop", "", "12")
    assert "-e" in seen[0], "a finished run is a banner, not a list entry"
    assert seen[0][seen[0].index("-r") + 1] == "12"


def test_no_tmux_socket_is_not_a_sandbox(monkeypatch) -> None:
    """After a reboot there is no socket at all, and tmux says "error
    connecting ... (No such file or directory)", not "no server running". wtx
    took that for a sandbox and told the user to run it from a real terminal,
    which is what they were doing."""
    from wtx import tmux

    def answers(err: str, code: int = 1):
        return lambda cmd, **kw: (code, "", err)

    monkeypatch.setattr(
        tmux,
        "capture_code",
        answers("error connecting to /tmp/tmux-1000/default (No such file or directory)"),
    )
    assert tmux.server_status()[0] == "absent"
    assert tmux.server_reachable()

    monkeypatch.setattr(
        tmux, "capture_code", answers("no server running on /tmp/tmux-1000/default")
    )
    assert tmux.server_status()[0] == "absent"
    assert tmux.server_reachable()

    monkeypatch.setattr(tmux, "capture_code", answers("", code=0))
    assert tmux.server_status()[0] == "up"
    assert tmux.server_reachable()


def test_only_a_permission_error_blames_the_sandbox(monkeypatch) -> None:
    """The sandbox advice is right for a blocked socket and wrong for anything
    else, so an error wtx does not know is passed on as tmux worded it."""
    from wtx import tmux

    def answers(err: str):
        return lambda cmd, **kw: (1, "", err)

    blocked = "error connecting to /tmp/tmux-1000/default (Operation not permitted)"
    monkeypatch.setattr(tmux, "capture_code", answers(blocked))
    state, err = tmux.server_status()
    assert state == "blocked"
    assert not tmux.server_reachable()
    assert "real terminal" in tmux.server_remedy(state, err)

    odd = "error connecting to /tmp/tmux-1000/default (Connection timed out)"
    monkeypatch.setattr(tmux, "capture_code", answers(odd))
    state, err = tmux.server_status()
    assert state == "unknown"
    assert not tmux.server_reachable()
    assert tmux.server_remedy(state, err) == f"tmux said: {odd}"


# -- review --------------------------------------------------------------------

SIDECAR = {
    "version": 1,
    "summary": "Add a health endpoint.\n\nChecked: pytest, all pass.",
    "files": [
        {
            "path": "backend/app.py",
            "summary": "the route",
            "annotations": [{"newRange": [3, 5], "summary": "new route", "author": "claude"}],
        }
    ],
}


def test_the_claude_review_is_a_forked_headless_turn() -> None:
    """Not forked, the run writes into the live pane's transcript. Saved, the
    pane's next `claude --continue` picks the review instead of the work."""
    cfg = _orchestrated()
    argv = ClaudeAgent().review_cmd(_rctx(cfg), prompt="write the notes")
    assert argv[:2] == ["claude", "-p"]
    for flag in ("--continue", "--fork-session", "--no-session-persistence"):
        assert flag in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == "opus"
    assert json.loads(argv[argv.index("--settings") + 1]) == {"disableAllHooks": True}
    assert argv[-1] == "write the notes"


def test_the_claude_review_tools_do_not_swallow_the_prompt() -> None:
    """--allowedTools takes several values. Right before the prompt, it would
    take the prompt as one more tool and the run would have none."""
    argv = ClaudeAgent().review_cmd(_rctx(_orchestrated()), prompt="p")
    i = argv.index("--allowedTools")
    j = next(k for k in range(i + 1, len(argv)) if argv[k].startswith("--"))
    assert argv[i + 1 : j] and all(a.startswith("Bash(git ") for a in argv[i + 1 : j])
    assert j < len(argv) - 1


def test_the_claude_review_answer_is_read_from_its_json() -> None:
    agent = ClaudeAgent()
    structured = json.dumps({"result": "", "structured_output": SIDECAR})
    assert json.loads(agent.review_result(structured)) == SIDECAR
    assert agent.review_result(json.dumps({"result": "the text"})) == "the text"
    assert agent.review_result("not json") == "not json"


def test_the_opencode_review_forks_and_keeps_the_model_rule() -> None:
    """Same rule as launch_cmd: with orchestration, -m would beat the config."""
    from wtx.agents.opencode import OpencodeAgent

    agent = OpencodeAgent()
    argv = agent.review_cmd(_rctx(_oc_orchestrated()), prompt="p")
    assert argv[:6] == ["opencode", "run", "-c", "--fork", "--format", "json"]
    assert "-m" not in argv
    assert argv[-1] == "p"
    plain = parse({"agent": {"tool": "opencode", "llm": "qwen", "opencode": {"provider": "rcp"}}})
    argv = agent.review_cmd(_rctx(plain), prompt="p")
    assert argv[argv.index("-m") + 1] == "rcp/qwen"


def test_the_opencode_review_answer_is_its_text_parts() -> None:
    from wtx.agents.opencode import OpencodeAgent

    lines = [
        {"type": "step_start", "part": {}},
        {"type": "text", "part": {"text": '{"version": 1,'}},
        {"type": "text", "part": {"text": '"summary": "s", "files": []}'}},
        {"type": "step_finish", "part": {}},
    ]
    stdout = "\n".join(json.dumps(x) for x in lines)
    assert OpencodeAgent().review_result(stdout) == '{"version": 1,\n"summary": "s", "files": []}'


def test_the_sidecar_is_found_in_prose_and_fences() -> None:
    from wtx import review

    text = f"Here are the notes.\n```json\n{json.dumps(SIDECAR)}\n```\nDone."
    assert review.extract_sidecar(text) == SIDECAR
    with pytest.raises(review.ReviewError, match="no JSON"):
        review.extract_sidecar("I could not run git diff.")


def test_the_review_prompt_asks_what_was_checked() -> None:
    """The reviewer must know what the agent ran, or that it ran nothing. It
    goes in the summary: hunk reads the sidecar, so no new key."""
    from wtx import review

    prompt = review.REVIEW_PROMPT.format(rng="origin/dev...HEAD", author="claude")
    assert "git diff origin/dev...HEAD" in prompt
    assert "Checked:" in prompt and "Checked: nothing." in prompt
    assert set(review.SIDECAR_SCHEMA["properties"]) == {"version", "summary", "files"}


def test_a_sidecar_hunk_would_refuse_is_caught() -> None:
    """hunk refuses the whole file on one bad range. Better said by wtx than
    by a hunk that opens and dies."""
    from wtx import review

    assert review.validate(SIDECAR) == []

    def with_note(**note) -> dict:
        data = json.loads(json.dumps(SIDECAR))
        data["files"][0]["annotations"] = [{"summary": "s", **note}]
        return data

    assert review.validate(with_note()) == ["backend/app.py note 1 has no newRange"]
    assert "not two whole numbers" in review.validate(with_note(newRange=[3]))[0]
    assert "from 1 up" in review.validate(with_note(newRange=[5, 3]))[0]
    assert review.validate(with_note(oldRange=[4, 6])) == []  # only removed lines
    assert review.validate({"version": 1, "summary": "", "files": []}) == ["no summary", "no files"]


def test_review_files_are_not_mistaken_for_states(tmp_path, monkeypatch) -> None:
    """`wtx status` and the status line read every *.json in the state dir as
    a session. A review there would show as a session that does not exist."""
    from wtx import notify, review

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    review.save("app/feat/x", SIDECAR, head="abc", rng="origin/dev...HEAD", agent="claude")
    for f in (review.sidecar_file("app/feat/x"), review.meta_file("app/feat/x")):
        assert f.is_file()
        assert not f.name.endswith(".json")
    assert notify.all_states() == {}


def test_a_review_goes_stale_when_the_branch_moves(tmp_path, monkeypatch) -> None:
    from wtx import review

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    rng = "origin/dev...HEAD"
    assert review.status("s", "abc", rng) == "none"
    review.save("s", SIDECAR, head="abc", rng=rng, agent="claude")
    assert review.status("s", "abc", rng) == "ok"
    assert review.status("s", "def", rng) == "stale"
    assert review.status("s", "abc", "main...HEAD") == "stale"
    review.clear("s")
    assert review.status("s", "abc", rng) == "none"


def test_hunk_notes_become_one_message() -> None:
    from wtx import review

    text = review.format_notes(
        [
            {"file": "a.py", "line": 12, "text": "rename this"},
            {"file": "b.py", "line": None, "text": "why two calls?\nOne is enough."},
        ]
    )
    assert text.splitlines() == [
        "Review notes from hunk, 2 items. Fix each one in this conversation:",
        "- a.py:12 rename this",
        "- b.py why two calls?",
        "  One is enough.",
    ]


def test_a_hook_leaves_the_agents_conversation_behind(tmp_path, monkeypatch) -> None:
    """A build brief resumes it. Settle must not clear it: an agent at work
    has no state and still has a conversation. Teardown does."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(notify, "session_for", lambda where: "app/feat/x")
    monkeypatch.setattr(notify, "_spawn_desktop", lambda *a, **k: None)
    monkeypatch.setattr(notify.tmux, "available", lambda: False)
    payload = {"cwd": str(tmp_path), "session_id": "conv-3"}
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: payload)
    assert notify.handle("permission", cwd=tmp_path) == 0
    assert notify.conversation("app/feat/x") == "conv-3"
    notify.settle("app/feat/x")
    assert notify.read_state("app/feat/x") == {}
    assert notify.conversation("app/feat/x") == "conv-3"
    notify.forget_conversation("app/feat/x")
    assert notify.conversation("app/feat/x") == ""


def test_a_headless_run_leaves_the_session_state_alone(tmp_path, monkeypatch) -> None:
    """The review run is the same agent with the same hooks. Its Stop would
    say the session waits on the human, and could fire a pending handoff."""
    from wtx import notify

    def boom(*args, **kwargs):
        raise AssertionError("a headless hook looked at the session")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(notify, "session_for", lambda where: "app/feat/x")
    monkeypatch.setattr(notify, "_spawn_desktop", boom)
    monkeypatch.setattr(orchestrate.context, "load", boom)
    monkeypatch.setenv(notify.HEADLESS_ENV, "1")
    assert notify.handle("stop", cwd=tmp_path) == 0
    assert notify.all_states() == {}
    payload = {"cwd": str(tmp_path), "session_id": "c", "tool_input": {"plan": "p"}}
    assert orchestrate.capture(payload) == ""


def _stub_repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "tracked.txt").write_text("content\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.org", "-c", "user.name=T", "commit", "-qm", "x"],
        cwd=root,
        check=True,
    )
    return root


def _sandbox_stubs(root: Path) -> None:
    """What the Claude Code sandbox leaves: empty files, some in a folder git
    would fold into one status line."""
    (root / ".bashrc").write_text("")
    (root / ".mcp.json").write_text("")
    (root / ".claude" / ".claude").mkdir(parents=True)
    (root / ".claude" / ".claude" / "settings.json").write_text("")


def test_empty_untracked_files_do_not_make_a_checkout_dirty(tmp_path: Path) -> None:
    from wtx import git

    root = _stub_repo(tmp_path)
    _sandbox_stubs(root)
    assert git.is_clean(root)
    assert len(git.empty_untracked(root)) == 3


def test_an_untracked_file_with_content_is_still_dirty(tmp_path: Path) -> None:
    from wtx import git

    root = _stub_repo(tmp_path)
    _sandbox_stubs(root)
    (root / "notes.txt").write_text("forgot to commit\n")
    assert not git.is_clean(root)


def test_a_tracked_file_made_empty_is_still_dirty(tmp_path: Path) -> None:
    from wtx import git

    root = _stub_repo(tmp_path)
    (root / "tracked.txt").write_text("")
    assert not git.is_clean(root)
    assert git.empty_untracked(root) == []


@pytest.mark.parametrize(
    ("keys", "enter"),
    [(b"\r", True), (b"\n", True), (b"xy\r", True), (b"q", False), (b"\x1b", False)],
)
def test_the_land_window_takes_one_key(keys: bytes, enter: bool, monkeypatch) -> None:
    """On a real terminal: no Enter after the key, and a stray key is not a
    yes. A key typed before the question is dropped. The terminal mode is
    given back after."""
    import pty
    import signal
    import sys
    import termios
    import threading
    import time

    from wtx import land

    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    os.write(master, b"\r")  # typed while the land ran
    time.sleep(0.05)  # the kernel queues it before the question flushes it

    def type_keys() -> None:
        # Once the question is asked, that is once the terminal left line mode.
        deadline = time.time() + 5
        while termios.tcgetattr(slave)[3] & termios.ICANON and time.time() < deadline:
            time.sleep(0.01)
        os.write(master, keys)

    with os.fdopen(slave, "r", closefd=False) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        typist = threading.Thread(target=type_keys)
        typist.start()
        old = signal.signal(signal.SIGALRM, lambda *a: pytest.fail("waited for a key"))
        signal.alarm(5)
        try:
            assert land._wait_for_enter() is enter
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
            typist.join()
        assert termios.tcgetattr(slave) == before
    os.close(slave)
    os.close(master)


# -- a Claude session outside tmux ---------------------------------------------


def _plain_hooks(tmp_path: Path, monkeypatch, payload: dict):
    """notify.handle for an agent in no tmux session. The banner is recorded,
    not forked, and the agent process is not looked up."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(notify, "session_for", lambda where: "")
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: payload)
    monkeypatch.setattr(notify, "agent_pid", lambda: (0, 0))
    monkeypatch.setattr(notify.tmux, "available", lambda: False)
    banners: list[tuple] = []
    monkeypatch.setattr(notify, "_spawn_desktop", lambda *a, **k: banners.append((a, k)))
    return notify, banners


def _boom(*args, **kwargs):
    raise AssertionError("called for a plain session")


def test_live_states_keeps_a_plain_session_that_tmux_does_not_know(tmp_path, monkeypatch) -> None:
    """live_states drops every state with no tmux session of that name. A
    plain session has none by definition, and must stay."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(notify.tmux, "available", lambda: True)
    monkeypatch.setattr(notify.tmux, "list_sessions", lambda: ["app/feat-up"])
    notify.write_state("app/feat-up", "idle")
    notify.write_state("app/feat-gone", "idle")
    notify.write_state(notify.plain_name("c1"), "idle", cwd=str(tmp_path))
    assert set(notify.live_states()) == {"app/feat-up", "plain:c1"}
    assert notify.read_state("app/feat-gone") == {}  # a dead tmux session still goes


def test_a_plain_session_leaves_the_list_when_it_ends(tmp_path, monkeypatch) -> None:
    payload = {"cwd": str(tmp_path), "session_id": "c1", "message": "Claude waits"}
    notify, banners = _plain_hooks(tmp_path, monkeypatch, payload)
    assert notify.handle("idle") == 0
    rows = notify.waiting()
    assert [(r["session"], r["state"], r["cwd"]) for r in rows] == [
        ("plain:c1", "idle", str(tmp_path))
    ]
    assert banners[0][0][0] == "plain:c1"  # the key of the banner...
    assert banners[0][1]["title"] == tmp_path.name  # ...and what it shows
    assert notify.handle("end") == 0
    assert notify.waiting() == []
    assert notify.all_states() == {}


def test_a_plain_session_whose_agent_is_gone_leaves_the_list(tmp_path, monkeypatch) -> None:
    """SessionEnd does not fire on a kill or a crash. The process does say it."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(notify.tmux, "available", lambda: False)
    processes = {100: ("claude", 1, 555)}
    monkeypatch.setattr(notify, "_read_stat", lambda pid: processes.get(pid))
    monkeypatch.setattr(notify, "_pid_namespace", lambda: "pid:[1]")

    def plain(conversation: str, **extra) -> None:
        notify.write_state(notify.plain_name(conversation), "idle", cwd="/x", **extra)

    plain("alive", pid=100, born=555, pidns="pid:[1]")
    plain("reused", pid=100, born=444, pidns="pid:[1]")  # same pid, another process
    plain("dead", pid=200, born=555, pidns="pid:[1]")
    plain("no-proc", pid=0, born=0, pidns="")  # written with no /proc: only SessionEnd
    plain("sandboxed", pid=200, born=555, pidns="pid:[2]")  # the reader cannot see it
    assert set(notify.live_states()) == {"plain:alive", "plain:no-proc", "plain:sandboxed"}
    assert notify.read_state("plain:dead") == {}
    assert notify.read_state("plain:reused") == {}


def test_a_plain_session_gets_no_nudge_no_handoff_no_auto_land(
    tmp_path, monkeypatch, capsys
) -> None:
    """They are about a wtx worktree and its tmux session. The hook returns
    before them, and keeps nothing but the state."""
    from wtx import autoland

    payload = {"cwd": str(tmp_path), "session_id": "c1", "message": "allow Bash?"}
    notify, _ = _plain_hooks(tmp_path, monkeypatch, payload)
    monkeypatch.setattr(notify, "commit_nudge", _boom)
    monkeypatch.setattr(notify, "remember_conversation", _boom)
    monkeypatch.setattr(notify, "mark_busy", _boom)
    monkeypatch.setattr(orchestrate, "drain", _boom)
    monkeypatch.setattr(autoland, "resume", _boom)
    for state in ("start", "running", "stop", "idle", "permission"):
        assert notify.handle(state) == 0
    assert capsys.readouterr().out == ""  # no block decision printed
    assert notify.read_state("plain:c1")["state"] == "permission"
    assert sorted(f.name for f in notify.state_dir().iterdir()) == ["plain%3Ac1.json"]


def test_a_plan_accepted_outside_tmux_is_not_handed_over(wtx_repo: Path, fake_bin: Path) -> None:
    """The ExitPlanMode hook is the other way to a handoff. With no tmux
    session there is no pane to respawn, so no record is written."""
    cfg = wtx_repo / "wtx.toml"
    text = cfg.read_text()
    assert "[agent.orchestration]\nenabled = false" in text
    cfg.write_text(
        text.replace(
            "[agent.orchestration]\nenabled = false", "[agent.orchestration]\nenabled = true"
        )
    )
    payload = {
        "cwd": str(wtx_repo),
        "session_id": "c1",
        "tool_name": "ExitPlanMode",
        "tool_input": {"plan": "1. do it\n\nwtx-effort: xhigh\n"},
    }
    assert orchestrate.capture(payload) == ""
    assert list(orchestrate.record_file("x").parent.glob("*.handoff")) == []


def test_a_wtx_session_keeps_its_state_as_it_was(tmp_path, monkeypatch) -> None:
    """Same file, the same four fields, the tmux option. And the end of its
    agent changes nothing: land.finish writes "landed" just before it."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(notify, "session_for", lambda where: "app/feat/x")
    monkeypatch.setattr(notify, "payload_from_stdin", lambda: {"session_id": "conv-1"})
    monkeypatch.setattr(notify, "_spawn_desktop", lambda *a, **k: None)
    monkeypatch.setattr(orchestrate, "drain", lambda session: False)
    monkeypatch.setattr(notify.tmux, "available", lambda: True)
    options: list[tuple] = []
    monkeypatch.setattr(notify.tmux, "set_session_option", lambda *a: options.append(a))

    assert notify.handle("idle", cwd=tmp_path) == 0
    path = tmp_path / "wtx" / "app%2Ffeat%2Fx.json"
    assert set(json.loads(path.read_text())) == {"session", "state", "since", "message"}
    assert options == [("app/feat/x", "@wtx_state", "idle")]

    before = sorted(f.name for f in path.parent.iterdir())
    text = path.read_text()
    assert notify.handle("end", cwd=tmp_path) == 0
    assert path.read_text() == text
    assert sorted(f.name for f in path.parent.iterdir()) == before
    assert notify.conversation("app/feat/x") == "conv-1"
    assert len(options) == 1


def test_a_plain_key_never_reaches_tmux(tmp_path, monkeypatch) -> None:
    """tmux reads `=plain:<id>` as session "plain", window "<id>". A real
    session called plain would get the mark, or be raised by a click."""
    from wtx import notify

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    for name in ("available", "cmd", "out", "has_session", "set_session_option"):
        monkeypatch.setattr(notify.tmux, name, _boom)
    opened: list[list[str]] = []
    monkeypatch.setattr(notify, "_open_terminal", opened.append)
    notify.write_state("plain:c1", "idle")
    notify.settle("plain:c1")
    assert notify.read_state("plain:c1") == {}
    notify._open_session("plain:c1", "/some/dir")
    assert "/some/dir" in opened[0][-1]


def test_the_end_of_a_session_removes_the_state_before_the_banner(tmp_path, monkeypatch) -> None:
    """SessionEnd hooks get 1.5 s, and closing the banner calls gdbus. The
    state file is what the list reads, so it goes first."""
    notify, _ = _plain_hooks(tmp_path, monkeypatch, {"cwd": str(tmp_path), "session_id": "c1"})
    seen: list[bool] = []
    monkeypatch.setattr(
        notify, "close_desktop", lambda s: seen.append(notify.state_file(s).exists())
    )
    notify.handle("idle")
    notify.handle("end")
    assert seen == [False]


def test_the_agent_pid_is_found_above_the_hook_shell(monkeypatch) -> None:
    """Claude Code runs a hook with `sh -c`: the parent can be a shell that is
    gone as soon as the hook ends."""
    from wtx import notify

    processes = {50: ("sh", 40, 1), 40: ("claude", 30, 777), 30: ("bash", 1, 2)}
    monkeypatch.setattr(notify, "_read_stat", lambda pid: processes.get(pid))
    monkeypatch.setattr(notify.os, "getppid", lambda: 50)
    assert notify.agent_pid() == (40, 777)
    monkeypatch.setattr(notify.os, "getppid", lambda: 40)  # sh exec'd the hook
    assert notify.agent_pid() == (40, 777)
    processes.update({60: ("sh", 61, 1), 61: ("sh", 62, 1), 62: ("sh", 63, 1), 63: ("sh", 1, 1)})
    monkeypatch.setattr(notify.os, "getppid", lambda: 60)
    assert notify.agent_pid() == (0, 0)  # only shells: no answer beats a wrong one
    monkeypatch.setattr(notify, "_read_stat", lambda pid: None)  # no /proc
    assert notify.agent_pid() == (0, 0)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_proc_stat_is_read_after_the_last_bracket() -> None:
    from wtx import notify

    name, parent, born = notify._read_stat(os.getpid())
    assert parent == os.getppid()
    assert name and born > 0


def test_waiting_puts_the_longest_wait_first(tmp_path, monkeypatch) -> None:
    from wtx import notify
    from wtx.cli import _waited

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(notify.tmux, "available", lambda: False)
    clock = iter([100.0, 50.0, 200.0])
    monkeypatch.setattr(notify.time, "time", lambda: next(clock))
    notify.write_state("app/feat-new", "idle")
    notify.write_state("plain:c1", "permission", cwd=str(tmp_path / "code" / "x"))
    notify.write_state("app/feat-done", "stop")

    rows = notify.waiting()
    assert [(r["session"], r["label"]) for r in rows] == [
        ("plain:c1", "~/code/x"),
        ("app/feat-new", "app/feat-new"),
    ]
    assert [r["session"] for r in notify.waiting(everything=True)][-1] == "app/feat-done"
    line = notify.status_line()
    assert "~/code/x" in line
    assert "plain:" not in line
    assert [_waited(s) for s in (45, 720, 7500, 3 * 86400)] == ["45s", "12m", "2h05", "3d"]


def test_the_session_end_hook_is_installed_and_parses() -> None:
    from wtx.cli import build_parser

    fragment = ClaudeAgent().hook_fragment()
    assert fragment["SessionEnd"][0]["hooks"][0]["command"] == "wtx notify end"
    assert build_parser().parse_args(["notify", "end"]).state == "end"
    assert build_parser().parse_args(["waiting", "--all", "--json"]).all


# -- servers on demand ----------------------------------------------------------


def _lazy(*, also_running: bool = False) -> config.WtxConfig:
    panes = [
        {"name": "agent", "role": "agent"},
        {"name": "backend", "role": "server", "cmd": "run", "log": True, "on_demand": True},
    ]
    if also_running:
        panes.append({"name": "frontend", "role": "server", "cmd": "dev", "log": True})
    return parse(
        {
            "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
            "ports": {"family": [{"name": "backend", "main": 8000}]},
            "panes": {"pane": panes},
        }
    )


def test_on_demand_is_read_and_off_by_default() -> None:
    assert [p.name for p in _lazy(also_running=True).panes.on_demand] == ["backend"]
    assert [p.name for p in _lazy(also_running=True).panes.always_on] == ["frontend"]
    assert not _served().panes.on_demand
    assert validate(_lazy()) == []


@pytest.mark.parametrize("role", ["agent", "shell"])
def test_on_demand_is_only_for_a_server(role: str) -> None:
    cfg = parse(
        {
            "panes": {
                "pane": [
                    {"name": "agent", "role": "agent", "on_demand": role == "agent"},
                    {"name": "shell", "role": "shell", "on_demand": role == "shell"},
                ]
            }
        }
    )
    assert any(f"pane {role} has on_demand" in p for p in validate(cfg))


def test_on_demand_must_be_a_real_bool() -> None:
    """bool("false") is True: a quoted value would start nothing, in silence."""
    with pytest.raises(config.ConfigError):
        parse(
            {"panes": {"pane": [{"name": "b", "role": "server", "cmd": "x", "on_demand": "false"}]}}
        )


def test_both_baselines_let_the_agent_start_a_server_with_no_prompt() -> None:
    """wtx start runs in the sandbox: it only drops a file the pane waits for.
    The excluded list stays `wtx curl *` alone, see the test above."""
    from wtx.agents.opencode import OpencodeAgent

    settings = ClaudeAgent().build_settings(_rctx(_lazy()))
    assert "Bash(wtx start *)" in settings["permissions"]["allow"]
    assert not _matches("wtx start backend", _bash_rules(settings["permissions"]["ask"]))
    assert settings["sandbox"]["excludedCommands"] == ["wtx curl *"]
    bash = OpencodeAgent().build_settings(_rctx(_lazy()))["permission"]["bash"]
    assert bash["wtx start *"] == "allow"


def _rules_in(tmp_path: Path, cfg: config.WtxConfig) -> str:
    from wtx.agents.claude import worktree_rules

    (tmp_path / ".env.worktree").write_text("BACKEND_PORT=18000\n")
    rctx = replace(_rctx(cfg), root=tmp_path, main=tmp_path / "main")
    return worktree_rules(rctx)


def test_the_rules_say_which_servers_wait_and_how_to_start_them(tmp_path: Path) -> None:
    rules = _rules_in(tmp_path, _lazy())
    assert "## Servers that are not started" in rules
    assert "- `backend`" in rules
    assert "wtx start backend" in rules
    # Nothing runs: "already running" would send the agent to a dead port.
    assert "already running" not in rules
    assert "cannot see or reach" in rules


def test_the_rules_keep_the_running_servers_apart(tmp_path: Path) -> None:
    rules = _rules_in(tmp_path, _lazy(also_running=True))
    assert "wtx start backend" in rules
    assert "The other servers are already running" in rules


def test_the_rules_do_not_change_without_on_demand(tmp_path: Path) -> None:
    rules = _rules_in(tmp_path, _served())
    assert "The dev servers are already running" in rules
    assert "wtx start" not in rules


def test_init_writes_on_demand_back() -> None:
    """A re-run of `wtx init` writes wtx.toml again from the answers: a key it
    drops is a server that starts with the session again, in silence."""
    from wtx import init as init_mod

    answers = {
        "repo": {"name": "app", "base_branch": "dev", "protected_branches": ["dev"]},
        "panes": {
            "pane": [
                {"name": "agent", "role": "agent"},
                {"name": "backend", "role": "server", "cmd": "run", "on_demand": True},
            ]
        },
    }
    text = init_mod.render_toml(answers)
    cfg = parse(tomllib.loads(text))
    assert [p.name for p in cfg.panes.on_demand] == ["backend"]
    assert "wtx start backend" in init_mod.claude_section(answers)


def test_a_long_brief_is_text_and_not_a_path(tmp_path: Path) -> None:
    """--prompt is a file or the text itself. To know which, wtx stats it.

    A brief of several lines is longer than a file name may be, and stat
    then raises OSError (errno 36) instead of saying "no such file". wtx
    crashed after the worktree was made, before the brief was written.
    """
    from wtx.cli import PROMPT_FILE, _write_prompt

    cfg = parse({})
    brief = "Add a view for the team lead.\n" * 20
    _write_prompt(tmp_path, brief, cfg)
    assert (tmp_path / PROMPT_FILE).read_text().startswith(brief)

    path = tmp_path / "brief.md"
    path.write_text("from a file\n")
    _write_prompt(tmp_path, str(path), cfg)
    assert (tmp_path / PROMPT_FILE).read_text().startswith("from a file\n")
