# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Tests for claude_sync.preview: `status`, `diff` and `sync|pull --dry-run`.

They run the real sync code against a throwaway copy of the clone and the
live config, so the checks here are: nothing real changes (homes,
~/.claude.json, the clone with its .git, origin), nothing reaches the
network or gh, and what the preview lists is what the real run then does.
Placeholder hostnames only: this file is published.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers import git, has_ref, make_dir_link, rev

from claude_sync import cli, doctor, gitflow, mcpsync, pr, preview, tools, util

TOKEN = "gh" + "p_" + "A1b2" * 9  # built at runtime: never a literal token in the source
SB = "sync/host-a"
CONF = "PRIMARY_PROJECT_PATH=/home/user/project\n"


# ── helpers ───────────────────────────────────────────────────────────────


def tree_bytes(root: Path) -> dict[str, object]:
    """Every entry under root: file bytes and mode, link targets, folders.
    Links are recorded, never followed."""
    found: dict[str, object] = {}
    if not os.path.lexists(root):
        return found
    if root.is_file():
        return {".": root.read_bytes()}
    for dirpath, dirs, files in os.walk(root):
        base = Path(dirpath)
        for name in list(dirs):
            p = base / name
            if p.is_symlink() or p.is_junction():
                found[str(p.relative_to(root))] = ("link", os.readlink(p))
                dirs.remove(name)
            else:
                found[str(p.relative_to(root))] = "dir"
        for name in files:
            p = base / name
            if p.is_symlink():
                found[str(p.relative_to(root))] = ("link", os.readlink(p))
            else:
                found[str(p.relative_to(root))] = (p.read_bytes(), os.lstat(p).st_mode)
    return found


def world_state(world, m) -> dict[str, object]:
    """Real homes, ~/.claude.json, the clone (including .git) and origin."""
    return {
        "claude": tree_bytes(m.claude),
        "agents": tree_bytes(m.agents),
        "claude.json": tree_bytes(m.claude.parent / ".claude.json"),
        "repo": tree_bytes(m.repo),
        "origin": tree_bytes(world.origin),
        "gh": world.gh_log.read_bytes(),
    }


def _git_sub(argv: list[str]) -> tuple[str, str]:
    """(the -C folder, the git subcommand) of a git argv."""
    where, i = "", 1
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in ("-c", "-C"):
            if argv[i] == "-C":
                where = argv[i + 1]
            i += 2
        else:
            i += 1
    return where, (argv[i] if i < len(argv) else "")


# Read-only git subcommands the preview may run on the real clone.
_REAL_OK = {"rev-parse", "symbolic-ref", "config", "ls-files", "remote", "show", "cat-file", "--version"}


@contextmanager
def watched(world, m, monkeypatch, tmp_path):
    """Runs the body as a preview must: afterwards the world is byte-identical,
    no scratch folder is left, os.environ and tempfile.tempdir are as before,
    and nothing fetched, locked, pushed or asked gh."""
    before = world_state(world, m)
    scratch_parent = tmp_path / "tmpdir"
    scratch_parent.mkdir(exist_ok=True)
    calls: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy(argv, *args, **kwargs):
        calls.append([os.fspath(a) for a in argv])
        return real_popen(argv, *args, **kwargs)

    def forbidden(name):
        def boom(*_a, **_k):
            raise AssertionError(f"a preview called {name}")

        return boom

    with monkeypatch.context() as mp:
        mp.setattr(tempfile, "tempdir", str(scratch_parent))
        env_before = dict(os.environ)
        for mod, name in (
            (pr, "_gh"), (pr, "gh_sync_pr_state"), (pr, "do_push"), (pr, "ensure_pr"),
            (doctor, "auto_install_plugins"), (doctor, "repin_marketplaces"), (doctor, "install_plugins"),
            (tools, "install_gh_tools"), (tools, "install_npm_tools"),
            (gitflow, "begin_sync"), (gitflow, "acquire_lock"), (gitflow, "integrate_current_branch"),
        ):
            mp.setattr(mod, name, forbidden(name))
        mp.setattr(subprocess, "Popen", spy)
        yield calls
        assert dict(os.environ) == env_before
        assert tempfile.tempdir == str(scratch_parent)
    assert os.listdir(scratch_parent) == [], "a scratch folder was left behind"
    after = world_state(world, m)
    for key in before:
        assert after[key] == before[key], f"the preview changed {key}"
    real = str(m.repo)
    for argv in calls:
        assert not argv[0].endswith(("gh", "gh.py", "gh.exe")), argv
        if Path(argv[0]).name.lower().startswith("git"):
            where, sub = _git_sub(argv)
            assert sub not in ("push", "ls-remote", "pull", "gc", "maintenance"), argv
            assert "set-head" not in argv, argv
            if sub == "fetch":
                assert where and where != real and not where.startswith(real + os.sep), argv
            if where == real:
                assert sub in _REAL_OK, argv
                if sub == "config":
                    assert any(a.startswith("--get") for a in argv), argv
                if sub == "remote":
                    assert "get-url" in argv, argv


def lines_of(out: str, verb: str) -> set[str]:
    """The paths a dry run lists under one verb (`  add     <path>`)."""
    found = set()
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and line.startswith("  ") and parts[0] == verb:
            found.add(parts[1])
    return found


def synced_live(m) -> dict[str, object]:
    """The synced kinds of machine m's live config, walked independently of
    preview.py: label (real path) -> bytes and exec bit, or link target.
    Stamps and backups are left out."""
    found: dict[str, object] = {}

    def walk(root: Path, label: Path) -> None:
        if not root.is_dir():  # follows a linked root, as a real apply does
            return
        for entry in sorted(os.scandir(root), key=lambda e: e.name):
            p, lab = Path(entry.path), label / entry.name
            if entry.name.endswith(".claude-sync-tmp"):
                continue
            if entry.is_symlink() or entry.is_junction():
                found[str(lab)] = ("link", os.path.normcase(os.readlink(p)))
            elif entry.is_dir():
                walk(p, lab)
            else:
                mode = os.lstat(p).st_mode & 0o111 if os.name == "posix" else 0
                found[str(lab)] = (p.read_bytes(), bool(mode))

    for name in ("CLAUDE.md", "settings.json", "keybindings.json"):
        p = m.claude / name
        if p.is_symlink():
            found[str(p)] = ("link", os.path.normcase(os.readlink(p)))
        elif p.is_file():
            found[str(p)] = (p.read_bytes(), False)
    for name in ("agents", "hooks", "rules", "commands", "skills"):
        walk(m.claude / name, m.claude / name)
    walk(m.agents / "skills", m.agents / "skills")
    projects = m.claude / "projects"
    if projects.is_dir():
        for proj in projects.iterdir():
            walk(proj / "memory", proj / "memory")
    return found


def classify(before: dict, after: dict) -> tuple[set, set, set]:
    added = set(after) - set(before)
    deleted = set(before) - set(after)
    changed = {k for k in set(before) & set(after) if before[k] != after[k]}
    return added, changed, deleted


def live_mcp(m) -> dict:
    path = m.claude.parent / ".claude.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})


def memdir(m) -> Path:
    d = gitflow.memory_dir_of(m.ctx())
    d.mkdir(parents=True, exist_ok=True)
    return d


def cloud_env(c) -> dict[str, str]:
    env = {k: v for k, v in c.env().items() if k != "CLAUDE_SYNC_HOSTNAME"}
    env["CLAUDE_CODE_REMOTE"] = "true"
    return env


def remote_world(world):
    """A fresh container: a clone with no conf for its hostname."""
    a = world.machine("a")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# shared by the remote test\n")
    git("-C", a.repo, "commit", "-q", "-am", "shared edit")
    git("-C", a.repo, "push", "-q", "origin", "HEAD")
    return world.machine("c", pull=False)


def busy_machine(world):
    """Machine a with a pushed (unmerged) sync branch, more local edits on
    top, and newer commits on origin already fetched into its clone."""
    world.seed_profiles()
    a = world.machine("a")
    (a.claude / "agents" / "mine.md").write_bytes(b"pending on the sync branch\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert has_ref(a.repo, f"refs/heads/{SB}")
    (a.claude / "CLAUDE.md").write_bytes(b"# edited locally again\n")
    (a.claude / "agents" / "reviewer.md").unlink()
    (memdir(a) / "note.md").write_bytes(b"a memory note\n")
    world.commit_on_origin({"dot-claude/agents/from-origin.md": b"new on origin\n"}, "newer on origin")
    git("-C", a.repo, "fetch", "-q")
    return a


# ── 1. safety ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [["status"], ["diff"], ["diff", "--show-content"], ["sync", "--dry-run"], ["pull", "--dry-run"]],
    ids=["status", "diff", "diff-content", "sync", "pull"],
)
def test_a_preview_changes_nothing(world, monkeypatch, tmp_path, argv):
    a = busy_machine(world)
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, *argv)
    assert rc == 0, out
    assert "Traceback" not in out
    assert str(tmp_path / "tmpdir") not in out, "a scratch path leaked into the output"


@pytest.mark.parametrize("argv", [["sync", "--dry-run"], ["pull", "--dry-run"], ["diff"], ["status"]])
def test_a_cloud_preview_changes_nothing_and_previews_the_remote_apply(world, monkeypatch, tmp_path, argv):
    c = remote_world(world)
    env = cloud_env(c)
    with watched(world, c, monkeypatch, tmp_path):
        rc, out = world.cli(c, *argv, env=env)
    assert rc == 0, out
    assert not (c.repo / "machines" / "cloud.conf").exists()
    assert not (c.claude / "CLAUDE.md").exists()
    if argv[0] in ("sync", "pull"):
        assert str(c.claude / "CLAUDE.md") in lines_of(out, "add")
        assert "cloud" in out
    if argv[0] == "diff":
        assert "+# shared by the remote test" in out


@pytest.mark.skipif(os.name == "nt", reason="the hook is a POSIX shell script")
@pytest.mark.parametrize("argv", [["sync", "--dry-run"], ["pull", "--dry-run"], ["diff"], ["status"]])
def test_a_preview_never_runs_the_clones_fsmonitor_hook(world, tmp_path_factory, argv):
    a = world.machine("a")
    (a.claude / "CLAUDE.md").write_bytes(b"# a live edit\n")
    outside = tmp_path_factory.mktemp("fsmonitor")
    marker = outside / "ran"
    hook = outside / "hook.sh"
    hook.write_text(f'#!/bin/sh\necho "$@" >> "{marker}"\nexit 1\n', encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    git("-C", a.repo, "config", "core.fsmonitor", str(hook))
    marker.unlink(missing_ok=True)
    rc, out = world.cli(a, *argv)
    assert rc == 0, out
    assert not marker.exists(), f"{' '.join(argv)} ran the clone's fsmonitor hook"


def test_a_conflict_fails_the_preview_with_real_paths_and_changes_nothing(world, monkeypatch, tmp_path):
    a = world.machine("a")
    (a.claude / "CLAUDE.md").write_bytes(b"# mine\n")
    rc, out = world.cli(a, "push")
    assert rc == 0, out
    world.commit_on_origin({"dot-claude/CLAUDE.md": b"# theirs\n"}, "conflicting change")
    git("-C", a.repo, "fetch", "-q")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 1
    assert "conflict" in out
    assert str(a.repo) in out
    assert str(tmp_path / "tmpdir") not in out


def test_a_refused_secret_is_reported_exits_1_and_changes_nothing(world, monkeypatch, tmp_path):
    a = world.machine("a")
    (memdir(a) / "note.md").write_text(f"# note\nuse {TOKEN} here\n")
    (a.claude / "CLAUDE.md").write_bytes(b"# edited\n")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 1, out
    assert "held back" in out
    assert "memory/note.md:2: github-token" in out
    assert TOKEN not in out
    assert "dot-claude/CLAUDE.md" in lines_of(out, "capture")


def test_a_signal_mid_preview_still_removes_the_scratch_and_restores_the_environment(world, monkeypatch, tmp_path):
    a = world.machine("a")
    scratch_parent = tmp_path / "tmpdir"
    scratch_parent.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_parent))
    env_before = dict(os.environ)

    def stopped(_ctx):
        raise SystemExit(143)

    monkeypatch.setattr(gitflow, "do_apply", stopped)
    before = world_state(world, a)
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 143, out
    assert os.listdir(scratch_parent) == []
    assert dict(os.environ) == env_before
    assert tempfile.tempdir == str(scratch_parent)
    assert world_state(world, a) == before


def test_read_only_git_objects_do_not_stop_the_cleanup(world, monkeypatch, tmp_path):
    """git writes its object files read-only; on Windows that blocks removal."""
    a = world.machine("a")
    seen: list[Path] = []
    real_build = preview._Session._build_repo

    def build(self):
        real_build(self)
        seen.append(self.root)
        for obj in (self.repo / ".git" / "objects").rglob("*"):
            if obj.is_file():
                obj.chmod(0o444)

    monkeypatch.setattr(preview._Session, "_build_repo", build)
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert seen and not seen[0].exists()


# ── links ────────────────────────────────────────────────────────────────


def test_a_junction_inside_a_live_tree_is_not_written_through(world, monkeypatch, tmp_path):
    """A folder link inside agents/ that apply removes (the repo has no such
    entry) must leave its target alone. Junctions on Windows."""
    a = world.machine("a")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.md").write_bytes(b"outside the homes\n")
    make_dir_link(a.claude / "agents" / "linked", outside)
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
        assert rc == 0, out
        rc, out = world.cli(a, "diff")
        assert rc == 0, out
    assert (outside / "keep.md").read_bytes() == b"outside the homes\n"
    assert str(a.claude / "agents" / "linked") in out


@pytest.mark.parametrize("argv", [["sync", "--dry-run"], ["diff"]], ids=["sync", "diff"])
def test_skill_junctions_are_copied_on_windows(world, monkeypatch, tmp_path, argv):
    """On Windows, apply makes ~/.claude/skills/<name> junctions into the
    agents home, and _winapi.CreateJunction fails (WinError 3, no path)
    when its target does not exist yet. Run on any OS: the preview takes
    its Windows path, with a make_link that is just as strict."""
    a = busy_machine(world)
    real_make_link = preview.skilllinks.make_link

    def strict_make_link(target, link):
        if not os.path.isdir(target):
            raise FileNotFoundError(3, "The system cannot find the path specified")
        real_make_link(target, link)

    with watched(world, a, monkeypatch, tmp_path), monkeypatch.context() as mp:
        mp.setattr(preview, "_WINDOWS", True)
        mp.setattr(preview.skilllinks, "make_link", strict_make_link)
        rc, out = world.cli(a, *argv)
    assert rc == 0, out


def test_a_dangling_junction_out_of_the_homes_is_previewed_on_windows(world, monkeypatch, tmp_path):
    """A live junction whose target outside the homes is gone: the preview
    neither fails (CreateJunction needs its target) nor creates that real
    path, shows the real target, and lists what the real pull then does.
    Run on any OS: the link is taken for a junction, make_link is strict."""
    a = world.machine("a")
    gone = tmp_path / "gone-outside"
    link = a.claude / "agents" / "dangling"
    gone.mkdir()
    make_dir_link(link, gone)
    gone.rmdir()
    real_make_link = preview.skilllinks.make_link
    real_is_junction = Path.is_junction
    targets: list[str] = []

    def strict_make_link(target, at):
        targets.append(os.path.normcase(os.path.abspath(target)))
        if not os.path.isdir(target):
            raise FileNotFoundError(3, "The system cannot find the path specified")
        real_make_link(target, at)

    with watched(world, a, monkeypatch, tmp_path), monkeypatch.context() as mp:
        mp.setattr(preview, "_WINDOWS", True)
        mp.setattr(preview.skilllinks, "make_link", strict_make_link)
        mp.setattr(Path, "is_junction", lambda p: real_is_junction(p) or p == link)
        rc, out = world.cli(a, "pull", "--dry-run")
        assert rc == 0, out
        rc, shown = world.cli(a, "diff")
        assert rc == 0, shown
    assert os.path.normcase(str(gone)) not in targets
    assert not os.path.lexists(gone)
    assert str(link) in lines_of(out, "delete")
    assert f"{link}: link to {gone} would be removed" in shown
    rc, real_out = world.cli(a, "pull")
    assert rc == 0, real_out
    assert not os.path.lexists(link)


@pytest.mark.skipif(os.name == "nt", reason="file symlinks need a privilege on Windows")
def test_a_file_link_inside_a_live_tree_keeps_its_target_byte_identical(world, monkeypatch, tmp_path):
    world.seed_profiles()
    a = world.machine("a")
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"outside, differs from the shared helper\n")
    helper = a.claude / "agents" / "helper.md"
    helper.unlink()
    helper.symlink_to(outside)
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert outside.read_bytes() == b"outside, differs from the shared helper\n"
    assert str(helper) in lines_of(out, "change")


@pytest.mark.skipif(os.name == "nt", reason="file symlinks need a privilege on Windows")
def test_a_linked_claude_md_is_listed_as_replaced_by_a_file(world, monkeypatch, tmp_path):
    """A real apply replaces a linked CLAUDE.md with a file, even with the same bytes."""
    a = world.machine("a")
    outside = tmp_path / "dotfiles-claude.md"
    outside.write_bytes((a.claude / "CLAUDE.md").read_bytes())
    (a.claude / "CLAUDE.md").unlink()
    (a.claude / "CLAUDE.md").symlink_to(outside)
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert str(a.claude / "CLAUDE.md") in lines_of(out, "change")
    plan = preview.plan("pull", a.repo, a.env())
    before = synced_live(a)
    world.ok(a, "pull")
    added, changed, deleted = classify(before, synced_live(a))
    assert (set(plan.added), set(plan.changed), set(plan.deleted)) == (added, changed, deleted)
    assert not (a.claude / "CLAUDE.md").is_symlink()
    assert outside.read_bytes() == (a.claude / "CLAUDE.md").read_bytes()


def test_a_linked_agents_folder_is_followed_like_a_real_apply(world, monkeypatch, tmp_path):
    world.seed_profiles()
    a = world.machine("a")
    elsewhere = tmp_path / "agents-elsewhere"
    (a.claude / "agents").rename(elsewhere)
    make_dir_link(a.claude / "agents", elsewhere)
    (elsewhere / "helper.md").write_bytes(b"edited through the link\n")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert str(a.claude / "agents" / "helper.md") in lines_of(out, "change")
    assert (elsewhere / "helper.md").read_bytes() == b"edited through the link\n"


def test_skill_links_are_rewritten_so_a_clean_pull_shows_no_difference(world):
    world.seed_profiles()
    a = world.machine("a")
    assert (a.claude / "skills" / "shared-skill").exists()
    rc, out = world.cli(a, "diff", "--exit-code")
    assert rc == 0, out
    assert "no differences" in out


def test_a_new_shared_skill_lists_its_folder_and_its_link(world):
    a = world.machine("a")
    world.commit_on_origin({"dot-agents/skills/fresh/SKILL.md": b"fresh skill\n"}, "new skill")
    git("-C", a.repo, "fetch", "-q")
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    added = lines_of(out, "add")
    assert str(a.agents / "skills" / "fresh" / "SKILL.md") in added
    assert str(a.claude / "skills" / "fresh") in added


# ── the scratch repo ─────────────────────────────────────────────────────


def _session_facts(m, env=None):
    with preview._Session(m.repo, env or m.env()) as s:
        return {
            "default": gitflow.default_branch(s.repo),
            "head": git("-C", s.repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip(),
            "head_sha": rev(s.repo, "HEAD"),
            "origin_url": git("-C", s.repo, "remote", check=False).stdout.strip(),
            "hooks": git("-C", s.repo, "config", "core.hooksPath").stdout.strip(),
            "status": git("-C", s.repo, "status", "--porcelain").stdout,
        }


def test_the_scratch_repo_matches_the_clone(world):
    a = world.machine("a")
    (a.repo / "untracked.txt").write_bytes(b"untracked\n")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# uncommitted\n")
    git("-C", a.repo, "config", "claude-sync.lastPushed", "0" * 40)
    facts = _session_facts(a)
    assert facts["default"] == gitflow.default_branch(a.repo) == "master"
    assert facts["head"] == "refs/heads/master"
    assert facts["head_sha"] == rev(a.repo, "HEAD")
    assert facts["origin_url"] == ""  # no remote at all: nothing can be fetched or pushed
    assert facts["hooks"]
    assert " M dot-claude/CLAUDE.md" in facts["status"]
    assert "?? untracked.txt" in facts["status"]


def test_a_worktree_clone_and_a_detached_head_work(world, tmp_path):
    a = world.machine("a")
    wt = tmp_path / "wt"
    git("-C", a.repo, "checkout", "-q", "-b", "other")
    git("-C", a.repo, "worktree", "add", "-q", wt, "master")
    assert (wt / ".git").is_file()
    a.repo = wt
    facts = _session_facts(a)
    assert facts["default"] == "master" and facts["head"] == "refs/heads/master"
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out
    git("-C", wt, "checkout", "-q", "--detach")
    facts = _session_facts(a)
    assert facts["head"] == "" and facts["head_sha"] == rev(wt, "HEAD")


def test_a_shallow_clone_can_be_previewed(world):
    a = world.machine("a", pull=False)
    import shutil

    shutil.rmtree(a.repo, onexc=lambda f, p, _e: (os.chmod(p, 0o700), f(p)))
    git("clone", "-q", "--depth", "1", "-c", "core.autocrlf=false", world.origin.as_uri(), a.repo)
    world.ok(a, "pull")
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out


def test_git_identity_only_in_the_global_config_still_commits(world, monkeypatch):
    a = world.machine("a")
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(key, raising=False)
    gitconfig = str(Path(os.environ["HOME"]) / ".gitconfig")
    git("config", "--file", gitconfig, "user.name", "someone")
    git("config", "--file", gitconfig, "user.email", "someone@example.invalid")
    (a.claude / "CLAUDE.md").write_bytes(b"# needs a commit\n")
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out
    assert "dot-claude/CLAUDE.md" in lines_of(out, "capture")


def test_the_global_ignore_file_still_applies(world, monkeypatch):
    """~/.config/git/ignore (HOME is moved for the preview) keeps a file out of capture."""
    world.seed_profiles()
    a = world.machine("a")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    ignore = Path(os.environ["HOME"]) / ".config" / "git" / "ignore"
    ignore.parent.mkdir(parents=True, exist_ok=True)
    ignore.write_bytes(b"*.ignored-here\n")
    (a.claude / "agents" / "scratch.ignored-here").write_bytes(b"never captured\n")
    (a.claude / "agents" / "real.md").write_bytes(b"captured\n")
    plan = preview.plan("sync", a.repo, a.env())
    captured = {p for _s, p in plan.captured}
    assert "dot-claude/agents/real.md" in captured
    assert "dot-claude/agents/scratch.ignored-here" not in captured
    world.cli(a, "sync")
    tree = git("-C", a.repo, "ls-tree", "-r", "--name-only", SB).stdout.split("\n")
    assert "dot-claude/agents/real.md" in tree
    assert "dot-claude/agents/scratch.ignored-here" not in tree


def test_the_preview_says_how_old_the_origin_refs_are(world):
    a = world.machine("a")
    fetch_head = Path(git("-C", a.repo, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD").stdout.strip())
    fetch_head.unlink(missing_ok=True)
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert "never fetched" in out
    git("-C", a.repo, "fetch", "-q")
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out
    assert "last fetched" in out
    assert "nothing was changed" in out.lower()
    assert "PR state is unknown" in out


def test_plugins_full_says_installs_are_not_previewed(world):
    world.commit_on_origin({"machines/host-a.conf": (CONF + "PLUGINS=full\n").encode()}, "plugins")
    a = world.machine("a", pull=False)
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert "plugin installs are not previewed" in out


# ── branches and origin ──────────────────────────────────────────────────


def test_sync_dry_run_off_the_default_branch_is_skipped(world, monkeypatch, tmp_path):
    a = world.machine("a")
    git("-C", a.repo, "checkout", "-q", "-b", "feature")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0
    assert "sync SKIPPED" in out


def test_pull_dry_run_off_the_default_branch_previews_the_checkout_as_it_is(world, monkeypatch, tmp_path):
    a = world.machine("a")
    git("-C", a.repo, "checkout", "-q", "-b", "feature", "--track", "origin/master")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# on the feature branch\n")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert "fetch and rebase" in out
    assert str(a.claude / "CLAUDE.md") in lines_of(out, "change")


def test_pull_dry_run_with_no_origin_previews_the_checkout(world, monkeypatch, tmp_path):
    a = world.machine("a")
    git("-C", a.repo, "remote", "remove", "origin")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# no origin\n")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "pull", "--dry-run")
        assert rc == 0, out
        assert str(a.claude / "CLAUDE.md") in lines_of(out, "change")
        rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 1
    assert "no 'origin' remote" in out


# ── 2. equality: the preview lists what the real run then does ───────────


def rich_machine(world):
    """Shared entries, a settings override, a profile entry and memory."""
    world.seed_profiles()
    world.commit_on_origin(
        {
            "machines/host-a.settings.json": b'{"model": "opus"}\n',
            "machines/host-a/agents/reviewer.md": b"profile reviewer\n",
            "memory/shared.md": b"shared memory\n",
            "dot-claude/rules/r.md": b"a rule\n",
            "dot-claude/settings.json": b'{"theme": "dark"}\n',
        },
        "override, profile, memory",
    )
    a = world.machine("a")
    assert (a.claude / "agents" / "reviewer.md").read_bytes() == b"profile reviewer\n"
    assert b"opus" in (a.claude / "settings.json").read_bytes()
    return a


def incoming_and_local_edits(world, a, cmd):
    # A sync re-captures settings.json in the overlay's own format, which
    # conflicts with a shared change to it (the real sync conflicts too),
    # so the shared settings change on origin only for pull.
    settings = {"dot-claude/settings.json": b'{"theme": "light"}\n'} if cmd == "pull" else {}
    world.commit_on_origin(
        {
            **settings,
            "dot-claude/CLAUDE.md": b"# shared, changed on origin\n",
            "dot-claude/agents/new.md": b"added on origin\n",
            "dot-claude/agents/helper.md": None,
            "memory/from-origin.md": b"memory from origin\n",
            "machines/host-a/agents/reviewer.md": b"profile reviewer, changed\n",
            "dot-agents/skills/third/SKILL.md": b"third skill\n",
            "dot-agents/skills/other-skill/SKILL.md": None,
        },
        "incoming changes",
    )
    git("-C", a.repo, "fetch", "-q")
    (a.claude / "hooks" / "local.sh").write_bytes(b"#!/bin/sh\necho local\n")
    (a.claude / "rules" / "r.md").unlink()
    (a.claude / "keybindings.json").write_bytes(b"[]\n")
    (memdir(a) / "shared.md").write_bytes(b"shared memory, edited here\n")


def sync_tree(repo: Path) -> str | None:
    if not has_ref(repo, f"refs/heads/{SB}"):
        return None
    return rev(repo, f"{SB}^{{tree}}")


@pytest.mark.parametrize("cmd", ["sync", "pull"])
def test_the_dry_run_lists_exactly_what_the_real_run_changes(world, cmd):
    a = rich_machine(world)
    incoming_and_local_edits(world, a, cmd)

    plan = preview.plan(cmd, a.repo, a.env())
    assert plan.failure is None, plan.stderr
    rc, out = world.cli(a, cmd, "--dry-run")
    assert rc == 0, out

    before = synced_live(a)
    rc, real_out = world.cli(a, cmd)
    assert rc == 0, real_out
    added, changed, deleted = classify(before, synced_live(a))

    assert set(plan.added) == added
    assert set(plan.changed) == changed
    assert set(plan.deleted) == deleted
    assert lines_of(out, "add") == added
    assert lines_of(out, "change") == changed
    assert lines_of(out, "delete") == deleted
    assert plan.sync_tree == sync_tree(a.repo)
    # The case covers every kind of change.
    assert added and changed and deleted
    if cmd == "sync":
        assert plan.sync_tree is not None
        captured = {p for _s, p in plan.captured}
        assert {"dot-claude/hooks/local.sh", "dot-claude/rules/r.md", "memory/shared.md"} <= captured
        assert lines_of(out, "capture") | lines_of(out, "drop") == captured


def test_an_existing_sync_branch_is_previewed_like_the_real_sync(world):
    a = busy_machine(world)
    plan = preview.plan("sync", a.repo, a.env())
    assert plan.failure is None, plan.stderr
    before = synced_live(a)
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    added, changed, deleted = classify(before, synced_live(a))
    assert (set(plan.added), set(plan.changed), set(plan.deleted)) == (added, changed, deleted)
    assert plan.sync_tree == sync_tree(a.repo)


PUSH_LINE = f"A real sync would then push {SB} and open or update its PR."
CHECK_LINE = f"A real sync would push nothing new ({SB} is as last pushed); it checks the PR only if none is recorded for this tip."


def test_a_sync_branch_already_pushed_is_previewed_as_nothing_new_to_push(world):
    a = world.machine("a")
    (a.claude / "CLAUDE.md").write_bytes(b"# a live edit\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert rev(a.repo, f"refs/heads/{SB}") == rev(a.repo, f"refs/remotes/origin/{SB}")
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out
    assert CHECK_LINE in out and PUSH_LINE not in out, out
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert f"pushed {SB}." not in out


def test_a_sync_branch_ahead_of_origin_is_previewed_as_a_push(world):
    a = busy_machine(world)
    rc, out = world.cli(a, "sync", "--dry-run")
    assert rc == 0, out
    assert PUSH_LINE in out and CHECK_LINE not in out, out
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert f"pushed {SB}." in out


def test_mcp_changes_are_listed_by_name(world):
    registry = {"off_until_asked": [], "enabled_per_project": [], "uninstalled": []}
    world.commit_on_origin(
        {
            "machines/host-a.conf": (CONF + "MCP_SYNC=on\n").encode(),
            "integrations.json": json.dumps(registry).encode(),
            mcpsync.REPO_FILE: mcpsync.render_repo({"shared": {"command": "npx", "args": ["shared-pkg"]}}),
        },
        "mcp",
    )
    a = world.machine("a", pull=False)
    secret = "pw" + "x" * 10
    (a.claude.parent / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"secret": secret}, "mcpServers": {"local": {"command": "uvx"}}})
    )
    plan = preview.plan("pull", a.repo, a.env())
    assert plan.failure is None, plan.stderr
    assert plan.mcp == {"shared": "added"}
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert "shared" in out and secret not in out and "npx" not in out
    rc, out = world.cli(a, "diff")
    assert "shared" in out and secret not in out and "npx" not in out
    rc, out = world.cli(a, "diff", "--show-content")
    assert "shared-pkg" in out and secret not in out and "oauthAccount" not in out
    before = live_mcp(a)
    world.ok(a, "pull")
    after = live_mcp(a)
    assert set(after) - set(before) == {"shared"}


# ── 3. diff ──────────────────────────────────────────────────────────────


def test_diff_hides_settings_and_memory_content_unless_asked(world):
    a = rich_machine(world)
    (a.claude / "settings.json").write_bytes(b'{"theme": "local-only-value", "model": "opus"}\n')
    (memdir(a) / "shared.md").write_bytes(b"private memory line\n")
    (a.claude / "CLAUDE.md").write_bytes(b"# shown in full\n")
    rc, out = world.cli(a, "diff")
    assert rc == 0, out
    assert str(a.claude / "settings.json") in out
    assert "local-only-value" not in out
    assert "private memory line" not in out
    assert "--show-content" in out
    assert "-# shown in full" in out
    rc, out = world.cli(a, "diff", "--show-content")
    assert rc == 0, out
    assert "local-only-value" in out
    assert "private memory line" in out


def test_diff_redacts_tokens_and_strips_control_characters(world):
    a = world.machine("a")
    (a.claude / "CLAUDE.md").write_bytes(f"# x\nuse {TOKEN} here\n\x1b[31mred\x1b[0m\tend\n".encode())
    rc, out = world.cli(a, "diff")
    assert rc == 0, out
    assert TOKEN not in out
    assert "***" in out
    assert "\x1b" not in out
    assert "red[0m\tend" in out or "red\tend" in out.replace("[31m", "").replace("[0m", "")


def test_diff_exit_code(world):
    a = rich_machine(world)
    rc, out = world.cli(a, "diff", "--exit-code")
    assert rc == 0, out  # a clean pull, override and profile applied: no false difference
    (a.claude / "agents" / "new-local.md").write_bytes(b"local\n")
    rc, out = world.cli(a, "diff", "--exit-code")
    assert rc == 1
    assert str(a.claude / "agents" / "new-local.md") in out
    rc, out = world.cli(a, "diff")
    assert rc == 0


def test_line_endings_only_are_reported_as_such(world):
    """apply copies bytes, so CRLF against LF is a change; diff says that
    instead of showing every line, and the dry run lists it as changed."""
    a = world.machine("a")
    shared = (a.repo / "dot-claude" / "CLAUDE.md").read_bytes()
    (a.claude / "CLAUDE.md").write_bytes(shared.replace(b"\n", b"\r\n"))
    rc, out = world.cli(a, "diff", "--exit-code")
    assert rc == 1
    assert "line endings" in out
    assert "-# shared" not in out and "+# shared" not in out
    rc, out = world.cli(a, "pull", "--dry-run")
    assert str(a.claude / "CLAUDE.md") in lines_of(out, "change")


def test_diff_says_binary_files_differ(world):
    world.seed_profiles()
    a = world.machine("a")
    (a.repo / "dot-claude" / "agents" / "blob.bin").write_bytes(b"\x00\x01repo")
    (a.claude / "agents" / "blob.bin").write_bytes(b"\x00\x02live")
    rc, out = world.cli(a, "diff")
    assert rc == 0, out
    assert "Binary" in out and str(a.claude / "agents" / "blob.bin") in out


def test_diff_works_off_the_default_branch(world):
    a = world.machine("a")
    git("-C", a.repo, "checkout", "-q", "-b", "feature")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# feature\n")
    rc, out = world.cli(a, "diff", "--exit-code")
    assert rc == 1
    assert "+# feature" in out


# ── status ───────────────────────────────────────────────────────────────


def test_status_summarises_from_local_records(world, monkeypatch, tmp_path):
    a = busy_machine(world)
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "status")
    assert rc == 0, out
    for word in ("tier", "profile", "branch", "PR", "capture", "add", "change", "delete"):
        assert word in out, word
    assert "full" in out and "master" in out and SB in out


def test_status_reports_a_problem_and_still_exits_0(world):
    a = world.machine("a")
    (a.claude / "CLAUDE.md").write_bytes(b"# mine\n")
    world.cli(a, "push")
    world.commit_on_origin({"dot-claude/CLAUDE.md": b"# theirs\n"}, "conflict")
    git("-C", a.repo, "fetch", "-q")
    rc, out = world.cli(a, "status")
    assert rc == 0, out
    assert "conflict" in out


def test_status_line_is_unchanged(world):
    a = world.machine("a")
    rc, out = world.cli(a, "status", "--line")
    assert rc == 0 and out == ""


# ── 4. arguments ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor", "please"],
        ["doctor", "remediate", "now"],
        ["doctor", "--yes"],
        ["push", "--dry-run"],
        ["bootstrap", "--dry-run"],
        ["--dry-run"],
        ["sync", "--dry-run", "--dry-run"],
        ["sync", "--dry-run", "x"],
        ["pull", "x", "--dry-run"],
        ["status", "--json"],
        ["status", "now"],
        ["diff", "--bogus"],
        ["diff", "--exit-code", "--exit-code"],
        ["diff", "--dry-run"],
    ],
)
def test_bad_arguments_are_usage_errors_before_anything_runs(world, monkeypatch, argv):
    a = world.machine("a")
    monkeypatch.setattr(doctor, "do_doctor", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    monkeypatch.setattr(cli, "make_ctx", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    rc, out = world.cli(a, *argv)
    assert rc == 1
    assert out == cli.USAGE


def test_remote_dry_run_is_a_usage_error(world):
    c = remote_world(world)
    rc, out = world.cli(c, "remote", "--dry-run", env=cloud_env(c))
    assert rc == 1
    assert out == cli.USAGE


def test_doctor_install_plugins_still_takes_yes(world, monkeypatch):
    a = world.machine("a")
    seen = []
    monkeypatch.setattr(doctor, "install_plugins", lambda ctx, args, **k: seen.append(args) or 0)
    rc, out = world.cli(a, "doctor", "install-plugins", "--yes")
    assert rc == 0, out
    assert seen == [["--yes"]]


def test_usage_mentions_the_new_commands():
    for text in ("status", "diff [--exit-code] [--show-content]", "--dry-run"):
        assert text in cli.USAGE


def test_redaction_helpers_keep_tabs():
    assert preview.clean_line("a\tb\x1b[0m\x07") == "a\tb[0m"
    assert TOKEN not in preview.clean_line(f"x {TOKEN}")


def test_the_module_uses_the_standard_library_only():
    text = (Path(preview.__file__)).read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith(("import ", "from ")):
            name = line.split()[1].split(".")[0]
            assert name in sys.stdlib_module_names or name in ("claude_sync", "__future__"), line


def test_util_is_untouched_by_a_preview(world):
    """util.run merges os.environ: after a preview a child sees the real HOME again."""
    a = world.machine("a")
    home = os.environ["HOME"]
    world.cli(a, "pull", "--dry-run")
    out = util.run([sys.executable, "-c", "import os; print(os.environ['HOME'])"]).stdout.strip()
    assert out == home


# ── review fixes ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["file", "link"])
def test_a_bad_backups_root_fails_the_preview_like_the_real_run(world, monkeypatch, tmp_path, kind):
    a = world.machine("a")
    root = a.claude / ".claude-sync-backups"
    outside = tmp_path / "backups-elsewhere"
    outside.mkdir()
    (outside / "keep").write_bytes(b"kept\n")
    if kind == "file":
        root.write_bytes(b"not a folder\n")
    else:
        make_dir_link(root, outside)
    (a.claude / "CLAUDE.md").write_bytes(b"# edited, so apply replaces it\n")
    with watched(world, a, monkeypatch, tmp_path):
        for argv in (["pull", "--dry-run"], ["diff"]):
            rc, out = world.cli(a, *argv)
            assert rc == 1, out
            assert "is a link or not a folder" in out and str(root) in out
        rc, out = world.cli(a, "sync", "--dry-run")
        assert rc == 1, out
        assert "is a link or not a folder" in out
        rc, out = world.cli(a, "status")
        assert rc == 0, out
        assert "is a link or not a folder" in out
        off = {**a.env(), "CLAUDE_SYNC_BACKUPS": "0"}
        rc, out = world.cli(a, "pull", "--dry-run", env=off)
        assert rc == 0, out
    assert tree_bytes(outside) == {"keep": (b"kept\n", os.lstat(outside / "keep").st_mode)}
    rc, out = world.cli(a, "pull")
    assert rc == 1, out
    assert "is a link or not a folder" in out


def test_cloud_status_suggests_a_command_that_exists(world):
    c = remote_world(world)
    rc, out = world.cli(c, "status", env=cloud_env(c))
    assert rc == 0, out
    assert "'sync --dry-run' lists them" in out
    assert "'remote --dry-run'" not in out


def test_status_off_the_default_branch_keeps_the_upstream_note(world, monkeypatch, tmp_path):
    a = world.machine("a")
    git("-C", a.repo, "checkout", "-q", "-b", "feature", "--track", "origin/master")
    with watched(world, a, monkeypatch, tmp_path):
        rc, out = world.cli(a, "status")
    assert rc == 0, out
    assert "fetch and rebase" in out
    assert "preview of 'pull'" in out


# Secrets built at runtime: never a literal in the source (the repo's own scan).
SK_KEY = "sk-" + "ant-" + "Ab1Cd2" * 8
AWS_KEY = "AKI" + "A" + "QWERTY1234567890"
SLACK = "xox" + "b-" + "1234567890-AbCdEf123456"
PASSWORD = "hun" + "ter2"
JSON_TOKEN = "jt" + "ok_9f8e7d6c"
BEARER = "be" + "arer.value.0123456789abcdef"
KEY_BODY = ["MIIEow" + "IBAAKCAQEA" + "q" * 50, "Zm9v" + "YmFy" * 14, "SECRETTAIL" + "x" * 40]


def _key_block(body: list[str]) -> list[str]:
    return ["-----BEGIN " + "RSA PRIVATE KEY-----", *body, "-----END " + "RSA PRIVATE KEY-----"]


def test_diff_redacts_known_secret_shapes(world):
    a = world.machine("a")
    live = [
        "# notes",
        f"anthropic {SK_KEY}",
        f"aws {AWS_KEY} and slack {SLACK}",
        f"password = {PASSWORD}",
        f'{{"token": "{JSON_TOKEN}"}}',
        f'"Authorization": "Bearer {BEARER}"',
        "api_key: " + "abc",
        *_key_block(KEY_BODY),
        "kept line",
    ]
    repo_side = ["# notes", *_key_block(KEY_BODY[:1] + ["changed" + "y" * 50] + KEY_BODY[2:]), "kept line"]
    (a.claude / "CLAUDE.md").write_text("\n".join(live) + "\n")
    (a.repo / "dot-claude" / "CLAUDE.md").write_text("\n".join(repo_side) + "\n")
    (a.claude / "agents").mkdir(exist_ok=True)
    (a.claude / "agents" / "api-token.md").write_bytes(b"x\n")
    for argv in (["diff"], ["diff", "--show-content"]):
        rc, out = world.cli(a, *argv)
        assert rc == 0, out
        for secret in (SK_KEY, AWS_KEY, SLACK, PASSWORD, JSON_TOKEN, BEARER, "abc", "changed", *KEY_BODY):
            assert secret not in out, (secret, out)
        assert " # notes" in out
        assert str(a.claude / "agents" / "api-token.md") in out  # a path is not a key = value


def test_diff_redacts_a_key_block_whose_hunk_starts_inside_it(world):
    a = world.machine("a")
    body = [f"line{i:02d}" + "Q" * 50 for i in range(20)]
    changed = list(body)
    changed[15] = "other" + "R" * 50
    (a.claude / "CLAUDE.md").write_text("\n".join(_key_block(body)) + "\n")
    (a.repo / "dot-claude" / "CLAUDE.md").write_text("\n".join(_key_block(changed)) + "\n")
    rc, out = world.cli(a, "diff")
    assert rc == 0, out
    assert "Q" * 50 not in out and "R" * 50 not in out, out


def test_mcp_diff_redacts_secrets(world, monkeypatch):
    """The real MCP sync keeps servers with literal credentials local, so
    the plan is built by hand: a live server with secrets the diff shows."""
    a = world.machine("a")
    live = {
        "command": "npx",
        "args": ["shared-pkg", f"--api-key={SK_KEY}"],
        "env": {"API_KEY": JSON_TOKEN, "OTHER": "visible-value"},
        "headers": {"Authorization": f"Bearer {BEARER}"},
        "key": "\n".join(_key_block(KEY_BODY)),
    }
    p = preview.Plan(
        command="apply",
        host=a.host,
        mcp={"shared": "changed"},
        mcp_before={"shared": live},
        mcp_after={"shared": {"command": "npx", "args": ["shared-pkg"]}},
        claude_json=str(a.claude.parent / ".claude.json"),
    )
    monkeypatch.setattr(preview, "plan", lambda *_a, **_k: p)
    rc, out = world.cli(a, "diff", "--show-content")
    assert rc == 0, out
    assert "shared-pkg" in out and "visible-value" in out
    for secret in (SK_KEY, JSON_TOKEN, BEARER, *KEY_BODY):
        assert secret not in out, out


def test_clean_line_redacts_each_rule():
    assert preview.clean_line(f"x {SK_KEY} y") == "x *** y"
    assert AWS_KEY not in preview.clean_line(AWS_KEY)
    assert preview.clean_line("password = x") == "password = ***"
    underscored = "_API_TOKEN=" + "Ab12Cd34Ef56Gh78"
    assert "Ab12Cd34Ef56Gh78" not in preview.clean_line(underscored)
    assert "Ab12Cd34Ef56Gh78" not in preview.clean_line("+" + underscored)
    assert preview.clean_line("+" + underscored).startswith("+")
    assert preview.clean_line("-----BEGIN " + "OPENSSH PRIVATE KEY-----").count("BEGIN") == 0
    assert preview.clean_line("/home/user/.claude/agents/secret-helper.md: would be added") == (
        "/home/user/.claude/agents/secret-helper.md: would be added"
    )


def _clone_links(a, tmp_path):
    """Links in the clone's tree that lead outside it: to a file and a
    folder, relative and absolute. Returns the outside folder."""
    outside = tmp_path / "outside"
    (outside / "skill").mkdir(parents=True)
    (outside / "skill" / "SKILL.md").write_bytes(b"outside skill\n")
    (outside / "agent.md").write_bytes(b"outside agent\n")
    agents, skills = a.repo / "dot-claude" / "agents", a.repo / "dot-agents" / "skills"
    agents.mkdir(parents=True, exist_ok=True)
    skills.mkdir(parents=True, exist_ok=True)
    (agents / "rel.md").symlink_to(os.path.relpath(outside / "agent.md", agents))
    (agents / "abs.md").symlink_to(outside / "agent.md")
    (skills / "relskill").symlink_to(os.path.relpath(outside / "skill", skills), target_is_directory=True)
    make_dir_link(skills / "absskill", outside / "skill")
    (skills / "gone").symlink_to(os.path.relpath(tmp_path / "missing", skills), target_is_directory=True)
    # Live copies a real apply keeps (it skips a folder link in the clone).
    for name in ("relskill", "absskill", "gone"):
        (a.agents / "skills" / name).mkdir(parents=True, exist_ok=True)
        (a.agents / "skills" / name / "SKILL.md").write_bytes(b"live copy\n")
    return outside


@pytest.mark.skipif(os.name == "nt", reason="file symlinks need a privilege on Windows")
def test_links_in_the_clone_are_previewed_like_the_real_pull(world):
    a = world.machine("a")
    _clone_links(a, world.tmp)
    plan = preview.plan("pull", a.repo, a.env())
    assert plan.failure is None, plan.stderr
    before = synced_live(a)
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    added, changed, deleted = classify(before, synced_live(a))
    assert (set(plan.added), set(plan.changed), set(plan.deleted)) == (added, changed, deleted)
    assert str(a.claude / "agents" / "rel.md") in added


@pytest.mark.skipif(os.name == "nt", reason="file symlinks need a privilege on Windows")
def test_links_in_the_scratch_never_lead_out_of_it(world, monkeypatch, tmp_path):
    a = world.machine("a")
    outside = _clone_links(a, tmp_path)
    (a.agents / "skills" / "relskill" / "SKILL.md").write_bytes(b"live edit\n")
    (a.claude / "agents" / "mine.md").write_bytes(b"captured\n")
    world.commit_on_origin({"dot-claude/agents/incoming.md": b"incoming\n"}, "incoming")
    git("-C", a.repo, "fetch", "-q")
    with preview._Session(a.repo, a.env()) as s:
        root = os.path.realpath(s.root)
        for dirpath, dirs, files in os.walk(s.repo):
            for name in dirs + files:
                p = Path(dirpath) / name
                if p.is_symlink() or p.is_junction():
                    target = os.path.realpath(p)
                    assert target == root or target.startswith(root + os.sep), (p, target)
    snap = tree_bytes(outside)
    with watched(world, a, monkeypatch, tmp_path):
        for argv in (["sync", "--dry-run"], ["pull", "--dry-run"], ["diff", "--show-content"], ["status"]):
            rc, out = world.cli(a, *argv)
            assert rc == 0, out
    assert tree_bytes(outside) == snap


def test_a_linked_synced_folder_in_the_clone_is_read_like_the_real_pull(world, monkeypatch, tmp_path):
    """apply follows a linked dot-claude/agents for reading; the copy reads
    a scratch copy of it, and the folder itself is never touched."""
    a = world.machine("a")
    outside = tmp_path / "agents-source"
    outside.mkdir()
    agents = a.repo / "dot-claude" / "agents"
    if agents.is_dir():
        for item in agents.iterdir():
            item.rename(outside / item.name)
        agents.rmdir()
    (outside / "from-link.md").write_bytes(b"from the linked folder\n")
    make_dir_link(agents, outside)
    snap = tree_bytes(outside)
    with watched(world, a, monkeypatch, tmp_path):
        plan = preview.plan("pull", a.repo, a.env())
    assert plan.failure is None, plan.stderr
    assert tree_bytes(outside) == snap
    before = synced_live(a)
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    added, changed, deleted = classify(before, synced_live(a))
    assert (set(plan.added), set(plan.changed), set(plan.deleted)) == (added, changed, deleted)
    assert str(a.claude / "agents" / "from-link.md") in added


def test_a_folder_link_in_the_clone_is_previewed_like_the_real_pull(world, monkeypatch, tmp_path):
    """Folder links only, so it runs on Windows too (junctions there): a
    real apply skips the clone's link and keeps the live folder."""
    a = world.machine("a")
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_bytes(b"outside skill\n")
    skills = a.repo / "dot-agents" / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    make_dir_link(skills / "ext", outside)
    (a.agents / "skills" / "ext").mkdir(parents=True)
    (a.agents / "skills" / "ext" / "SKILL.md").write_bytes(b"live copy\n")
    snap = tree_bytes(outside)
    with watched(world, a, monkeypatch, tmp_path):
        plan = preview.plan("pull", a.repo, a.env())
        rc, out = world.cli(a, "sync", "--dry-run")
        assert rc == 0, out
    assert plan.failure is None, plan.stderr
    assert tree_bytes(outside) == snap
    assert str(a.agents / "skills" / "ext" / "SKILL.md") not in plan.deleted
    before = synced_live(a)
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    added, changed, deleted = classify(before, synced_live(a))
    assert (set(plan.added), set(plan.changed), set(plan.deleted)) == (added, changed, deleted)
    assert tree_bytes(outside) == snap


def test_a_cloud_preview_never_writes_through_a_linked_machines_folder(world, monkeypatch, tmp_path):
    """'remote' writes machines/cloud.conf; in the copy that must land in
    the copy, not in the folder the clone's machines link leads to."""
    c = remote_world(world)
    outside = tmp_path / "machines-elsewhere"
    outside.mkdir()
    machines = c.repo / "machines"
    for item in machines.iterdir():
        item.rename(outside / item.name)
    machines.rmdir()
    make_dir_link(machines, outside)
    snap = tree_bytes(outside)
    env = cloud_env(c)
    with watched(world, c, monkeypatch, tmp_path):
        for argv in (["status"], ["sync", "--dry-run"], ["diff"]):
            world.cli(c, *argv, env=env)
    assert tree_bytes(outside) == snap
    assert not (outside / "cloud.conf").exists()


def test_a_bad_sync_branch_name_hint_gives_the_name_rule(world):
    from types import SimpleNamespace

    from claude_sync import preview, profile
    from claude_sync.util import Fail

    a = world.machine("a")
    ctx = a.ctx(hostname="../master")
    session = SimpleNamespace(real_repo=a.repo, real_busy=False)
    with pytest.raises(Fail) as info:
        preview._offline_begin(session, ctx)
    assert "sync branch name" in info.value.message
    assert profile.NAME_RULE in info.value.hint
