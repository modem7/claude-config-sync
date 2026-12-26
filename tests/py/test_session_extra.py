# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The session-extra extension point: wired in, and silent unless a profile replaces it."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STUB = ROOT / "dot-claude" / "hooks" / "session-extra.py"


def test_shared_stub_is_silent():
    proc = subprocess.run([sys.executable, str(STUB)], capture_output=True, timeout=30)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")


def test_both_session_events_run_it():
    settings = json.loads((ROOT / "dot-claude" / "settings.json").read_text(encoding="utf-8"))
    for event in ("SessionStart", "SessionEnd"):
        commands = [h["command"] for group in settings["hooks"][event] for h in group["hooks"]]
        wired = [c for c in commands if ".claude/hooks/session-extra.py" in c]
        assert len(wired) == 1, event
        assert wired[0].endswith("; true"), event


@pytest.mark.skipif(os.name == "nt", reason="bash on PATH may be WSL's")
def test_wired_command_runs_the_live_hook_from_home(tmp_path):
    settings = json.loads((ROOT / "dot-claude" / "settings.json").read_text(encoding="utf-8"))
    hooks = settings["hooks"]["SessionStart"][0]["hooks"]
    command = next(h["command"] for h in hooks if "session-extra.py" in h["command"])
    live = tmp_path / ".claude" / "hooks"
    live.mkdir(parents=True)
    (live / "session-extra.py").write_text("import os\nprint(os.getcwd())\n")
    proc = subprocess.run(
        ["bash", "-c", command],
        env={**os.environ, "HOME": str(tmp_path)},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.stdout.strip() == os.path.realpath(tmp_path)
