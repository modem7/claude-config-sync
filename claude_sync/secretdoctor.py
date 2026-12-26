# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The read-only secret scan `claude-sync doctor` prints (issue 73).

Looks at the live files capture would take and scans those that are new
or differ from the clone's copy: capture scans changed files only, so an
unchanged file is never held back and is not reported here. The roots
come from capture's own lists in syncfiles, so the two cannot drift.
~/.claude.json is not scanned: capture takes only eligible MCP servers
from it, and the MCP report covers its literal credentials.

Paths are repo-relative (dot-claude/..., dot-agents/..., memory/...), the
same paths the allow list in machines/<host>.secretscan-allow uses at
capture. Prints file, line and rule only, never a value. Writes nothing.
Every line is a WARNING or a note, never an ISSUE, so the doctor exit
code does not change.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from claude_sync import gitflow, machineconf, profile, secretscan, syncfiles
from claude_sync.memorypath import resolve_memory_dir
from claude_sync.util import Fail, printable

if TYPE_CHECKING:
    from claude_sync.gitflow import SyncCtx

SKIPPED_LINE = "Secret scan skipped: internal error."


def _live_roots(ctx: SyncCtx) -> list[tuple[Path, str]]:
    """(live folder, repo folder) pairs capture mirrors, memory included
    when this machine syncs it. A top-level entry the machine's profile
    owns maps to machines/<profile>/<kind>/<name>, where capture writes it
    back (a pooled skill to machines/_shared/skills/<name>); an owned name
    the profile no longer lists is not captured at all."""
    owned: dict[str, set[str]] = {}
    listed: dict[str, set[str]] = {}
    pooled: set[str] = set()
    prof = ""
    try:
        prof = gitflow.current_profile(ctx)
        owned = profile.profile_excludes(ctx.repo, ctx.claude_home, prof)
        for kind, markers in profile.profile_live_markers(ctx.claude_home, ctx.agents_home).items():
            owned[kind] |= markers  # never captured, so never scanned
        pdir = profile.profile_dir(ctx.repo, prof)
        listed = {kind: set(profile.profile_entries(pdir, kind)) for kind in owned}
        pooled = set(profile.profile_pooled(pdir))
    except (Fail, OSError):
        owned, listed, pooled = {}, {}, set()  # doctor's profile check reports a broken profile
    roots: list[tuple[Path, str]] = []
    for kind, live, in_repo in syncfiles._pairs(ctx.claude_home, ctx.agents_home, ctx.repo):
        shared = in_repo.relative_to(ctx.repo).as_posix()
        names = owned.get(kind, set())
        if not names or not live.is_dir() or live.is_symlink():
            roots.append((live, shared))
            continue
        for entry in sorted(os.listdir(live)):
            if entry not in names:
                roots.append((live / entry, f"{shared}/{entry}"))
            elif entry in listed.get(kind, set()):
                roots.append((live / entry, f"machines/{prof}/{kind}/{entry}"))
            elif kind == "skills" and entry in pooled:
                roots.append((live / entry, f"machines/{profile.POOL}/skills/{entry}"))
    if gitflow.memory_mode(ctx) != gitflow.MEMORY_OFF:
        project = machineconf.read_primary_project_path(ctx.repo, ctx.hostname)
        if project is not None:
            roots.append((resolve_memory_dir(ctx.claude_home, project), "memory"))
    return roots


def _walk(live: Path, rel: str) -> Iterator[tuple[Path, str]]:
    """Regular files under `live` as (path, repo path). Links are not
    followed; .gitkeep and in-flight temp files are left out, as capture
    leaves them out."""
    for dirpath, dirnames, filenames in os.walk(live, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        sub = Path(dirpath).relative_to(live).as_posix()
        prefix = rel if sub == "." else f"{rel}/{sub}"
        for name in sorted(filenames):
            if name == syncfiles.GITKEEP or syncfiles._is_tmp(name):
                continue
            yield Path(dirpath) / name, f"{prefix}/{name}"


def _candidates(ctx: SyncCtx) -> Iterator[tuple[Path, str]]:
    for live, in_repo in syncfiles._FILES:
        path = ctx.claude_home / live
        if path.is_file():
            yield path, in_repo
    for live, rel in _live_roots(ctx):
        if live.name == syncfiles.GITKEEP or syncfiles._is_tmp(live.name):
            continue
        if live.is_symlink():
            continue
        if live.is_dir():
            yield from _walk(live, rel)
        elif live.is_file():
            yield live, rel


def _changed(live: Path, clone: Path) -> bool:
    """Whether capture would write `live` over `clone` (new or other bytes)."""
    try:
        a = os.lstat(live)
        if not stat.S_ISREG(a.st_mode):
            return False  # links and the like are skipped by the scan anyway
        b = os.lstat(clone)
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(b.st_mode) or a.st_size != b.st_size:
        return True
    return not syncfiles._same_bytes(live, clone)


def _report(ctx: SyncCtx) -> list[str]:
    allow_path = machineconf.secretscan_allow_path(ctx.repo, ctx.hostname)
    allow = secretscan.load_allow_list(allow_path)
    warn, hard, limit_warnings = secretscan.resolve_limits()
    report = secretscan.Report(warnings=limit_warnings + allow.warnings)
    for live, rel in _candidates(ctx):
        if not _changed(live, ctx.repo / rel):
            continue
        result = secretscan.scan_file(live, allow=allow, max_warn=warn, max_hard=hard, rel=rel)
        if result.symlink or result.not_regular:
            report.skipped += 1
            continue
        report.scanned += 1
        if result.notable:
            report.files.append(result)

    lines = [f"WARNING: secret scan: {line}" for line in secretscan.format_report(report)]
    held = len(report.refused)
    lines.append(
        f"Secret scan: {report.scanned} new or changed live file(s) that capture would take"
        f" checked; {held} would be held back."
    )
    if held:
        allow_rel = f"machines/{printable(ctx.hostname)}.secretscan-allow"
        lines.append(
            f"WARNING: secret scan: 'sync' will hold this machine's capture back (clean files"
            " committed locally, nothing pushed or pulled) until each rule hit or too-large"
            " file above is fixed in the live config, or a false positive is allow-listed in"
            f" {allow_rel}, one entry per line: path:RULE or path:LINE:RULE."
        )
    return lines


def secret_report(ctx: SyncCtx) -> list[str]:
    """Lines for doctor. Never raises, never writes, never prints a value."""
    try:
        return _report(ctx)
    except Exception:  # noqa: BLE001 - a report must not stop doctor or show a traceback
        return [SKIPPED_LINE]
