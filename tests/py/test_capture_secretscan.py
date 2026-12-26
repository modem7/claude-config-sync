# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Secret scan at capture: refused files are held back from the commit and
stay live-only, everything else is captured and pushed, and the run exits 1.

Every token-shaped string is built at run time from pieces, so this file
never holds a literal that a secret scanner would flag. Placeholder
hostnames only: this file is published.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import git, has_ref, merge_sync_pr

from claude_sync import gitflow, machineconf, secretscan

TOKEN = "gh" + "p_" + "A1b2" * 9
SB = "sync/host-a"


def memdir(m) -> Path:
    d = gitflow.memory_dir_of(m.ctx())
    d.mkdir(parents=True, exist_ok=True)
    return d


def names(repo: Path, ref: str) -> set[str]:
    return set(git("-C", repo, "ls-tree", "-r", "--name-only", ref).stdout.split("\n")) - {""}


def blob(repo: Path, ref: str, rel: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:{rel}"], capture_output=True, check=True
    ).stdout


def history(repo: Path) -> str:
    return git("-C", repo, "log", "-p", "--all").stdout


def all_objects(repo: Path) -> bytes:
    """Every object in the store, reachable or not."""
    return subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch-all-objects", "--batch"],
        capture_output=True, check=True,
    ).stdout


def assert_never_committed(world, m) -> None:
    """Not in any commit, and not even hashed into either object store."""
    assert TOKEN not in history(m.repo)
    assert TOKEN not in history(world.origin)
    assert TOKEN.encode() not in all_objects(m.repo)
    assert TOKEN.encode() not in all_objects(world.origin)


def refusal_lines(out: str) -> list[str]:
    """The refusal's own lines, without the run's other chatter."""
    keep = ("held back", "github-token", "too large", "To fix:")
    return [ln for ln in out.splitlines() if any(k in ln for k in keep)]


@pytest.fixture
def a(world):
    return world.machine("a")


# ── refusal ──────────────────────────────────────────────────────────────


def test_a_memory_token_is_refused_named_by_line_and_never_shown(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"# note\nclean line\nuse {TOKEN} here\n")
    (mem / "clean.md").write_text("nothing secret\n")
    (a.claude / "CLAUDE.md").write_text("# edited on a\n")

    rc, out = world.cli(a, "sync")

    assert rc == 1, out
    assert "memory/note.md:3: github-token" in out
    assert "secretscan-allow" in out and "live-only" in out
    assert "path:LINE:RULE" in out
    assert TOKEN not in out
    assert "Traceback" not in out
    # Held back: not in the clone, not in any commit, still live.
    assert not (a.repo / "memory" / "note.md").exists()
    assert TOKEN in (mem / "note.md").read_text()
    assert_never_committed(world, a)
    # Everything else was committed on the sync branch; sync stops there,
    # so nothing was pushed (or applied).
    local = f"refs/heads/{SB}"
    assert "memory/clean.md" in names(a.repo, local)
    assert "memory/note.md" not in names(a.repo, local)
    assert blob(a.repo, local, "dot-claude/CLAUDE.md") == b"# edited on a\n"
    assert not has_ref(world.origin, local)
    assert "pr create" not in world.gh_log.read_text()
    # The clone holds nothing, staged or not, for the held-back path.
    assert git("-C", a.repo, "status", "--porcelain", "--", "memory/note.md").stdout == ""


def test_push_command_also_pushes_the_clean_files_and_exits_1(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"{TOKEN}\n")
    (mem / "clean.md").write_text("fine\n")
    rc, out = world.cli(a, "push")
    assert rc == 1, out
    assert "memory/note.md:1: github-token" in out
    assert TOKEN not in out
    assert "memory/clean.md" in names(world.origin, SB)
    assert_never_committed(world, a)


def test_a_second_sync_refuses_the_same_way_without_new_commits_then_a_fix_captures(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"one\n{TOKEN}\n")
    (mem / "clean.md").write_text("fine\n")
    rc1, out1 = world.cli(a, "sync")
    tip1 = git("-C", a.repo, "rev-parse", f"refs/heads/{SB}").stdout
    branches1 = git("-C", a.repo, "branch", "--list").stdout
    origin_refs1 = git("-C", world.origin, "show-ref").stdout
    prs1 = sorted(p.name for p in a.gh_state.iterdir())

    rc2, out2 = world.cli(a, "sync")

    assert rc1 == rc2 == 1
    assert refusal_lines(out1) == refusal_lines(out2) != []
    assert "stale" not in out2 and "refusing to capture" not in out2
    assert git("-C", a.repo, "rev-parse", f"refs/heads/{SB}").stdout == tip1
    assert git("-C", a.repo, "branch", "--list").stdout == branches1
    assert git("-C", world.origin, "show-ref").stdout == origin_refs1
    assert sorted(p.name for p in a.gh_state.iterdir()) == prs1

    # Fixed live: the next sync captures it as usual.
    (mem / "note.md").write_text("one\nno secret now\n")
    rc3, out3 = world.cli(a, "sync")
    assert rc3 == 0, out3
    assert blob(world.origin, SB, "memory/note.md") == b"one\nno secret now\n"
    assert_never_committed(world, a)


def test_a_refused_sync_after_an_earlier_pushed_pr_leaves_origin_alone(world, a):
    """A PR pushed before the secret appeared, then merged: the refused sync
    pushes nothing and opens no PR, and the fix then syncs as usual."""
    mem = memdir(a)
    (mem / "clean.md").write_text("fine\n")
    assert world.cli(a, "sync")[0] == 0
    merge_sync_pr(world.origin, a.host, gh_state=a.gh_state)
    assert "memory/clean.md" in names(world.origin, "master")
    refs_before = git("-C", world.origin, "show-ref").stdout
    calls_before = world.gh_log.read_text()

    (mem / "note.md").write_text(f"{TOKEN}\n")
    (mem / "other.md").write_text("also fine\n")
    rc, out = world.cli(a, "sync")

    assert rc == 1, out
    assert "memory/note.md:1: github-token" in out
    assert git("-C", world.origin, "show-ref").stdout == refs_before
    assert "pr create" not in world.gh_log.read_text()[len(calls_before):]
    assert_never_committed(world, a)

    (mem / "note.md").write_text("clean now\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert blob(world.origin, SB, "memory/note.md") == b"clean now\n"
    assert blob(world.origin, SB, "memory/other.md") == b"also fine\n"


def test_an_allow_listed_line_passes(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"one\n{TOKEN}\n")
    allow = machineconf.secretscan_allow_path(a.repo, a.host)
    allow.write_text("# reviewed\nmemory/note.md:2:github-token\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert "memory/note.md" in names(world.origin, SB)
    assert TOKEN not in out


def test_allow_listing_after_a_refusal_captures_the_file(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"{TOKEN}\n")
    assert world.cli(a, "sync")[0] == 1
    machineconf.secretscan_allow_path(a.repo, a.host).write_text("memory/note.md:github-token\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert "memory/note.md" in names(world.origin, SB)


def test_a_changed_file_that_now_holds_a_secret_keeps_the_repo_version(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text("v1\n")
    assert world.cli(a, "sync")[0] == 0
    assert blob(world.origin, SB, "memory/note.md") == b"v1\n"

    (mem / "note.md").write_text(f"v1\n{TOKEN}\n")
    rc, out = world.cli(a, "sync")

    assert rc == 1, out
    assert "memory/note.md:2: github-token" in out
    assert (a.repo / "memory" / "note.md").read_bytes() == b"v1\n"
    assert blob(a.repo, f"refs/heads/{SB}", "memory/note.md") == b"v1\n"
    assert blob(world.origin, SB, "memory/note.md") == b"v1\n"
    assert TOKEN in (mem / "note.md").read_text()  # live left alone
    assert_never_committed(world, a)


def test_a_deleted_live_file_still_propagates_alongside_a_refusal(world, a):
    mem = memdir(a)
    (mem / "old.md").write_text("old\n")
    (a.claude / "CLAUDE.md").write_text("# keeps the sync branch alive\n")
    assert world.cli(a, "sync")[0] == 0
    assert "memory/old.md" in names(world.origin, SB)

    (mem / "old.md").unlink()
    (mem / "new.md").write_text(f"{TOKEN}\n")
    rc, out = world.cli(a, "push")  # push still pushes the clean part

    assert rc == 1, out
    assert has_ref(world.origin, f"refs/heads/{SB}")
    for repo, ref in ((world.origin, SB), (a.repo, f"refs/heads/{SB}")):
        tree = names(repo, ref)
        assert "memory/old.md" not in tree
        assert "memory/new.md" not in tree
    assert_never_committed(world, a)


# ── a run that dies between capture and the scan ─────────────────────────


def token_files(repo: Path) -> list[str]:
    """Files in the clone's working tree (not .git) that hold the token."""
    found = []
    for path in repo.rglob("*"):
        if ".git" in path.relative_to(repo).parts or not path.is_file():
            continue
        if TOKEN.encode() in path.read_bytes():
            found.append(path.relative_to(repo).as_posix())
    return found


def uncommitted(repo: Path) -> str:
    return git("-C", repo, "status", "--porcelain", "--untracked-files=all", "--", "memory").stdout


def _interrupt(*_a, **_k):
    raise KeyboardInterrupt


def _git_fails(*_a, **_k):
    raise gitflow.Fail("could not list what capture changed (git add failed).")


@pytest.mark.parametrize(
    ("target", "boom", "rc"),
    [
        (secretscan, ("scan_paths", _interrupt), 130),
        (gitflow, ("captured_changes", _git_fails), 1),
        (gitflow, ("_restore_path", _git_fails), 1),
    ],
    ids=["ctrl-c-in-scan", "git-fails-listing", "hold-back-fails"],
)
def test_a_run_that_dies_after_capture_leaves_no_secret_in_the_clone(
    world, a, monkeypatch, target, boom, rc
):
    mem = memdir(a)
    (mem / "note.md").write_text(f"x\n{TOKEN}\n")
    (mem / "clean.md").write_text("fine\n")
    name, fn = boom
    if name == "_restore_path":
        # Only the hold-back fails; the cleanup's own restore works.
        real, calls = gitflow._restore_path, []

        def first_fails(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                _git_fails()
            return real(*args, **kwargs)

        fn = first_fails
    with monkeypatch.context() as patch:
        patch.setattr(target, name, fn)
        got, out = world.cli(a, "sync")

    assert got == rc, out
    assert TOKEN not in out
    assert token_files(a.repo) == []
    assert uncommitted(a.repo) == ""
    assert_never_committed(world, a)
    # A later pull commits nothing unscanned (there is nothing left).
    assert world.cli(a, "pull")[0] == 0
    assert_never_committed(world, a)


def test_the_cleanup_falls_back_when_listing_changes_fails(world, a, monkeypatch):
    """Both listings in captured_changes fail: the cleanup lists the
    capture roots with git diff and ls-files instead."""
    mem = memdir(a)
    (mem / "note.md").write_text(f"{TOKEN}\n")
    monkeypatch.setattr(gitflow, "captured_changes", _git_fails)
    rc, out = world.cli(a, "sync")
    assert rc == 1, out
    assert "could not all be put back" not in out
    assert token_files(a.repo) == []
    assert_never_committed(world, a)


def test_a_failed_cleanup_says_what_to_check(world, a, monkeypatch):
    (memdir(a) / "note.md").write_text(f"{TOKEN}\n")
    monkeypatch.setattr(gitflow, "captured_changes", _git_fails)
    monkeypatch.setattr(gitflow, "_uncommitted_in_roots", _git_fails)
    rc, out = world.cli(a, "sync")
    assert rc == 1, out
    assert "could not all be put back" in out and "git -C" in out
    assert TOKEN not in out


# ── a dirty clone: the 'clone edits' commits are scanned too ─────────────


@pytest.mark.parametrize("rel", ["memory/note.md", "dot-claude/agents/leak.md"])
def test_pull_on_a_dirty_clone_does_not_commit_a_secret(world, a, rel):
    """A live file a crashed run left in the clone, then 'pull': the clone
    edits commit holds it back, commits nothing and refuses."""
    (a.repo / rel).write_text(f"left over\n{TOKEN}\n")
    (a.repo / "memory" / "fine.md").write_text("clean leftover\n")
    rc, out = world.cli(a, "pull")
    assert rc == 1, out
    assert f"{rel}:2: github-token" in out
    assert "held back 1 file(s)" in out and "Nothing else was committed" in out
    assert TOKEN not in out
    assert not (a.repo / rel).exists()
    assert not has_ref(a.repo, f"refs/heads/{SB}")
    assert (a.repo / "memory" / "fine.md").is_file()  # left for the next run
    assert_never_committed(world, a)
    # Restored, so the next pull goes through and commits the clean leftover.
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    assert "memory/fine.md" in names(a.repo, f"refs/heads/{SB}")
    assert_never_committed(world, a)


def test_a_leftover_in_live_and_clone_then_pull_then_sync_refuses_normally(world, a):
    """What a killed run leaves (the live files copied into the clone):
    'pull' holds the secret back, then 'sync' refuses the usual way (not
    "refusing to capture"), and once fixed captures as usual."""
    mem = memdir(a)
    for root in (mem, a.repo / "memory"):
        (root / "note.md").write_text(f"x\n{TOKEN}\n")
        (root / "fine.md").write_text("fine\n")
    rc, out = world.cli(a, "pull")
    assert rc == 1, out
    assert "memory/note.md:2: github-token" in out
    rc, out = world.cli(a, "sync")
    assert rc == 1, out
    assert "refusing to capture" not in out
    assert "memory/note.md:2: github-token" in out
    assert "Everything else was committed" in out
    assert_never_committed(world, a)
    (mem / "note.md").write_text("x\nclean\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert blob(world.origin, SB, "memory/note.md") == b"x\nclean\n"
    assert blob(world.origin, SB, "memory/fine.md") == b"fine\n"
    assert_never_committed(world, a)


def test_push_squash_on_a_dirty_clone_does_not_commit_a_secret(world, a):
    """do_squash's clone edits commit (push after a capture) is scanned."""
    ctx = a.ctx()
    (a.repo / "memory" / "note.md").write_text(f"{TOKEN}\n")
    from contextlib import ExitStack

    with ExitStack() as stack:
        gitflow.begin_sync(ctx, stack)
        with pytest.raises(gitflow.CaptureRefused) as held:
            gitflow.do_squash(ctx)
    assert held.value.paths == ["memory/note.md"]
    assert not (a.repo / "memory" / "note.md").exists()
    assert_never_committed(world, a)


def test_adopting_origins_sync_branch_scans_clone_edits(world, a):
    """A fresh clone picking up this machine's open sync branch commits
    its uncommitted edits too; a secret there is held back."""
    (a.claude / "CLAUDE.md").write_text("# pending on a\n")
    assert world.cli(a, "sync")[0] == 0
    shutil.rmtree(a.repo)
    git("clone", "-q", "-c", "core.autocrlf=false", world.origin, a.repo)
    (a.repo / "memory" / "note.md").write_text(f"{TOKEN}\n")
    rc, out = world.cli(a, "pull")
    assert rc == 1, out
    assert "picked up this machine's open" in out
    assert "memory/note.md:1: github-token" in out
    assert not (a.repo / "memory" / "note.md").exists()
    assert_never_committed(world, a)


# ── the applied stamp after a refusal ────────────────────────────────────


def test_refuse_then_the_clone_moves_then_sync_refuses_the_same_way(world, a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"one\n{TOKEN}\n")
    (mem / "clean.md").write_text("fine\n")
    rc1, out1 = world.cli(a, "sync")
    world.commit_on_origin({"dot-claude/agents/other.md": b"from another machine\n"}, "other")

    rc2, out2 = world.cli(a, "sync")

    assert rc1 == rc2 == 1, out2
    assert refusal_lines(out1) == refusal_lines(out2) != []
    assert "refusing to capture" not in out2 and "stale" not in out2
    assert "moved" not in out2
    assert_never_committed(world, a)
    # Fixed: the next sync integrates the other machine's change as usual.
    (mem / "note.md").write_text("one\nclean now\n")
    rc3, out3 = world.cli(a, "sync")
    assert rc3 == 0, out3
    assert (a.claude / "agents" / "other.md").read_bytes() == b"from another machine\n"
    assert_never_committed(world, a)


# ── commands that capture first ──────────────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ("override", "add", ".theme"),
        ("override", "remove", ".theme"),
        ("profile", "use", "host-a"),
        ("tier", "basic"),
    ],
    ids=lambda argv: "-".join(argv[:2]),
)
def test_a_refusal_says_the_requested_change_was_not_made(world, a, argv):
    (a.claude / "agents").mkdir(exist_ok=True)
    (a.claude / "agents" / "leak.md").write_text(f"{TOKEN}\n")
    conf = machineconf.machine_conf_path(a.repo, a.host)
    conf_before = conf.read_bytes()
    rc, out = world.cli(a, *argv)
    assert rc == 1, out
    assert "dot-claude/agents/leak.md:1: github-token" in out
    assert f"The requested change ({' '.join(argv)}) was NOT made" in out
    assert TOKEN not in out
    assert conf.read_bytes() == conf_before
    assert not (a.repo / "machines" / f"{a.host}.settings.json").exists()
    assert_never_committed(world, a)


def test_profile_copy_refusal_says_the_copy_was_not_made(world, a):
    world.commit_on_origin({"machines/host-b/agents/b.md": b"b's agent\n"}, "b profile")
    assert world.cli(a, "pull")[0] == 0
    (a.claude / "agents").mkdir(exist_ok=True)
    (a.claude / "agents" / "leak.md").write_text(f"{TOKEN}\n")
    rc, out = world.cli(a, "profile", "copy", "host-b", "--yes")
    assert rc == 1, out
    assert "The requested change (profile copy host-b) was NOT made" in out
    assert not (a.repo / "machines" / "host-a").exists()
    assert_never_committed(world, a)


# ── size ─────────────────────────────────────────────────────────────────


def test_an_oversize_file_is_refused(world, a, monkeypatch):
    monkeypatch.setenv(secretscan.MAX_ENV, "0.001")  # about 1 KiB
    monkeypatch.setenv(secretscan.WARN_ENV, "0.0005")
    mem = memdir(a)
    (mem / "big.md").write_text("x" * 4000 + "\n")
    (mem / "small.md").write_text("ok\n")
    rc, out = world.cli(a, "sync")
    assert rc == 1, out
    assert "memory/big.md: too large" in out
    committed = names(a.repo, f"refs/heads/{SB}")
    assert "memory/big.md" not in committed and "memory/small.md" in committed
    assert not (a.repo / "memory" / "big.md").exists()


def test_warnings_alone_exit_0_and_capture(world, a, monkeypatch):
    monkeypatch.setenv(secretscan.WARN_ENV, "0.001")
    mem = memdir(a)
    (mem / "big.md").write_text("x" * 4000 + "\n")
    machineconf.secretscan_allow_path(a.repo, a.host).write_text("not a valid entry\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert "secret scan: memory/big.md: large file" in out
    assert "line 1 is malformed" in out
    assert "memory/big.md" in names(world.origin, SB)


def test_a_clean_capture_prints_nothing_from_the_scan(world, a):
    (memdir(a) / "note.md").write_text("plain\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert "secret scan" not in out
    assert "memory/note.md" in names(world.origin, SB)


def test_only_files_capture_changed_are_scanned(world, a):
    """A token-shaped line already in the repo (another machine's, or a
    fixture) is not capture's to judge, so it never blocks a sync."""
    world.commit_on_origin({"docs/sample.md": f"{TOKEN}\n".encode()}, "sample")
    assert world.cli(a, "pull")[0] == 0
    (a.claude / "CLAUDE.md").write_text("# edited\n")
    rc, out = world.cli(a, "sync")
    assert rc == 0, out


# ── hooks ────────────────────────────────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
def test_the_session_hook_never_fails_when_sync_exits_1(tmp_path, event):
    """The hook in dot-claude/settings.json wraps the sync: a refusal (exit
    1) is logged and shown as a message, and the hook itself exits 0."""
    shipped = Path(__file__).resolve().parents[2] / "dot-claude" / "settings.json"
    if not shipped.is_file():
        pytest.skip("no dot-claude/settings.json in this tree")
    settings = json.loads(shipped.read_text())
    commands = [
        h["command"]
        for entry in settings["hooks"][event]
        for h in entry["hooks"]
        if "claude-sync.sh\" sync" in h.get("command", "")
    ]
    assert len(commands) == 1
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / "claude-config").mkdir()
    fake = home / "claude-config" / "claude-sync.sh"
    fake.write_text("#!/bin/sh\necho 'claude-sync: held back 1 file(s)' >&2\nexit 1\n")
    fake.chmod(0o755)
    env = {**os.environ, "HOME": str(home)}
    result = subprocess.run(
        ["bash", "-c", commands[0]], env=env, capture_output=True, text=True, timeout=30, check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["systemMessage"].startswith("claude-config sync failed")
    log = (home / ".claude" / "claude-config-sync.log").read_text()
    assert "held back" in log and f"{event} exit=1" in log


def test_a_pooled_skill_edit_is_scanned_and_held_back(world):
    world.commit_on_origin(
        {
            "machines/_shared/skills/pooled/SKILL.md": b"pool skill\n",
            "machines/host-a/skills/pooled.use": b"",
        },
        "pooled skill",
    )
    a = world.machine("a")
    live = a.agents / "skills" / "pooled" / "SKILL.md"
    assert live.read_bytes() == b"pool skill\n"

    live.write_text(f"pool skill\n{TOKEN}\n")
    rc, out = world.cli(a, "sync")

    assert rc == 1, out
    assert "machines/_shared/skills/pooled/SKILL.md:2: github-token" in out
    assert (a.repo / "machines/_shared/skills/pooled/SKILL.md").read_bytes() == b"pool skill\n"
    assert TOKEN in live.read_text()  # live left alone
    assert_never_committed(world, a)
