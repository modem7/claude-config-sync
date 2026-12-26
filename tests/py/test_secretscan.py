# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Secret scan: rules, allow list, size limits, file and tree walks.

Every token-shaped string is built at run time from pieces, so this file
never holds a literal that a secret scanner would flag.
"""

from __future__ import annotations

import os
import sys
import time

import pytest

from claude_sync import machineconf, publish, secretscan
from claude_sync.safety import assert_public_tree_clean
from claude_sync.secretscan import (
    Hit,
    format_report,
    load_allow_list,
    parse_allow_list,
    resolve_limits,
    scan_file,
    scan_paths,
    scan_text,
    scan_tree,
)
from claude_sync.util import Fail

# Synthetic values, one per rule. Bodies mix letters and digits.
BODY = "A1b2" * 9
GH = "gh" + "p_" + BODY
GH_SERVER = "gh" + "s_" + BODY
GH_PAT = "github" + "_pat_" + "Q7w" * 12
SK = "s" + "k-" + "proj" + "Z9y8" * 6
SK_ANT = "s" + "k-" + "ant-" + "api03" + "M4n5" * 6
AWS = "AK" + "IA" + "Q2W3E4R5T6Y7U8I9"
AWS_TEMP = "AS" + "IA" + "Z1X2C3V4B5N6M7K8"
PEM = "-----" + "BEGIN RSA PRIV" + "ATE KEY-----"
BEARER_VALUE = "Tk" + "9f8e7d6c5b4a3" * 3
SLACK = "xo" + "xb-" + "1234567890-" + "Ab1Cd2Ef3Gh4"
JWT = (
    "ey"
    + "J"
    + "hbGciOiJIUzI1NiJ9"
    + "."
    + "ey"
    + "J"
    + "zdWIiOiIxMjM0NTY3ODkwIn0"
    + "."
    + "Sf1KxwRJ" * 3
)
PW_VALUE = "Hunt" + "er2" + "R7t" * 5

CASES = [
    ("github-token", f"push with {GH} now"),
    ("github-token", f"server {GH_SERVER}"),
    ("github-token", f"pat={GH_PAT}"),
    ("openai-style-key", f"key {SK}"),
    ("openai-style-key", f"anthropic {SK_ANT}"),
    ("aws-access-key", f"aws {AWS}"),
    ("aws-access-key", f"aws {AWS_TEMP}"),
    ("private-key-block", PEM),
    ("bearer-header", f"Authorization: Bearer {BEARER_VALUE}"),
    ("bearer-header", f'curl -H "authorization: bearer {BEARER_VALUE}"'),
    ("slack-token", f"slack {SLACK}"),
    ("jwt", f"cookie {JWT}"),
    ("password-assignment", f"DB_PASSWORD={PW_VALUE}"),
    ("password-assignment", f'"apiKey": "{PW_VALUE}"'),
    ("password-assignment", f"client_secret: {PW_VALUE}"),
    ("password-assignment", f"api-key = '{PW_VALUE}'"),
]
SECRETS = [
    GH,
    GH_SERVER,
    GH_PAT,
    SK,
    SK_ANT,
    AWS,
    AWS_TEMP,
    BEARER_VALUE,
    SLACK,
    JWT,
    PW_VALUE,
]


def _write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("rule", "line"), CASES, ids=[f"{r}-{i}" for i, (r, _) in enumerate(CASES)]
)
def test_each_rule_fires(rule, line):
    hits = scan_text(f"first line\n{line}\nlast")
    assert Hit(2, rule) in hits


def test_all_rules_are_covered():
    assert {rule for rule, _ in CASES} == set(secretscan.RULES)


@pytest.mark.parametrize(
    "line",
    [
        "gh" + "p_" + "short1",
        "gh" + "p_" + "x" * 36,
        "gh" + "p_" + "X" * 36,
        "s" + "k-" + "learn-is-a-python-package-name",
        "ri" + "sk-" + "assessment-Z9y8Z9y8Z9y8Z9y8Z9y8",
        "AK" + "IA" + "IOSFODNN7" + "EXAMPLE",
        "AK" + "IA" + "Q2W3E4R5",
        "AK" + "IA" + "Q2W3E4R5T6Y7U8I9ZZ",
        "-----" + "BEGIN PUB" + "LIC KEY-----",
        "Authorization: Bearer ${GITHUB_TOKEN}",
        "Authorization: Bearer <your-token>",
        "Authorization: Bearer short",
        "Bearer tokens expire after an hour",
        "xo" + "xb-" + "your-token-here-please",
        "ey" + "J" + "hbGciOiJIUzI1NiJ9 alone",
        "password: ${DB_PASSWORD}",
        "password: <your password goes here>",
        "API_KEY=your-api-key-goes-here-123",
        "token: changeme1234567890",
        "secret: xxxxxxxxxxxxxxxxxxxxxxxx",
        "password=aaaaaaaaaaaaaaaaaaaaaaaa",
        "token = get_token_from_keyring(name)",
        "max_tokens: 100000000000000000000",
        "tokenizer: bert-base-uncased-v2-large",
        "token_file: /home/someone/.config/tok3n-file",
        "token_path: ~/.config/gh/hosts-v2.yml",
        "secret_url: https://vault.internal/v1/secret/data/app1",
        "token: the thing Claude counts in the context window 2025",
        "secret_name: aws-prod-db-credentials-v2",
        "SECRET = " + '"SECRET-TOKEN-123"',
        "password: example-Hunter2-Hunter2",
        "short: Z9y8Z9y8Z9y8Z9y8Z9y8Z9y8",
    ],
    ids=lambda _: "case",
)
def test_near_misses_and_placeholders_do_not_fire(line):
    assert scan_text(line) == []


def test_generic_rule_yields_to_specific_rule():
    assert scan_text(f"GITHUB_TOKEN={GH}") == [Hit(1, "github-token")]


def test_url_with_credentials_fires():
    assert (
        scan_text(f"secret_url: https://bot:{PW_VALUE}@git.example.invalid/x") == []
    )  # placeholder word
    assert scan_text(f"secret_url: https://bot:{PW_VALUE}@git.host.invalid/x") == [
        Hit(1, "password-assignment")
    ]


def test_values_never_reach_reports_or_reprs(tmp_path):
    root = tmp_path / "cap"
    _write(root / "memory" / "notes.md", "\n".join(line for _, line in CASES) + "\n")
    report = scan_tree(root)
    lines = format_report(report)
    assert len(lines) == len(CASES)
    blob = "\n".join(lines) + repr(report) + repr(report.files)
    for value in SECRETS:
        assert value not in blob
    assert "BEGIN RSA" not in blob
    for line in lines:
        path, number, rule = line.split(":", 2)
        assert path == "memory/notes.md"
        assert number.isdigit()
        assert rule.strip() in secretscan.RULES


def test_scan_file_reports_line_numbers(tmp_path):
    f = tmp_path / "a.md"
    _write(f, f"clean\nclean\n{GH}\n")
    result = scan_file(f, rel="a.md")
    assert result.hits == [Hit(3, "github-token")]
    assert result.refused


def test_crlf_and_bad_utf8(tmp_path):
    f = tmp_path / "a.md"
    f.write_bytes(b"ok\r\n\xff\xfe broken\r\n" + AWS.encode() + b"\r\n")
    assert scan_file(f, rel="a.md").hits == [Hit(3, "aws-access-key")]


# ---- allow list --------------------------------------------------------------


def test_allow_whole_file_and_line_specific(tmp_path):
    root = tmp_path / "cap"
    _write(root / "memory" / "a.md", f"{GH}\n{AWS}\n")
    _write(root / "memory" / "b.md", f"x\n{SK}\n{SK}\n")
    allow = parse_allow_list(
        "# false positives\n\nmemory/a.md:github-token\nmemory/a.md:aws-access-key\n"
        "./memory/b.md:2:openai-style-key\n"
    )
    assert allow.warnings == []
    report = scan_tree(root, allow)
    assert [(r.path, r.hits) for r in report.refused] == [
        ("memory/b.md", [Hit(3, "openai-style-key")])
    ]
    assert format_report(report) == ["memory/b.md:3: openai-style-key"]


def test_allow_rule_must_match(tmp_path):
    _write(tmp_path / "a.md", f"{GH}\n")
    allow = parse_allow_list("a.md:aws-access-key\n")
    assert scan_file(tmp_path / "a.md", allow=allow, rel="a.md").hits == [
        Hit(1, "github-token")
    ]


def test_allow_backslash_paths(tmp_path):
    _write(tmp_path / "m" / "a.md", f"{GH}\n")
    allow = parse_allow_list("m\\a.md:1:github-token\n")
    result = scan_file(tmp_path / "m" / "a.md", allow=allow, rel="m\\a.md")
    assert result.hits == [] and result.allowed == 1


@pytest.mark.parametrize(
    "line",
    [
        "memory/a.md",
        "memory/a.md:not-a-rule",
        f"memory/a.md:{GH}",
        ":github-token",
        "/etc/passwd:github-token",
        "../escape.md:github-token",
        "memory/a.md:0:github-token",
    ],
    ids=lambda _: "case",
)
def test_malformed_allow_line_warns_without_text(line):
    allow = parse_allow_list(f"# c\n{line}\n", source="host.secretscan-allow")
    assert allow.whole_file == set() and allow.by_line == set()
    assert allow.warnings == [
        "host.secretscan-allow: line 2 is malformed and was ignored (expected path:RULE or path:LINE:RULE)."
    ]
    assert GH not in allow.warnings[0]


def test_allow_warnings_reach_the_report(tmp_path):
    allow_file = tmp_path / "h.secretscan-allow"
    _write(allow_file, f"bad line {GH}\n")
    allow = load_allow_list(allow_file)
    _write(tmp_path / "cap" / "a.md", "clean\n")
    lines = format_report(scan_tree(tmp_path / "cap", allow))
    assert lines == [allow.warnings[0]]
    assert GH not in lines[0]


def test_missing_allow_file_is_empty(tmp_path):
    allow = load_allow_list(tmp_path / "nope")
    assert allow.warnings == [] and not allow.whole_file


def test_allow_path_helper_and_private_tree(tmp_path):
    path = machineconf.secretscan_allow_path(tmp_path, "host-a")
    assert path == tmp_path / "machines" / "host-a.secretscan-allow"
    _write(path, "memory/a.md:jwt\n")
    with pytest.raises(Fail, match=r"\./machines"):
        assert_public_tree_clean(tmp_path)
    assert "machines" in publish.safety.PRIVATE_TOP_LEVEL
    assert not any(p == "machines" or p.startswith("machines/") for p in publish.PATHS)


# ---- size limits ---------------------------------------------------------------


def test_size_warn_and_hard_refuse(tmp_path):
    f = tmp_path / "a.md"
    _write(f, "y" * 200)
    assert not scan_file(f, max_warn=500, max_hard=1000).size_warning
    warned = scan_file(f, max_warn=100, max_hard=1000)
    assert warned.size_warning and not warned.refused
    refused = scan_file(f, max_warn=50, max_hard=100)
    assert refused.too_big and refused.refused
    report = scan_tree(tmp_path, max_warn=50, max_hard=100)
    assert format_report(report) == [
        "a.md: too large (0.0 MiB), over the hard size limit"
    ]


def test_too_big_file_is_not_read(tmp_path):
    f = tmp_path / "a.md"
    _write(f, f"{GH}\n" * 10)
    result = scan_file(f, max_warn=10, max_hard=20)
    assert result.too_big and result.hits == []


def test_env_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_SYNC_WARN_FILE_MB", "0.5")
    monkeypatch.setenv("CLAUDE_SYNC_MAX_FILE_MB", "2")
    assert resolve_limits() == (secretscan.MIB // 2, 2 * secretscan.MIB, [])
    assert resolve_limits(10, 20) == (10, 20, [])


@pytest.mark.parametrize("bad", ["lots", "-1", "0", "nan", "inf"])
def test_bad_env_limits_fall_back(monkeypatch, bad):
    monkeypatch.setenv("CLAUDE_SYNC_MAX_FILE_MB", bad)
    monkeypatch.delenv("CLAUDE_SYNC_WARN_FILE_MB", raising=False)
    warn, hard, warnings = resolve_limits()
    assert (warn, hard) == (secretscan.DEFAULT_WARN_BYTES, secretscan.DEFAULT_MAX_BYTES)
    assert len(warnings) == 1 and "CLAUDE_SYNC_MAX_FILE_MB" in warnings[0]


def test_bad_env_warning_in_report(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_SYNC_WARN_FILE_MB", "big")
    _write(tmp_path / "a.md", "clean\n")
    lines = format_report(scan_tree(tmp_path))
    assert len(lines) == 1 and "CLAUDE_SYNC_WARN_FILE_MB" in lines[0]


def test_warn_above_hard_is_clamped():
    warn, hard, warnings = resolve_limits(50, 10)
    assert (warn, hard) == (10, 10) and len(warnings) == 1


# ---- odd files -----------------------------------------------------------------


def test_binary_gets_size_check_only(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"\0\1\2" + GH.encode() + b"\n")
    result = scan_file(f)
    assert result.binary and result.hits == []
    assert scan_file(f, max_warn=1, max_hard=2).too_big


@pytest.mark.skipif(
    sys.platform == "win32", reason="chmod does not block reads on Windows"
)
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything"
)
def test_unreadable_file_is_reported(tmp_path):
    f = tmp_path / "a.md"
    _write(f, "clean\n")
    f.chmod(0)
    try:
        report = scan_tree(tmp_path)
    finally:
        f.chmod(0o600)
    assert format_report(report) == ["a.md: could not read (PermissionError)"]
    assert report.ok


def test_symlink_not_followed(tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "leak.md", f"{GH}\n")
    root = tmp_path / "cap"
    root.mkdir()
    try:
        (root / "file.md").symlink_to(outside / "leak.md")
        (root / "dir").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not available")
    assert scan_file(root / "file.md").symlink
    report = scan_tree(root)
    assert report.ok and report.files == [] and report.skipped == 1
    paths = scan_paths(root, ["file.md", "dir/leak.md"])
    assert paths.ok and paths.files == []
    assert any("symlinked directory" in w for w in paths.warnings)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs")
def test_fifo_is_skipped(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    assert scan_file(tmp_path / "pipe").not_regular
    assert scan_tree(tmp_path).skipped == 1


def test_very_long_lines_are_fast(tmp_path):
    f = tmp_path / "long.md"
    adversarial = "token=" * 20_000 + " " + "eyJ" * 20_000 + " " + "a" * 500_000
    _write(f, "x" * 50_000 + "\n" + adversarial + "\n" + GH + "\n")
    start = time.monotonic()
    result = scan_file(f)
    text_hits = scan_text(adversarial)
    assert time.monotonic() - start < 5
    assert result.hits == [Hit(3, "github-token")]
    assert text_hits == []


W = secretscan.WINDOW_CHARS


def test_a_secret_past_the_first_window_is_found():
    assert scan_text("x" * 10_001 + " " + GH) == [Hit(1, "github-token")]
    assert scan_text("a " * 6000 + GH) == [Hit(1, "github-token")]
    assert scan_text("a " * 10 + GH) == [Hit(1, "github-token")]


@pytest.mark.parametrize("offset", [-len(GH) - 2, -20, -1, 0, 1])
def test_a_secret_straddling_a_window_boundary_is_found(offset):
    line = "a" * (W + offset) + " " + GH + " tail"
    assert scan_text(line) == [Hit(1, "github-token")]


@pytest.mark.parametrize("offset", [-len(GH) - 2, -20, -1, 0, 1])
def test_a_window_starting_mid_word_is_not_a_hit(offset):
    """The lookbehind still sees the character before the window."""
    assert scan_text("a" * (W + offset) + "x" + GH + " tail") == []


def test_a_generic_hit_straddling_a_boundary_is_found():
    line = "a" * (W - 10) + f" DB_PASSWORD={PW_VALUE} tail"
    assert scan_text(line) == [Hit(1, "password-assignment")]


def test_one_hit_per_rule_per_line_across_windows():
    line = "a " * 2000 + GH + " " + "b " * 30_000 + GH + " " + GH_SERVER
    assert scan_text(line) == [Hit(1, "github-token")]
    # A specific rule in a later window still silences the generic one.
    line = f"DB_PASSWORD={PW_VALUE} " + "c " * 20_000 + AWS
    assert scan_text(line) == [Hit(1, "aws-access-key")]


def test_a_long_line_in_a_file_is_scanned_in_windows(tmp_path):
    f = tmp_path / "long.md"
    _write(f, "first\n" + "z " * 40_000 + GH + "\nlast " + GH + "\n")
    assert scan_file(f).hits == [Hit(2, "github-token"), Hit(3, "github-token")]


def test_a_5mb_single_line_scans_fast(tmp_path):
    f = tmp_path / "huge.md"
    _write(f, "x" * (5 * secretscan.MIB) + " " + GH)
    start = time.monotonic()
    result = scan_file(f, max_hard=20 * secretscan.MIB)
    text = scan_text("q " * (2 * secretscan.MIB))
    assert time.monotonic() - start < 20
    assert result.hits == [Hit(1, "github-token")]
    assert text == []


@pytest.mark.parametrize(
    "key",
    [
        "accesstoken",
        "ACCESSTOKEN",
        "authtoken",
        "authkey",
        "AUTH_KEY",
        "oauthkey",
        "secretkey",
        "signingkey",
        "signingKey",
        "SIGNING_KEY",
        "clientsecret",
    ],
)
def test_secret_key_endings_fire(key):
    assert scan_text(f"{key}={PW_VALUE}") == [Hit(1, "password-assignment")]


@pytest.mark.parametrize(
    "key", ["AUTHOR", "author_name", "TOKENIZER_PATH", "monkey", "keystore_path"]
)
def test_secret_key_ending_near_misses_stay_clean(key):
    assert scan_text(f"{key}={PW_VALUE}") == []


# ---- trees and paths -----------------------------------------------------------


def test_clean_tree_reports_nothing(tmp_path):
    _write(tmp_path / "memory" / "MEMORY.md", "# Index\n- token budgets matter\n")
    _write(
        tmp_path / "dot-claude" / "settings.json",
        '{"env": {"API_KEY": "${API_KEY}"}}\n',
    )
    report = scan_tree(tmp_path)
    assert report.ok and report.files == [] and format_report(report) == []
    assert report.scanned == 2


def test_git_dir_is_skipped(tmp_path):
    _write(tmp_path / ".git" / "config", f"{GH}\n")
    _write(tmp_path / "sub" / ".git" / "x", f"{GH}\n")
    report = scan_tree(tmp_path)
    assert report.ok and report.scanned == 0


def test_scan_paths_changed_files(tmp_path):
    _write(tmp_path / "memory" / "a.md", f"{GH}\n")
    _write(tmp_path / "memory" / "b.md", f"{GH}\n")
    report = scan_paths(
        tmp_path, ["memory/a.md", "memory/deleted.md", "../x.md", "/abs.md"]
    )
    assert [r.path for r in report.refused] == ["memory/a.md"]
    assert report.scanned == 1
    assert sum("outside the scan root" in w for w in report.warnings) == 2


def test_many_small_files_finish_quickly(tmp_path):
    for i in range(3000):
        _write(
            tmp_path / f"d{i % 30}" / f"f{i}.md",
            f"note {i}\npassword reset at {i}\n" * 3,
        )
    start = time.monotonic()
    report = scan_tree(tmp_path)
    assert time.monotonic() - start < 20
    assert report.ok and report.scanned == 3000


def test_text_and_file_number_lines_alike(tmp_path):
    text = f"a\fb\x85c d\rcr\r\n{GH}\n"
    f = tmp_path / "a.md"
    f.write_bytes(text.encode("utf-8"))
    assert scan_text(text) == scan_file(f).hits == [Hit(3, "github-token")]
