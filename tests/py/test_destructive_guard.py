"""The force-checkout check must stay inside the git command it belongs to."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "dot-claude" / "hooks" / "destructive-guard.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def run_guard(command: str, log: Path) -> int:
    env = dict(os.environ, CC_BLOCK_LOG=log.as_posix(), CC_ALLOW_DESTRUCTIVE="0")
    return subprocess.run(
        [BASH, str(HOOK)],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    ).returncode


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -f main",
        "git switch --force topic",
        "git switch topic --discard-changes",
        "git status && git switch -f topic",
        "git checkout main 2>&1 -f",
        "git checkout main >&2 --force",
        "git checkout main &>out.log -f",
        "git checkout main && git co -f x",
        "git checkout main; echo -f | xargs git checkout",
        'git checkout "feat;x" -f',
        "git switch 'a|b' --discard-changes",
        'git checkout a\\;b -f',
        'git checkout $(git rev-parse x | head -1) -f',
        'git checkout `echo a;echo b` -f',
        'git checkout ${B:-a|b} -f',
        'git checkout main >|out.log -f',
        'git checkout main > >(tee a | cat) -f',
        'git checkout main & git checkout -f x',
        'git checkout main | git checkout -f x',
        'git checkout main && (git checkout -f x)',
        'git checkout main; if true; then git checkout -f x; fi',
        'git checkout main && git -C repo checkout -f x',
        'git checkout main && sudo git switch --force x',
    ],
)
def test_force_checkout_is_blocked(command: str, tmp_path: Path) -> None:
    log = tmp_path / "blocked.log"
    assert run_guard(command, log) == 2
    assert "git checkout/switch --force" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        "git switch -q --detach origin/topic && rm -f note.txt",
        "git checkout main; rm -f note.txt",
        "git checkout main | grep -f patterns.txt",
        "git checkout main || cp -f a b",
        "git switch topic & tail -f out.log",
        "git switch topic 2>&1 && rm -f note.txt",
        'git switch "topic" && rm -f note.txt',
    ],
)
def test_force_flag_of_a_later_command_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0
