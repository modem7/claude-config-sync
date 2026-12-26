# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Issue 125: a sync PR can ship hooks, scripts and binaries to every
machine. gitflow.flagged_files lists the new or changed ones; do_push
prints them and keeps a block listing them in the PR body. Flag only,
never block.

Fixtures with odd modes or names are built with git plumbing (hash-object,
update-index --cacheinfo, commit-tree), never os.chmod, so they hold on
Windows too.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from helpers import git, rev

from claude_sync import gitflow, pr
from claude_sync.gitflow import SyncCtx
from claude_sync.util import Fail, run

START = "<!-- claude-sync:flags -->"
END = "<!-- /claude-sync:flags -->"
BASE = "refs/remotes/origin/master"
TIP = "refs/heads/sync/host-a"


# ── plumbing helpers ──────────────────────────────────────────────────────


def blob(repo: Path, data: bytes, scratch: Path) -> str:
    """Writes `data` as a blob (no filters) and returns its id."""
    scratch.mkdir(parents=True, exist_ok=True)
    f = scratch / "blob.tmp"
    f.write_bytes(data)
    return git("-C", repo, "hash-object", "-w", "--no-filters", f).stdout.strip()


def commit(repo: Path, parent: str, files: dict, scratch: Path, msg: str = "c") -> str:
    """A commit on top of `parent` (a rev) changing `files`: path ->
    bytes (mode 100644), (mode, bytes), or None to delete. The clone's own
    index and working tree are not touched."""
    scratch.mkdir(parents=True, exist_ok=True)
    index = scratch / "index.tmp"
    index.unlink(missing_ok=True)
    env = {"GIT_INDEX_FILE": str(index)}

    def g(*args):
        result = run(["git", "-C", str(repo), *map(str, args)], env=env)
        assert result.returncode == 0, f"git {' '.join(map(str, args))}: {result.stderr}"
        return result.stdout.strip()

    g("read-tree", parent)
    for rel, value in files.items():
        if value is None:
            g("update-index", "--force-remove", "--", rel)
            continue
        mode, data = value if isinstance(value, tuple) else ("100644", value)
        sha = data if mode == "160000" else blob(repo, data, scratch)
        g("update-index", "--add", "--cacheinfo", f"{mode},{sha},{rel}")
    tree = g("write-tree")
    return git("-C", repo, "commit-tree", tree, "-p", parent, "-m", msg).stdout.strip()


def ctx_for(repo: Path, host: str = "host-a") -> SyncCtx:
    ctx = SyncCtx(repo=repo, claude_home=repo / "x", agents_home=repo / "y", hostname=host)
    ctx.default = "master"
    return ctx


@pytest.fixture
def clone(git_repo, tmp_path):
    """The git_repo clone, with refs/remotes/origin/master as the base."""
    return git_repo.clone


def on_branch(repo: Path, files: dict, scratch: Path, base: str = BASE) -> str:
    tip = commit(repo, base, files, scratch)
    git("-C", repo, "update-ref", TIP, tip)
    return tip


# ── flagged_files ─────────────────────────────────────────────────────────


def test_each_flag_type_and_the_joined_reason_format(clone, tmp_path):
    s = tmp_path / "s"
    base_sha = rev(clone, BASE)
    on_branch(
        clone,
        {
            "a/hook.sh": b"echo hi\n",
            "a/Tool.PS1": b"Write-Host hi\n",
            "a/run.cmd": b"@echo off\n",
            "a/run.BAT": b"@echo off\n",
            "a/tool.py": b"print(1)\n",
            "a/noext": b"#!/bin/sh\necho hi\n",
            "a/blob.bin": b"\x7fELF\x00\x01\x02",
            "a/late-nul.dat": b"a" * 9000 + b"\x00",
            "a/exec": ("100755", b"plain text\n"),
            "a/notes.md": b"# notes\n",
            "a/all.sh": ("100755", b"#!/bin/sh\n\x00"),
            "a/link.sh": ("120000", b"target.sh"),
            "a/sub.sh": ("160000", base_sha),
        },
        s,
    )
    got = gitflow.flagged_files(ctx_for(clone), BASE, TIP)
    assert got == [
        ("a/Tool.PS1", ".ps1 script"),
        ("a/all.sh", ".sh script, #! line, binary, made executable"),
        ("a/blob.bin", "binary"),
        ("a/exec", "made executable"),
        ("a/hook.sh", ".sh script"),
        ("a/noext", "#! line"),
        ("a/run.BAT", ".bat script"),
        ("a/run.cmd", ".cmd script"),
        ("a/tool.py", ".py script"),
    ]


def test_mode_rule_only_fires_when_newly_executable(clone, tmp_path):
    s = tmp_path / "s"
    base = commit(
        clone, BASE,
        {"a/was-plain": b"x\n", "a/was-exec": ("100755", b"x\n"), "a/drop-exec": ("100755", b"x\n")},
        s,
    )  # fmt: skip
    git("-C", clone, "update-ref", "refs/remotes/origin/master", base)
    on_branch(
        clone,
        {
            "a/was-plain": ("100755", b"x\n"),
            "a/was-exec": ("100755", b"changed\n"),
            "a/drop-exec": ("100644", b"x\n"),
        },
        s,
    )
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [("a/was-plain", "made executable")]


def test_type_change_to_a_regular_file_is_checked(clone, tmp_path):
    s = tmp_path / "s"
    base = commit(clone, BASE, {"a/thing": ("120000", b"elsewhere")}, s)
    git("-C", clone, "update-ref", "refs/remotes/origin/master", base)
    on_branch(clone, {"a/thing": b"#!/bin/sh\n"}, s)
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [("a/thing", "#! line")]


def test_content_comes_from_the_blob_not_the_working_tree(clone, tmp_path):
    on_branch(clone, {"a/from-blob": b"#!/bin/sh\n", "a/from-disk": b"plain\n"}, tmp_path / "s")
    (clone / "a").mkdir()
    (clone / "a" / "from-blob").write_bytes(b"plain\n")
    (clone / "a" / "from-disk").write_bytes(b"#!/bin/sh\n\x00")
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [("a/from-blob", "#! line")]


def test_deletions_are_not_listed(clone, tmp_path):
    s = tmp_path / "s"
    base = commit(clone, BASE, {"a/old.sh": b"#!/bin/sh\n"}, s)
    git("-C", clone, "update-ref", "refs/remotes/origin/master", base)
    on_branch(clone, {"a/old.sh": None}, s)
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == []


def test_files_already_on_the_default_branch_are_not_listed(clone, tmp_path):
    """Three dots: only what the sync branch changed since it forked. origin
    moved on (a merged PR changed shared.sh); the branch still has the old
    copy, which a two-dot diff would list as changed."""
    s = tmp_path / "s"
    fork = commit(clone, BASE, {"a/shared.sh": b"#!/bin/sh\nold\n"}, s)
    git("-C", clone, "update-ref", "refs/remotes/origin/master", fork)
    tip = commit(clone, fork, {"a/mine.sh": b"echo mine\n"}, s)
    git("-C", clone, "update-ref", TIP, tip)
    moved = commit(clone, fork, {"a/shared.sh": b"#!/bin/sh\nnew\n", "a/theirs.py": b"x\n"}, s)
    git("-C", clone, "update-ref", "refs/remotes/origin/master", moved)
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [("a/mine.sh", ".sh script")]


def test_full_refs_win_over_a_tag_of_the_same_name(clone, tmp_path):
    s = tmp_path / "s"
    on_branch(clone, {"a/real.sh": b"x\n"}, s)
    decoy = commit(clone, BASE, {"a/decoy.sh": b"x\n"}, s)
    git("-C", clone, "update-ref", "refs/tags/sync/host-a", decoy)
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [("a/real.sh", ".sh script")]


def test_big_blobs_are_read_only_as_far_as_needed(clone, tmp_path):
    on_branch(
        clone,
        {"a/big.bin": b"\x00" + b"z" * (3 << 20), "a/big-text": b"#!" + b"y" * (3 << 20)},
        tmp_path / "s",
    )
    assert gitflow.flagged_files(ctx_for(clone), BASE, TIP) == [
        ("a/big-text", "#! line"),
        ("a/big.bin", "binary"),
    ]


def test_a_git_failure_raises_fail(clone, tmp_path):
    on_branch(clone, {"a/x.sh": b"x\n"}, tmp_path / "s")
    with pytest.raises(Fail):
        gitflow.flagged_files(ctx_for(clone), "refs/heads/no-such-branch", TIP)


def test_a_blob_read_failure_raises_fail_with_gits_error(clone):
    with pytest.raises(Fail) as err:
        gitflow._blob_head(ctx_for(clone), "0" * 40)
    assert "cat-file" in err.value.message
    assert "fatal" in err.value.hint


# ── the PR body block ─────────────────────────────────────────────────────


PINNED_BLOCK = (
    f"{START}\n"
    "### Files that can run, or are binary\n"
    "\n"
    "This sync adds or changes these files. Merging sends them to every machine, so check them first.\n"
    "\n"
    "- `dot-claude/hooks/new.sh` (.sh script, #! line, made executable)\n"
    "- `a/b c.bin` (binary)\n"
    f"{END}\n"
)


def test_the_block_format_is_pinned():
    flags = [("dot-claude/hooks/new.sh", ".sh script, #! line, made executable"), ("a/b c.bin", "binary")]
    assert pr.flag_block(flags) == PINNED_BLOCK
    assert pr.flag_block([]) == ""


def test_the_block_caps_its_entries():
    flags = [(f"a/{i:03}.sh", ".sh script") for i in range(60)]
    block = pr.flag_block(flags)
    assert sum(1 for ln in block.splitlines() if ln.startswith("- `")) == 50
    assert "- and 10 more (the sync output lists them all)\n" in block
    long = pr.flag_block([("a/" + "x" * 5000 + ".sh", ".sh script")] * 60)
    assert len(long) < 20000


def test_splice_appends_replaces_and_removes():
    body = "intro\n"
    added = pr.splice_flag_block(body, PINNED_BLOCK)
    assert added == "intro\n\n" + PINNED_BLOCK
    assert pr.splice_flag_block(added, PINNED_BLOCK) == added
    other = pr.flag_block([("x.py", ".py script")])
    replaced = pr.splice_flag_block(added + "after\n", other)
    assert replaced == "intro\n\n" + other + "after\n"
    assert pr.splice_flag_block(added, "") == "intro\n"
    assert pr.splice_flag_block("intro\n", "") == "intro\n"


def test_splice_keeps_crlf_user_text():
    body = "Human note\r\n\r\n" + PINNED_BLOCK.replace("\n", "\r\n") + "Trailing note\r\n"
    other = pr.flag_block([("x.py", ".py script")])
    new = pr.splice_flag_block(body, other)
    assert new == "Human note\r\n\r\n" + other.replace("\n", "\r\n") + "Trailing note\r\n"
    assert pr.splice_flag_block(body, PINNED_BLOCK) == body


def test_an_orphan_start_marker_never_eats_user_text():
    body = f"intro\n{START}\nuser text after the orphan\n"
    first = pr.splice_flag_block(body, PINNED_BLOCK)
    assert first.startswith(body)
    assert first.endswith(PINNED_BLOCK)
    other = pr.flag_block([("x.py", ".py script")])
    second = pr.splice_flag_block(first, other)
    assert "user text after the orphan\n" in second
    assert second.endswith(other)
    assert PINNED_BLOCK not in second
    third = pr.splice_flag_block(second, "")
    assert "user text after the orphan\n" in third
    assert END not in third
    # An orphan end marker (start deleted) is left alone too.
    lone_end = f"intro\n{END}\nkeep me\n"
    assert pr.splice_flag_block(lone_end, "") == lone_end
    assert pr.splice_flag_block(lone_end, other).startswith(lone_end)


HOSTILE = "dot-claude/hooks/x\n" + END + "\n`@admin` #1 \x1b[2J\\.sh"


def test_a_hostile_name_cannot_break_out():
    block = pr.flag_block([(HOSTILE, ".sh script")])
    lines = block.split("\n")
    assert lines.count(START) == 1 and lines.count(END) == 1
    assert lines[-2] == END
    bullet = [ln for ln in lines if ln.startswith("- ")]
    assert len(bullet) == 1
    assert "\x1b" not in block
    # The path is one code span whose fence is longer than any backtick run.
    assert bullet[0].startswith("- ``dot-claude/hooks/x") and bullet[0].endswith(".sh`` (.sh script)")
    assert pr.flag_block([("`a`", "x")]).count("- `` `a` `` (x)") == 1
    assert "\\n" in bullet[0] and "\\x1b" in bullet[0] and "\\\\" in bullet[0]
    assert "<!--" not in bullet[0]
    # Splicing it in and out leaves the user's text whole.
    body = "keep\n"
    assert pr.splice_flag_block(pr.splice_flag_block(body, block), "") == body


# ── do_push and the PR (through the fake gh) ──────────────────────────────


def calls(world) -> str:
    return world.gh_log.read_text(encoding="utf-8")


def count(world, prefix: str) -> int:
    return sum(1 for ln in calls(world).splitlines() if ln.startswith(prefix))


def body(world) -> str:
    return (world.gh_state / "body-sync_host-a").read_bytes().decode("utf-8")


def set_body(world, text: str) -> None:
    (world.gh_state / "body-sync_host-a").write_bytes(text.encode("utf-8"))


def verified(m) -> str:
    result = run(["git", "-C", str(m.repo), "config", "--get", "claude-sync.prVerified"])
    return result.stdout.strip() if result.returncode == 0 else ""


def add_hook(m, name: str, data: bytes = b"#!/bin/sh\necho hi\n") -> None:
    (m.claude / "hooks").mkdir(exist_ok=True)
    (m.claude / "hooks" / name).write_bytes(data)


def edit_md(m, text: str) -> None:
    (m.claude / "CLAUDE.md").write_bytes(text.encode("utf-8") + b"\n")


HEADER = "claude-sync: sync/host-a adds or changes {n} file(s) that can run or are binary; check them before merging its PR:"


def test_create_lists_the_files_in_the_output_and_the_body(world):
    a = world.machine("a")
    add_hook(a, "new.sh")
    out = world.ok(a, "sync")
    assert HEADER.format(n=1) in out
    assert "\n  dot-claude/hooks/new.sh (.sh script, #! line, made executable)\n" in out
    b = body(world)
    assert b.count(START) == 1 and b.count(END) == 1
    assert "- `dot-claude/hooks/new.sh` (.sh script, #! line, made executable)" in b
    assert b.startswith("Config changes captured on machine `host-a`")
    assert verified(a) == rev(a.repo, "sync/host-a")


def test_no_flagged_files_means_no_block_and_no_list(world):
    a = world.machine("a")
    edit_md(a, "just text")
    out = world.ok(a, "sync")
    assert "file(s) that can run" not in out
    assert START not in body(world)


def test_the_list_prints_even_with_nothing_new_to_push(world):
    a = world.machine("a")
    add_hook(a, "new.sh")
    world.ok(a, "sync")
    before = calls(world)
    out = world.ok(a, "sync")
    assert HEADER.format(n=1) in out
    assert "pushed" not in out
    assert calls(world) == before


def test_update_keeps_user_text_and_skips_an_unchanged_body(world):
    a = world.machine("a")
    add_hook(a, "one.sh")
    world.ok(a, "sync")
    set_body(world, "Human note\r\n\r\n" + body(world).replace("\n", "\r\n") + "Trailing note\r\n")
    add_hook(a, "two.sh", b"echo two\n")
    world.ok(a, "sync")
    b = body(world)
    assert b.startswith("Human note\r\n\r\nConfig changes captured")
    assert b.endswith(f"{END}\r\nTrailing note\r\n")
    assert "- `dot-claude/hooks/one.sh`" in b and "- `dot-claude/hooks/two.sh` (.sh script" in b
    assert count(world, "gh pr edit https://github.example/test/repo/pull/1 --repo test/repo --body-file ") == 1
    assert verified(a) == rev(a.repo, "sync/host-a")
    # A new tip with the same list: view, but no edit.
    edits, views = count(world, "gh pr edit"), count(world, "gh pr view")
    edit_md(a, "other text")
    world.ok(a, "sync")
    assert count(world, "gh pr view https://github.example/test/repo/pull/1 --repo test/repo --json body") == views + 1
    assert count(world, "gh pr edit") == edits
    assert body(world) == b


def test_the_block_goes_when_the_flagged_file_is_deleted(world):
    a = world.machine("a")
    edit_md(a, "keep a change pending")
    add_hook(a, "gone.sh")
    out = world.ok(a, "sync")
    assert HEADER.format(n=1) in out
    assert START in body(world) and "- `dot-claude/hooks/gone.sh`" in body(world)
    set_body(world, body(world) + "my note\n")
    (a.claude / "hooks" / "gone.sh").unlink()
    out = world.ok(a, "sync")
    assert "file(s) that can run" not in out
    b = body(world)
    assert START not in b and END not in b
    assert b.endswith("my note\n")


@pytest.mark.parametrize("knob", ["FAKE_GH_EDIT_RC", "FAKE_GH_VIEW_RC"])
def test_a_failing_view_or_edit_warns_and_retries_next_sync(world, monkeypatch, knob):
    a = world.machine("a")
    edit_md(a, "first")
    world.ok(a, "sync")
    before = body(world)
    add_hook(a, "late.sh")
    monkeypatch.setenv(knob, "1")
    rc, out = world.run(a, "sync")
    assert rc == 0, out
    assert "GraphQL: " in out  # gh's own error is shown
    assert "claude-sync: warning: could not update the file list in the description of" in out
    assert "the next sync tries again" in out
    assert verified(a) not in ("", rev(a.repo, "sync/host-a"))  # still the first sync's tip
    assert body(world) == before
    if knob == "FAKE_GH_VIEW_RC":
        assert count(world, "gh pr edit") == 0
    monkeypatch.delenv(knob)
    edits = count(world, "gh pr edit")
    world.ok(a, "sync")
    assert count(world, "gh pr edit") == edits + 1
    assert "- `dot-claude/hooks/late.sh`" in body(world)
    assert verified(a) == rev(a.repo, "sync/host-a")


@pytest.mark.parametrize("error", [Fail("git diff broke"), OSError("no fork")])
def test_a_flagged_files_failure_never_blocks_the_push(world, monkeypatch, error):
    a = world.machine("a")
    add_hook(a, "new.sh")

    def boom(*_args):
        raise error

    monkeypatch.setattr(pr, "flagged_files", boom)
    out = world.ok(a, "sync")
    assert "claude-sync: warning: could not list the new or changed executables and binaries" in out
    assert "pushed sync/host-a." in out
    assert rev(world.origin, "sync/host-a") == rev(a.repo, "sync/host-a")
    assert START not in body(world)
    assert verified(a) == ""
    # On the open-PR path the body is not touched at all.
    edit_md(a, "more")
    set_body(world, body(world) + "note\n")
    before = body(world)
    world.ok(a, "sync")
    assert count(world, "gh pr view") == 0 and count(world, "gh pr edit") == 0
    assert body(world) == before
    assert verified(a) == ""
    # Once it works again, the next sync (nothing new to push) adds the block.
    monkeypatch.setattr(pr, "flagged_files", gitflow.flagged_files)
    world.ok(a, "sync")
    assert "- `dot-claude/hooks/new.sh`" in body(world)
    assert body(world).startswith(before)
    assert verified(a) == rev(a.repo, "sync/host-a")


def test_a_hostile_filename_through_do_push(world):
    a = world.machine("a")
    s = world.tmp / "s"
    tip = commit(a.repo, BASE, {HOSTILE: b"#!/bin/sh\n"}, s)
    git("-C", a.repo, "update-ref", TIP, tip)
    git("-C", a.repo, "update-ref", "refs/tags/sync/host-a", commit(a.repo, BASE, {"decoy.sh": b"x\n"}, s))
    ctx = a.ctx()
    ctx.default = "master"
    import io
    from contextlib import redirect_stderr, redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        pr.do_push(ctx)
    out = buf.getvalue()
    assert "\x1b" not in out
    assert "decoy.sh" not in out
    listed = [ln for ln in out.splitlines() if ln.startswith("  dot-claude/hooks/x")]
    assert len(listed) == 1 and "\\n" in listed[0] and "\\x1b" in listed[0]
    b = body(world)
    lines = b.split("\n")
    assert lines.count(START) == 1 and lines.count(END) == 1
    assert "\x1b" not in b


def test_cap_in_the_body_but_all_in_the_output(world):
    a = world.machine("a")
    files = {f"dot-claude/hooks/h{i:02}.sh": b"echo\n" for i in range(55)}
    tip = commit(a.repo, BASE, files, world.tmp / "s")
    git("-C", a.repo, "update-ref", TIP, tip)
    ctx = a.ctx()
    ctx.default = "master"
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        pr.do_push(ctx)
    out = buf.getvalue()
    assert HEADER.format(n=55) in out
    assert sum(1 for ln in out.splitlines() if ln.startswith("  dot-claude/hooks/h")) == 55
    b = body(world)
    assert sum(1 for ln in b.splitlines() if ln.startswith("- `")) == 50
    assert "- and 5 more (the sync output lists them all)" in b


def test_fake_gh_view_prints_json(world):
    """The fake answers `pr view --json body` the way real gh does."""
    a = world.machine("a")
    edit_md(a, "x")
    world.ok(a, "sync")
    set_body(world, "a\r\nb")
    result = run([str(world.gh_log.parent / "gh.py"), "pr", "view", "https://github.example/test/repo/pull/1",
                  "--repo", "test/repo", "--json", "body"])
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"body": "a\r\nb"}
    assert os.environ.get("FAKE_GH_VIEW_RC") is None
