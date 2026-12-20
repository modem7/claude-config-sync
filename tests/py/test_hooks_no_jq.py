"""The guard hooks must read their input and block without jq.

Windows machines often have no jq. A hook that cannot read its input allows
everything, so each guard falls back to Python (dot-claude/hooks/lib-json.sh).
CC_JSON_NO_JQ=1 forces that path, so the test does not depend on the machine.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "dot-claude" / "hooks"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def run_hook(name: str, payload: dict, no_jq: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if no_jq:
        env["CC_JSON_NO_JQ"] = "1"
    return subprocess.run(
        [BASH, str(HOOKS / f"{name}.sh")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def bash_payload(command: str) -> dict:
    return {"tool_input": {"command": command}, "cwd": str(ROOT)}


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("branch-guard", "git push --force origin master"),
        ("destructive-guard", "rm -rf /"),
        ("secret-guard", "git add .env"),
        ("attribution-guard", 'git commit -m "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"'),
    ],
)
def test_guard_blocks_without_jq(hook: str, command: str) -> None:
    result = run_hook(hook, bash_payload(command))
    assert result.returncode == 2, result.stderr


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("branch-guard", "git push origin feature/x"),
        ("destructive-guard", "ls"),
        ("secret-guard", "git add README.md"),
        ("attribution-guard", 'git commit -m "plain"'),
    ],
)
def test_guard_allows_without_jq(hook: str, command: str) -> None:
    result = run_hook(hook, bash_payload(command))
    assert result.returncode == 0, result.stderr


def test_cd_git_allow_emits_valid_json_without_jq() -> None:
    result = run_hook("cd-git-allow", bash_payload("cd /tmp && git status"))
    assert result.returncode == 0
    out = json.loads(result.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_comment_strip_emits_updated_command_without_jq() -> None:
    result = run_hook("comment-strip", bash_payload("# note\nls -la"))
    assert result.returncode == 0
    out = json.loads(result.stdout)
    assert out["hookSpecificOutput"]["updatedInput"]["command"] == "ls -la"


def test_comment_strip_leaves_heredoc_headers_without_jq() -> None:
    command = "gh pr create --body-file - <<'EOF'\n## Summary\n\nbody\nEOF"
    result = run_hook("comment-strip", bash_payload(command))
    assert result.returncode == 0
    assert result.stdout == ""


def test_syntax_check_reports_bad_json_without_jq(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(bad)}})
    assert "SYNTAX ERROR (JSON)" in result.stderr


def test_syntax_check_accepts_good_json_without_jq(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text("{}", encoding="utf-8")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(good)}})
    assert "SYNTAX ERROR" not in result.stderr


def test_non_ascii_command_survives_without_jq() -> None:
    result = run_hook("comment-strip", bash_payload("# café\necho héllo ✓"))
    assert result.returncode == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"] == "echo héllo ✓"


def test_lone_surrogate_in_command_still_checked() -> None:
    payload = '{"tool_input":{"command":"git push --force origin master # \\ud800"}}'
    env = dict(os.environ, CC_JSON_NO_JQ="1")
    result = subprocess.run(
        [BASH, str(HOOKS / "branch-guard.sh")],
        input=payload, capture_output=True, text=True, encoding="utf-8", env=env, timeout=60, check=False,
    )
    assert result.returncode == 2, result.stderr


def test_syntax_check_accepts_json_with_bom(tmp_path: Path) -> None:
    f = tmp_path / "bom.json"
    f.write_bytes(b"\xef\xbb\xbf{}")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(f)}})
    assert "SYNTAX ERROR" not in result.stderr


def test_guard_blocks_when_lib_is_missing(tmp_path: Path) -> None:
    hook = tmp_path / "branch-guard.sh"
    shutil.copy(HOOKS / "branch-guard.sh", hook)
    result = subprocess.run(
        [BASH, str(hook)], input=json.dumps(bash_payload("ls")),
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert result.returncode == 2
    assert "lib-json.sh" in result.stderr
