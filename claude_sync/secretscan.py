# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Scan files for high-confidence secret patterns and oversized files.

A net, not a guarantee: only well-known token shapes and long literal
values under a secret-sounding key are caught. Results carry the file,
line number and rule name only; the matched value is never stored.

Walks never follow symlinks; symlinks and non-regular files are skipped
without being opened. Stdlib only, so it runs the same on Windows.
"""

from __future__ import annotations

import io
import math
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import IO

from claude_sync.util import printable, redact

MIB = 1024 * 1024
DEFAULT_WARN_BYTES = 1 * MIB
DEFAULT_MAX_BYTES = 10 * MIB
WARN_ENV = "CLAUDE_SYNC_WARN_FILE_MB"
MAX_ENV = "CLAUDE_SYNC_MAX_FILE_MB"

# Long lines are scanned in windows of WINDOW_CHARS new characters, each
# with the previous OVERLAP_CHARS in front, so a match up to that long
# that straddles a boundary is still found. Memory and time per window
# stay bounded however long the line is.
WINDOW_CHARS = 10_000
OVERLAP_CHARS = 4_096
BINARY_SNIFF_BYTES = 8192

# Rule names, in report order.
RULES = (
    "github-token",
    "openai-style-key",
    "aws-access-key",
    "private-key-block",
    "bearer-header",
    "slack-token",
    "jwt",
    "password-assignment",
)

# Every quantifier is bounded or anchored by a lookbehind, so no pattern
# can backtrack badly on a full window. Lookbehinds are one character.
_TOKEN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "github-token",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{22,255})"
        ),
    ),
    (
        "openai-style-key",
        re.compile(r"(?<![A-Za-z0-9_\-])sk-(?:ant-)?[A-Za-z0-9_\-]{20,255}"),
    ),
    (
        "aws-access-key",
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
    ),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")),
    (
        "bearer-header",
        re.compile(
            r"(?i)(?<![A-Za-z0-9_\-])authorization[\"']?[ \t]{0,5}[:=][ \t]{0,5}[\"']?"
            r"bearer[ \t]{1,5}([A-Za-z0-9._~+/\-]{20,2048}=*)"
        ),
    ),
    ("slack-token", re.compile(r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9\-]{10,255}")),
    (
        "jwt",
        re.compile(
            r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{8,2048}\.eyJ[A-Za-z0-9_\-]{8,4096}"
            r"\.[A-Za-z0-9_\-]{10,2048}"
        ),
    ),
)

# key = value / key: value. The key starts where an identifier starts (the
# lookbehind), so a long run of word characters is tried once, not per char.
_ASSIGN = re.compile(
    r"(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{1,64})[\"']?[ \t]{0,5}[:=][ \t]{0,5}[\"']?"
    r"([^\s\"'`,;()\[\]{}<>]{16,1024})"
)
_SECRET_WORDS = frozenset({"password", "passwd", "secret", "token", "apikey"})
# A word, or two adjacent words joined, ending in one of these also counts
# (accesstoken, oauthkey, auth_key, signingKey).
_SECRET_ENDINGS = (
    "accesstoken",
    "authtoken",
    "authkey",
    "secretkey",
    "signingkey",
    "clientsecret",
)
_PLACEHOLDER_WORDS = (
    "example",
    "changeme",
    "your-",
    "your_",
    "placeholder",
    "redacted",
    "xxxx",
    "dummy",
)
_URL = re.compile(r"(?i)^[a-z][a-z0-9+.\-]{0,20}://")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_IDENT = re.compile(r"^[A-Za-z0-9]+(?:[._\-][A-Za-z0-9]+){1,40}$")


@dataclass(frozen=True)
class Hit:
    """One finding: 1-based line number and rule name. Never the value."""

    line: int
    rule: str


def _key_words(key: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    return [w.casefold() for w in re.split(r"[^A-Za-z0-9]+", spaced) if w]


def _secret_key(key: str) -> bool:
    words = _key_words(key)
    if _SECRET_WORDS.intersection(words):
        return True
    if any(w.endswith(_SECRET_ENDINGS) for w in words):
        return True
    return any(
        (a == "api" and b == "key") or (a + b).endswith(_SECRET_ENDINGS)
        for a, b in pairwise(words)
    )


def is_placeholder(value: str) -> bool:
    """Template references, docs placeholders and filler, not real secrets."""
    v = value.strip()
    if not v or len(set(v)) == 1:
        return True
    if v[0] in "$%<" or "${" in v or "{{" in v or ">" in v:
        return True
    low = v.casefold()
    return any(word in low for word in _PLACEHOLDER_WORDS)


def _body_placeholder(value: str) -> bool:
    """Placeholder check on a prefixed token, ignoring the fixed prefix."""
    body = value.split("_", 1)[-1] if "_" in value[:12] else value.split("-", 1)[-1]
    return is_placeholder(value) or len(set(body)) == 1


def _mixed(value: str) -> bool:
    return any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def _assignment_value_ok(value: str) -> bool:
    """Whether a value under a secret-sounding key looks like a real literal."""
    if is_placeholder(value) or not _mixed(value):
        return False
    if value[0] in "/~." or _DRIVE.match(value) or "\\" in value:
        return False
    if _URL.match(value):
        # A URL only counts when it carries user:secret@.
        return "@" in value.split("://", 1)[1].split("/", 1)[0]
    return not _IDENT.match(value)


class _LineScan:
    """Rules found so far on one line, across all its windows."""

    def __init__(self) -> None:
        self.tokens: set[str] = set()
        self.generic = False

    def window(self, buf: str, start: int, final: bool) -> None:
        """Scan `buf` from `start`. Characters before `start` are context
        for the lookbehinds only. In a window that is not the line's last,
        a match touching the end may be cut short (or its lookahead and
        '(' check may be wrong), so it is left for the next window."""
        end = len(buf)
        for rule, pattern in _TOKEN_RULES:
            if rule in self.tokens:
                continue
            for m in pattern.finditer(buf, start):
                if not final and m.end() >= end:
                    break
                value = m.group(m.lastindex or 0)
                if rule != "private-key-block":
                    if _body_placeholder(value):
                        continue
                    if rule in ("openai-style-key", "slack-token") and not _mixed(value[4:]):
                        continue
                self.tokens.add(rule)
                break
        # The generic rule only matters while no specific rule has fired.
        if self.tokens or self.generic:
            return
        for m in _ASSIGN.finditer(buf, start):
            if not final and m.end() >= end:
                break
            key, value = m.group(1), m.group(2)
            if m.end() < end and buf[m.end()] == "(":
                continue
            if _secret_key(key) and _assignment_value_ok(value):
                self.generic = True
                break

    def rules(self) -> list[str]:
        """Each rule at most once, in RULES order. The generic rule only
        reports lines no specific rule already named."""
        if self.tokens:
            return [r for r in RULES if r in self.tokens]
        return ["password-assignment"] if self.generic else []


def scan_text(text: str) -> list[Hit]:
    """Hits in `text`, one per rule per line. Long lines are scanned in
    overlapping windows (see WINDOW_CHARS)."""
    return _scan_stream(io.StringIO(text, newline=None))


# ---- allow list -------------------------------------------------------------


def _norm_rel(rel: str) -> str:
    rel = rel.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


@dataclass
class AllowList:
    """Entries `path:RULE` (whole file) or `path:LINE:RULE` (one line)."""

    whole_file: set[tuple[str, str]] = field(default_factory=set)
    by_line: set[tuple[str, int, str]] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)

    def allows(self, rel: str, hit: Hit) -> bool:
        rel = _norm_rel(rel)
        return (rel, hit.rule) in self.whole_file or (
            rel,
            hit.line,
            hit.rule,
        ) in self.by_line


def parse_allow_list(text: str, source: str = "allow list") -> AllowList:
    """Parse allow-list text. Malformed lines become warnings that name the
    line number only, never the line's text (it may hold a pasted secret)."""
    allow = AllowList()
    for number, raw in enumerate(text.splitlines(), start=1):
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        head, sep, rule = entry.rpartition(":")
        line_no: int | None = None
        path = head
        mid_head, mid_sep, mid = head.rpartition(":")
        if mid_sep and mid.isdigit():
            path, line_no = mid_head, int(mid)
        path = _norm_rel(path.strip())
        parts = PurePosixPath(path).parts if path else ()
        bad = (
            not sep
            or rule.strip() not in RULES
            or not path
            or path.startswith("/")
            or _DRIVE.match(path) is not None
            or ".." in parts
            or line_no == 0
        )
        if bad:
            allow.warnings.append(
                f"{source}: line {number} is malformed and was ignored"
                " (expected path:RULE or path:LINE:RULE)."
            )
            continue
        if line_no is None:
            allow.whole_file.add((path, rule.strip()))
        else:
            allow.by_line.add((path, line_no, rule.strip()))
    return allow


def load_allow_list(path: Path | None) -> AllowList:
    """Read an allow-list file. A missing file is an empty list, no warning."""
    if path is None:
        return AllowList()
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return AllowList()
    except OSError as exc:
        return AllowList(
            warnings=[f"{printable(path.name)}: could not read ({type(exc).__name__})."]
        )
    if not stat.S_ISREG(st.st_mode):
        return AllowList(
            warnings=[f"{printable(path.name)}: not a regular file, ignored."]
        )
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return AllowList(
            warnings=[f"{printable(path.name)}: could not read ({type(exc).__name__})."]
        )
    return parse_allow_list(text, source=printable(path.name))


# ---- size limits ------------------------------------------------------------


def _env_bytes(name: str, default: int, warnings: list[str]) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        mb = float(raw)
    except ValueError:
        mb = -1.0
    if not math.isfinite(mb) or mb <= 0:
        warnings.append(
            f"{name} is not a positive number of MiB; using the default {default // MIB} MiB."
        )
        return default
    return int(mb * MIB)


def resolve_limits(
    max_warn: int | None = None, max_hard: int | None = None
) -> tuple[int, int, list[str]]:
    """(warn_bytes, hard_bytes, warnings). Args are in bytes and win over the
    env vars (in MiB), which win over the defaults (1 MiB and 10 MiB)."""
    warnings: list[str] = []
    warn = (
        max_warn
        if max_warn is not None
        else _env_bytes(WARN_ENV, DEFAULT_WARN_BYTES, warnings)
    )
    hard = (
        max_hard
        if max_hard is not None
        else _env_bytes(MAX_ENV, DEFAULT_MAX_BYTES, warnings)
    )
    if warn <= 0:
        warnings.append(
            f"Size warning limit must be positive; using {DEFAULT_WARN_BYTES // MIB} MiB."
        )
        warn = DEFAULT_WARN_BYTES
    if hard <= 0:
        warnings.append(
            f"Size hard limit must be positive; using {DEFAULT_MAX_BYTES // MIB} MiB."
        )
        hard = DEFAULT_MAX_BYTES
    if warn > hard:
        warnings.append(
            "Size warning limit is above the hard limit; using the hard limit for both."
        )
        warn = hard
    return warn, hard, warnings


# ---- files ------------------------------------------------------------------


@dataclass
class FileResult:
    """What scanning one file found. Paths, sizes and hits only."""

    path: str
    size: int = 0
    hits: list[Hit] = field(default_factory=list)
    allowed: int = 0
    size_warning: bool = False
    too_big: bool = False
    binary: bool = False
    symlink: bool = False
    not_regular: bool = False
    error: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        """A secret hit or over the hard size limit."""
        return bool(self.hits) or self.too_big

    @property
    def notable(self) -> bool:
        return (
            self.refused
            or self.size_warning
            or self.error is not None
            or bool(self.warnings)
        )


def _scan_stream(f: IO[str]) -> list[Hit]:
    """Read line by line, at most WINDOW_CHARS + OVERLAP_CHARS + 1 of a
    line held at once. Only LF, CR and CRLF end a line (not form feed and
    the like), so text and file scans number lines the same way."""
    hits: list[Hit] = []
    number = 0
    while True:
        chunk = f.readline(WINDOW_CHARS)
        if not chunk:
            break
        number += 1
        scan = _LineScan()
        done = chunk.endswith("\n")
        buf, start = chunk.rstrip("\n"), 0
        while True:
            if done:
                scan.window(buf, start, final=True)
                break
            more = f.readline(WINDOW_CHARS)
            if not more:
                scan.window(buf, start, final=True)
                break
            scan.window(buf, start, final=False)
            # Keep the overlap plus one character of lookbehind context.
            keep = buf[-(OVERLAP_CHARS + 1) :]
            start = 0 if len(keep) == len(buf) else 1
            done = more.endswith("\n")
            buf = keep + more.rstrip("\n")
        hits.extend(Hit(number, rule) for rule in scan.rules())
    return hits


def _read_file(path: Path) -> list[Hit] | None:
    """Hits in a text file, or None for a binary one (NUL in the first 8 KiB).
    Opened once, without following a symlink where the OS allows it."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with open(os.open(path, flags), "rb") as raw:
        if b"\0" in raw.read(BINARY_SNIFF_BYTES):
            return None
        raw.seek(0)
        with io.TextIOWrapper(
            raw, encoding="utf-8", errors="replace", newline=None
        ) as f:
            return _scan_stream(f)


def scan_file(
    path: Path,
    *,
    allow: AllowList | None = None,
    max_warn: int | None = None,
    max_hard: int | None = None,
    rel: str | None = None,
) -> FileResult:
    """Scan one file. `rel` is the path relative to the capture root, used
    for the allow list and the report (defaults to the path as given).
    `max_warn` and `max_hard` are in bytes; None means env or default."""
    path = Path(path)
    rel = _norm_rel(rel if rel is not None else path.as_posix())
    result = FileResult(path=rel)
    warn, hard, limit_warnings = resolve_limits(max_warn, max_hard)
    result.warnings.extend(limit_warnings)
    try:
        st = os.lstat(path)
    except OSError as exc:
        result.error = type(exc).__name__
        return result
    if stat.S_ISLNK(st.st_mode):
        result.symlink = True
        return result
    if not stat.S_ISREG(st.st_mode):
        result.not_regular = True
        return result
    result.size = st.st_size
    if st.st_size > hard:
        result.too_big = True
        return result
    result.size_warning = st.st_size > warn
    try:
        hits = _read_file(path)
    except OSError as exc:
        result.error = type(exc).__name__
        return result
    if hits is None:
        result.binary = True
        return result
    for hit in hits:
        if allow is not None and allow.allows(rel, hit):
            result.allowed += 1
        else:
            result.hits.append(hit)
    return result


# ---- trees and reports ------------------------------------------------------


@dataclass
class Report:
    """Notable files (hits, size, errors) plus counts and global warnings."""

    files: list[FileResult] = field(default_factory=list)
    scanned: int = 0
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def refused(self) -> list[FileResult]:
        return [r for r in self.files if r.refused]

    @property
    def ok(self) -> bool:
        return not self.refused


def _new_report(
    allow: AllowList | None, max_warn: int | None, max_hard: int | None
) -> tuple[Report, int, int]:
    warn, hard, warnings = resolve_limits(max_warn, max_hard)
    report = Report(warnings=list(warnings))
    if allow is not None:
        report.warnings.extend(allow.warnings)
    return report, warn, hard


def _add(report: Report, result: FileResult) -> None:
    if result.symlink or result.not_regular:
        report.skipped += 1
        return
    report.scanned += 1
    if result.notable:
        report.files.append(result)


def scan_tree(
    root: Path,
    allow: AllowList | None = None,
    *,
    max_warn: int | None = None,
    max_hard: int | None = None,
) -> Report:
    """Scan every regular file under `root`. Skips .git at any depth and
    never follows symlinks (linked files are counted as skipped)."""
    root = Path(root)
    report, warn, hard = _new_report(allow, max_warn, max_hard)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix()
            _add(
                report,
                scan_file(
                    Path(dirpath) / name,
                    allow=allow,
                    max_warn=warn,
                    max_hard=hard,
                    rel=rel,
                ),
            )
    return report


def _inside_without_links(root: Path, rel: str) -> bool:
    """No parent directory between root and rel is a symlink."""
    current = root
    for part in PurePosixPath(rel).parts[:-1]:
        current = current / part
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return False
        except OSError:
            return True  # missing parent: the file is missing too
    return True


def scan_paths(
    root: Path,
    relpaths: Iterable[str],
    allow: AllowList | None = None,
    *,
    max_warn: int | None = None,
    max_hard: int | None = None,
) -> Report:
    """Scan an explicit list of paths relative to `root` (for example the
    files a capture changes). Missing paths (deletions) are skipped silently.
    Paths that escape root, or pass through a symlinked directory, are
    skipped with a warning."""
    root = Path(root)
    report, warn, hard = _new_report(allow, max_warn, max_hard)
    for raw in relpaths:
        rel = _norm_rel(str(raw))
        parts = PurePosixPath(rel).parts
        if not rel or rel.startswith("/") or _DRIVE.match(rel) or ".." in parts:
            report.warnings.append(f"{_show(rel)}: outside the scan root, skipped.")
            continue
        if not _inside_without_links(root, rel):
            report.warnings.append(
                f"{_show(rel)}: under a symlinked directory, skipped."
            )
            report.skipped += 1
            continue
        path = root / rel
        if not os.path.lexists(path):
            continue
        _add(
            report, scan_file(path, allow=allow, max_warn=warn, max_hard=hard, rel=rel)
        )
    return report


def _show(rel: str) -> str:
    return redact(printable(rel))


def _mib(size: int) -> str:
    return f"{size / MIB:.1f} MiB"


def format_report(report: Report) -> list[str]:
    """Human-readable lines. Hits name file, line and rule only."""
    lines: list[str] = []
    for result in report.files:
        shown = _show(result.path)
        for hit in result.hits:
            lines.append(f"{shown}:{hit.line}: {hit.rule}")
        if result.too_big:
            lines.append(
                f"{shown}: too large ({_mib(result.size)}), over the hard size limit"
            )
        elif result.size_warning:
            lines.append(
                f"{shown}: large file ({_mib(result.size)}), over the size warning limit"
            )
        if result.error is not None:
            lines.append(f"{shown}: could not read ({result.error})")
        lines.extend(
            f"{shown}: {w}" for w in result.warnings if w not in report.warnings
        )
    lines.extend(report.warnings)
    return lines
