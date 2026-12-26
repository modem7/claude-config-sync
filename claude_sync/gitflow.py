# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""How changes leave this machine: the git flow of claude-sync.sh.

Nothing is ever committed or pushed to the default branch. Each machine
has one branch, sync/<hostname>, holding exactly one commit on top of the
default branch: everything this machine has captured that is not merged
yet. Each sync rebuilds that commit, force-pushes the branch (with a
lease) and makes sure a PR is open for it. Merging the PR shares it. When
nothing is left pending without a merge (a change set back), the local
branch is deleted here and origin's by pr.do_push, closing the PR.

The clone stays on the default branch, but its index and working tree
hold the effective state: the sync branch's tree when one exists, else
the default branch's. A command that rewrites the working tree first
commits whatever is in it to the sync branch, so nothing can be lost.

The bash keeps its state in globals (REPO_DIR, CLAUDE_HOME, DEF,
SYNC_START, ...); here they live on a SyncCtx passed to every function.

Every git call goes through `_git`, which passes `-c core.autocrlf=false`
so a global autocrlf on Windows never turns LF into CRLF in the clone (and
from there in ~/.claude). Output is read as text: only ids, ref names and
paths are read back, never file content. File content leaves git through
read-tree / checkout-index, which write the bytes themselves. The one
exception is _blob_head, which reads the first bytes of a blob as bytes
for flagged_files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from claude_sync import (
    desktopmcp,
    machineconf,
    mcpsync,
    overlay,
    profile,
    safety,
    secretscan,
    skilllinks,
    syncfiles,
)
from claude_sync.lock import DEFAULT_WAIT, SyncLock
from claude_sync.memorypath import long_name_warning, resolve_memory_dir
from claude_sync.util import Fail, printable, redact, replace, run

MIN_GIT = (2, 40)

# What GitHub knows about head branch `branch` at tip `tip`: "open", "done"
# (a merged or closed PR had exactly that tip), "nopr" or "unknown".
PrState = Callable[[str, str], str]


def _unknown_pr_state(_branch: str, _tip: str) -> str:
    return "unknown"


@dataclass
class SyncCtx:
    """One run's paths and state (the bash globals)."""

    repo: Path
    claude_home: Path
    agents_home: Path
    hostname: str
    lock_wait: float = DEFAULT_WAIT
    # CLAUDE_SYNC_BACKUPS: backup folders apply keeps (0: none made).
    backups: int = syncfiles.DEFAULT_BACKUPS
    # T10's gh_sync_pr_state bound to the repo slug; "unknown" until then.
    pr_state: PrState = _unknown_pr_state
    default: str = ""  # DEF: origin's default branch, set by begin_sync
    sync_start: str = ""  # SYNC_START: the pending state at the start of the run
    _lock: SyncLock | None = field(default=None, repr=False)
    _long_path_warned: bool = field(default=False, repr=False)
    # Looked up once per run: process starts are slow on a loaded Windows PC.
    _git_dir: str = field(default="", repr=False)
    _running_profiles: list[Path] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.repo = Path(self.repo)
        self.claude_home = Path(self.claude_home)
        self.agents_home = Path(self.agents_home)


# ── git helpers ───────────────────────────────────────────────────────────


def _git_argv(repo: Path, *args: str) -> list[str]:
    return ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args]


def _git(ctx_or_repo, *args: str, env: dict | None = None, new_process_group: bool = False):
    repo = ctx_or_repo.repo if isinstance(ctx_or_repo, SyncCtx) else Path(ctx_or_repo)
    return run(_git_argv(repo, *args), env=env, new_process_group=new_process_group)


def _show_stderr(result) -> None:
    # The bash lets git's own error reach the terminal; "see the git error
    # above". Redacted, so a credential in a remote URL never shows.
    if result.stderr:
        sys.stderr.write(redact(result.stderr))


def _out(
    ctx: SyncCtx, *args: str, what: str | None = None, new_process_group: bool = False
) -> str:
    """stdout of a git call with the trailing newline removed; Fail on error."""
    result = _git(ctx, *args, new_process_group=new_process_group)
    if result.returncode != 0:
        raise Fail(
            what or f"git {args[0]} failed in {ctx.repo} (exit {result.returncode}).",
            hint=result.stderr.rstrip("\n"),
        )
    return result.stdout.rstrip("\n")


def _ok(ctx: SyncCtx, *args: str, new_process_group: bool = False) -> bool:
    return _git(ctx, *args, new_process_group=new_process_group).returncode == 0


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _indent_conflicts(out: str) -> str:
    """merge-tree output without its first line (the tree), blank lines
    dropped, each line indented four spaces (bash tail | sed)."""
    lines = out.split("\n")[1:]
    return "\n".join("    " + ln for ln in lines if ln)


def _hint(*lines: str) -> str:
    return "\n".join(ln for ln in lines if ln != "")


def _write_atomic(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── branch helpers ────────────────────────────────────────────────────────


def default_branch(repo: Path) -> str:
    """origin's default branch from refs/remotes/origin/HEAD, or "" when the
    clone has none (git init'd, never cloned)."""
    result = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    ref = result.stdout.strip() if result.returncode == 0 else ""
    return ref.removeprefix("origin/")


def on_default_branch(repo: Path) -> bool:
    """True when HEAD is on the default branch, or there is none to compare."""
    default = default_branch(repo)
    if not default:
        return True
    result = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return result.returncode == 0 and result.stdout.strip() == default


def sync_branch(hostname: str) -> str:
    return f"sync/{hostname}"


def has_origin(repo: Path) -> bool:
    return _git(repo, "remote", "get-url", "origin").returncode == 0


def has_sync_branch(ctx: SyncCtx, *, new_process_group: bool = False) -> bool:
    return _ok(
        ctx, "show-ref", "-q", "--verify", f"refs/heads/{sync_branch(ctx.hostname)}",
        new_process_group=new_process_group,
    )


def effective_commit(ctx: SyncCtx, *, new_process_group: bool = False) -> str:
    """The sync branch tip when this machine has pending changes, else HEAD."""
    group = {"new_process_group": new_process_group}
    ref = f"refs/heads/{sync_branch(ctx.hostname)}"
    # One git call for both. HEAD goes first: --revs-only prints nothing at all
    # when the first name does not resolve, and drops a later one that does not.
    # Not for a hostname ending like `git describe` output (-1-gbbd7): rev-parse
    # would read a missing branch of that name as the commit bbd7.
    if not re.search(r"-g[0-9a-fA-F]{4,}$", ctx.hostname):
        listed = _git(ctx, "rev-parse", "--revs-only", "HEAD", f"{ref}^{{commit}}", **group)
        shas = listed.stdout.split()
        if listed.returncode == 0 and shas:
            return shas[-1]
    # Ask for each on its own (such a hostname, or no HEAD commit yet).
    if has_sync_branch(ctx, **group):
        return _out(ctx, "rev-parse", ref, **group)
    return _out(ctx, "rev-parse", "HEAD", **group)


def git_path(ctx: SyncCtx, name: str) -> Path:
    """An absolute path inside the clone's git dir."""
    if not ctx._git_dir:
        ctx._git_dir = _out(ctx, "rev-parse", "--absolute-git-dir")
    return Path(ctx._git_dir) / name


def tree_of(ctx: SyncCtx, rev: str) -> str:
    return _out(ctx, "rev-parse", f"{rev}^{{tree}}")


def current_profile(ctx: SyncCtx) -> str:
    """PROFILE= in this machine's conf, else the hostname. Read afresh each
    time, since a pull or 'profile use' can change it."""
    return profile.profile_resolve_name(ctx.repo, ctx.hostname)


def require_project_path(ctx: SyncCtx) -> str:
    project = machineconf.read_primary_project_path(ctx.repo, ctx.hostname)
    if project is None:
        conf = machineconf.machine_conf_path(ctx.repo, ctx.hostname)
        if conf.is_file():
            raise Fail(
                f"{conf} has no PRIMARY_PROJECT_PATH= line, which the full sync tier needs"
                " to find the memory folder.",
                hint=f"  Add PRIMARY_PROJECT_PATH=/absolute/path/of/your/project to {conf},"
                " or set TIER=basic there to sync without memory, then re-run.",
            )
        raise Fail(f"No machine config at {conf}. Run install.sh first.")
    return project


def memory_dir_of(ctx: SyncCtx) -> Path:
    """The memory folder; warns once per run when its name is very long.
    Only for a step that syncs memory (memory_mode is not MEMORY_OFF): a
    basic machine's conf may have no project path."""
    project = require_project_path(ctx)
    warning = long_name_warning(project)
    if warning and not ctx._long_path_warned:
        ctx._long_path_warned = True
        print(f"claude-sync: warning: {warning}", file=sys.stderr)
    return resolve_memory_dir(ctx.claude_home, project)


# ── sync tier ────────────────────────────────────────────────────────────
# How a step treats memory, from the tier and the local tier record. Worked
# out afresh by each step (like current_profile), since an integrate can
# bring in a changed TIER= line in the middle of a run.
MEMORY_ON = "on"  # full tier: memory captured and applied with delete (as before tiers)
MEMORY_OFF = "off"  # basic tier: memory/ and the local memory folder left alone
MEMORY_ADOPT = "adopt"  # full tier after basic: memory merged both ways, nothing deleted


def current_tier(ctx: SyncCtx) -> str:
    """TIER= in this machine's conf ('full' without one). Read afresh each
    time, since a pull or 'tier' can change it."""
    return machineconf.read_machine_tier(ctx.repo, ctx.hostname)


def applied_tier_stamp(ctx: SyncCtx) -> Path:
    """Local-only record that a basic-tier run left memory alone: holds
    'basic', then 'merged' once a full-tier apply has merged the repo's
    memory in. Removed by the first full-tier capture that adopted memory.
    Missing means full, so every machine from before tiers syncs as it
    did. In CLAUDE_HOME but outside everything sync_capture copies."""
    return ctx.claude_home / ".claude-sync-applied-tier"


def memory_backup_root(ctx: SyncCtx) -> Path:
    """Where memory adoption keeps a copy of each local memory file it is
    about to overwrite with the repo's version."""
    return ctx.claude_home / ".claude-sync-memory-backup"


def backups_root(ctx: SyncCtx) -> Path:
    """Where apply keeps a copy of each live file it overwrites or deletes,
    one folder per apply. Outside everything capture copies."""
    return ctx.claude_home / syncfiles.BACKUP_DIR


# ── MCP servers (opt-in) ─────────────────────────────────────────────────
# On the full tier, unless the conf says MCP_SYNC=off, sync merges the
# user-scope servers in ~/.claude.json through mcp/servers.json
# (claude_sync/mcpsync.py). Off, the file is never opened. Each step works the plan out before it changes
# anything, so a bad MCP_SYNC= value fails with nothing touched.


def mcp_sync_enabled(ctx: SyncCtx) -> bool:
    """Not MCP_SYNC=off and not the basic tier. Read afresh each time. Fail for
    a bad MCP_SYNC= or TIER= value."""
    if not machineconf.read_machine_mcp_sync(ctx.repo, ctx.hostname):
        return False
    return current_tier(ctx) != machineconf.TIER_BASIC


def plugins_auto_enabled(ctx: SyncCtx) -> bool:
    """PLUGINS=full in this machine's conf, on any tier: sync, pull and
    remote then install what settings.json enables. Read afresh each time.
    Fail for a bad PLUGINS= value (callers warn and treat it as off)."""
    return machineconf.read_machine_plugins(ctx.repo, ctx.hostname)


def claude_json_path(ctx: SyncCtx) -> Path:
    """~/.claude.json: next to CLAUDE_HOME, not inside it."""
    return ctx.claude_home.parent / ".claude.json"


def desktop_profiles(ctx: SyncCtx) -> list[Path]:
    """The claude_desktop_config.json files this machine has: default dirs
    under the home next to CLAUDE_HOME, plus (only when that is the real home,
    never a test's or a preview's) the conf's DESKTOP_PROFILES entries and the
    running --user-data-dir profiles on Windows."""
    home = ctx.claude_home.parent
    try:
        real = home.resolve() == Path.home().resolve()
    except (OSError, RuntimeError):
        real = False
    explicit = machineconf.read_machine_desktop_profiles(ctx.repo, ctx.hostname) if real else []
    def running() -> list[Path]:
        if ctx._running_profiles is None:
            ctx._running_profiles = desktopmcp.running_profile_dirs()
        return ctx._running_profiles

    scan = running if real and sys.platform == "win32" else None
    return desktopmcp.discover(home, sys.platform, explicit, scan=scan)


def mcp_backups_root(ctx: SyncCtx) -> Path:
    """Where an MCP apply keeps a copy of ~/.claude.json before it writes.
    Not syncfiles.BACKUP_DIR, and outside everything capture copies."""
    return ctx.claude_home / ".claude-sync-mcp-backups"


def mcp_policy(ctx: SyncCtx, say: mcpsync.Say = mcpsync.default_say) -> mcpsync.Policy | None:
    """The rules from the clone's integrations.json, or None (one line said)
    when it cannot be used, which skips MCP sync for this step."""
    names = mcpsync.host_names(ctx.hostname, current_profile(ctx))
    try:
        policy = mcpsync.load_policy(ctx.repo / "integrations.json", names)
    except Exception:  # noqa: BLE001 - MCP sync must never abort a sync
        policy = None
    if policy is None:
        say("mcp: integrations.json unreadable, MCP sync skipped")
    return policy


def _mcp_plan(ctx: SyncCtx, say: mcpsync.Say = mcpsync.default_say) -> mcpsync.Policy | None:
    """The policy when this step syncs MCP servers, else None."""
    if not mcp_sync_enabled(ctx):
        return None
    return mcp_policy(ctx, say)


def _quiet(_line: str) -> None:
    pass


def memory_mode(ctx: SyncCtx) -> str:
    """MEMORY_OFF on the basic tier. On the full tier MEMORY_ADOPT while the
    local record says the last run was basic, else MEMORY_ON."""
    if current_tier(ctx) == machineconf.TIER_BASIC:
        return MEMORY_OFF
    stamp = applied_tier_stamp(ctx)
    if _tier_record(ctx) in (machineconf.TIER_BASIC, _MERGED):
        return MEMORY_ADOPT
    return MEMORY_ON


_MERGED = "merged"


def _tier_record(ctx: SyncCtx) -> str:
    stamp = applied_tier_stamp(ctx)
    if not stamp.is_file():
        return ""
    return stamp.read_text(encoding="utf-8", errors="replace").strip()


def _memory_dir_for(ctx: SyncCtx, mode: str) -> Path | None:
    return None if mode == MEMORY_OFF else memory_dir_of(ctx)


def _write_tier_record(ctx: SyncCtx, value: str) -> None:
    stamp = applied_tier_stamp(ctx)
    data = f"{value}\n".encode()
    if not (stamp.is_file() and stamp.read_bytes() == data):
        _write_atomic(stamp, data)


def _record_memory_off(ctx: SyncCtx) -> None:
    _write_tier_record(ctx, machineconf.TIER_BASIC)


def _record_memory_merged(ctx: SyncCtx) -> None:
    """An adopting apply merged the repo's memory in: a later capture must
    not merge again, or it would undo local edits made since."""
    _write_tier_record(ctx, _MERGED)


def _end_memory_adoption(ctx: SyncCtx) -> None:
    applied_tier_stamp(ctx).unlink(missing_ok=True)


def _backup_memory_clashes(ctx: SyncCtx, memory_dir: Path) -> None:
    """Copies each local memory file that the repo's memory/ holds with
    other bytes (what a non-deleting apply would overwrite) to a new folder
    under memory_backup_root, and says where."""
    clashes = syncfiles.differing_files(ctx.repo / "memory", memory_dir)
    if not clashes:
        return
    root = memory_backup_root(ctx)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = Path(tempfile.mkdtemp(prefix=f"{stamp}-", dir=root))
    for rel in clashes:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(memory_dir / rel, target)
    print(
        f"claude-sync: memory sync starts on this machine; {len(clashes)} local memory file(s)"
        f" differ from the shared copy, which wins. Local versions kept in {dest}",
        file=sys.stderr,
    )


def _adopt_memory(ctx: SyncCtx, memory_dir: Path) -> None:
    """First full-tier capture after basic, as bootstrap does: the repo's
    memory is merged into the local folder first (nothing local deleted;
    a same-named file takes the repo's version, the local one backed up),
    so the capture after it adds local-only files without deleting or
    blindly replacing shared ones."""
    shared = ctx.repo / "memory"
    if not shared.is_dir():
        return
    _backup_memory_clashes(ctx, memory_dir)
    syncfiles.mirror(shared, memory_dir, delete=False)


def parse_git_version(text: str) -> tuple[int, int] | None:
    m = re.search(r"([0-9]+)\.([0-9]+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def require_git_version(min: tuple[int, int] = MIN_GIT) -> None:
    """merge-tree --write-tree arrived in git 2.38 and --merge-base in 2.40."""
    result = run(["git", "--version"])
    v = result.stdout.strip() if result.returncode == 0 else ""
    found = parse_git_version(v)
    if found is None or found < tuple(min):
        raise Fail(
            f"git {min[0]}.{min[1]} or newer is needed (found: {v or 'no git'}). "
            "claude-sync relies on 'git merge-tree --write-tree --merge-base'.",
            hint="  Upgrade git and re-run. Nothing was changed.",
        )


def set_sync_branch(ctx: SyncCtx, new: str, old: str) -> None:
    """Points the sync branch at `new`, expecting it at `old` ("" = absent).

    bash feeds `create`/`update` to `update-ref --stdin`; run() has no
    stdin, so this passes the expected old value on the command line, where
    "" means "must not exist yet". Same check, same atomicity.
    """
    ref = f"refs/heads/{sync_branch(ctx.hostname)}"
    result = _git(ctx, "update-ref", "-m", "claude-sync", ref, new, old)
    if result.returncode != 0:
        _show_stderr(result)
        verb = "create" if not old else "update"
        raise Fail(f"could not {verb} {ref}. Another process may have changed it; re-run.")


def delete_sync_branch(ctx: SyncCtx) -> None:
    sb = sync_branch(ctx.hostname)
    if not has_sync_branch(ctx):
        return
    result = _git(ctx, "branch", "-q", "-D", sb)
    if result.returncode != 0:
        _show_stderr(result)
        raise Fail(f"could not delete the local branch {sb}.")


def merge_trees(ctx: SyncCtx, *args: str) -> tuple[bool, str]:
    """git merge-tree --write-tree --name-only ARGS: (clean, output), output
    being the tree then any conflicts. Any exit above 1 is git failing,
    raised as that rather than reported as a conflict."""
    result = _git(ctx, "merge-tree", "--write-tree", "--name-only", *args)
    if result.returncode > 1:
        _show_stderr(result)
        raise Fail(
            f"git merge-tree failed (exit {result.returncode}, see the git error above). "
            "This is a git error, not a merge conflict.",
            hint=f"  Nothing was pushed. Check 'git -C {ctx.repo} status' and re-run.",
        )
    return result.returncode == 0, result.stdout.rstrip("\n")


def _first_line(out: str) -> str:
    return out.split("\n", 1)[0]


def changes_contained(ctx: SyncCtx, a: str, b: str) -> bool:
    """True when merging `b` into `a` would change nothing."""
    result = _git(ctx, "merge-base", a, b)
    if result.returncode != 0:
        return False
    clean, out = merge_trees(ctx, f"--merge-base={result.stdout.strip()}", a, b)
    return clean and _first_line(out) == tree_of(ctx, a)


# ── materialise ──────────────────────────────────────────────────────────

_EXIT_FOR = {"SIGINT": 130, "SIGTERM": 143, "SIGHUP": 129}
# Windows has no signal mask for git to inherit, so git started inside a
# held window (do_apply) gets its own process group there instead (Ctrl-C
# off). Off on POSIX, where the blocked mask is inherited.
_HELD_GROUP = os.name == "nt"


def _held_signals() -> list[signal.Signals]:
    return [getattr(signal, n) for n in _EXIT_FOR if hasattr(signal, n)]


def materialise(ctx: SyncCtx) -> None:
    """Makes the working tree match the effective commit, and the index
    match HEAD, so nothing pending is staged. Only call it once everything
    in the working tree is in a commit (commit_worktree).

    INT, TERM and HUP are held off so a timeout or Ctrl-C can't leave the
    working tree half old, half new (bash: `trap '' INT TERM HUP`). bash's
    ignored disposition passes on to git. Here this process blocks the
    three signals meanwhile, and git inherits that blocked mask (Python
    does not reset it in the child). git also runs in its own process
    group, so a Ctrl-C or `timeout` aimed at this run's group is not even
    sent to it. One that arrived ends the run afterwards with 130 / 143 /
    129, as bash's restored traps do for signals after the window (bash
    drops those inside it).

    Windows has no signal mask: there git gets CREATE_NEW_PROCESS_GROUP
    (Ctrl-C off) and this process records Ctrl-C in a handler instead.
    """
    eff = effective_commit(ctx)
    rc = 0
    err = ""
    with _signals_held() as caught:
        for args in (("read-tree", "-u", "--reset", eff), ("reset", "-q")):
            result = _git(ctx, *args, new_process_group=True)
            if result.returncode != 0:
                rc, err = result.returncode, result.stderr
                break
    if rc != 0:
        if err:
            sys.stderr.write(err)
        raise Fail(
            f"could not update the working tree in {ctx.repo} to {eff}.",
            hint=f"  Nothing was lost: every change is committed on {sync_branch(ctx.hostname)} "
            f"or {ctx.default}. Check 'git -C {ctx.repo} status' and re-run.",
        )
    _exit_if_caught(caught)


def _exit_if_caught(caught: list[signal.Signals]) -> None:
    if caught:
        raise SystemExit(_EXIT_FOR[caught[0].name])


class _signals_held:
    """Context manager: holds INT/TERM/HUP off; `as` gives the list of
    signals that arrived meanwhile, filled in on exit."""

    def __init__(self) -> None:
        self.caught: list[signal.Signals] = []
        self._old_mask = None
        self._old_handlers: dict = {}

    def __enter__(self) -> list[signal.Signals]:
        sigs = _held_signals()
        if hasattr(signal, "pthread_sigmask"):
            self._old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
            return self.caught
        # Windows: no mask. Record instead of raising KeyboardInterrupt mid-way.
        for sig in sigs:
            try:
                self._old_handlers[sig] = signal.signal(sig, lambda s, _f: self.caught.append(
                    signal.Signals(s)))
            except (ValueError, OSError):  # not the main thread, or not settable
                pass
        return self.caught

    def __exit__(self, *exc: object) -> None:
        if self._old_mask is not None:
            pending = signal.sigpending()
            for sig in _held_signals():
                if sig in pending:
                    signal.sigwait([sig])  # consume it while still blocked
                    self.caught.append(sig)
            signal.pthread_sigmask(signal.SIG_SETMASK, self._old_mask)
        for sig, handler in self._old_handlers.items():
            signal.signal(sig, handler)


# ── commit and rebuild ───────────────────────────────────────────────────


_HOOK_PATH = re.compile(r"(?:dot-claude/hooks|machines/[^/]+/hooks)/.+")


def is_hook_path(rel: str) -> bool:
    """dot-claude/hooks/** or machines/<profile>/hooks/**."""
    return _HOOK_PATH.fullmatch(rel) is not None


def looks_executable(rel: str, path: Path) -> bool:
    """A `.sh` name or a `#!` first line."""
    if rel.endswith(".sh"):
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


_SCRIPT_EXTS = (".sh", ".ps1", ".cmd", ".bat", ".py")
_HEAD_BYTES = 8192  # git's own binary check reads this much


def _blob_head(ctx: SyncCtx, sha: str, limit: int = _HEAD_BYTES) -> bytes:
    """The first `limit` bytes of blob `sha`, as bytes. run() reads text
    with errors="replace", so this starts git itself: stdout is read once,
    up to `limit`, and git is killed if more is left (cat-file holds no
    locks); stderr goes to a file, so neither pipe can fill up and hang.
    Raises Fail when git fails."""
    argv = _git_argv(ctx.repo, "cat-file", "blob", sha)
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
        except OSError as exc:
            raise Fail(f"could not run git to read {sha} in {ctx.repo}: {exc}") from None
        try:
            data = proc.stdout.read(limit)
            proc.stdout.close()
            if len(data) < limit:  # end of the blob: git must have succeeded
                rc = proc.wait()
            else:
                proc.kill()
                proc.wait()
                rc = 0
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        if rc != 0:
            err.seek(0)
            raise Fail(
                f"git cat-file failed in {ctx.repo} (exit {rc}).",
                hint=redact(err.read().decode("utf-8", "replace").rstrip("\n")),
            )
    return data


def flagged_files(ctx: SyncCtx, base: str, tip: str) -> list[tuple[str, str]]:
    """(path, reason) for each regular file `tip` adds or changes since it
    forked from `base` (three dots, so what is already on the default
    branch is not listed) that can run or is binary: a script name (.sh,
    .ps1, .cmd, .bat, .py, any case), a `#!` first line, a NUL byte in the
    first 8 KiB, or a mode newly 100755. Reasons for one path are joined
    with ", ". Deleted files, symlinks and submodules are skipped. Content
    is read from the blob, never the working tree. Pass full refs, so a
    tag of the same name cannot win. Raises Fail when git fails."""
    out = _out(
        ctx, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--no-color", "--no-ext-diff",
        "--diff-filter=AMT", f"{base}...{tip}", "--",
        what=f"could not list what {tip} changes since {base} in {ctx.repo}.",
    )  # fmt: skip
    fields = out.split("\0")
    flagged = []
    for meta, rel in zip(fields[0::2], fields[1::2]):
        if not meta.startswith(":"):
            continue
        old_mode, new_mode, _old_sha, new_sha, _status = meta[1:].split(" ", 4)
        if new_mode not in ("100644", "100755"):
            continue
        head = _blob_head(ctx, new_sha)
        reasons = []
        ext = next((e for e in _SCRIPT_EXTS if rel.lower().endswith(e)), "")
        if ext:
            reasons.append(f"{ext} script")
        if head.startswith(b"#!"):
            reasons.append("#! line")
        if b"\0" in head:
            reasons.append("binary")
        if new_mode == "100755" and old_mode != "100755":
            reasons.append("made executable")
        if reasons:
            flagged.append((rel, ", ".join(reasons)))
    return flagged


def _modes(ctx: SyncCtx, *args: str) -> dict[str, str]:
    """path -> mode from `git ls-tree -r -z REV` or `git ls-files -s -z`."""
    out = _out(ctx, *args)
    modes = {}
    for record in out.split("\0"):
        if record:
            meta, rel = record.split("\t", 1)
            modes[rel] = meta.split(" ", 1)[0]
    return modes


def tree_modes(ctx: SyncCtx, rev: str) -> dict[str, str]:
    return _modes(ctx, "ls-tree", "-r", "-z", rev)


def keep_exec_bits(ctx: SyncCtx, base: str) -> None:
    """Sets the exec bit in the index that `git add -A` just filled, before
    write-tree. Windows git (core.filemode=false) stages a file it has no
    index entry for as 100644, so a hook would reach Linux non-executable.
    Only adds the bit, never removes it:
    - a path at `base` as 100755 stays 100755;
    - a new hook (is_hook_path) that looks_executable gets 100755.
    Everything else keeps the mode git add gave it."""
    before = tree_modes(ctx, base)
    plus = [
        rel
        for rel, mode in _modes(ctx, "ls-files", "-s", "-z").items()
        if mode == "100644"
        and (
            before.get(rel) == "100755"
            or (rel not in before and is_hook_path(rel) and looks_executable(rel, ctx.repo / rel))
        )
    ]
    # Batches keep the command line short enough for Windows.
    for i in range(0, len(plus), 100):
        _out(
            ctx, "update-index", "--chmod=+x", "--", *plus[i:i + 100],
            what=f"could not set the exec bit in the index of {ctx.repo}.",
        )


def check_denylist(ctx: SyncCtx) -> None:
    """Fail when a denylisted file is in the clone's working tree. Runs
    before anything there is staged or hashed."""
    try:
        safety.assert_no_denylisted_files(ctx.repo)
    except Fail as err:
        raise Fail(
            "refusing to commit: denylisted file present in repo tree.",
            hint=f"  {err.message}\n  Remove it from {ctx.repo} (it must never be synced),"
            " then re-run.",
        ) from None


def commit_worktree(ctx: SyncCtx, msg: str) -> None:
    """Commits everything in the working tree onto the sync branch (creating
    it off the default branch if needed), when it differs from the
    effective state. Never commits on the default branch. Exec bits are
    kept as keep_exec_bits says, against the effective commit."""
    check_denylist(ctx)
    _out(ctx, "add", "-A", what=f"git add failed in {ctx.repo}.")
    eff = effective_commit(ctx)
    keep_exec_bits(ctx, eff)
    tree = _out(ctx, "write-tree", what=f"git write-tree failed in {ctx.repo}.")
    if tree == tree_of(ctx, eff):
        return
    new = _out(
        ctx, "commit-tree", tree, "-p", eff, "-m", msg,
        what=f"git commit-tree failed in {ctx.repo} (is git's user.name/user.email set?).",
    )
    old = eff if has_sync_branch(ctx) else ""
    set_sync_branch(ctx, new, old)


def _rebuild_conflict(ctx: SyncCtx, out: str) -> Fail:
    sb, default, repo = sync_branch(ctx.hostname), ctx.default, ctx.repo
    return Fail(
        f"this machine's pending changes on {sb} conflict with changes merged on {default} "
        "(a real conflict, not staleness).",
        hint=_hint(
            f"  Nothing was applied and {default} was not moved; the live config is untouched.",
            "  Conflicts:",
            _indent_conflicts(out),
            f"  Resolve manually: in {repo}, merge origin/{default} into {sb}, fix the conflict"
            " and commit, then re-run 'claude-sync.sh sync'.",
            f"  Or drop this machine's pending changes: git -C {repo} branch -D {sb}"
            f" && git -C {repo} reset -q --hard && claude-sync.sh pull",
            f"  If {sb}'s PR was already merged or closed, a stale copy was picked up from"
            " origin: drop it as above.",
        ),
    )


def _rebuild_body(ctx: SyncCtx, target: str, tip: str) -> str:
    log = _out(ctx, "log", "--format=%B", f"{target}..{tip}")
    lines = set()
    for line in log.split("\n"):
        if line.startswith(("sync: ", "claude-sync: ")) or line == "":
            continue
        lines.add(line if line.startswith("- ") else f"- {line}")
    return "\n".join(sorted(lines))


def _note_withdrawal(ctx: SyncCtx, target: str) -> None:
    """Called just before the local sync branch goes because `target` has
    everything pending. When origin's sync branch still holds the tip this
    machine last pushed and `target` lacks its changes, this run set that
    change back: WITHDRAWING records the tip, so pr.do_push deletes origin's
    copy, in this run or (if it stops first) a later one. A merged PR's tip
    is never recorded: it is contained in `target`, or (push rebuilds onto
    the local default branch) in one of the newest 100 first-parent commits
    origin's default branch has over `target`, even if a later commit
    changed the same lines."""
    sb = sync_branch(ctx.hostname)
    remote = _git(ctx, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
    tip = remote.stdout.strip() if remote.returncode == 0 else ""
    if not tip or tip != _config_get(ctx, "claude-sync.lastPushed"):
        return
    if _git(ctx, "merge-base", target, tip).returncode != 0 or changes_contained(ctx, target, tip):
        return
    if ctx.default:
        newer = _git(
            ctx, "rev-list", "--first-parent", "--max-count=100",
            f"{target}..refs/remotes/origin/{ctx.default}",
        )  # fmt: skip
        if any(changes_contained(ctx, c, tip) for c in newer.stdout.split()):
            return
    _config_set(ctx, WITHDRAWING, tip)


def rebuild_sync_branch(ctx: SyncCtx, target: str) -> None:
    """Rebuilds the sync branch as one commit on top of `target`. Two steps,
    so a pending change that was already merged (even squash-merged) drops
    out cleanly before this run's new commits go on top: first the pending
    state at the start of the run (ctx.sync_start), then everything
    committed since. Deletes the local branch when nothing is left that
    `target` doesn't already have; pr.do_push then deals with origin's."""
    sb = sync_branch(ctx.hostname)
    if not has_sync_branch(ctx):
        return
    tip = _out(ctx, "rev-parse", f"refs/heads/{sb}")
    target = _out(ctx, "rev-parse", f"{target}^{{commit}}")
    found = _git(ctx, "merge-base", ctx.sync_start, target)
    if found.returncode != 0:
        raise Fail(
            f"{sb} and {ctx.default} share no history, so the sync branch can't be rebuilt.",
            hint=f"  Inspect {ctx.repo} by hand; to start over: git -C {ctx.repo} branch -D {sb}",
        )
    mb = found.stdout.strip()
    clean, out = merge_trees(ctx, f"--merge-base={mb}", target, ctx.sync_start)
    if not clean:
        raise _rebuild_conflict(ctx, out)
    tree1 = tree2 = _first_line(out)
    if tip != ctx.sync_start:
        s1 = _out(ctx, "commit-tree", tree1, "-p", target, "-m", "claude-sync: intermediate")
        clean, out = merge_trees(ctx, f"--merge-base={ctx.sync_start}", s1, tip)
        if not clean:
            raise _rebuild_conflict(ctx, out)
        tree2 = _first_line(out)

    if tree2 == tree_of(ctx, target):
        # Everything pending is merged: back to plain default branch.
        _note_withdrawal(ctx, target)
        delete_sync_branch(ctx)
    elif (
        tree2 == tree_of(ctx, tip)
        and _out(ctx, "rev-list", "--count", f"{target}..{tip}") == "1"
        and _out(ctx, "rev-parse", f"{tip}^") == target
    ):
        pass  # already one commit with this content on this target
    else:
        body = _rebuild_body(ctx, target, tip)
        msg = f"sync: {ctx.hostname} {_now()}"
        if body:
            msg = f"{msg}\n\n{body}"
        new = _out(
            ctx, "commit-tree", tree2, "-p", target, "-m", msg,
            what=f"git commit-tree failed while rebuilding {sb}.",
        )
        set_sync_branch(ctx, new, tip)
    ctx.sync_start = effective_commit(ctx)


# ── adopt and migrate ────────────────────────────────────────────────────


def migrate_legacy_default(ctx: SyncCtx) -> None:
    """A default branch carrying commits that are not on origin was left by
    a claude-sync.sh from before sync branches existed. Those commits move
    onto the sync branch (and out as a PR); the default branch goes back to
    where it left origin. The working tree is untouched."""
    sb, default, repo = sync_branch(ctx.hostname), ctx.default, ctx.repo
    ahead = int(_out(ctx, "rev-list", "--count", f"refs/remotes/origin/{default}..HEAD"))
    if ahead <= 0:
        return
    if has_sync_branch(ctx):
        raise Fail(
            f"local {default} has {ahead} commit(s) that are not on origin, and {sb} also exists.",
            hint=_hint(
                f"  claude-sync never commits on {default}, so these came from elsewhere."
                f" See them with: git -C {repo} log origin/{default}..{default}",
                f"  Move them onto {sb} or drop them (git -C {repo} branch -f {default}"
                f" origin/{default} while on another branch), then re-run.",
            ),
        )
    head = _out(ctx, "rev-parse", "HEAD")
    mb = _out(
        ctx, "merge-base", "HEAD", f"refs/remotes/origin/{default}",
        what=f"local {default} shares no history with origin/{default}. Fix {repo} by hand.",
    )
    set_sync_branch(ctx, head, "")
    result = _git(
        ctx, "update-ref", "-m", f"claude-sync: move local commits to {sb}",
        f"refs/heads/{default}", mb, head,
    )
    if result.returncode != 0:
        _show_stderr(result)
        raise Fail(
            f"could not move {default} back to origin/{default} after copying its commits to {sb}."
        )
    print(f"claude-sync: moved {ahead} unpushed commit(s) from {default} onto {sb};"
          " they will go out as a PR.")


def _config_get(ctx: SyncCtx, key: str) -> str:
    result = _git(ctx, "config", "--get", key)
    return result.stdout.strip() if result.returncode == 0 else ""


def _config_set(ctx: SyncCtx, key: str, value: str) -> None:
    _out(ctx, "config", key, value)


# The set-back tip origin's sync branch still holds, recorded by
# _note_withdrawal and kept until pr.withdraw_remote_branch has deleted it
# (so a run that stops first is retried), and the tip it deleted (so a
# branch pushed back at that tip is picked up again, not re-deleted).
WITHDRAWING = "claude-sync.withdrawing"
WITHDRAWN = "claude-sync.withdrawn"


def adopt_remote_sync_branch(ctx: SyncCtx) -> None:
    """A fresh clone has no local sync branch, but origin may still hold
    this machine's open one. Pick it up so its pending changes are neither
    dropped from the live config nor overwritten by the next push. Edits
    already in the working tree are merged on top.

    Not when it is the tip this machine last pushed: the local branch was
    then deleted because the PR was merged (or dropped by hand), and GitHub
    just kept the branch. Except when it is the tip pr.do_push withdrew
    and it was pushed back: picked up once GitHub says its PR is open again
    (reopened), so a stray re-push of that tip is not. Uses
    ctx.pr_state(branch, tip)."""
    sb, repo = sync_branch(ctx.hostname), ctx.repo
    if has_sync_branch(ctx):
        return
    result = _git(ctx, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
    if result.returncode != 0:
        return
    remote = result.stdout.strip()
    restored = remote == _config_get(ctx, WITHDRAWN)
    if not restored and remote == _config_get(ctx, "claude-sync.lastPushed"):
        return
    if changes_contained(ctx, f"refs/remotes/origin/{ctx.default}", remote):
        return
    # No record (a fresh clone): skip it only on proof that its PR at this
    # very tip was merged or closed. A branch pushed without a PR still
    # holds pending changes, so it is picked up.
    state = ctx.pr_state(sb, remote)
    if state == "done" and restored:
        print(
            f"claude-sync: origin's {sb} is back at the tip this machine withdrew, but its PR is"
            " still closed, so it was not picked up. To share it, reopen the PR on GitHub and sync.",
            file=sys.stderr,
        )
        return
    if state == "done":
        _config_set(ctx, "claude-sync.lastPushed", remote)
        print(
            f"claude-sync: origin's {sb} belongs to a PR that was merged or closed, so it was not"
            " picked up; the next push replaces it.",
            file=sys.stderr,
        )
        return
    if state not in ("open", "nopr"):
        print(
            f"claude-sync: gh could not say whether {sb} still has an open PR, so origin's {sb}"
            " is picked up as if it had.",
            file=sys.stderr,
        )

    # Uncommitted capture-root files may be live files a failed run left
    # unscanned: scan before anything is hashed, hold back what is refused.
    held = scan_captured(ctx)
    _out(ctx, "add", "-A", what=f"git add failed in {repo}.")
    head = _out(ctx, "rev-parse", "HEAD")
    keep_exec_bits(ctx, head)
    tree = _out(ctx, "write-tree", what=f"git write-tree failed in {repo}.")
    merged = tree_of(ctx, remote)
    if tree != tree_of(ctx, head):
        wt = _out(ctx, "commit-tree", tree, "-p", head, "-m", "claude-sync: clone edits")
        clean, out = merge_trees(ctx, f"--merge-base={head}", remote, wt)
        if not clean:
            raise Fail(
                f"origin has this machine's open {sb}, but it conflicts with uncommitted"
                f" changes in {repo}.",
                hint=_hint(
                    _indent_conflicts(out),
                    f"  Move those changes aside (git -C {repo} stash -u), re-run,"
                    " then reapply them.",
                ),
            )
        merged = _first_line(out)
    set_sync_branch(ctx, remote, "")
    ctx.sync_start = remote
    _config_set(ctx, "claude-sync.lastPushed", remote)
    if merged != tree_of(ctx, remote):
        new = _out(
            ctx, "commit-tree", merged, "-p", remote, "-m", f"sync: {ctx.hostname} clone edits"
        )
        set_sync_branch(ctx, new, remote)
    if restored:
        _git(ctx, "config", "--unset", WITHDRAWN)
    materialise(ctx)
    print(f"claude-sync: picked up this machine's {'restored' if restored else 'open'} {sb} from origin.")
    if held:
        raise _refusal(ctx, held)


# ── applied-commit record ────────────────────────────────────────────────


def applied_commit_stamp(ctx: SyncCtx) -> Path:
    """Local-only record of the commit the live config last matched. In
    CLAUDE_HOME but outside everything sync_capture copies."""
    return ctx.claude_home / ".claude-sync-applied-commit"


def applied_override_stamp(ctx: SyncCtx) -> Path:
    """Local-only record of the override the last apply layered on."""
    return ctx.claude_home / ".claude-sync-applied-override.json"


def record_applied_commit(ctx: SyncCtx, *, new_process_group: bool = False) -> None:
    """The ref keeps the stamped commit from being garbage-collected once
    the sync branch is rebuilt or deleted. `new_process_group` is passed to
    every git call (do_apply sets it on Windows, see _HELD_GROUP)."""
    eff = effective_commit(ctx, new_process_group=new_process_group)
    result = _git(
        ctx, "update-ref", "-m", "claude-sync: applied", "refs/claude-sync/applied", eff,
        new_process_group=new_process_group,
    )
    if result.returncode != 0:
        _show_stderr(result)
        raise Fail(
            f"could not record the applied commit in {ctx.repo} (git update-ref failed)."
        )
    _write_atomic(applied_commit_stamp(ctx), f"{eff}\n".encode())


def _same_tree(a: Path, b: Path) -> bool:
    """diff -rq: same names, same file bytes, same link targets."""
    names = sorted(os.listdir(a))
    if names != sorted(os.listdir(b)):
        return False
    for name in names:
        x, y = a / name, b / name
        if x.is_symlink() or y.is_symlink():
            if not (x.is_symlink() and y.is_symlink()) or os.readlink(x) != os.readlink(y):
                return False
        elif x.is_dir() and y.is_dir():
            if not _same_tree(x, y):
                return False
        elif x.is_file() and y.is_file():
            if x.stat().st_size != y.stat().st_size or x.read_bytes() != y.read_bytes():
                return False
        else:
            return False
    return True


def _export_commit(ctx: SyncCtx, sha: str, dest: Path, scratch: Path) -> None:
    """Writes commit `sha`'s files under dest (bash: git archive | tar -x).
    A throwaway index keeps the clone's own index untouched, and git writes
    the bytes itself."""
    env = {"GIT_INDEX_FILE": str(scratch / "index")}
    for args in (
        ("read-tree", sha),
        ("checkout-index", "-a", "-f", f"--prefix={dest.as_posix()}/"),
    ):
        result = _git(ctx, *args, env=env)
        if result.returncode != 0:
            raise Fail(
                f"could not read commit {sha} in {ctx.repo} (git {args[0]} failed).",
                hint=result.stderr.rstrip("\n"),
            )


def _canonical_mcp_file(path: Path) -> None:
    """Rewrites a usable servers file in the form capture writes, so a
    hand-formatted one does not read as a local edit. Others stay as they are."""
    if path.is_symlink() or not path.is_file():
        return
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
        path.write_bytes(mcpsync.render_repo(data["mcpServers"]))


def live_matches_commit(ctx: SyncCtx, sha: str, memory_dir: Path | None) -> bool:
    """True when the live config is exactly what a clean apply of `sha`
    would have left, i.e. nothing was edited locally since. The capture
    into the scratch tree is the same one a real capture does.
    memory_dir=None leaves memory out of the comparison (basic tier, and
    memory adoption): the commit's memory/ is copied as is on both sides.
    With MCP sync on, the live servers are captured into the scratch
    mcp/servers.json too, so a local edit to one counts as an edit."""
    mcp = _mcp_plan(ctx, _quiet)
    with tempfile.TemporaryDirectory(prefix="claude-sync-") as tmp_name:
        tmp = Path(tmp_name)
        applied, live = tmp / "applied", tmp / "live"
        applied.mkdir()
        _export_commit(ctx, sha, applied, tmp)
        # The export drops empty directories, which sync_capture always creates.
        for d in syncfiles._REPO_DIRS:
            (applied / d).mkdir(parents=True, exist_ok=True)
        if mcp is not None:
            _canonical_mcp_file(applied / mcpsync.REPO_FILE)
            _canonical_mcp_file(applied / mcpsync.DESKTOP_REPO_FILE)
        shutil.copytree(applied, live, symlinks=True)
        profile.profile_capture(
            live, ctx.claude_home, ctx.agents_home, memory_dir, current_profile(ctx)
        )
        if mcp is not None:
            mcpsync.capture(claude_json_path(ctx), live, mcp, _quiet)
            desktopmcp.capture_all(desktop_profiles(ctx), live, mcp, _quiet)
        stamp = applied_override_stamp(ctx)
        shared = applied / "dot-claude" / "settings.json"
        if stamp.is_file() and shared.is_file():
            try:
                merged = overlay.merge_files(shared, stamp)
            except Fail:
                pass  # bash: overlay_merge ... && mv; a failed merge is left out
            else:
                shared.write_bytes(merged)
        return _same_tree(applied, live)


# Everything in the clone that capture writes or apply reads. memory/ is
# added by synced_paths_differ. A new synced location must be listed here.
_SYNCED_PATHS = (
    "dot-claude", "dot-agents", "machines", mcpsync.REPO_FILE, mcpsync.DESKTOP_REPO_FILE,
    "integrations.json",
)


def synced_paths_differ(ctx: SyncCtx, a: str, b: str, memory: bool) -> bool:
    """True when commits `a` and `b` differ in anything live config mirrors."""
    paths = [f":(literal){p}" for p in (*_SYNCED_PATHS, *(("memory",) if memory else ()))]
    result = _git(ctx, "diff", "--quiet", "--no-ext-diff", "--no-renames", a, b, "--", *paths)
    if result.returncode not in (0, 1):
        _show_stderr(result)
        raise Fail(f"could not compare commits {a} and {b} in {ctx.repo} (git diff failed).")
    return result.returncode == 1


CAPTURE = "capture"
SKIP = "skip"
MERGE = "merge"


@dataclass(frozen=True)
class CapturePlan:
    """What check_capture_is_safe decided. `base` is the last applied
    commit (S) when action is MERGE, else ""."""

    action: str
    base: str = ""


def _changed_paths(ctx: SyncCtx, a: str, b: str, *paths: str, only: str = "") -> list[str]:
    """Paths that differ between commits `a` and `b` under the literal
    `paths`; `only` is a --diff-filter value."""
    args = ["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff"]
    if only:
        args.append(f"--diff-filter={only}")
    specs = [f":(literal){p}" for p in paths]
    out = _out(ctx, *args, a, b, "--", *specs, what=f"could not compare {a} and {b} in {ctx.repo}.")
    return [p for p in out.split("\0") if p]


def _merge_hint() -> str:
    return _hint(
        "  Nothing was captured or changed. Review the differences, then run",
        "  'claude-sync.sh pull' (discards local edits, applies the repo) or copy your",
        "  edits somewhere safe first.",
    )


def _refuse_moved_ownership(ctx: SyncCtx, sha: str, eff: str) -> None:
    """Merge mode only: capture decides from this machine's conf and its
    profile and pool folders which live entries go where, so a move there
    would misfile them. Raises Fail naming the paths."""
    prof = current_profile(ctx)
    moved = _changed_paths(ctx, sha, eff, f"machines/{ctx.hostname}.conf")
    moved += _changed_paths(
        ctx, sha, eff, f"machines/{prof}", f"machines/{profile.POOL}", only="AD"
    )
    if moved:
        raise Fail(
            "refusing to capture. The clone moved since the last apply and the live config"
            " has local edits, but the move changed this machine's conf or profile, so"
            " local edits can't be merged safely:\n"
            + "\n".join(f"    {printable(p)}" for p in sorted(set(moved))),
            hint=_merge_hint(),
        )


def check_capture_is_safe(ctx: SyncCtx, memory_dir: Path | None) -> CapturePlan:
    """CAPTURE as usual, SKIP (live is stale but unmodified, so integrate
    and apply bring it up to date), or MERGE when live has local edits AND
    the clone moved: capture, then merge the move back in per file
    (_merge_moved_paths). Raises Fail when the stamped commit is gone, or
    when the move touched this machine's conf, profile or pool folders.

    Capture copies live over the clone, so it must never run plainly when
    the live files are older than the clone's effective state: it would
    commit the stale files over newer work. Only synced paths are compared,
    not commit ids (each sync rebuilds the sync branch's commit) or whole
    trees (a pull that brought in only docs or scripts leaves live just as
    current).

    memory_dir=None (basic tier, memory adoption) leaves memory out: a
    clone that moved only in memory/ counts as not moved.
    """
    stamp = applied_commit_stamp(ctx)
    if not stamp.is_file():
        return CapturePlan(CAPTURE)
    sha = stamp.read_text(encoding="utf-8", errors="replace").rstrip("\n")
    eff = effective_commit(ctx)
    if sha == eff:
        return CapturePlan(CAPTURE)
    if not _ok(ctx, "cat-file", "-e", f"{sha}^{{commit}}"):
        raise Fail(
            f"refusing to capture. The last applied commit {sha} (recorded in {stamp}) "
            f"is no longer in {ctx.repo}.",
            hint=_hint(
                "  Usually the clone was re-cloned or garbage-collected; claude-sync now pins it,"
                " so this should not recur.",
                "  Without it, local edits can't be told apart from stale files,"
                " so nothing was captured or changed.",
                "  Either run 'claude-sync.sh pull' (discards local edits, applies the repo),",
                f"  or copy your edits somewhere safe, delete {stamp}, and re-run"
                " 'claude-sync.sh sync' (captures the live config as it is).",
            ),
        )
    if not synced_paths_differ(ctx, sha, eff, memory_dir is not None):
        return CapturePlan(CAPTURE)
    if live_matches_commit(ctx, sha, memory_dir):
        print(
            "claude-sync: the clone moved on since the last apply and the live config is "
            "unmodified; skipping capture so stale files are not committed.",
            file=sys.stderr,
        )
        return CapturePlan(SKIP)
    _refuse_moved_ownership(ctx, sha, eff)
    return CapturePlan(MERGE, sha)


# ── merge of a moved clone with local edits ──────────────────────────────
# Capture has copied live (based on S, the last applied commit) over the
# working tree, which held E (the effective commit). For each synced path
# that differs between S and E, W (the working tree) is put right:
#   W == E   nothing to do
#   W == S   take E (live never touched it)
#   else     three-way merge, or a conflict.
# Every result is worked out before anything is written. Nothing here
# hashes a file into the clone's .git: scan_captured runs after.

_MISSING = object()


@dataclass
class _Version:
    """One side of a path: kind is "absent", "file", "link" or "other"
    (a folder, a submodule)."""

    kind: str
    data: bytes = b""
    exec: bool = False


class _JsonConflict(Exception):
    pass


def _tree_version(modes: dict[str, str], export: Path, rel: str) -> _Version:
    mode = modes.get(rel)
    if mode is None:
        return _Version("absent")
    if mode in ("100644", "100755"):
        return _Version("file", (export / rel).read_bytes(), mode == "100755")
    return _Version("link" if mode == "120000" else "other")


def _work_version(repo: Path, rel: str) -> _Version:
    path = repo / rel
    # A file where a parent folder should be is a file/folder clash.
    for parent in Path(rel).parents:
        if str(parent) in ("", "."):
            continue
        p = repo / parent
        if os.path.lexists(p) and (p.is_symlink() or not p.is_dir()):
            return _Version("other")
    if not os.path.lexists(path):
        return _Version("absent")
    if path.is_symlink():
        return _Version("link")
    if not path.is_file():
        return _Version("other")
    return _Version("file", path.read_bytes(), bool(path.stat().st_mode & 0o100))


def _parse_json(data: bytes):
    try:
        return json.loads(data.decode("utf-8-sig"), parse_constant=_no_json)
    except (UnicodeDecodeError, ValueError):
        return _MISSING


def _no_json(name: str):
    raise ValueError(f"{name} is not JSON")


def _json_same(a, b) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return overlay._json_eq(a, b)


def _same(a: _Version, b: _Version, is_json: bool) -> bool:
    if a.kind != b.kind:
        return False
    if a.kind != "file":
        return a.kind == "absent"  # links and others never count as equal
    if a.data == b.data:
        return True
    if is_json:
        pa, pb = _parse_json(a.data), _parse_json(b.data)
        return pa is not _MISSING and pb is not _MISSING and overlay._json_eq(pa, pb)
    return False


def _merge_json(s, e, w):
    """Three-way merge of parsed JSON, objects key by key (recursively).
    _MISSING marks an absent key. Raises _JsonConflict."""
    if _json_same(w, e) or _json_same(w, s):
        return e
    if _json_same(e, s):
        return w
    if isinstance(e, dict) and isinstance(w, dict) and (s is _MISSING or isinstance(s, dict)):
        base = {} if s is _MISSING else s
        out = {}
        for key in [*w, *(k for k in e if k not in w)]:
            v = _merge_json(base.get(key, _MISSING), e.get(key, _MISSING), w.get(key, _MISSING))
            if v is not _MISSING:
                out[key] = v
        return out
    raise _JsonConflict


def _merge_text(
    ctx: SyncCtx, s: bytes, e: bytes, w: bytes, scratch: Path, union: bool
) -> bytes | None:
    """git merge-file on temp copies; None on a conflict. The result is
    read from the file, never from git's output (which is decoded text)."""
    scratch.mkdir(parents=True, exist_ok=True)
    cur, base, other = scratch / "current", scratch / "base", scratch / "other"
    cur.write_bytes(w)
    base.write_bytes(s)
    other.write_bytes(e)
    union_flag = ("--union",) if union else ()
    args = ["merge-file", "-q", *union_flag, "--", str(cur), str(base), str(other)]
    result = _git(ctx, *args)
    if result.returncode != 0:
        return None
    return cur.read_bytes()


def _is_crlf(data: bytes) -> bool:
    """Every line ending is CRLF, and there is at least one."""
    return 0 < data.count(b"\r\n") == data.count(b"\n")


def _lf(v: _Version) -> _Version:
    return _Version(v.kind, v.data.replace(b"\r\n", b"\n"), v.exec)


def _merge_one(
    ctx: SyncCtx, rel: str, s: _Version, e: _Version, w: _Version, scratch: Path
) -> tuple[bytes, bool] | str:
    """(bytes, exec) of the merge of a path changed on both sides, or the
    reason it conflicts."""
    if s.kind == "absent" and "absent" not in (e.kind, w.kind):
        return "added here and in the repo"
    if e.kind == "absent":
        return "changed here, deleted in the repo"
    if w.kind == "absent":
        return "deleted here, changed in the repo"
    if "link" in (s.kind, e.kind, w.kind):
        return "a symbolic link"
    if {s.kind, e.kind, w.kind} != {"file"}:
        return "a file/folder clash"
    if any(b"\0" in v.data for v in (s, e, w)):
        return "a binary file"
    exe = e.exec if w.exec == s.exec else w.exec
    if rel.endswith(".json"):
        parsed = [_parse_json(v.data) for v in (s, e, w)]
        if any(p is _MISSING for p in parsed):
            return "not valid JSON"
        try:
            merged = _merge_json(*parsed)
        except _JsonConflict:
            return "the same keys changed here and in the repo"
        if rel in (mcpsync.REPO_FILE, mcpsync.DESKTOP_REPO_FILE) and isinstance(merged, dict) and set(merged) == {"mcpServers"}:
            return mcpsync.render_repo(merged["mcpServers"]), exe
        return overlay.dump_json(merged), exe
    # git stores machines/ with LF (.gitattributes), so a CRLF live copy
    # differs from the commits on every line: merge as LF, then give the
    # result the live file's endings. Other synced paths are byte exact.
    crlf = False
    if rel.startswith("machines/"):
        crlf = _is_crlf(w.data)
        s, e, w = _lf(s), _lf(e), _lf(w)
    out = _merge_text(ctx, s.data, e.data, w.data, scratch, union=rel == "memory/MEMORY.md")
    if out is None:
        return "the same lines changed here and in the repo"
    return (out.replace(b"\n", b"\r\n") if crlf else out), exe


def _export_paths(ctx: SyncCtx, sha: str, rels: list[str], dest: Path, scratch: Path) -> None:
    """Writes `rels` (all in commit `sha`) under dest, through a throwaway
    index."""
    env = {"GIT_INDEX_FILE": str(scratch / f"index-{sha}")}
    batches = [rels[i:i + 100] for i in range(0, len(rels), 100)]
    for args in (("read-tree", sha), *(
        ("checkout-index", "-f", f"--prefix={dest.as_posix()}/", "--", *b) for b in batches
    )):
        result = _git(ctx, *args, env=env)
        if result.returncode != 0:
            raise Fail(
                f"could not read commit {sha} in {ctx.repo} (git {args[0]} failed).",
                hint=result.stderr.rstrip("\n"),
            )


def _write_version(repo: Path, rel: str, data: bytes | None, exe: bool) -> None:
    """Puts `data` at rel in the working tree (the index is not touched),
    or removes it when data is None."""
    path = repo / rel
    if data is None:
        if os.path.lexists(path):
            path.unlink()
        return
    _write_atomic(path, data)
    if os.name != "nt":
        path.chmod(0o755 if exe else 0o644)


@dataclass
class _MergeResult:
    """What live holds for each moved path, for the snapshot stamp:
    `from_base` paths as S has them; `premerge` paths as the bytes (and
    exec bit) capture copied in before the merge."""

    base: str
    moved: set[str] = field(default_factory=set)
    from_base: set[str] = field(default_factory=set)
    premerge: dict[str, tuple[bytes, bool]] = field(default_factory=dict)


def _merge_moved_paths(ctx: SyncCtx, base: str, eff: str, memory: bool) -> _MergeResult:
    """See the comment above. Raises Fail naming every conflicting path,
    before anything is written."""
    paths = [*_SYNCED_PATHS, *(("memory",) if memory else ())]
    moved = _changed_paths(ctx, base, eff, *paths)
    result = _MergeResult(base, set(moved))
    if not moved:
        return result
    s_modes, e_modes = tree_modes(ctx, base), tree_modes(ctx, eff)
    writes: dict[str, tuple[bytes | None, bool]] = {}
    chmods: dict[str, bool] = {}
    conflicts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="claude-sync-merge-") as tmp_name:
        tmp = Path(tmp_name)
        for sha, modes, name in ((base, s_modes, "s"), (eff, e_modes, "e")):
            files = [r for r in moved if modes.get(r) in ("100644", "100755")]
            if files:
                _export_paths(ctx, sha, files, tmp / name, tmp)
        moved_set = set(moved)
        for rel in moved:
            s = _tree_version(s_modes, tmp / "s", rel)
            e = _tree_version(e_modes, tmp / "e", rel)
            w = _work_version(ctx.repo, rel)
            is_json = rel.endswith(".json")
            if any(m.startswith(rel + "/") for m in moved_set):
                conflicts.append(f"{rel} (a file/folder clash)")
            elif _same(w, e, is_json):
                if (
                    {s.kind, e.kind, w.kind} == {"file"}
                    and s.exec != e.exec and w.exec == s.exec
                ):
                    chmods[rel] = e.exec
                    # Live keeps S's mode: the snapshot says so.
                    result.premerge[rel] = (w.data, w.exec)
                elif rel.startswith("machines/"):
                    # Capture writes an owned or pool entry back only when it
                    # was edited live, so E's bytes here do not show that
                    # live holds them: the snapshot keeps S's version.
                    result.from_base.add(rel)
            elif _same(w, s, is_json):
                if e.kind not in ("file", "absent") or w.kind not in ("file", "absent"):
                    conflicts.append(f"{rel} (a symbolic link or folder)")
                    continue
                writes[rel] = (e.data if e.kind == "file" else None, e.exec)
                result.from_base.add(rel)
            else:
                merged = _merge_one(ctx, rel, s, e, w, tmp / "merge")
                if isinstance(merged, str):
                    conflicts.append(f"{rel} ({merged})")
                    continue
                writes[rel] = merged
                result.premerge[rel] = (w.data, w.exec)
        if conflicts:
            raise Fail(
                "refusing to capture. The clone moved since the last apply and the live config"
                " has local edits that can't be merged with it:\n"
                + "\n".join(f"    {printable(c)}" for c in conflicts),
                hint=_merge_hint(),
            )
    for rel, (data, exe) in writes.items():
        _write_version(ctx.repo, rel, data, exe)
    if os.name != "nt":
        for rel, exe in chmods.items():
            (ctx.repo / rel).chmod(0o755 if exe else 0o644)
    return result


def _record_live_snapshot(
    ctx: SyncCtx, merge: _MergeResult, held: set[str]
) -> None:
    """After a merged capture, live does not hold the committed tree: the
    moved paths are still as live had them. Records a commit of what live
    holds (parent S) as applied, so a later run (after a push, which never
    applies, or a failed run) merges against it. A held-back path, or a
    pre-merge file the scan refuses, is recorded as S has it; nothing
    unscanned is hashed."""
    base, eff = merge.base, effective_commit(ctx)
    premerge = {r: v for r, v in merge.premerge.items() if r not in held}
    from_base = set(merge.from_base) | (held & merge.moved)
    allow = secretscan.load_allow_list(machineconf.secretscan_allow_path(ctx.repo, ctx.hostname))
    s_modes = tree_modes(ctx, base)
    with tempfile.TemporaryDirectory(prefix="claude-sync-snap-") as tmp_name:
        tmp = Path(tmp_name)
        files = tmp / "files"
        for rel, (data, _exe) in premerge.items():
            (files / rel).parent.mkdir(parents=True, exist_ok=True)
            (files / rel).write_bytes(data)
        if premerge:
            report = secretscan.scan_paths(files, list(premerge), allow)
            for r in report.files:
                if r.refused:
                    from_base.add(r.path)
                    premerge.pop(r.path, None)
        env = {"GIT_INDEX_FILE": str(tmp / "index")}

        def git_ok(*args: str) -> str:
            result = _git(ctx, *args, env=env)
            if result.returncode != 0:
                raise Fail(
                    f"could not record what the live config holds in {ctx.repo}"
                    f" (git {args[0]} failed).",
                    hint=result.stderr.rstrip("\n"),
                )
            return result.stdout.strip()

        git_ok("read-tree", eff)
        for rel in sorted(from_base):
            if rel in s_modes:
                sha = git_ok("rev-parse", f"{base}:{rel}")
                git_ok("update-index", "--add", "--cacheinfo", f"{s_modes[rel]},{sha},{rel}")
            else:
                git_ok("update-index", "--force-remove", "--", rel)
        for rel, (_data, exe) in premerge.items():
            sha = git_ok("hash-object", "-w", "--no-filters", "--", str(files / rel))
            mode = "100755" if exe else "100644"
            git_ok("update-index", "--add", "--cacheinfo", f"{mode},{sha},{rel}")
        tree = git_ok("write-tree")
        snap = git_ok(
            "commit-tree", tree, "-p", base, "-m",
            "claude-sync: live config after a merged capture (not pushed)",
        )
    result = _git(ctx, "update-ref", "-m", "claude-sync: applied", "refs/claude-sync/applied", snap)
    if result.returncode != 0:
        _show_stderr(result)
        raise Fail(f"could not record the applied commit in {ctx.repo} (git update-ref failed).")
    _write_atomic(applied_commit_stamp(ctx), f"{snap}\n".encode())


# ── begin, capture, integrate ────────────────────────────────────────────


def _fetch_failed() -> Fail:
    return Fail(
        "git fetch failed - could not reach the remote (network, SSH or auth problem). "
        "Nothing was changed locally; fix connectivity and re-run."
    )


def acquire_lock(ctx: SyncCtx, stack: ExitStack) -> None:
    """Takes the lock (once per run; a second call while held does nothing,
    like bash's acquire_lock). It is released when `stack` closes, or by
    release_lock."""
    if ctx._lock is not None:
        return
    lock_file = Path(_out(ctx, "rev-parse", "--absolute-git-dir")) / "claude-sync.flock"
    lock = SyncLock(lock_file, ctx.lock_wait, repo_dir=ctx.repo)
    stack.enter_context(lock)
    ctx._lock = lock
    stack.callback(setattr, ctx, "_lock", None)


def release_lock(ctx: SyncCtx) -> None:
    """Lets the lock go early (doctor remediate around its nested sync)."""
    lock, ctx._lock = ctx._lock, None
    if lock is not None:
        lock.__exit__(None, None, None)


def begin_sync(ctx: SyncCtx, stack: ExitStack) -> None:
    """Common start of every command that changes the repo: lock, fetch,
    and get the sync branch into a known state. Sets ctx.default and
    ctx.sync_start. The lock is held until `stack` closes."""
    sb, repo = sync_branch(ctx.hostname), ctx.repo
    require_git_version()
    if not has_origin(repo):
        raise Fail(
            f"the clone at {repo} has no 'origin' remote, so there is nowhere to push.",
            hint=f"  Add it (git -C {repo} remote add origin <url>) and re-run.",
        )
    acquire_lock(ctx, stack)
    if (
        git_path(ctx, "rebase-merge").is_dir()
        or git_path(ctx, "rebase-apply").is_dir()
        or git_path(ctx, "MERGE_HEAD").is_file()
    ):
        raise Fail(
            f"{repo} is in the middle of a rebase or merge.",
            hint="  Run 'claude-sync.sh doctor remediate', or finish/abort it by hand"
            f" (git -C {repo} status), then re-run.",
        )
    # Fetch separately so an unreachable remote isn't misreported as a conflict.
    fetched = _git(ctx, "fetch", "-q", "--prune", "origin")
    if fetched.returncode != 0:
        _show_stderr(fetched)
        raise _fetch_failed()
    ctx.default = default_branch(repo)
    if not ctx.default:
        _git(ctx, "remote", "set-head", "origin", "--auto")
        ctx.default = default_branch(repo)
    if not ctx.default:
        raise Fail(
            "can't tell origin's default branch (is the remote repository empty?).",
            hint=_hint(
                "  claude-sync only pushes sync/<hostname> branches and opens PRs against the"
                " default branch,",
                "  so the default branch must exist first: push an initial commit to it by hand,"
                " then re-run.",
            ),
        )
    if not _ok(ctx, "show-ref", "-q", "--verify", f"refs/remotes/origin/{ctx.default}"):
        raise Fail(f"origin/{ctx.default} does not exist after fetching. Check the remote, then re-run.")
    if not _ok(ctx, "check-ref-format", "--branch", sb) or sb == ctx.default:
        raise Fail(
            f"'{sb}' can't be used as this machine's sync branch name.",
            hint=f"  Set CLAUDE_SYNC_HOSTNAME to a name of {profile.NAME_RULE} and re-run.",
        )
    migrate_legacy_default(ctx)
    adopt_remote_sync_branch(ctx)
    if not ctx.sync_start:
        ctx.sync_start = effective_commit(ctx)


_SHARED_SETTINGS = "dot-claude/settings.json"


def _export_shared_settings(ctx: SyncCtx, sha: str, dest: Path, scratch: Path) -> bool:
    """Writes commit `sha`'s shared settings.json to dest, or `{}` when the
    commit has none; True when it has one. A throwaway index keeps the
    clone's own untouched."""
    if not _ok(ctx, "cat-file", "-e", f"{sha}:{_SHARED_SETTINGS}"):
        dest.write_bytes(b"{}\n")
        return False
    out = scratch / "shared-export"
    env = {"GIT_INDEX_FILE": str(scratch / "shared-index")}
    for args in (
        ("read-tree", sha),
        ("checkout-index", "-f", f"--prefix={out.as_posix()}/", "--", _SHARED_SETTINGS),
    ):
        result = _git(ctx, *args, env=env)
        if result.returncode != 0:
            raise Fail(
                f"could not read {_SHARED_SETTINGS} from commit {sha} in {ctx.repo}"
                f" (git {args[0]} failed).",
                hint=result.stderr.rstrip("\n"),
            )
    os.replace(out / _SHARED_SETTINGS, dest)
    return True


def _restore_shared_settings(shared: Path, committed: Path | None) -> None:
    """Puts the clone's shared settings.json back as committed (`committed`
    is its copy, None when the commit has none). Best effort: it runs while
    another error is on its way out."""
    try:
        if committed is None:
            if shared.is_file() and not shared.is_symlink():
                shared.unlink()
        else:
            _write_atomic(shared, committed.read_bytes())
    except OSError as err:
        print(
            f"claude-sync: could not restore {shared} ({err}); before the next pull or sync,"
            f" run: git -C {shared.parent.parent} checkout -- {_SHARED_SETTINGS}",
            file=sys.stderr,
        )


def do_capture_and_commit(ctx: SyncCtx) -> bool:
    """Captures the live config into the clone and commits it onto the sync
    branch, then records it as applied. Skips (returns False) when live is
    stale but unmodified; raises Fail when that is not safe to tell.

    When the clone moved since the last apply (S) and live has local edits,
    the moved paths are merged per file after capture (_merge_moved_paths),
    and what live actually holds is recorded as applied instead of the
    commit (_record_live_snapshot): live gets the moved changes only at
    the next apply.

    Memory follows memory_mode: left out entirely on the basic tier; on the
    first full-tier capture after basic, adopted (_adopt_memory) and
    copied in without deleting, after which the tier record is dropped.

    With MCP sync on, the eligible live servers are merged into
    mcp/servers.json last, just before the commit. That step never fails
    the run."""
    mode = memory_mode(ctx)
    memory_dir = _memory_dir_for(ctx, mode)
    mcp = _mcp_plan(ctx)
    if mode == MEMORY_OFF:
        _record_memory_off(ctx)
    plan = check_capture_is_safe(ctx, memory_dir if mode == MEMORY_ON else None)
    if plan.action == SKIP:
        return False
    merging = plan.action == MERGE

    # With an override, local settings.json = shared * override, so it can't
    # be copied into the shared file verbatim: keep the shared file as it
    # was before capture, so the override's leaves can be split back out.
    prof = current_profile(ctx)
    override = overlay.overlay_path(ctx.repo, prof)
    stamp = applied_override_stamp(ctx)
    local_settings = ctx.claude_home / "settings.json"
    shared = ctx.repo / "dot-claude" / "settings.json"
    copied = False
    merge: _MergeResult | None = None
    with tempfile.TemporaryDirectory(prefix="claude-sync-") as tmp_name:
        tmp = Path(tmp_name)
        split = local_settings.is_file() and (override.is_file() or stamp.is_file())
        shared_before = tmp / "shared-before.json"
        shared_eff = tmp / "shared-effective.json"
        override_before = tmp / "override-before.json"
        had_eff = False
        # The override as the clone has it (None: no file), put back if a
        # merge fails.
        override_was = override.read_bytes() if merging and override.is_file() else None
        # Capture refreshes the profile stamp for owned entries edited live;
        # kept so a failed run can put it back, or the edit would no longer
        # look like one and the next apply would overwrite it.
        stamp_dir = profile.profile_stamp_dir(ctx.claude_home)
        stamp_copy = tmp / "profile-stamp"
        if stamp_dir.is_dir() and not stamp_dir.is_symlink():
            shutil.copytree(stamp_dir, stamp_copy, symlinks=True)

        def restore_clone_settings() -> None:
            # Capture put the merged live file (shared plus override) in the
            # clone. Left there, a later 'clone edits' commit (pull,
            # bootstrap) would send the override's values out as shared.
            # Always the effective commit's copy, also when merging (whose
            # split base is the older S).
            if split:
                _restore_shared_settings(shared, shared_eff if had_eff else None)

        try:
            if split:
                # Every input is checked before capture touches the clone, so
                # a typo fails with the working tree as it was.
                for path in (local_settings, override, stamp):
                    if path.is_file():
                        overlay.load_json(path)
                # From a commit, not the working tree: a run that failed
                # after capture left the merged live file there. Live was
                # applied from S, so a merge splits against S.
                had_eff = _export_shared_settings(ctx, effective_commit(ctx), shared_eff, tmp)
                if merging:
                    _export_shared_settings(ctx, plan.base, shared_before, tmp)
                else:
                    shutil.copyfile(shared_eff, shared_before)
                # What the last apply layered on. No record means nothing was:
                # local lacking an override key then means "not applied yet".
                override_before.write_bytes(stamp.read_bytes() if stamp.is_file() else b"{}\n")
            if mode == MEMORY_ADOPT and _tier_record(ctx) == machineconf.TIER_BASIC:
                # Only when no adopting apply merged it in yet. Local only: the
                # clone is not touched until profile_capture.
                _adopt_memory(ctx, memory_dir)

            try:
                # Profile-owned entries stay out of the shared copy; a local edit
                # to one goes back into machines/<profile>/ instead.
                copied = True
                profile.profile_capture(
                    ctx.repo, ctx.claude_home, ctx.agents_home, memory_dir, prof, True,
                    memory_delete=mode == MEMORY_ON,
                )
                if split:
                    overlay.split_files(
                        local_settings, shared_before, override_before, override, shared
                    )
            except BaseException:
                restore_clone_settings()
                raise

            if mcp is not None:
                mcpsync.capture(claude_json_path(ctx), ctx.repo, mcp, mcpsync.default_say)
                desktopmcp.capture_all(desktop_profiles(ctx), ctx.repo, mcp, mcpsync.default_say)
            if merging:
                merge = _merge_moved_paths(
                    ctx, plan.base, effective_commit(ctx), mode == MEMORY_ON
                )
            # Last capture step done: scan what it changed, hold back what is refused.
            held = scan_captured(ctx)
        except BaseException:
            # Anything from the first copy to the end of the scan (Ctrl-C too):
            # no unscanned live file may stay in the clone's working tree.
            if copied:
                if merging:
                    restore_clone_settings()
                    _restore_override(override, override_was)
                _undo_capture(ctx)
                _restore_profile_stamp(stamp_dir, stamp_copy)
            raise
    refused = [r.path for r in held]
    commit_worktree(ctx, f"sync: {ctx.hostname} {_now()}")
    if merge is not None:
        # Live does not hold the moved changes yet: record what it holds.
        _record_live_snapshot(ctx, merge, set(refused))
        print(
            "claude-sync: the clone had moved on since the last apply; local edits were"
            " merged with it.",
            file=sys.stderr,
        )
    else:
        # Live now equals the effective state apart from any held-back file,
        # which stays live-only and is scanned again by every capture. The
        # stamp is recorded even then: without it, the clean files just
        # committed would make the next sync see a moved clone and merge
        # again, instead of refusing the same way.
        record_applied_commit(ctx)
    if mode == MEMORY_ADOPT and not any(r.startswith("memory/") for r in refused):
        # Local memory is all in the commit now, so a mirroring apply loses nothing.
        # Not while a memory file is held back: the apply would delete it.
        _end_memory_adoption(ctx)
    if held:
        raise _refusal(ctx, held)
    return True


def _restore_profile_stamp(stamp_dir: Path, copy: Path) -> None:
    """Puts the profile stamp back as it was before capture (removes it
    when there was none). Best effort, like _restore_shared_settings."""
    try:
        if stamp_dir.is_symlink():
            return
        if stamp_dir.is_dir():
            shutil.rmtree(stamp_dir)
        if copy.is_dir():
            shutil.copytree(copy, stamp_dir, symlinks=True)
    except OSError as err:
        print(
            f"claude-sync: could not restore {stamp_dir} ({err}); a profile entry edited"
            " here may be overwritten by the next apply, so copy it somewhere safe first.",
            file=sys.stderr,
        )


def _restore_override(path: Path, data: bytes | None) -> None:
    """Puts the override back as it was (data None: removes one the split
    created). Best effort, like _restore_shared_settings."""
    try:
        if data is None:
            if path.is_file() and not path.is_symlink():
                path.unlink()
        elif not path.is_file() or path.read_bytes() != data:
            _write_atomic(path, data)
    except OSError as err:
        print(
            f"claude-sync: could not restore {path} ({err}); before the next pull or sync,"
            f" run: git -C {path.parent.parent} checkout -- machines/{path.name}",
            file=sys.stderr,
        )


# ── secret scan at capture ───────────────────────────────────────────────


class CaptureRefused(Fail):
    """Capture held back files the secret scan refused (a secret-like line,
    or over the hard size limit). Everything else was committed. `paths` are
    the held-back repo paths. Exits 1 like any other Fail. 'sync' stops at
    it (clean files committed, not pushed or applied); 'push' and
    'bootstrap' still push. Nothing applies after it, since an apply would
    delete or overwrite the live-only file."""

    def __init__(self, message: str, hint: str, paths: list[str]) -> None:
        super().__init__(message, hint)
        self.paths = paths


def _capture_roots(ctx: SyncCtx) -> list[str]:
    """Literal pathspecs for everything capture writes into the clone. A
    clone-only edit elsewhere has no live copy, so it is never scanned or
    restored here."""
    roots = (
        "dot-claude",
        "dot-agents",
        "memory",
        f"machines/{current_profile(ctx)}",
        f"machines/{profile.POOL}",  # a pooled skill's edits go back here
        mcpsync.REPO_FILE,
        mcpsync.DESKTOP_REPO_FILE,
    )
    return [f":(literal){r}" for r in roots]


def captured_changes(ctx: SyncCtx, base: str) -> list[str]:
    """Paths capture added or changed against `base` (renames as adds,
    deletions left out). Worked out in a throwaway index and object store
    (the clone's objects as an alternate), so a file about to be refused
    is never hashed into the clone's .git and the real index is untouched."""
    objects = _out(ctx, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="claude-sync-scan-") as tmp_name:
        tmp = Path(tmp_name)
        (tmp / "objects").mkdir()
        env = {
            "GIT_INDEX_FILE": str(tmp / "index"),
            "GIT_OBJECT_DIRECTORY": str(tmp / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }
        out = ""
        for args in (
            ("read-tree", base),
            ("add", "-A"),
            (
                "diff", "--cached", "--name-only", "-z", "--no-renames",
                "--diff-filter=AMT", base, "--", *_capture_roots(ctx),
            ),
        ):
            result = _git(ctx, *args, env=env)
            if result.returncode != 0:
                raise Fail(
                    f"could not list what capture changed in {ctx.repo} (git {args[0]} failed).",
                    hint=result.stderr.rstrip("\n"),
                )
            out = result.stdout
    return [p for p in out.split("\0") if p]


def _restore_path(ctx: SyncCtx, base: str, rel: str) -> None:
    """Puts `rel` back as `base` has it, in the index and the working tree,
    or removes it from both when `base` has none. From `base` (the
    effective commit), not HEAD: HEAD is the default branch."""
    if _ok(ctx, "cat-file", "-e", f"{base}:{rel}"):
        _out(
            ctx, "checkout", base, "--", f":(literal){rel}",
            what=f"could not restore {rel} in {ctx.repo}.",
        )
        return
    _out(
        ctx, "update-index", "--force-remove", "--", rel,
        what=f"could not unstage {rel} in {ctx.repo}.",
    )
    path = ctx.repo / rel
    if os.path.lexists(path) and not path.is_dir():
        path.unlink()


def scan_captured(ctx: SyncCtx) -> list[secretscan.FileResult]:
    """Scans the files capture just added or changed in the clone and holds
    back the refused ones (restored as the effective commit has them, so
    the clone never holds their content). Warnings are printed and never
    fail the run. Returns the held-back files' results."""
    check_denylist(ctx)  # before anything is hashed
    base = effective_commit(ctx)
    changed = captured_changes(ctx, base)
    if not changed:
        return []
    allow = secretscan.load_allow_list(machineconf.secretscan_allow_path(ctx.repo, ctx.hostname))
    report = secretscan.scan_paths(ctx.repo, changed, allow)
    refused = [r for r in report.files if r.refused]
    notes = secretscan.Report(
        files=[r for r in report.files if not r.refused], warnings=report.warnings
    )
    for line in secretscan.format_report(notes):
        print(f"claude-sync: secret scan: {line}", file=sys.stderr)
    for result in refused:
        try:
            _restore_path(ctx, base, result.path)
        except (Fail, OSError) as err:
            raise Fail(
                f"could not hold back {printable(result.path)} from capture, so"
                " nothing was committed.",
                hint=_hint(
                    f"  {err}",
                    f"  Before any other sync or pull, run: git -C {ctx.repo} checkout"
                    f" {base} -- <that path> (or delete it if it is new), then fix the"
                    " live file and re-run.",
                ),
            ) from None
    return refused


def _uncommitted_in_roots(ctx: SyncCtx, base: str) -> list[str]:
    """Fallback for _undo_capture when captured_changes failed: paths under
    the capture roots that differ from `base` or are untracked. Hashes
    nothing into the clone's object store."""
    roots = _capture_roots(ctx)
    changed = _out(
        ctx, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AMT", base, "--", *roots
    )
    untracked = _out(ctx, "ls-files", "-z", "--others", "--exclude-standard", "--", *roots)
    return sorted({p for p in (changed + "\0" + untracked).split("\0") if p})


def _put_back_deleted(ctx: SyncCtx, base: str) -> bool:
    """Writes back every file under the capture roots that `base` has and
    the working tree lacks, from `base` (already in .git), leaving the
    index alone. True when all of them are back."""
    out = _out(
        ctx, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", base,
        "--", *_capture_roots(ctx),
    )
    gone = [p for p in out.split("\0") if p]
    if not gone:
        return True
    ok = True
    with tempfile.TemporaryDirectory(prefix="claude-sync-undo-") as tmp_name:
        tmp = Path(tmp_name)
        _export_paths(ctx, base, gone, tmp / "files", tmp)
        for rel in gone:
            try:
                dest = ctx.repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp / "files" / rel, dest)
            except OSError:
                ok = False
    return ok


def _undo_capture(ctx: SyncCtx) -> None:
    """After capture copied live files into the clone and then failed (an
    error, Ctrl-C, a failed hold-back): puts every path capture added or
    changed back as the effective commit has it, so no unscanned live file
    is left for a later 'clone edits' commit. Files capture mirrored away
    are put back too, or that commit would send their deletion out (a
    refused merge leaves a file the moved clone added that live never had).
    The live config keeps its files, so the next capture copies them
    again. Best effort: never raises, and says what to check by hand when
    a step fails."""
    try:
        base = effective_commit(ctx)
        try:
            paths = captured_changes(ctx, base)
        except Fail:
            paths = _uncommitted_in_roots(ctx, base)
        failed = []
        for rel in paths:
            try:
                _restore_path(ctx, base, rel)
            except (Fail, OSError):
                failed.append(rel)
        clean = not failed and _put_back_deleted(ctx, base)
    except Exception:  # noqa: BLE001 - best effort; the original error is re-raised
        clean = False
    if clean:
        return
    print(
        "claude-sync: the run stopped after capture copied live files into the clone, and"
        " they could not all be put back. Before any other sync or pull, check"
        f" 'git -C {ctx.repo} status' and restore or delete every uncommitted file under"
        " dot-claude/, dot-agents/, memory/, machines/ or mcp/ (the live config keeps them).",
        file=sys.stderr,
    )


def commit_clone_edits(ctx: SyncCtx) -> None:
    """The 'clone edits' commit that integrate and squash start with. An
    uncommitted file under the capture roots may be a live file a failed
    run copied in and never scanned, so they are scanned first. A refused
    one is held back (restored, not committed) and nothing else is
    committed either: a commit here would move the effective commit
    without an apply, and the next 'sync' would then refuse to capture
    ("clone moved and live has local edits") instead of refusing the
    same way. The next capture copies live over the leftovers anyway."""
    held = scan_captured(ctx)
    if held:
        raise _refusal(ctx, held, committed=False)
    commit_worktree(ctx, f"sync: {ctx.hostname} clone edits {_now()}")


def _refusal(
    ctx: SyncCtx, held: list[secretscan.FileResult], *, committed: bool = True
) -> CaptureRefused:
    """The one error a refused capture ends with: what was held back (file,
    line and rule only, never a value) and what to do. `committed` says
    whether everything else was committed."""
    allow = machineconf.secretscan_allow_path(ctx.repo, ctx.hostname).relative_to(ctx.repo)
    lines = [f"  {line}" for line in secretscan.format_report(secretscan.Report(files=held))]
    lines.append(
        f"  To fix: review each file above in the live config and remove the secret (or"
        f" shrink it), or for a false positive add path:LINE:RULE to {allow.as_posix()};"
        " then run 'claude-sync.sh sync' again. Until then it stays live-only, and"
        " 'sync' neither pushes nor pulls on this machine."
    )
    rest = (
        f"Everything else was committed on {sync_branch(ctx.hostname)}."
        if committed
        else "Nothing else was committed either."
    )
    return CaptureRefused(
        f"held back {len(held)} file(s) from capture (secret scan hit or over the size"
        f" limit); they were not committed. {rest}",
        hint="\n".join(lines),
        paths=[r.path for r in held],
    )


def do_integrate(ctx: SyncCtx) -> None:
    """Brings this machine onto origin's default branch: rebuilds the sync
    branch on top of it, fast-forwards the local default branch, and
    updates the working tree. Callers apply straight after."""
    default, repo = ctx.default, ctx.repo
    commit_clone_edits(ctx)
    target = _out(ctx, "rev-parse", f"refs/remotes/origin/{default}")
    rebuild_sync_branch(ctx, target)
    head = _out(ctx, "rev-parse", "HEAD")
    if head != target:
        if not _ok(ctx, "merge-base", "--is-ancestor", head, target):
            raise Fail(
                f"local {default} has commits that are not on origin/{default};"
                " it can only fast-forward.",
                hint=f"  See them with: git -C {repo} log origin/{default}..{default}",
            )
        result = _git(
            ctx, "update-ref", "-m", "claude-sync: fast-forward",
            f"refs/heads/{default}", target, head,
        )
        if result.returncode != 0:
            _show_stderr(result)
            raise Fail(f"could not fast-forward {default} to origin/{default}.")
    materialise(ctx)


def do_squash(ctx: SyncCtx) -> None:
    """Squashes the sync branch onto the local default branch without moving
    anything else ('push' doesn't integrate)."""
    commit_clone_edits(ctx)
    rebuild_sync_branch(ctx, _out(ctx, "rev-parse", "HEAD"))
    materialise(ctx)


def integrate_current_branch(ctx: SyncCtx) -> None:
    """'pull' on a clone not on its default branch, or with no origin:
    rebase onto the upstream if there is one. Never pushes."""
    if not _ok(ctx, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"):
        return
    fetched = _git(ctx, "fetch")
    if fetched.returncode != 0:
        _show_stderr(fetched)
        raise _fetch_failed()
    rebased = _git(ctx, "rebase")
    if rebased.returncode != 0:
        _show_stderr(rebased)
        if git_path(ctx, "rebase-merge").is_dir() or git_path(ctx, "rebase-apply").is_dir():
            _git(ctx, "rebase", "--abort")
        raise Fail(
            f"git rebase onto upstream failed (conflict). Resolve manually in {ctx.repo}"
            " and re-run."
        )


# ── apply ────────────────────────────────────────────────────────────────


def _layer_settings(ctx: SyncCtx, tmp: Path) -> tuple[Path | None, bytes | None]:
    """(file holding shared * override, the override's bytes), or (None, None)
    when this machine has no override or there are no shared settings."""
    override = overlay.overlay_path(ctx.repo, current_profile(ctx))
    shared = ctx.repo / "dot-claude" / "settings.json"
    if not override.is_file() or not shared.is_file():
        return None, None
    data = override.read_bytes()
    merged = tmp / "settings.json"
    merged.write_bytes(overlay.merge_files(shared, override))
    # The shared file's times, so an unchanged result leaves live's mtime alone.
    # 0600 as the override layering has always left it.
    shutil.copystat(shared, merged)
    merged.chmod(0o600)
    return merged, data


def _record_override(ctx: SyncCtx, override: bytes | None) -> None:
    """Records what the apply layered on settings.json."""
    stamp = applied_override_stamp(ctx)
    if override is None:
        stamp.unlink(missing_ok=True)
    else:
        _write_atomic(stamp, override)


def apply_settings_overlay(ctx: SyncCtx) -> None:
    """Layers the override over an already copied settings.json. Apply itself
    does not use this: it is for the config-sync-checker agent's script, whose
    installed copy runs against the clone's newer code until the next pull."""
    with tempfile.TemporaryDirectory(prefix="claude-sync-", ignore_cleanup_errors=True) as tmp:
        settings, override = _layer_settings(ctx, Path(tmp))
        if settings is not None:
            _write_atomic(ctx.claude_home / "settings.json", settings.read_bytes())
    _record_override(ctx, override)


def expected_local_settings(ctx: SyncCtx) -> bytes:
    """What this machine's settings.json should be after a clean apply."""
    override = overlay.overlay_path(ctx.repo, current_profile(ctx))
    shared = ctx.repo / "dot-claude" / "settings.json"
    if override.is_file():
        return overlay.merge_files(shared, override)
    return shared.read_bytes()


def apply_local_config(
    ctx: SyncCtx, memory_dir: Path | None, mirror: bool = True, memory_mirror: bool | None = None
) -> None:
    """Every apply goes through here, so the profile is never left out.
    Skill links are wired last, after profile-disabled skills are gone.
    memory_dir=None leaves local memory alone (basic tier); memory_mirror
    overrides `mirror` for memory only (see syncfiles.sync_apply).

    Unless ctx.backups is 0, each live file this overwrites or deletes is
    copied under backups_root first. The check that the root is a real
    folder runs before anything changes; copies of files the apply put back
    as they were (an override or profile layered on again) are dropped at
    the end, so an apply that changed nothing leaves no folder.

    With MCP sync on, the eligible repo servers are then merged into
    ~/.claude.json (backed up under mcp_backups_root). That step never
    fails the apply; it is worked out first, so a bad MCP_SYNC= value
    fails before anything changes."""
    mcp = _mcp_plan(ctx)
    prof = current_profile(ctx)
    # A .use marker with no pool skill fails before anything live changes.
    profile.profile_check_pool_skills(ctx.repo, prof)
    backup = None
    if ctx.backups > 0:
        backup = syncfiles.Backup(
            backups_root(ctx), ((ctx.claude_home, ""), (ctx.agents_home, ".agents/"))
        )
        backup.check()
    # Merged before anything live changes, and written in one step: a run that
    # stops part-way must not leave settings.json without the override's keys,
    # which the next capture would record as deletions.
    # A scanner holding the temp file must not stop the apply on the way out.
    with tempfile.TemporaryDirectory(prefix="claude-sync-", ignore_cleanup_errors=True) as tmp:
        settings, override = _layer_settings(ctx, Path(tmp))
        # Entries the profile writes anyway never hold the shared copy live.
        kept = profile.profile_kept_names(ctx.repo, ctx.claude_home, prof)
        profile.profile_unapply(ctx.claude_home, ctx.agents_home, backup, kept)
        syncfiles.sync_apply(
            ctx.repo, ctx.claude_home, ctx.agents_home, mirror=mirror, memory_dir=memory_dir,
            memory_mirror=memory_mirror, backup=backup, settings=settings,
            profile_excludes=kept,
        )
    _record_override(ctx, override)
    if mcp is not None:
        mcpsync.apply(
            claude_json_path(ctx), ctx.repo, mcp, mcp_backups_root(ctx), mcpsync.default_say
        )
        desktopmcp.apply_all(
            desktop_profiles(ctx), ctx.repo, mcp, mcp_backups_root(ctx), mcpsync.default_say
        )
    profile.profile_apply(ctx.repo, ctx.claude_home, ctx.agents_home, prof)
    tracked, disabled = skilllinks.tracked_skills(ctx.repo, profile.profile_dir(ctx.repo, prof))
    skilllinks.wire_skill_links(ctx.claude_home, ctx.agents_home, tracked, disabled)
    if backup is not None:
        backup.finish()


def do_apply(ctx: SyncCtx) -> None:
    """Applies the clone's effective state to the live config and records it.

    INT, TERM and HUP are held off until the record is written (unlike
    bash), as for materialise, so that live and the record of what was
    applied stay in step. A signal that arrived meanwhile ends the run
    afterwards with 130 / 143 / 129. Power loss is not covered.

    Memory follows memory_mode: left alone on the basic tier, merged in
    without deleting while adopting it after a switch to full.
    """
    mode = memory_mode(ctx)
    memory_dir = _memory_dir_for(ctx, mode)
    if mode == MEMORY_ADOPT:
        _backup_memory_clashes(ctx, memory_dir)
    with _signals_held() as caught:
        apply_local_config(
            ctx, memory_dir, memory_mirror=False if mode == MEMORY_ADOPT else None
        )
        record_applied_commit(ctx, new_process_group=_HELD_GROUP)
        if mode == MEMORY_OFF:
            _record_memory_off(ctx)
        elif mode == MEMORY_ADOPT:
            _record_memory_merged(ctx)
        syncfiles.prune_backups(backups_root(ctx), ctx.backups)
    _exit_if_caught(caught)


def do_apply_merge(ctx: SyncCtx) -> None:
    """Non-destructive apply for a machine's first-ever sync: merges the
    repo's shared config into local paths without deleting local-only
    entries. Records nothing, as bash, except the basic tier's record that
    memory was left alone. Signals are held off as in do_apply."""
    mode = memory_mode(ctx)
    memory_dir = _memory_dir_for(ctx, mode)
    if mode == MEMORY_ADOPT:
        _backup_memory_clashes(ctx, memory_dir)
    with _signals_held() as caught:
        apply_local_config(ctx, memory_dir, mirror=False)
        if mode == MEMORY_OFF:
            _record_memory_off(ctx)
        elif mode == MEMORY_ADOPT:
            _record_memory_merged(ctx)
        syncfiles.prune_backups(backups_root(ctx), ctx.backups)
    _exit_if_caught(caught)
