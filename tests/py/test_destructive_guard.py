"""Two checks of destructive-guard.sh that must not match too widely or too narrowly.

The force-checkout check must stay inside the git command it belongs to, and the
delete check must ignore a delete command that is only quoted text for a reader.
"""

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


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn 'rm -rf /' docs",
        'grep -n "rm -rf /" hook.sh | head -5',
        'grep -E "rm\\s+-rf /" hook.sh 2>/dev/null',
        "echo 'never run rm -rf /'",
        "echo 'rm -rf ~/' >/dev/null; grep 'rm -rf /' f 2>/dev/null",
        'git commit -m "guard: stop rm -rf / in quotes from matching"',
        "git commit -m 'first line\nrm -rf / is only text here'",
        'echo "it\'s rm -rf / in text" 2>&1 | tail -1',
    ],
)
def test_delete_text_quoted_for_a_reader_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "bash -c 'rm -rf /'",
        "ssh host 'rm -rf /'",
        "eval 'rm -rf /'",
        "echo 'rm -rf /' | sh",
        "echo 'rm -rf /' | xargs -I{} sh -c {}",
        "echo 'rm -rf /' > run.sh; bash run.sh",
        "echo 'rm -rf /' >> ~/.bashrc",
        'echo "$(rm -rf /)"',
        'echo "`rm -rf /`"',
        "echo \\'; rm -rf / ; echo \\'",
        "echo \"it's\"; rm -rf / ; echo \"'\"",
        "echo a # '\nrm -rf /\n'",
        "echo ok\nrm -rf /",
        "echo ok & rm -rf /",
        "grep x <(rm -rf /)",
        "cat <<'EOF' | bash\nrm -rf /\nEOF",
        "rg --pre 'rm -rf /' x .",
        "printf -v 'a[$(rm -rf /)]' x",
        "printf -v GIT_EDITOR 'rm -rf / #'; git commit",
        "echo 'rm -rf / #' x2>&1run.sh",
        "echo 'rm -rf /' >/dev/nullx",
        "echo 'rm -rf / #' x2>&1\rrun.sh",
        "echo 'rm -rf / #' x2>&1\frun.sh",
        "echo 'rm -rf / #' >/dev/null\vx",
        "git -c core.editor=x commit -m 'rm -rf /'",
        "find . -exec sh -c 'rm -rf /' ';'",
    ],
)
def test_delete_that_could_run_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        'rm -rf "/"',
        'rm -rf "/home/x"; echo done',
        "rm -rf '/etc'",
        'rm -rf "~/"',
        'rm "-rf" /home/x',
        "'rm' -rf /",
        'rm -rf /ho""me/x',
        "rm -rf \\/etc",
        "rm -rf /ho\\me/x",
        "r\\m -rf /",
        "rm -rf \\\n/home/x",
        '/bin/"rm" -rf /',
    ],
)
def test_quoted_delete_of_a_sensitive_path_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        'rm -rf "node_modules"',
        'rm -rf "./dist/"',
        'rm -f "/tmp/x"',
        'rm -rf "/home/x/node_modules"',
        'rg "confirm" .',
        'rg "alarm" ../src',
        "cd src && grep -rn 'platform' .",
        'docker run --rm "/IMG"',
    ],
)
def test_quoted_delete_of_a_safe_path_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0
