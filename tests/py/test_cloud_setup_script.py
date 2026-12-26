# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The cloud setup script in the README, run for real under a fake HOME.

The script is README text that users paste into their environment, so these
tests extract it from both READMEs and run it with a fake `git`, in a temp
folder standing in for the session's checkouts. A cloud session started with no
checkout of the sync repo (for example one made by `create_session` without
`source_url`) must say so instead of starting silently without its config.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from helpers import git

ROOT = Path(__file__).resolve().parents[2]
MARKER = "<!-- claude-sync: fallback -->"


def _script(readme: str) -> str:
    text = (ROOT / readme).read_text(encoding="utf-8")
    after = text.split("Paste this into **Setup script**", 1)[1]
    m = re.search(r"```bash\n(.*?)\n```", after, re.S)
    assert m, f"no setup script in {readme}"
    return m.group(1).replace('SYNC_REPO="OWNER/REPO"', 'SYNC_REPO="acme/sync-repo"')


def _readme_params():
    """README.public.md exists only in the private repo: the public mirror
    publishes it as README.md, so a test run there has just the one file."""
    return [
        pytest.param(
            name,
            marks=pytest.mark.skipif(not (ROOT / name).exists(), reason=f"{name} is not in this checkout"),
        )
        for name in ("README.md", "README.public.md")
    ]


@pytest.fixture(params=_readme_params())
def script(request):
    return _script(request.param)


def _run(script: str, tmp_path: Path, git_fails: bool = True):
    home = tmp_path / "home"
    work = tmp_path / "work"
    bin_ = tmp_path / "bin"
    for d in (home, work, bin_):
        d.mkdir(exist_ok=True)
    fake = bin_ / "git"
    fake.write_text("#!/bin/sh\nexit 128\n" if git_fails else "#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(home)}
    r = subprocess.run(["bash", "-c", script], cwd=work, env=env, capture_output=True, text=True, timeout=30)
    return r, home / ".claude" / "CLAUDE.md", work


def test_script_parses_and_exits_zero_when_nothing_is_there(script, tmp_path):
    r, _, _ = _run(script, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "WARNING: could not clone acme/sync-repo" in r.stderr


def test_no_checkout_writes_the_marked_fallback(script, tmp_path):
    r, md, _ = _run(script, tmp_path)
    text = md.read_text()
    assert text.splitlines()[0] == MARKER
    assert "CONFIG NOT APPLIED" in text
    assert "add_repo for acme/sync-repo" in text
    assert "claude-sync.sh remote --plugins --tools" in text
    assert "source_url" in text
    assert "Do not push" in text
    assert "OWNER/REPO" not in text and "$" not in text.replace("$HOME", "")


def test_an_existing_claude_md_is_never_overwritten(script, tmp_path):
    md = tmp_path / "home" / ".claude" / "CLAUDE.md"
    md.parent.mkdir(parents=True)
    md.write_text("# mine\n")
    r, _, _ = _run(script, tmp_path)
    assert r.returncode == 0
    assert md.read_text() == "# mine\n"


def test_a_found_checkout_writes_no_fallback(script, tmp_path):
    work = tmp_path / "work" / "repo"
    (work / "machines").mkdir(parents=True)
    # a fake claude-sync.sh that applies nothing and succeeds
    sh = work / "claude-sync.sh"
    sh.write_text("#!/bin/sh\nexit 0\n")
    sh.chmod(0o755)
    r, md, _ = _run(script, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not md.exists()
    assert "WARNING" not in r.stderr


def _template_checkout(tmp_path: Path, name: str) -> Path:
    """A copy of the template nobody has run the installer for: no machines/."""
    work = tmp_path / "work" / name
    (work / "dot-claude").mkdir(parents=True)
    sh = work / "claude-sync.sh"
    sh.write_text("#!/bin/sh\ntouch applied\n")
    sh.chmod(0o755)
    return work


def test_the_sync_repo_checkout_is_found_without_a_machines_folder(script, tmp_path):
    work = _template_checkout(tmp_path, "sync-repo")  # named like SYNC_REPO
    r, md, _ = _run(script, tmp_path)
    assert r.returncode == 0, r.stderr
    assert (work / "applied").exists(), r.stderr
    assert not md.exists() and "WARNING" not in r.stderr


def test_the_named_checkout_wins_over_one_with_a_machines_folder(script, tmp_path):
    work = _template_checkout(tmp_path, "sync-repo")
    other = _template_checkout(tmp_path, "a-other")  # sorts first
    (other / "machines").mkdir()
    r, _, _ = _run(script, tmp_path)
    assert r.returncode == 0, r.stderr
    assert (work / "applied").exists() and not (other / "applied").exists()


def test_another_copy_of_the_tool_is_not_taken_for_the_sync_repo(script, tmp_path):
    other = _template_checkout(tmp_path, "claude-config-sync")
    r, md, _ = _run(script, tmp_path)
    assert not (other / "applied").exists()
    assert md.read_text().splitlines()[0] == MARKER


def _checkout(tmp_path: Path, rc: int, stderr: str = "boom") -> None:
    work = tmp_path / "work" / "repo"
    (work / "machines").mkdir(parents=True)
    sh = work / "claude-sync.sh"
    sh.write_text(f"#!/bin/sh\necho {stderr} >&2\nexit {rc}\n")
    sh.chmod(0o755)


@pytest.mark.parametrize("rc", [1, 2, 124])
def test_a_failed_remote_exits_zero_warns_logs_and_leaves_a_note(script, tmp_path, rc):
    _checkout(tmp_path, rc)
    r, md, _ = _run(script, tmp_path)
    assert r.returncode == 0
    assert f"WARNING: claude-sync remote failed in repo (exit {rc})" in r.stderr
    text = md.read_text()
    assert text.splitlines()[0] == MARKER
    assert f"failed with exit {rc}" in text and "claude-sync.sh remote --plugins --tools" in text
    assert str(tmp_path / "work" / "repo") in text
    log = (tmp_path / "home" / ".claude" / "claude-config-sync.log").read_text()
    assert re.search(rf"^claude-sync-hook: SetupScript exit={rc} \d{{4}}-", log, re.M)


def test_a_failed_remote_never_replaces_an_existing_claude_md(script, tmp_path):
    _checkout(tmp_path, 1)
    md = tmp_path / "home" / ".claude" / "CLAUDE.md"
    md.parent.mkdir(parents=True)
    md.write_text("# applied before the failure\n")  # for example the apply worked and --tools failed
    r, _, _ = _run(script, tmp_path)
    assert r.returncode == 0
    assert md.read_text() == "# applied before the failure\n"


def test_a_failed_clone_is_logged_as_a_failure_too(script, tmp_path):
    r, _, _ = _run(script, tmp_path)
    log = (tmp_path / "home" / ".claude" / "claude-config-sync.log").read_text()
    assert "WARNING: could not clone acme/sync-repo" in log
    assert re.search(r"^claude-sync-hook: SetupScript exit=1 ", log, re.M)


def test_a_good_run_logs_nothing(script, tmp_path):
    _checkout(tmp_path, 0, stderr="fine")
    r, md, _ = _run(script, tmp_path)
    assert r.returncode == 0 and "WARNING" not in r.stderr
    assert not md.exists()
    assert not (tmp_path / "home" / ".claude" / "claude-config-sync.log").exists()


def test_an_unwritable_home_still_exits_zero(script, tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".claude").write_text("a file where the folder should be")
    r, _, _ = _run(script, tmp_path)
    assert r.returncode == 0
    assert "WARNING: could not clone" in r.stderr


def test_status_reads_the_setup_script_failure(script, tmp_path):
    """The line the script logs is the one `status` reads (P5)."""
    from claude_sync import status

    _checkout(tmp_path, 1)
    _run(script, tmp_path)
    claude_home = tmp_path / "home" / ".claude"
    assert status.last_hook_result(claude_home) == ("SetupScript", 1)


@pytest.mark.skipif(not (ROOT / "README.public.md").exists(), reason="README.public.md is not in this checkout (public mirror)")
def test_the_two_readmes_carry_the_same_script():
    assert _script("README.md") == _script("README.public.md")


def test_remote_removes_a_marked_fallback_and_applies_the_synced_file(world):
    a = world.machine("a")
    (a.repo / "dot-claude" / "CLAUDE.md").write_bytes(b"# synced\n")
    git("-C", a.repo, "commit", "-q", "-am", "shared")
    git("-C", a.repo, "push", "-q", "origin", "HEAD")
    c = world.machine("c", pull=False)
    c.claude.mkdir(parents=True, exist_ok=True)
    (c.claude / "CLAUDE.md").write_text(MARKER + "\nCONFIG NOT APPLIED.\n")
    env = {**c.env(), "CLAUDE_SYNC_REMOTE": "1", "CLAUDE_SYNC_HOSTNAME": "cloud"}
    rc, out = world.cli(c, "remote", env=env)
    assert rc == 0, out
    assert (c.claude / "CLAUDE.md").read_bytes() == b"# synced\n"


def test_only_a_first_line_marker_is_removed(tmp_path):
    from claude_sync.cli import _drop_fallback_claude_md

    env = {"CLAUDE_SYNC_CLAUDE_HOME": str(tmp_path)}
    md = tmp_path / "CLAUDE.md"
    md.write_text("# mine\n" + MARKER + "\n")
    _drop_fallback_claude_md(env)
    assert md.exists()
    md.write_text(MARKER + "\nCONFIG NOT APPLIED.\n")
    _drop_fallback_claude_md(env)
    assert not md.exists()
    _drop_fallback_claude_md(env)  # nothing there: no error
