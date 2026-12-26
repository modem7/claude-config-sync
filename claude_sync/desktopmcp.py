# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""MCP servers in Claude Desktop's claude_desktop_config.json (issue 262).

Desktop keeps one config file per profile: the data dir of the app, or of
each --user-data-dir profile. Only its top-level `mcpServers` object is read
or written; every other key stays as it is. Two legs, both on the MCP_SYNC
switch:

* Repo leg: servers without a literal credential travel between machines
  through mcp/desktop-servers.json, with the rules and the code of
  claude_sync/mcpsync.py (the registry buckets and `machines` lists in
  integrations.json decide where a server may land).
* Local leg: a server missing from one profile on this machine is copied in
  from another profile, secrets included, because it never leaves the
  machine: not the repo, the PR, the log or the public mirror. A literal
  credential is kept out of the repo leg exactly as for ~/.claude.json.

Merges never delete and never replace a server a profile already has. Every
say() line names servers and keys only, never a command, arg, env, header or
url value. Standard library only.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from claude_sync import mcpdoctor, mcpsync, safejson
from claude_sync.util import printable

if TYPE_CHECKING:
    from claude_sync.gitflow import SyncCtx

CONFIG_NAME = "claude_desktop_config.json"
ATTEMPTS = 3
SCAN_TIMEOUT = 10
MARKER = "--user-data-dir="

Say = mcpsync.Say
Scan = Callable[[], list[Path]]


def _norm(path: Path) -> str:
    try:
        path = path.resolve()
    except OSError:
        pass
    return str(path).replace("\\", "/").rstrip("/").casefold()


def standard_dirs(home: Path, platform: str) -> list[Path]:
    """The profile dirs a default install uses, under `home`. Globbed on
    Windows, where the MSIX app keeps its data under Claude-Data."""
    if platform == "win32":
        local = home / "AppData" / "Local" / "Claude-Data"
        found = sorted(p for p in local.glob("*") if p.is_dir()) if local.is_dir() else []
        return [*found, home / "AppData" / "Roaming" / "Claude"]
    if platform == "darwin":
        return [home / "Library" / "Application Support" / "Claude"]
    return [home / ".config" / "Claude"]


def running_profile_dirs() -> list[Path]:
    """--user-data-dir values of the running Claude processes (Windows).
    Any failure gives []: this only finds extra profiles."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
        "ForEach-Object { $_.CommandLine }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=SCAN_TIMEOUT, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found: list[Path] = []
    for line in out.splitlines():
        at = line.find(MARKER)
        if at < 0:
            continue
        rest = line[at + len(MARKER):]
        value = rest[1:rest.find('"', 1)] if rest.startswith('"') and '"' in rest[1:] else rest.split(" ")[0]
        if value:
            found.append(Path(value))
    return found


def discover(
    home: Path, platform: str, explicit: list[str], *, scan: Scan | None = None,
) -> list[Path]:
    """Existing claude_desktop_config.json files: default dirs, then the
    conf's DESKTOP_PROFILES entries (a dir or the file), then the running
    profiles from `scan`. No duplicates; order is stable."""
    dirs = standard_dirs(home, platform)
    candidates = [d / CONFIG_NAME for d in dirs]
    for entry in explicit:
        p = Path(entry)
        candidates.append(p if p.name == CONFIG_NAME else p / CONFIG_NAME)
    if scan is not None:
        candidates += [d / CONFIG_NAME for d in scan()]
    seen: set[str] = set()
    out: list[Path] = []
    for c in candidates:
        key = _norm(c)
        if key in seen or not c.is_file():
            continue
        seen.add(key)
        out.append(c)
    return out


def profile_label(path: Path) -> str:
    return printable(path.parent.name or str(path.parent))


def capture_all(profiles: list[Path], repo: Path, policy: mcpsync.Policy, say: Say) -> bool:
    """Repo leg, capture: each profile's eligible servers into the repo file."""
    wrote = False
    for path in profiles:
        wrote |= mcpsync.capture(
            path, repo, policy, say,
            repo_file=mcpsync.DESKTOP_REPO_FILE, label=f"Desktop profile {profile_label(path)}",
        )
    return wrote


def apply_all(
    profiles: list[Path], repo: Path, policy: mcpsync.Policy, backup_dir: Path, say: Say,
) -> bool:
    """Repo leg, apply, then the local leg."""
    wrote = False
    for path in profiles:
        wrote |= mcpsync.apply(
            path, repo, policy, backup_dir, say,
            repo_file=mcpsync.DESKTOP_REPO_FILE, label=f"Desktop profile {profile_label(path)}",
        )
    wrote |= propagate(profiles, policy, backup_dir, say)
    return wrote


def _servers(path: Path, label: str, say: Say) -> dict[str, Any] | None:
    try:
        data, _meta = safejson.read_json_with_meta(path, label)
    except safejson.SafeJsonError as exc:
        say(f"desktop: skipped: {exc}")
        return None
    table = data.get("mcpServers", {}) if isinstance(data, dict) else None
    if not isinstance(table, dict):
        say(f"desktop: skipped: {label} has no usable mcpServers object")
        return None
    return table


def propagate(profiles: list[Path], policy: mcpsync.Policy, backup_dir: Path, say: Say) -> bool:
    """Local leg: add to each profile the servers another profile on this
    machine has and it lacks. The first profile that has a name supplies it.
    Registry-excluded and other-machine servers stay put. True if any file
    was written."""
    try:
        return _propagate(profiles, policy, backup_dir, say)
    except Exception:  # noqa: BLE001 - must not abort sync or print a value
        say("desktop: local copy skipped: internal error")
        return False


def _shareable(table: dict[str, Any], policy: mcpsync.Policy) -> dict[str, Any]:
    return {n: s for n, s in table.items() if isinstance(s, dict) and policy.reason(n) is None}


def _propagate(profiles: list[Path], policy: mcpsync.Policy, backup_dir: Path, say: Say) -> bool:
    if len(profiles) < 2:
        return False
    pool: dict[str, Any] = {}
    for path in profiles:
        table = _servers(path, f"Desktop profile {profile_label(path)}", say)
        if table is not None:
            for name, server in _shareable(table, policy).items():
                pool.setdefault(name, server)
    wrote = False
    for path in profiles:
        wrote |= _fill(path, pool, backup_dir, say)
    return wrote


def _fill(path: Path, pool: dict[str, Any], backup_dir: Path, say: Say) -> bool:
    label = f"Desktop profile {profile_label(path)}"
    for _attempt in range(ATTEMPTS):
        try:
            data, meta = safejson.read_json_with_meta(path, label)
        except safejson.SafeJsonError:
            return False  # already said while reading the pool
        if not isinstance(data, dict):
            return False
        live = data.get("mcpServers", {})
        if not isinstance(live, dict):
            return False
        missing = sorted(n for n in pool if n not in live)
        if not missing:
            return False
        out = dict(data)
        out["mcpServers"] = {**live, **{n: pool[n] for n in missing}}
        try:
            wrote = safejson.write_json_atomic(path, out, meta, backup_dir=backup_dir)
        except safejson.Changed:
            continue
        except (safejson.SafeJsonError, OSError) as exc:
            say(f"desktop: local copy failed for {label}: {exc.__class__.__name__}")
            return False
        if wrote:
            say("desktop: copied " + ", ".join(printable(str(n)) for n in missing) + f" into {label}")
        return wrote
    say(f"desktop: local copy skipped: {label} kept changing, try again")
    return False


def report(profiles: list[Path], policy: mcpsync.Policy | None, on: bool) -> list[str]:
    """Doctor lines: every Desktop server per profile, literal credentials
    flagged. Reads only; never a command, arg, env, header or url value."""
    lines = ["MCP servers in Claude Desktop profiles (report only, changes nothing):"]
    if not profiles:
        return [*lines, "  no claude_desktop_config.json found"]
    warnings: list[str] = []
    for path in profiles:
        try:
            data = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError):
            lines.append(f"  {profile_label(path)}: not readable as JSON, skipped")
            continue
        table = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(table, dict) or not table:
            lines.append(f"  {profile_label(path)}: no servers")
            continue
        eligible: dict[str, Any] = {}
        reasons: dict[str, str | None] = {}
        if policy is not None:
            eligible, skipped = mcpsync.classify(table, policy)
            reasons = {**dict.fromkeys(eligible), **dict(skipped)}
        for name, server in sorted(table.items()):
            shown = printable(str(name))
            if not isinstance(server, dict):
                lines.append(f"  {shown} ({profile_label(path)}): not a JSON object")
                continue
            why = reasons.get(name, "no policy") if policy is not None else "integrations.json unusable"
            repo = "repo: yes" if why is None else f"repo: no ({why})"
            lines.append(f"  {shown} ({profile_label(path)}): {repo}; other profiles: {'yes' if on else 'off'}")
            for where in mcpdoctor.scan_server(server):
                warnings.append(
                    f"WARNING: Desktop MCP server {shown} ({profile_label(path)}): literal credential in {where}"
                )
    lines += warnings
    lines.append(
        f"Desktop profiles: {len(profiles)}. A server with a literal credential is copied between"
        " profiles on this machine only, never to the repo. MCP sync is "
        + ("on." if on else "off.")
    )
    return lines


def desktop_report(ctx: SyncCtx) -> list[str]:
    """Never raises, never writes."""
    try:
        from claude_sync import gitflow

        profiles = gitflow.desktop_profiles(ctx)
        on = gitflow.mcp_sync_enabled(ctx)
        names = mcpsync.host_names(ctx.hostname, gitflow.current_profile(ctx))
        policy = mcpsync.load_policy(ctx.repo / "integrations.json", names)
        return report(profiles, policy, on)
    except Exception:  # noqa: BLE001 - a report must not stop doctor
        return ["Claude Desktop MCP check skipped: internal error."]

