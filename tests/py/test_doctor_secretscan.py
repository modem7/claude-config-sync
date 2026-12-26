# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The read-only secret scan in `claude-sync doctor` (issue 73): new or
changed live files capture would take are reported by file, line and rule,
never by value, as WARNING lines that leave the exit code alone.

Every token-shaped string is built at run time from pieces, so this file
never holds a literal that a secret scanner would flag. Placeholder
hostnames only: this file is published.
"""

from __future__ import annotations

import io
import os
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from claude_sync import doctor, gitflow, machineconf, secretdoctor
from claude_sync.util import Fail

TOKEN = "gh" + "p_" + "Z9y8" * 9
SUMMARY = "Secret scan: "
HOLD = "'sync' will hold this machine's capture back"


def run_doctor(m) -> tuple[int, str]:
    """(exit code, output) of do_doctor as machine m, without remediate."""
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        try:
            with ExitStack() as stack:
                rc = doctor.do_doctor(m.ctx(), stack)
        except Fail as err:
            print(f"claude-sync: {err.message}\n{err.hint}")
            rc = 1
    return rc, buf.getvalue()


def memdir(m) -> Path:
    d = gitflow.memory_dir_of(m.ctx())
    d.mkdir(parents=True, exist_ok=True)
    return d


def snapshot(*roots: Path, skip_git: bool = False) -> dict[str, tuple[bytes, int]]:
    """Bytes and mtime of every file under the roots, the clone's .git
    included unless `skip_git`."""
    seen: dict[str, tuple[bytes, int]] = {}
    for root in roots:
        for dirpath, dirs, files in os.walk(root):
            if skip_git:
                dirs[:] = [d for d in dirs if d != ".git"]
            for name in files:
                p = Path(dirpath) / name
                if p.is_symlink():
                    continue
                seen[str(p)] = (p.read_bytes(), p.stat().st_mtime_ns)
    return seen


def scan_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if "secret scan" in ln.casefold()]


@pytest.fixture
def a(world):
    return world.machine("a")


def test_clean_tree_prints_one_clean_line(a):
    (memdir(a) / "note.md").write_text("# note\nnothing secret here\n")
    rc, out = run_doctor(a)
    assert rc == 0, out
    lines = scan_lines(out)
    want = (
        "Secret scan: 1 new or changed live file(s) that capture would take checked;"
        " 0 would be held back."
    )
    assert lines == [want], out
    assert "No issues found - sync is healthy." in out


def test_unchanged_files_are_not_scanned(a):
    # After a pull the live files equal the clone's, so nothing is new.
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert any(ln.startswith(SUMMARY + "0 new or changed") for ln in out.splitlines()), out


def test_a_token_is_reported_by_file_line_rule_and_never_shown(a):
    (memdir(a) / "note.md").write_text(f"# note\nclean\nuse {TOKEN} here\n")
    (a.claude / "hooks").mkdir(exist_ok=True)
    (a.claude / "hooks" / "h.sh").write_text(f"#!/bin/sh\nexport GH={TOKEN}\n")
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert TOKEN not in out
    assert TOKEN[4:20] not in out
    assert "WARNING: secret scan: memory/note.md:3: github-token" in out
    assert "WARNING: secret scan: dot-claude/hooks/h.sh:2: github-token" in out
    assert "ISSUE:" not in out
    assert "2 would be held back." in out
    hold = [ln for ln in out.splitlines() if HOLD in ln]
    assert len(hold) == 1 and hold[0].startswith("WARNING: ")
    assert "machines/host-a.secretscan-allow" in hold[0]
    assert "path:LINE:RULE" in hold[0]


def test_an_allow_listed_line_passes(a):
    (memdir(a) / "note.md").write_text(f"x\nuse {TOKEN} here\n")
    allow = machineconf.secretscan_allow_path(a.repo, a.host)
    allow.write_text("# reviewed\nmemory/note.md:2:github-token\n")
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert "github-token" not in out
    assert "0 would be held back." in out


def test_an_allow_entry_for_another_line_does_not_pass(a):
    (memdir(a) / "note.md").write_text(f"x\nuse {TOKEN} here\n")
    allow = machineconf.secretscan_allow_path(a.repo, a.host)
    allow.write_text("memory/note.md:1:github-token\n")
    _rc, out = run_doctor(a)
    assert "WARNING: secret scan: memory/note.md:2: github-token" in out


def test_a_large_file_is_warned_not_held(a, monkeypatch):
    monkeypatch.setenv("CLAUDE_SYNC_WARN_FILE_MB", "0.001")
    (memdir(a) / "big.md").write_text("plain words\n" * 200)
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert any(
        ln.startswith("WARNING: secret scan: memory/big.md: large file") for ln in out.splitlines()
    ), out
    assert "0 would be held back." in out
    assert HOLD not in out


def test_a_file_over_the_hard_limit_would_be_held(a, monkeypatch):
    monkeypatch.setenv("CLAUDE_SYNC_WARN_FILE_MB", "0.001")
    monkeypatch.setenv("CLAUDE_SYNC_MAX_FILE_MB", "0.002")
    (memdir(a) / "huge.md").write_text("plain words\n" * 400)
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert "WARNING: secret scan: memory/huge.md: too large" in out
    assert HOLD in out


def test_basic_tier_leaves_memory_out(a):
    (memdir(a) / "note.md").write_text(f"use {TOKEN}\n")
    conf = machineconf.machine_conf_path(a.repo, a.host)
    conf.write_text(conf.read_text() + "TIER=basic\n")
    _rc, out = run_doctor(a)
    assert "memory/note.md" not in out


def test_exit_code_is_unchanged_by_a_hit(world, a):
    rc_clean, _ = run_doctor(a)
    (memdir(a) / "note.md").write_text(f"use {TOKEN}\n")
    rc_hit, out = run_doctor(a)
    assert rc_clean == rc_hit == 0, out


def test_nothing_is_written(a):
    mem = memdir(a)
    (mem / "note.md").write_text(f"use {TOKEN}\n")
    (a.claude / "CLAUDE.md").write_text(f"# changed\n{TOKEN}\n")
    before = snapshot(a.claude, a.agents, a.repo)
    lines = secretdoctor.secret_report(a.ctx())
    assert any("github-token" in ln for ln in lines), lines
    assert snapshot(a.claude, a.agents, a.repo) == before
    # Doctor as a whole: its upstream check fetches (.git), the tree is untouched.
    before = snapshot(a.claude, a.agents, a.repo, skip_git=True)
    run_doctor(a)
    assert snapshot(a.claude, a.agents, a.repo, skip_git=True) == before


def test_an_internal_error_is_one_line(a, monkeypatch):
    (memdir(a) / "note.md").write_text(f"use {TOKEN}\n")

    def boom(*_args, **_kw):
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(secretdoctor.secretscan, "scan_file", boom)
    rc, out = run_doctor(a)
    assert rc == 0, out
    assert scan_lines(out) == [secretdoctor.SKIPPED_LINE]
    assert TOKEN not in out


def test_temp_and_gitkeep_files_are_left_out(a):
    mem = memdir(a)
    (mem / ".gitkeep").write_text(f"{TOKEN}\n")
    (mem / "x.md.claude-sync-tmp").write_text(f"{TOKEN}\n")
    _rc, out = run_doctor(a)
    assert "github-token" not in out


def test_linked_files_are_not_followed(a, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text(f"{TOKEN}\n")
    try:
        (memdir(a) / "link.md").symlink_to(outside)
    except OSError:
        pytest.skip("no symlinks here")
    _rc, out = run_doctor(a)
    assert "github-token" not in out


def test_a_profile_entry_is_compared_and_named_where_capture_puts_it(world):
    world.commit_on_origin(
        {"machines/host-a/hooks/own.sh": b"#!/bin/sh\necho mine\n"},
        "profile hook",
        executable=("machines/host-a/hooks/own.sh",),
    )
    a = world.machine("a")
    assert (a.claude / "hooks" / "own.sh").is_file()
    _rc, out = run_doctor(a)
    assert any(ln.startswith(SUMMARY + "0 new or changed") for ln in out.splitlines()), out

    (a.claude / "hooks" / "own.sh").write_text(f"#!/bin/sh\necho {TOKEN}\n")
    _rc, out = run_doctor(a)
    assert "WARNING: secret scan: machines/host-a/hooks/own.sh:2: github-token" in out
    assert "dot-claude/hooks/own.sh" not in out


def test_a_pooled_skill_is_named_where_capture_puts_it(world):
    world.commit_on_origin(
        {
            "machines/_shared/skills/pooled/SKILL.md": b"pool skill\n",
            "machines/host-a/skills/pooled.use": b"",
        },
        "pooled skill",
    )
    a = world.machine("a")
    (a.agents / "skills" / "pooled" / "SKILL.md").write_text(f"pool skill\n{TOKEN}\n")
    _rc, out = run_doctor(a)
    assert "WARNING: secret scan: machines/_shared/skills/pooled/SKILL.md:2: github-token" in out
    assert "dot-agents/skills/pooled" not in out
