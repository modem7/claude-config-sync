# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Previews: `status`, `diff` and `sync|pull --dry-run`.

A preview runs the real sync code (gitflow's capture, integrate and apply)
against a throwaway copy and compares the copy before and after. There is
no second planning path, so what it lists is what the real run does with
the same refs and files.

The copy lives in a private temporary folder that is always removed:
- a scratch repo: `git init`, then a fetch of every ref from the real clone
  (a worktree or a shallow clone works too), HEAD and origin/HEAD set as
  there, the claude-sync.* and user.* config, info/exclude and the working
  tree (uncommitted and untracked files too). It has no remote URL, hooks
  off, gc off;
- scratch homes: the synced parts of the Claude home and the agents home,
  the local records the sync reads (`.claude-sync-applied-*`), and
  ~/.claude.json only when MCP sync may be on. A linked synced folder is
  copied as a real folder (a real apply follows it); a link inside a tree
  stays a link, pointed into the scratch homes when it led into the real
  ones. The sync code removes or replaces links, never writes through them.
  A link in the clone's tree never leads out of the copy: one leading out
  points at a scratch copy of its file (or of a folder the sync code reads
  through), an empty scratch folder, or nothing (see _clone_link).

While the sync code runs, HOME, USERPROFILE, GH_CONFIG_DIR, CLAUDE_SYNC_GH
and tempfile.tempdir point into the copy, and git keeps the real global
config, ignore and attributes files. The git variables that pick a repo
(GIT_DIR and friends) are unset. Everything is put back in a `finally`.
Nothing fetches, locks, pushes or asks GitHub: PR state is "unknown", and
the origin/* refs are those of the last fetch. Scratch paths in anything
the sync code says are replaced with the real ones.
"""

from __future__ import annotations

import difflib
import io
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from claude_sync import gitflow, machineconf, pr, profile, secretscan, skilllinks, syncfiles
from claude_sync.gitflow import SyncCtx
from claude_sync.lock import lock_wait_from_env
from claude_sync.util import Fail, UsageError, is_remote, redact, run

# Variables that point git at another repo, index or object store.
_GIT_LOCATORS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
)
_HOME_FILES = ("CLAUDE.md", "settings.json", "keybindings.json")
_HOME_DIRS = ("agents", "hooks", "rules", "commands", "skills")
# Repo folders the sync reads from the working tree, ignored files included.
_REPO_ROOTS = ("dot-claude", "dot-agents", "memory", "machines", "mcp", "integrations.json")
_STAMP_PREFIX = ".claude-sync-applied-"
# Folder links are junctions on Windows. A flag, so tests can take that path.
_WINDOWS = os.name == "nt"
# Repo folders the sync code reads through a link: syncfiles.sync_apply
# follows these, skilllinks.tracked_skills a profile's skills folder.
_FOLLOWED_ROOTS = frozenset(
    {"dot-claude", "dot-agents", "dot-agents/skills", "memory", "mcp"} | {f"dot-claude/{d}" for d in _HOME_DIRS}
)


def _followed(rel: str | None) -> bool:
    if rel is None:
        return False
    parts = rel.split("/")
    return rel in _FOLLOWED_ROOTS or (len(parts) == 3 and parts[0] == "machines" and parts[2] == "skills")


# Redaction for display. On top of util.redact: the shapes the capture
# scan (secretscan) flags, any value under a secret-sounding key, and
# private key blocks. Over-redacting is fine here; nothing is parsed back.
_REDACTED = "***"
_KEY_LINE = "*** (private key line redacted)"
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----")
# The scan's bounded token patterns stop at 255 or so characters; the tail
# of a longer token goes too.
_TOKEN_TAIL = re.compile(r"[A-Za-z0-9_\-]*")
# key = value, key: value, "key": "value". The key cannot follow a path
# separator, so a file named secret-notes.md in a path is left alone.
_KEY_VALUE = re.compile(
    r"(?<![A-Za-z0-9_.\-/\\])([\"']?)([A-Za-z0-9_.\-]{1,64})\1[ \t]{0,5}[:=][ \t]{0,5}"
    r"(?:\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|([^\s,;}\]][^,;}\]]*))"
)


def _secret_name(key: str) -> bool:
    words = secretscan._key_words(key)
    return secretscan._secret_key(key) or "authorization" in words


def _redact_tokens(text: str) -> str:
    for rule, pattern in secretscan._TOKEN_RULES:
        if rule == "private-key-block":
            continue
        out, pos = [], 0
        for m in pattern.finditer(text):
            start, end = m.span(m.lastindex or 0)
            if start < pos:
                continue
            tail = _TOKEN_TAIL.match(text, end)
            end = tail.end() if tail else end
            out.append(text[pos:start] + _REDACTED)
            pos = end
        text = "".join(out) + text[pos:]
    return text


def _redact_values(text: str) -> str:
    def sub(m: re.Match[str]) -> str:
        if not _secret_name(m.group(2)):
            return m.group(0)
        group = next(g for g in (3, 4, 5) if m.group(g) is not None)
        start, end = m.span(group)
        base = m.start()
        whole = m.group(0)
        return whole[: start - base] + _REDACTED + whole[end - base :]

    return _KEY_VALUE.sub(sub, text)


def clean_line(line: str) -> str:
    """One line fit to print: control characters gone (tabs kept), then
    known secret shapes redacted (not every secret). A line with a private
    key marker is replaced whole."""
    text = "".join(ch for ch in line if ch == "\t" or ch.isprintable())
    marker = text[:1] if text[:1] in ("+", "-", " ") else ""
    if _KEY_BEGIN.search(text) or _KEY_END.search(text):
        return marker + _KEY_LINE
    text = _redact_values(_redact_tokens(redact(text)))
    if secretscan.scan_text(text):  # something the capture scan flags is left
        return marker + "*** (line redacted: it looks like it holds a secret)"
    return text


def _hide_key_blocks(lines: list[str]) -> list[str]:
    """lines with every line of a private key block (BEGIN to END, or to
    the end when END is missing) replaced, before they are diffed. An END
    with no BEGIN hides everything above it too."""
    out, inside = list(lines), False
    for i, line in enumerate(lines):
        if _KEY_BEGIN.search(line):
            inside = True
        if inside:
            out[i] = _KEY_LINE
            if _KEY_END.search(line):
                inside = False
        elif _KEY_END.search(line):
            out[: i + 1] = [_KEY_LINE] * (i + 1)
    return out


# ── what changed ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Entry:
    """A live file (bytes and exec bit) or link (its target, as shown)."""

    kind: str  # "file" | "link"
    data: bytes = b""
    exec_bit: bool = False
    target: str = ""


@dataclass
class Plan:
    """What a preview found. Paths in `added`, `changed` and `deleted` are
    the real live paths; `captured` and `pending` are (status, repo path)."""

    command: str
    host: str = ""
    skipped: bool = False
    captured: list[tuple[str, str]] = field(default_factory=list)
    held_back: list[str] = field(default_factory=list)
    pending: list[tuple[str, str]] = field(default_factory=list)
    sync_tree: str | None = None
    sync_pushed: bool = False  # the sync branch tip equals origin's copy (do_push pushes nothing)
    withdraw: str = ""  # origin's sync branch tip do_push would delete (pr.withdraw_tip)
    default: str = ""
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    mcp: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    failure: Fail | None = None
    before: dict[str, Entry] = field(default_factory=dict)
    after: dict[str, Entry] = field(default_factory=dict)
    sensitive: set[str] = field(default_factory=set)
    mcp_before: dict = field(default_factory=dict)
    mcp_after: dict = field(default_factory=dict)
    claude_json: str = ""

    def counts(self) -> tuple[int, int, int, int]:
        mcp = list(self.mcp.values())
        return (
            len(self.captured),
            len(self.added) + mcp.count("added"),
            len(self.changed) + mcp.count("changed"),
            len(self.deleted) + mcp.count("removed"),
        )


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


# ── the scratch copy ─────────────────────────────────────────────────────


class _Session:
    """The scratch repo and homes, and the environment switched to them.
    A context manager: on exit (an error or a signal's SystemExit too)
    every change to os.environ and tempfile.tempdir is undone and the
    scratch folder removed."""

    def __init__(self, repo: Path, env: Mapping[str, str], *, remote: bool = False) -> None:
        self.real_repo = Path(repo)
        self.env = dict(env)
        self.remote = remote
        self.real_home = Path.home()
        self.real_claude = Path(env.get("CLAUDE_SYNC_CLAUDE_HOME") or self.real_home / ".claude")
        self.real_agents = Path(env.get("CLAUDE_SYNC_AGENTS_HOME") or self.real_home / ".agents")
        self.real_claude_json = self.real_claude.parent / ".claude.json"
        self.host = env.get("CLAUDE_SYNC_HOSTNAME") or socket.gethostname()
        if not profile.profile_valid_name(self.host):  # as cli.make_ctx
            raise Fail(
                f"Not a valid hostname: {self.host}",
                hint=f"Set CLAUDE_SYNC_HOSTNAME to a name of {profile.NAME_RULE}, then re-run.",
            )
        # Bad values fail the real run, so they fail the preview too. The
        # copy keeps no backups; the real root is checked (read only) instead.
        self.backups = syncfiles.backups_from_env(env)
        self.lock_wait = lock_wait_from_env(env)
        self.root: Path | None = None
        self._saved_env: dict[str, str | None] = {}
        self._saved_tempdir = tempfile.tempdir
        self._pairs: list[tuple[str, str]] = []

    # environment

    def _set(self, key: str, value: str | None) -> None:
        if key not in self._saved_env:
            self._saved_env[key] = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def _restore(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._saved_env = {}
        tempfile.tempdir = self._saved_tempdir

    def __enter__(self) -> _Session:
        try:
            for key in _GIT_LOCATORS:
                self._set(key, None)
            self._set("GIT_OPTIONAL_LOCKS", "0")  # no index refresh in the real clone
            gitflow.require_git_version()
            self._read_real()
            raw = Path(tempfile.mkdtemp(prefix="claude-sync-preview-"))
            self.root = raw.resolve()  # git prints long paths (an 8.3 TEMP on Windows)
            self._raw_root = raw
            self.repo = self.root / "repo"
            self.home = self.root / "home"
            self.claude = self.home / ".claude"
            self.agents = self.home / ".agents"
            self.claude_json = self.claude.parent / ".claude.json"
            self._make_pairs()
            for d in (self.home, self.root / "tmp", self.root / "no-hooks", self.root / "template"):
                d.mkdir(parents=True)
            self._global_config()
            self._switch_env()
            self._build_repo()
            if self.remote:
                from claude_sync import cli

                self.env = dict(cli._remote_env(self.repo, self.env))
                self.host = self.env["CLAUDE_SYNC_HOSTNAME"]
            self._copy_homes()
            self.ctx = SyncCtx(
                repo=self.repo,
                claude_home=self.claude,
                agents_home=self.agents,
                hostname=self.host,
                lock_wait=self.lock_wait,
                backups=0,
            )
        except Fail as err:
            self.__exit__(None, None, None)
            raise self.mapped_fail(err) from None
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type=None, *exc: object) -> None:
        try:
            self._restore()
        finally:
            if self.root is not None:
                # A stop during the removal would leave copies of the config behind.
                with gitflow._signals_held() as caught:
                    _remove_tree(self.root)
                    self.root = None
                if exc_type is None:
                    gitflow._exit_if_caught(caught)

    # the real clone, read only

    def _real_git(self, *args: str):
        # An index read would run the clone's fsmonitor hook (or start its daemon).
        return gitflow._git(self.real_repo, "-c", "core.fsmonitor=false", *args)

    def _real_out(self, *args: str) -> str:
        result = self._real_git(*args)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _read_real(self) -> None:
        repo = self.real_repo
        paths = self._real_git(
            "rev-parse", "--path-format=absolute",
            "--git-path", "info/exclude", "--git-path", "FETCH_HEAD",
            "--git-path", "rebase-merge", "--git-path", "rebase-apply", "--git-path", "MERGE_HEAD",
        )  # fmt: skip
        if paths.returncode != 0:
            raise Fail(f"could not read the git repo at {repo}.", hint=paths.stderr.strip())
        exclude, fetch_head, rb_merge, rb_apply, merge_head = paths.stdout.splitlines()[:5]
        self.real_exclude = Path(exclude)
        self.real_busy = Path(rb_merge).is_dir() or Path(rb_apply).is_dir() or Path(merge_head).is_file()
        try:
            self.fetched_at: float | None = os.stat(fetch_head).st_mtime
        except OSError:
            self.fetched_at = None
        self.head_ref = self._real_out("symbolic-ref", "-q", "HEAD")
        self.head_sha = self._real_out("rev-parse", "-q", "--verify", "HEAD^{commit}")
        self.origin_head = self._real_out("symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        self.on_default = gitflow.on_default_branch(repo)
        self.has_origin = gitflow.has_origin(repo)
        self.upstream = self._real_git(
            "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
        ).returncode == 0
        listed = self._real_git("config", "--local", "-z", "--get-regexp", r"^(claude-sync|user)\.")
        self.config: list[tuple[str, str]] = []
        for record in listed.stdout.split("\0") if listed.returncode == 0 else []:
            if record:
                key, _, value = record.partition("\n")
                self.config.append((key, value))
        self.identity = {k: self._real_out("config", "--get", k) for k in ("user.name", "user.email")}
        self.git_paths = {
            k: self._real_out("config", "--type=path", "--get", k)
            for k in ("core.excludesFile", "core.attributesFile")
        }
        # What git probed on the clone's file system (TEMP may be another one).
        self.probed = {
            k: self._real_out("config", "--get", k)
            for k in ("core.filemode", "core.symlinks", "core.ignorecase", "core.precomposeunicode")
        }
        files = self._real_git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if files.returncode != 0:
            raise Fail(f"could not list the files of {repo}.", hint=files.stderr.strip())
        names = {n for n in files.stdout.split("\0") if n}
        for root in _REPO_ROOTS:
            top = repo / root
            if _is_link(top) or not top.is_dir():
                continue
            for dirpath, dirs, fnames in os.walk(top):
                base = Path(dirpath)
                for name in list(dirs):
                    if _is_link(base / name):
                        dirs.remove(name)
                        fnames.append(name)
                for name in fnames:
                    names.add((base / name).relative_to(repo).as_posix())
        self.worktree_files = sorted(names)
        forced = os.environ.get("GIT_CONFIG_GLOBAL")
        xdg = os.environ.get("XDG_CONFIG_HOME") or str(self.real_home / ".config")
        self.real_xdg = xdg
        if forced:
            self.global_files = [forced]
        else:
            self.global_files = [
                p for p in (str(Path(xdg) / "git" / "config"), str(self.real_home / ".gitconfig"))
                if os.path.isfile(p)
            ]

    # scratch

    def _make_pairs(self) -> None:
        assert self.root is not None
        pairs = [
            (self.repo, self.real_repo),
            (self.claude_json, self.real_claude_json),
            (self.claude, self.real_claude),
            (self.agents, self.real_agents),
            (self.home, Path("<preview home>")),
            (self.root, Path("<preview copy>")),
        ]
        out: list[tuple[str, str]] = []
        for scratch, real in pairs:
            forms = {str(scratch), scratch.as_posix()}
            try:
                rel = scratch.relative_to(self.root)
                for base in (self._raw_root, Path(os.path.realpath(self.root))):
                    forms.update({str(base / rel), (base / rel).as_posix()})
            except ValueError:
                pass
            for form in forms:
                out.append((form, str(real)))
        out.sort(key=lambda p: len(p[0]), reverse=True)
        self._pairs = out

    def map(self, text: str) -> str:
        """text with every scratch path replaced by the real one."""
        for scratch, real in self._pairs:
            text = text.replace(scratch, real)
        return text

    def mapped_fail(self, err: Fail) -> Fail:
        message, hint = self.map(err.message), self.map(err.hint)
        if isinstance(err, gitflow.CaptureRefused):
            return gitflow.CaptureRefused(message, hint, list(err.paths))
        return Fail(message, hint)

    def _global_config(self) -> None:
        assert self.root is not None
        self.gitconfig = self.root / "gitconfig"
        self.gitconfig.write_bytes(b"")
        for path in self.global_files:
            run(["git", "config", "--file", str(self.gitconfig), "--add", "include.path", path], check=True)

    def _switch_env(self) -> None:
        assert self.root is not None
        home = str(self.home)
        for key, value in (
            ("HOME", home),
            ("USERPROFILE", home),
            ("GH_CONFIG_DIR", str(self.root / "gh")),
            ("CLAUDE_SYNC_GH", str(self.root / "no-gh" / "gh")),
            ("GIT_CONFIG_GLOBAL", str(self.gitconfig)),
            ("XDG_CONFIG_HOME", self.real_xdg),
            ("CLAUDE_SYNC_REPO_DIR", str(self.repo)),
            ("CLAUDE_SYNC_CLAUDE_HOME", str(self.claude)),
            ("CLAUDE_SYNC_AGENTS_HOME", str(self.agents)),
        ):
            self._set(key, value)
        tempfile.tempdir = str(self.root / "tmp")

    def _sgit(self, *args: str, what: str = "") -> str:
        result = gitflow._git(self.repo, *args)
        if result.returncode != 0:
            raise Fail(
                what or f"could not copy {self.real_repo} for the preview (git {args[0]} failed).",
                hint=result.stderr.strip(),
            )
        return result.stdout

    def _build_repo(self) -> None:
        assert self.root is not None
        init = run(["git", "init", "-q", f"--template={self.root / 'template'}", str(self.repo)])
        if init.returncode != 0:
            raise Fail("could not create the preview copy (git init failed).", hint=init.stderr.strip())
        for key, value in (
            ("core.hooksPath", str(self.root / "no-hooks")),
            ("core.fsmonitor", "false"),
            ("core.autocrlf", "false"),
            ("gc.auto", "0"),
            ("maintenance.auto", "false"),
        ):
            self._sgit("config", key, value)
        for key, value in (*self.git_paths.items(), *self.probed.items()):
            if value:
                self._sgit("config", key, value)
        local = {k.lower() for k, _ in self.config}
        for key, value in self.config:
            self._sgit("config", "--add", key, value)
        for key, value in self.identity.items():
            if value and key not in local:
                self._sgit("config", key, value)
        self._sgit(
            "fetch", "-q", "--update-head-ok", "--update-shallow", "--no-recurse-submodules",
            str(self.real_repo), "+refs/*:refs/*",
        )  # fmt: skip
        if self.head_ref:
            self._sgit("symbolic-ref", "HEAD", self.head_ref)
        elif self.head_sha:
            self._sgit("update-ref", "--no-deref", "HEAD", self.head_sha)
        if self.origin_head:
            self._sgit("symbolic-ref", "refs/remotes/origin/HEAD", self.origin_head)
        else:
            gitflow._git(self.repo, "update-ref", "-d", "refs/remotes/origin/HEAD")
        info = self.repo / ".git" / "info"
        info.mkdir(parents=True, exist_ok=True)
        if self.real_exclude.is_file():
            shutil.copyfile(self.real_exclude, info / "exclude")
        top = self.repo.resolve()
        for rel in self.worktree_files:
            src, dst = self.real_repo / rel, self.repo / rel
            if not os.path.lexists(src):
                continue  # a pending deletion
            if not dst.parent.resolve().is_relative_to(top):
                continue  # never write through a link in the copy
            dst.parent.mkdir(parents=True, exist_ok=True)
            if _is_link(src):
                self._clone_link(src, dst, rel)
            elif src.is_file():
                shutil.copy2(src, dst)
        if self.head_sha:
            self._sgit("reset", "-q")

    def _store(self, name: str) -> Path:
        """A fresh path in the scratch, outside the repo and the homes."""
        assert self.root is not None
        self._stored = getattr(self, "_stored", 0) + 1
        return self.root / "linked" / str(self._stored) / name

    def _clone_link(self, src: Path, dst: Path, rel: str | None) -> None:
        """A link (symlink or junction) in the clone's tree, made so the
        sync code sees what it would see in the real clone, and so it never
        leads out of the scratch:
        - into the clone: points into the scratch repo (a relative link
          that still fits stays as it was);
        - to a file outside: a link to a scratch copy of that file (apply
          copies its bytes, capture replaces the link);
        - to a folder outside: a link to an empty scratch folder (apply
          skips a folder link and keeps the live entry), or to a scratch
          copy of the folder where apply follows it (`rel` a synced root);
        - to nothing: a link to nothing in the scratch.
        Link targets change, so git in the copy may see a tracked link
        leading outside the clone as modified."""
        raw = skilllinks.read_link(src)
        if raw is None:
            return
        final = os.path.realpath(src)
        top = os.path.realpath(self.real_repo)
        norm = os.path.normcase
        keep_raw = False
        if norm(final) == norm(top) or norm(final).startswith(norm(top) + os.sep):
            new = self.repo / os.path.relpath(final, top)
            if not raw.is_absolute():
                fits = os.path.normpath(dst.parent / raw)
                keep_raw = norm(fits) == norm(os.path.normpath(new))
            folder = os.path.isdir(final)
        elif os.path.isfile(final):
            new = self._store(src.name)
            new.parent.mkdir(parents=True)
            shutil.copy2(final, new)
            folder = False
        elif os.path.isdir(final):
            new = self._store(src.name)
            if _followed(rel):
                self._copy_outside(Path(final), new)
            else:
                new.mkdir(parents=True)
            folder = True
        else:
            new = self._store(src.name)
            new.parent.mkdir(parents=True)
            folder = src.is_junction() or src.is_dir()
        if _WINDOWS:
            if folder:
                self._junction(new, dst)
                return
            try:
                os.symlink(raw if keep_raw else new, dst)
            except OSError:
                if new.is_file():
                    shutil.copy2(new, dst)
            return
        os.symlink(raw if keep_raw else new, dst, target_is_directory=folder)

    def _junction(self, target: Path, link: Path) -> None:
        """A junction at link to target. CreateJunction needs the target
        to exist (else WinError 3, with no path named): when it is missing
        and inside the scratch, make the missing folders, link, then remove
        exactly those again (an empty synced folder left behind would make
        apply delete live entries). A target outside the scratch is never
        created."""
        assert self.root is not None
        made: list[Path] = []
        if Path(os.path.abspath(target)).is_relative_to(self.root):
            for d in (target, *target.parents):
                if os.path.lexists(d):
                    break
                made.append(d)
        for d in reversed(made):
            d.mkdir()
        try:
            skilllinks.make_link(target, link)
        finally:
            for d in made:
                d.rmdir()

    def _copy_outside(self, src: Path, dst: Path) -> None:
        """A folder outside the clone that apply follows, copied into the
        scratch; links in it go through _clone_link (never a synced root)."""
        dst.mkdir(parents=True, exist_ok=True)
        with os.scandir(src) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            s, d = Path(entry.path), dst / entry.name
            if entry.is_symlink() or entry.is_junction():
                self._clone_link(s, d, None)
            elif entry.is_dir(follow_symlinks=False):
                self._copy_outside(s, d)
            elif entry.is_file(follow_symlinks=False):
                shutil.copy2(s, d)

    def _to_scratch(self, target: Path) -> Path | None:
        """target moved into the scratch homes when it lies in a real one."""
        text = os.path.normcase(os.path.normpath(str(target)))
        for real, scratch in ((self.real_claude, self.claude), (self.real_agents, self.agents)):
            for base in {str(real), os.path.realpath(real)}:
                b = os.path.normcase(os.path.normpath(base))
                if text == b:
                    return scratch
                if text.startswith(b + os.sep):
                    return scratch / os.path.normpath(str(target))[len(b) + 1:]
        return None

    def _relink(self, src: Path, dst: Path) -> None:
        raw = skilllinks.read_link(src)
        if raw is None:
            return
        target = raw if raw.is_absolute() else Path(os.path.normpath(src.parent / raw))
        new = self._to_scratch(target) or target
        folder = src.is_junction() or target.is_dir()
        if _WINDOWS:
            if folder:
                assert self.root is not None
                if not os.path.isdir(new) and not Path(os.path.abspath(new)).is_relative_to(self.root):
                    # A junction to a real path that is gone: CreateJunction
                    # needs its target, and a real path is never created. Link
                    # to a scratch stand-in (also gone afterwards) and show
                    # the real target in its place.
                    stand_in = self._store(src.name)
                    self._junction(stand_in, dst)
                    for form in {str(stand_in), stand_in.as_posix()}:
                        self._pairs.append((form, str(new)))
                    self._pairs.sort(key=lambda p: len(p[0]), reverse=True)
                    return
                self._junction(new, dst)
                return
            try:
                os.symlink(new, dst)
            except OSError:
                if target.is_file():
                    shutil.copy2(target, dst)
            return
        if not raw.is_absolute() and os.path.normpath(dst.parent / raw) == os.path.normpath(new):
            os.symlink(raw, dst)  # a relative link that still fits stays as it was
        else:
            os.symlink(new, dst)

    def _copy_tree(self, src: Path, dst: Path) -> None:
        dst.mkdir(parents=True, exist_ok=True)
        with os.scandir(src) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            s, d = Path(entry.path), dst / entry.name
            if entry.is_symlink() or entry.is_junction():
                self._links.append((s, d))  # made once every folder is copied
            elif entry.is_dir(follow_symlinks=False):
                self._copy_tree(s, d)
            elif entry.is_file(follow_symlinks=False):
                shutil.copy2(s, d)

    def _copy_root(self, src: Path, dst: Path) -> None:
        if src.is_dir():  # a linked root is followed, as a real apply follows it
            self._copy_tree(src, dst)

    def _copy_homes(self) -> None:
        # Links are made last, so one into the other home (a skill
        # junction into the agents home) finds its target copied.
        self._links: list[tuple[Path, Path]] = []
        self.claude.mkdir(parents=True, exist_ok=True)
        self.agents.mkdir(parents=True, exist_ok=True)
        real = self.real_claude
        if real.is_dir():
            for name in _HOME_FILES:
                # A link stays a link: a real apply replaces it with a file.
                if _is_link(real / name):
                    self._links.append((real / name, self.claude / name))
                elif (real / name).is_file():
                    shutil.copy2(real / name, self.claude / name)
            for name in _HOME_DIRS:
                self._copy_root(real / name, self.claude / name)
            projects = real / "projects"
            if projects.is_dir():
                for proj in sorted(projects.iterdir()):
                    self._copy_root(proj / "memory", self.claude / "projects" / proj.name / "memory")
            for entry in sorted(real.iterdir()):
                if not entry.name.startswith(_STAMP_PREFIX):
                    continue
                if entry.is_dir():
                    shutil.copytree(entry, self.claude / entry.name, symlinks=True)
                elif entry.is_file():
                    shutil.copy2(entry, self.claude / entry.name)
        self._copy_root(self.real_agents / "skills", self.agents / "skills")
        for src, dst in self._links:
            self._relink(src, dst)
        if self.real_claude_json.is_file() and self._mcp_may_be_on():
            shutil.copy2(self.real_claude_json, self.claude_json)

    def _mcp_may_be_on(self) -> bool:
        """Everything but an explicit MCP_SYNC=off in this machine's conf
        (the default is on): only then is ~/.claude.json copied. The conf
        is read from the working tree, origin's default branch and the sync
        branches; any of them without an off line (or without a conf)
        counts as on."""
        rel = f"machines/{self.host}.conf"
        texts = []
        conf = self.repo / rel
        if conf.is_file():
            texts.append(conf.read_bytes())
        default = gitflow.default_branch(self.repo)
        sb = gitflow.sync_branch(self.host)
        for ref in (f"refs/remotes/origin/{default}", f"refs/heads/{sb}", f"refs/remotes/origin/{sb}"):
            if ref.endswith("/"):
                continue
            shown = run(["git", "-C", str(self.repo), "show", f"{ref}:{rel}"])
            if shown.returncode == 0:
                texts.append(shown.stdout.encode())
        if not texts:
            return True
        for data in texts:
            value = ""
            for line in data.split(b"\n"):
                if line.startswith(b"MCP_SYNC="):
                    value = line[len(b"MCP_SYNC="):].strip().decode("utf-8", "replace")
                    break
            if value != machineconf.MCP_SYNC_OFF:
                return True
        return False

    # snapshots

    def snapshot(self) -> tuple[dict[str, Entry], set[str]]:
        """The synced kinds of the scratch homes: real label -> Entry, and
        the labels whose content is shown only on request."""
        found: dict[str, Entry] = {}
        sensitive: set[str] = set()

        def entry(path: Path) -> Entry | None:
            if _is_link(path):
                raw = skilllinks.read_link(path)
                return Entry("link", target=self.map(str(raw)) if raw is not None else "?")
            if path.is_file():
                mode = os.lstat(path).st_mode
                exec_bit = os.name == "posix" and bool(stat.S_IMODE(mode) & 0o111)
                return Entry("file", path.read_bytes(), exec_bit)
            return None

        def walk(root: Path, label: Path, secret: bool = False) -> None:
            if _is_link(root):
                e = entry(root)
                if e is not None:
                    found[str(label)] = e
                return
            if not root.is_dir():
                return
            with os.scandir(root) as it:
                entries = sorted(it, key=lambda e: e.name)
            for item in entries:
                if item.name.endswith(syncfiles.TMP_SUFFIX):
                    continue
                p, lab = Path(item.path), label / item.name
                if item.is_dir(follow_symlinks=False) and not item.is_junction() and not item.is_symlink():
                    walk(p, lab, secret)
                    continue
                e = entry(p)
                if e is not None:
                    found[str(lab)] = e
                    if secret:
                        sensitive.add(str(lab))

        for name in _HOME_FILES:
            e = entry(self.claude / name)
            if e is not None:
                found[str(self.real_claude / name)] = e
        sensitive.add(str(self.real_claude / "settings.json"))
        for name in _HOME_DIRS:
            walk(self.claude / name, self.real_claude / name)
        walk(self.agents / "skills", self.real_agents / "skills")
        projects = self.claude / "projects"
        if projects.is_dir():
            for proj in sorted(projects.iterdir()):
                walk(proj / "memory", self.real_claude / "projects" / proj.name / "memory", True)
        return found, sensitive

    def mcp_servers(self) -> dict:
        """The mcpServers object of the scratch ~/.claude.json, else {}."""
        try:
            data = json.loads(self.claude_json.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            return {}
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        return servers if isinstance(servers, dict) else {}


def _remove_tree(path: Path) -> None:
    """Removes the scratch folder: links and junctions first (never
    followed), read-only files (git objects on Windows) unlocked."""
    for _attempt in range(3):
        try:
            for dirpath, dirs, files in os.walk(path):
                for name in dirs + files:
                    p = Path(dirpath) / name
                    if _is_link(p):
                        if p.is_junction():
                            os.rmdir(p)
                        else:
                            os.unlink(p)
            shutil.rmtree(path, onexc=syncfiles._rmtree_onexc)
            return
        except FileNotFoundError:
            if not os.path.lexists(path):
                return
        except OSError:
            time.sleep(0.2)
    if os.path.lexists(path):
        print(
            f"claude-sync: could not remove the preview copy at {path}. Delete it by hand"
            " (it may hold copies of your config).",
            file=sys.stderr,
        )


# ── running the real code on the copy ────────────────────────────────────


def _no_origin(repo: Path) -> Fail:
    """begin_sync's own message."""
    return Fail(
        f"the clone at {repo} has no 'origin' remote, so there is nowhere to push.",
        hint=f"  Add it (git -C {repo} remote add origin <url>) and re-run.",
    )


def _offline_begin(s: _Session, ctx: SyncCtx) -> None:
    """gitflow.begin_sync without the lock and the fetch."""
    sb, real = gitflow.sync_branch(ctx.hostname), s.real_repo
    if s.real_busy:
        raise Fail(
            f"{real} is in the middle of a rebase or merge.",
            hint="  Run 'claude-sync.sh doctor remediate', or finish/abort it by hand"
            f" (git -C {real} status), then re-run.",
        )
    ctx.default = gitflow.default_branch(ctx.repo)
    if not ctx.default:
        raise Fail(
            "can't tell origin's default branch (is the remote repository empty?).",
            hint=f"  The clone has no refs/remotes/origin/HEAD. A real sync asks origin for it"
            " (git remote set-head origin --auto); a preview does not reach the network.\n"
            f"  Run 'git -C {real} remote set-head origin --auto' or a real sync, then re-run.",
        )
    if not gitflow._ok(ctx, "show-ref", "-q", "--verify", f"refs/remotes/origin/{ctx.default}"):
        raise Fail(
            f"origin/{ctx.default} does not exist in the last fetch.",
            hint=f"  Run 'git -C {real} fetch origin' or a real sync, then re-run.",
        )
    if not gitflow._ok(ctx, "check-ref-format", "--branch", sb) or sb == ctx.default:
        raise Fail(
            f"'{sb}' can't be used as this machine's sync branch name.",
            hint=f"  Set CLAUDE_SYNC_HOSTNAME to a name of {profile.NAME_RULE} and re-run.",
        )
    gitflow.migrate_legacy_default(ctx)
    gitflow.adopt_remote_sync_branch(ctx)
    if not ctx.sync_start:
        ctx.sync_start = gitflow.effective_commit(ctx)


def _name_status(ctx: SyncCtx, a: str, b: str) -> list[tuple[str, str]]:
    if not a or not b or a == b:
        return []
    out = gitflow._out(ctx, "diff-tree", "-r", "--no-renames", "--name-status", "-z", a, b)
    parts = [p for p in out.split("\0") if p]
    return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def _fetch_note(s: _Session) -> str:
    if s.fetched_at is None:
        return (
            "There is no record of a fetch (no FETCH_HEAD: never fetched since it was cloned),"
            " so it used the origin/* refs from the clone."
        )
    at = datetime.fromtimestamp(s.fetched_at, UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"It used the origin/* refs as last fetched {_age(time.time() - s.fetched_at)} ({at})."


def plan(cmd: str, repo: Path, env: Mapping[str, str]) -> Plan:
    """Runs `cmd` ("sync", "pull", or "apply": an apply of the checkout as it
    is) on a scratch copy and returns what it changed. A Fail from the sync
    code is kept in Plan.failure (paths mapped back); a signal's SystemExit
    or Ctrl-C ends the preview after the copy is removed."""
    repo = Path(repo)
    remote = is_remote(env)
    if remote:
        from claude_sync import cli

        env = {**env, "CLAUDE_SYNC_HOSTNAME": env.get("CLAUDE_SYNC_HOSTNAME") or cli.REMOTE_HOSTNAME}
    p = Plan(command="remote" if remote else cmd)
    integrate = False
    if not remote and cmd == "sync":
        # Decided on the real clone, as cli._main does.
        if not gitflow.on_default_branch(repo):
            p.skipped = True
            return p
        if not gitflow.has_origin(repo):
            p.failure = _no_origin(repo)
            return p
        integrate = True
    with _Session(repo, env, remote=remote) as s:
        ctx = s.ctx
        p.host = ctx.hostname
        p.claude_json = str(s.real_claude_json)
        p.notes.append(_fetch_note(s))
        if remote:
            p.notes.append(
                f"Cloud session: this previews 'remote' as machine '{ctx.hostname}' (no fetch, no capture);"
                f" machines/{ctx.hostname}.conf, if missing, is written to the preview copy only."
            )
        elif cmd == "pull":
            integrate = s.on_default and s.has_origin
            if not integrate:
                if s.upstream:
                    p.notes.append(
                        "This clone is not on its default branch or has no origin: a real pull would fetch"
                        " and rebase onto the upstream first. The preview did neither and applies the"
                        " checkout as it is."
                    )
                else:
                    p.notes.append(
                        "This clone is not on its default branch or has no origin, and has no upstream:"
                        " a real pull applies the checkout as it is, and so does the preview."
                    )
        if integrate:
            p.notes.append(
                "PR state is unknown offline: a real run asks GitHub, which can decide whether a clone"
                f" without a local {gitflow.sync_branch(ctx.hostname)} picks up origin's copy of it."
            )
        p.before, p.sensitive = s.snapshot()
        p.mcp_before = s.mcp_servers()
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                _run_flow(s, ctx, p, cmd if not remote else "apply", integrate)
        except Fail as failure:
            p.failure = s.mapped_fail(failure)
        finally:
            p.stdout = s.map(out.getvalue())
            p.stderr = s.map(err.getvalue())
        p.default = ctx.default
        if integrate and cmd == "sync" and p.failure is None:
            try:
                p.withdraw = pr.withdraw_tip(ctx)
            except Fail:
                pass  # a real run would fail there too; the preview shows no deletion
        if gitflow.has_sync_branch(ctx):
            p.sync_tree = gitflow.tree_of(ctx, f"refs/heads/{gitflow.sync_branch(ctx.hostname)}")
            # As pr.do_push decides: a missing origin copy counts as different.
            sb = gitflow.sync_branch(ctx.hostname)
            remote = gitflow._git(ctx, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
            remote_tip = remote.stdout.strip() if remote.returncode == 0 else ""
            p.sync_pushed = gitflow._out(ctx, "rev-parse", f"refs/heads/{sb}") == remote_tip
            if ctx.default:
                p.pending = _name_status(
                    ctx, f"refs/remotes/origin/{ctx.default}", f"refs/heads/{gitflow.sync_branch(ctx.hostname)}"
                )
        p.after, sensitive = s.snapshot()
        p.sensitive |= sensitive
        p.mcp_after = s.mcp_servers()
        try:
            if gitflow.plugins_auto_enabled(ctx):
                p.notes.append("PLUGINS=full: plugin installs are not previewed.")
        except Fail:
            pass
    before, after = p.before, p.after
    p.added = sorted(set(after) - set(before))
    p.deleted = sorted(set(before) - set(after))
    p.changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    for name in sorted(set(p.mcp_before) | set(p.mcp_after), key=str):
        if name not in p.mcp_before:
            p.mcp[name] = "added"
        elif name not in p.mcp_after:
            p.mcp[name] = "removed"
        elif p.mcp_before[name] != p.mcp_after[name]:
            p.mcp[name] = "changed"
    return p


def _run_flow(s: _Session, ctx: SyncCtx, p: Plan, cmd: str, integrate: bool) -> None:
    if cmd == "sync":
        _offline_begin(s, ctx)
        start = gitflow.effective_commit(ctx)
        try:
            gitflow.do_capture_and_commit(ctx)
        except gitflow.CaptureRefused as held:
            p.captured = _name_status(ctx, start, gitflow.effective_commit(ctx))
            p.held_back = list(held.paths)
            raise
        p.captured = _name_status(ctx, start, gitflow.effective_commit(ctx))
        gitflow.do_integrate(ctx)
    elif cmd == "pull" and integrate:
        _offline_begin(s, ctx)
        gitflow.do_integrate(ctx)
    if s.backups > 0:
        # Where the real apply's Backup.check runs: the real root, read only.
        syncfiles._check_backup_root(s.real_claude / syncfiles.BACKUP_DIR)
    gitflow.do_apply(ctx)


# ── sync|pull --dry-run ──────────────────────────────────────────────────


def _print_chatter(p: Plan) -> None:
    text = (p.stdout + p.stderr).strip("\n")
    if not text:
        return
    print("What the sync code said (paths are where a real run would write):", file=sys.stderr)
    for line in text.split("\n"):
        print(clean_line(f"  | {line}"), file=sys.stderr)


def format_plan(p: Plan) -> list[str]:
    sb = gitflow.sync_branch(p.host) if p.host else "sync/<hostname>"
    shown = "pull" if p.command == "apply" else p.command
    lines = [
        f"claude-sync: dry run of '{shown}' for {p.host}. Nothing was changed: no fetch, lock, push or PR"
        " happened, and the live config, the clone and origin are as they were."
    ]
    lines += [f"  {n}" for n in p.notes if not n.startswith("PLUGINS=")]
    if p.command == "sync":
        lines.append(f"Would capture onto {sb} (repo paths):")
        if p.captured:
            for status, path in p.captured:
                lines.append(f"  {'drop' if status == 'D' else 'capture':<7} {path}")
        else:
            lines.append("  (nothing to capture)")
        if p.held_back:
            lines.append("Held back by the secret scan (stays live-only; the run stops here):")
            lines += [f"  {'held':<7} {path}" for path in p.held_back]
    if p.failure is None and p.command in ("sync", "pull") and p.default:
        if p.pending:
            lines.append(f"{sb} would then differ from origin/{p.default} in:")
            lines += [f"  {status} {path}" for status, path in p.pending]
        else:
            lines.append(f"{sb} would then hold nothing that origin/{p.default} lacks.")
    if p.failure is None or p.added or p.changed or p.deleted or p.mcp:
        lines.append("Live config changes a real run would make:")
        for verb, paths in (("add", p.added), ("change", p.changed), ("delete", p.deleted)):
            lines += [f"  {verb:<7} {path}" for path in paths]
        for name, change in p.mcp.items():
            lines.append(f"  mcp     {name} ({change}) in {p.claude_json}")
        if not (p.added or p.changed or p.deleted or p.mcp):
            lines.append("  (no live file would change)")
    if p.failure is None and p.command == "sync":
        if p.sync_tree is not None and p.sync_pushed:
            lines.append(f"A real sync would push nothing new ({sb} is as last pushed); it checks the PR only if none is recorded for this tip.")
        elif p.sync_tree is not None:
            lines.append(f"A real sync would then push {sb} and open or update its PR.")
        elif p.withdraw:
            lines.append(
                f"A real sync would delete origin's {sb} (tip {p.withdraw}), which closes its PR:"
                " nothing is pending any more."
            )
        else:
            lines.append("A real sync would push nothing.")
    lines += [n for n in p.notes if n.startswith("PLUGINS=")]
    return lines


def dry_run(cmd: str, repo: Path, env: Mapping[str, str]) -> int:
    """`sync --dry-run` / `pull --dry-run`. A Fail (CaptureRefused too) is
    raised after the plan so far is printed, so it exits 1 as usual."""
    p = plan(cmd, repo, env)
    if p.skipped:
        from claude_sync import cli

        print(cli._skip_message(Path(repo)), file=sys.stderr)
        return 0
    if p.failure is not None and not p.host:
        raise p.failure  # before the copy was made (no origin)
    _print_chatter(p)
    for line in format_plan(p):
        print(clean_line(line))
    if p.failure is not None:
        raise p.failure
    return 0


# ── diff ─────────────────────────────────────────────────────────────────


def diff_options(args: list[str]) -> dict[str, bool]:
    """`diff [--exit-code] [--show-content]`, each at most once."""
    allowed = ("--exit-code", "--show-content")
    if any(a not in allowed for a in args) or len(set(args)) != len(args):
        raise UsageError()
    return {"exit_code": "--exit-code" in args, "show_content": "--show-content" in args}


def _text(data: bytes) -> list[str] | None:
    """Lines with line endings normalised, or None for a binary file."""
    if b"\0" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.replace("\r\n", "\n").splitlines()


def _file_lines(label: str, old: Entry | None, new: Entry | None, show: bool) -> list[str]:
    """The diff of one live file (either side may be missing or a link)."""
    a = old.data if old is not None and old.kind == "file" else None
    b = new.data if new is not None and new.kind == "file" else None
    if a is not None and b is not None and a == b:
        if old.exec_bit != new.exec_bit:  # type: ignore[union-attr]
            return [f"{label}: only the exec bit would change"]
        return []
    lines: list[str] = []
    if old is not None and old.kind == "link":
        fate = "replace" if new else "remove"
        lines.append(f"{label}: a link (to {old.target}) that apply would {fate}")
    if new is not None and new.kind == "link":
        lines.append(f"{label}: apply would make it a link to {new.target}")
    if a is None and b is None:
        return lines
    ta, tb = (_text(a) if a is not None else []), (_text(b) if b is not None else [])
    verb = "added" if a is None else "deleted" if b is None else "changed"
    if ta is None or tb is None:
        return lines + [f"Binary files differ: {label} would be {verb}"]
    if a is not None and b is not None and ta == tb:
        return lines + [
            f"{label}: only line endings differ (CRLF against LF, or the final newline);"
            " apply would write the repo's bytes"
        ]
    if not show:
        return lines + [f"{label}: would be {verb} (content hidden; --show-content shows it)"]
    ta, tb = _hide_key_blocks(ta), _hide_key_blocks(tb)
    if a is not None and b is not None and ta == tb:
        return lines + [f"{label}: differs only in lines hidden as secrets (a private key block)"]
    old_name = f"{label} (live)" if a is not None else "/dev/null"
    new_name = f"{label} (after apply)" if b is not None else "/dev/null"
    return lines + list(difflib.unified_diff(ta, tb, old_name, new_name, lineterm=""))


def diff_lines(p: Plan, show_content: bool) -> list[str]:
    lines: list[str] = []
    for label in sorted(set(p.before) | set(p.after)):
        old, new = p.before.get(label), p.after.get(label)
        if old == new:
            continue
        if old is not None and new is not None and old.kind == new.kind == "link":
            lines.append(f"{label}: link to {old.target} would point to {new.target}")
            continue
        if old is None and new is not None and new.kind == "link":
            lines.append(f"{label}: link to {new.target} would be added")
            continue
        if new is None and old is not None and old.kind == "link":
            lines.append(f"{label}: link to {old.target} would be removed")
            continue
        show = show_content or label not in p.sensitive
        lines += _file_lines(label, old, new, show)
    for name, change in p.mcp.items():
        where = f"MCP server '{name}' in {p.claude_json}"
        if not show_content:
            lines.append(f"{where}: would be {change} (content hidden; --show-content shows it)")
            continue
        old = json.dumps(p.mcp_before[name], indent=2, sort_keys=True).split("\n") if name in p.mcp_before else []
        new = json.dumps(p.mcp_after[name], indent=2, sort_keys=True).split("\n") if name in p.mcp_after else []
        lines += list(
            difflib.unified_diff(
                old, new,
                f"{where} (live)" if old else "/dev/null",
                f"{where} (after apply)" if new else "/dev/null",
                lineterm="",
            )
        )  # fmt: skip
    return lines


def diff(repo: Path, env: Mapping[str, str], *, exit_code: bool = False, show_content: bool = False) -> int:
    """`diff`: live config against what an apply of the clone, as it is,
    would leave (override and profile applied, memory per tier). Exits 0,
    or with --exit-code 1 when they differ. A Fail exits 1 as usual."""
    p = plan("apply", repo, env)
    if p.failure is not None:
        raise p.failure
    lines = diff_lines(p, show_content)
    for line in lines:
        print(clean_line(line))
    if not lines:
        print("claude-sync: no differences: an apply of the clone would leave the live config as it is.")
    return 1 if exit_code and lines else 0


# ── status ───────────────────────────────────────────────────────────────


def _pr_line(repo: Path, host: str) -> tuple[str, str]:
    """(sync branch line, PR line) from local records only."""
    sb = gitflow.sync_branch(host)

    def get(*args: str) -> str:
        result = gitflow._git(repo, *args)
        return result.stdout.strip() if result.returncode == 0 else ""

    tip = get("rev-parse", "-q", "--verify", f"refs/heads/{sb}")
    if not tip:
        on_origin = get("rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
        pr_text = "no PR pending from here"
        if on_origin:
            pr_text += f" (origin still has {sb} as last fetched; a sync asks GitHub whether its PR is open)"
        return f"{sb}: none (nothing pending)", pr_text
    pushed, verified = get("config", "--get", "claude-sync.lastPushed"), get("config", "--get", "claude-sync.prVerified")
    if tip == verified:
        pr_text = "open when this tip was pushed (as recorded then; not checked now)"
    elif tip == pushed:
        pr_text = "pushed, but no open PR was recorded for this tip"
    else:
        pr_text = "not pushed yet: the next sync pushes it and opens or updates the PR"
    return f"{sb} at {tip[:12]}", pr_text


def status(repo: Path, env: Mapping[str, str]) -> int:
    """`status`: one screen from local records plus a dry run's counts.
    Always exits 0; a problem is printed instead."""
    repo = Path(repo)
    print("claude-sync status (local records only: nothing was fetched or changed)")
    try:
        if not (repo / ".git").exists():
            print(f"  problem:  no git repo at {repo}. Run install.sh first.")
            return 0
        remote = is_remote(env)
        host = env.get("CLAUDE_SYNC_HOSTNAME") or socket.gethostname()
        print(f"  machine:  {host}{' (cloud session)' if remote else ''}")
        conf = machineconf.machine_conf_path(repo, host)
        try:
            tier = machineconf.read_machine_tier(repo, host)
            if remote and not conf.is_file():
                tier = f"{machineconf.TIER_BASIC} (a cloud session's default)"
            print(f"  tier:     {tier}")
        except Fail as err:
            print(f"  tier:     unknown ({err.message})")
        try:
            print(f"  profile:  {profile.profile_resolve_name(repo, host)}")
        except Fail as err:
            print(f"  profile:  unknown ({err.message})")
        head = gitflow._git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "?"
        default = gitflow.default_branch(repo) or "unknown"
        print(f"  branch:   {head} (default branch: {default})")
        branch_line, pr_text = _pr_line(repo, host)
        print(f"  pending:  {branch_line}")
        print(f"  PR:       {pr_text}")
        cmd = "sync"
        p = plan("sync", repo, env)
        if p.skipped:
            print("  sync:     skipped on this branch (the clone is not on its default branch)")
            cmd = "pull"
            p = plan("pull", repo, env)
        elif p.failure is not None and not p.host:
            cmd = "pull"
            print(f"  sync:     would fail: {p.failure.message}")
            p = plan("pull", repo, env)
        shown = "remote" if p.command == "remote" else cmd
        if p.failure is not None:
            print(f"  preview of '{shown}' failed: {clean_line(p.failure.message)}")
            for line in p.failure.hint.split("\n") if p.failure.hint else []:
                print(clean_line(f"    {line}"))
        captured, added, changed, deleted = p.counts()
        what = f"{captured} to capture, " if p.command == "sync" else ""
        # 'remote' takes no --dry-run; in a cloud session 'sync --dry-run' previews it.
        listed = "sync" if shown == "remote" else shown
        print(
            f"  preview of '{shown}': {what}{added} to add, {changed} to change, {deleted} to delete"
            f" in the live config ('{listed} --dry-run' lists them)"
        )
        if p.withdraw:
            print(
                f"  next:     the next sync deletes origin's {gitflow.sync_branch(p.host)} (tip {p.withdraw[:12]}),"
                " which closes its PR (nothing is pending any more)"
            )
        for note in p.notes:
            print(clean_line(f"  {note}"))
    except Exception as err:  # noqa: BLE001 - status always exits 0
        message = err.message if isinstance(err, Fail) else f"{type(err).__name__}: {err}"
        print(clean_line(f"  problem:  {message}"))
    return 0
