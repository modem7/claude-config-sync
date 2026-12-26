# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The guard hooks must also check commands from the PowerShell tool (#400).

Its hook input has tool_name PowerShell and the command in tool_input.command.
dot-claude/hooks/lib-powershell.sh reads the PowerShell syntax for them.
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
TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
SCRATCH = r"C:\Users\me\AppData\Local\Temp\claude\s\01\scratchpad"

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def run_guard(name: str, command: str, cwd: Path, tool: str = "PowerShell", **extra: str) -> int:
    env = dict(os.environ, CC_BLOCK_LOG=(cwd / "blocked.log").as_posix(), CC_ALLOW_DESTRUCTIVE="0")
    for key in ("CC_PROTECT_BRANCHES", "CC_ALLOW_FORCE_PUSH", "CC_SAFE_DELETE_DIRS"):
        env.pop(key, None)
    env.update(extra)
    return subprocess.run(
        [BASH, str(HOOKS / f"{name}.sh")],
        input=json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd)}),
        capture_output=True, text=True, encoding="utf-8", cwd=cwd, env=env, timeout=60, check=False,
    ).returncode


def test_settings_run_the_guards_on_both_shells() -> None:
    settings = json.loads((ROOT / "dot-claude" / "settings.json").read_text(encoding="utf-8"))
    found = {}
    for entry in settings["hooks"]["PreToolUse"]:
        for hook in entry["hooks"]:
            for name in ("destructive-guard", "branch-guard", "secret-guard", "attribution-guard"):
                if f"/{name}.sh" in hook["command"]:
                    found[name] = (entry["matcher"], hook.get("onFailure"))
    assert found == {
        "destructive-guard": ("Bash|PowerShell", "block"),
        "branch-guard": ("Bash|PowerShell", "block"),
        "secret-guard": ("Bash|PowerShell", "block"),
        "attribution-guard": ("Bash|PowerShell", None),
    }


@pytest.mark.parametrize("command", [
    "Remove-Item C:\\ -Recurse",
    "remove-item -r C:/",
    "ri ~ -rec",
    "rm $HOME -Recurse",
    "rm ${HOME} -Recurse",
    "del $env:USERPROFILE -Recurse",
    'erase "$env:USERPROFILE\\*" -Recurse',
    "rd ${env:USERPROFILE} -Recurse",
    "rmdir C:\\Users\\me -Recurse",
    "Remove-Item 'C:\\Users' -Recurse",
    "Remove-Item C:\\Users\\me\\Documents\\.. -Recurse",
    "Remove-Item -Recurse .",
    "Remove-Item -Recurse .\\*",
    "Remove-Item * -Recurse",
    "Remove-Item .. -Recurse",
    "Remove-Item ..\\..\\ -Recurse",
    "Remove-Item dist, ~ -Recurse",
    "Remove-Item -Path:C:\\ -Recurse:$true",
    "Remove-Item ($HOME) -Recurse",
    "Remove-Item @('dist','~') -Recurse",
    "Remove-Item (Get-Location) -Recurse",
    "Remove-Item `\n  C:\\ `\n  -Recurse",
    "R`emove-Item C:\\ -Recurse",
    "Microsoft.PowerShell.Management\\Remove-Item C:\\ -Recurse",
    "cmd /c rmdir /s C:\\",
    'cmd.exe /c "rd /s /q %USERPROFILE%"',
    "cmd /c 'rd/s/q C:\\Users\\me'",
    "cmd /c del /s C:\\*",
    'cmd /c "cd /d C:\\ && rd /s /q ."',
    "Remove-Item 'C:\\Users\\A Name' -Recurse",
    "Remove-Item C:\\U*\\me -Recurse",
    "Remove-Item dist,\n  C:\\ -Recurse",
    "rm -rf ~",
    # -Force with a target that is not known to be expendable
    "Remove-Item src -Recurse -Force",
    "Remove-Item $dir -r -fo",
    "Remove-Item $dir\\node_modules -Recurse -Force",
    "Remove-Item node_modules, src -Recurse -Force",
    "Get-ChildItem | Remove-Item -Recurse -Force",
    "gci | % { Remove-Item $_ -Recurse -Force }",
    "if (Test-Path x) { Remove-Item x -Recurse -Force }",
    "if ($a) { b } Remove-Item x -Recurse -Force",
    "Remove-Item @options",
    "foreach ($d in $x) { Remove-Item $d -Recurse -Force }",
    "try { Remove-Item src -r -fo } catch { }",
    "Remove-Item src -Recurse -Force:$true -Confirm:$false",
    "$null = Remove-Item x -Recurse -Force",
    f"Remove-Item {SCRATCH} -Recurse -Force",
    f"Remove-Item {SCRATCH}\\..\\x -Recurse -Force",
    f"Remove-Item {SCRATCH}\\a, src -Recurse -Force",
    # Text that runs
    "iex 'Remove-Item src -Recurse -Force'",
    "'Remove-Item src -Recurse -Force' | iex",
    "iex @'\nRemove-Item src -Recurse -Force\n'@",
    'powershell -NoProfile -Command "Remove-Item src -Recurse -Force"',
    'Write-Output "$(Remove-Item src -Recurse -Force)"',
    "Write-Output 'a','b'\nRemove-Item src -Recurse -Force",
    "bash -c 'rm -rf /'",
    "wsl rm -rf /home/me",
    "ssh host 'rm -rf /'",
    "ssh.exe host \"cd x`nrm -rf /home\"",
    "docker exec c rm -rf /home",
    "podman run --rm img sh -c 'rm -rf /'",
    "Start-Process docker -ArgumentList 'exec','c','rm','-rf','/home'",
    "Start-Process rm.exe -ArgumentList '-r','-f','/home'",
    # Comma lists: only the option's own values are skipped
    "Remove-Item -Exclude a.txt,b.txt -Path dist,src -Recurse -Force",
    "Remove-Item -Exclude a.txt src -Recurse -Force",
    "Remove-Item dist,C:\\ -Recurse",
    "Remove-Item -Pat:dist,C:\\ -Recurse",
    # git
    "git reset --hard",
    "cd x; git.exe reset --hard HEAD~1",
    "git status & git reset --hard",
    "git reset `\n --hard",
    "& 'C:\\Program Files\\Git\\cmd\\git.exe' clean -fdx",
    "git -C x clean -xdf",
    "git clean -fd -e -n",
    "git clean -fd -- -n",
    "git clean -fde -n",
    "git clean -fden",
    "git clean -fd --exc -n",
    "git clean -n --no-dry-run -fd",
    "git clean -fd x,-n",
    "git clean -fd $x -n",
    "Start-Process -vb git 'clean -fd'",
    "Start-Process git '-C','@repo','clean','-fd'",
    "git reset,--hard",
    "git -C a,b reset --hard",
    "git -c a,b clean -fd",
    "git clean --,-fd",
    "git checkout --,-f main",
    "'rm -rf /' | ssh host bash",
    "Write-Output 'rm -rf /home' | podman exec -i c sh",
    "'rm -rf /' | Out-String | ssh host bash",
    "@'\ncd x\nrm -rf /\n'@ | docker exec -i c sh",
    "Remove-Item ('dist','C:\\') -Recurse",
    "git checkout -f main",
    "git switch topic --discard-changes",
])
def test_destructive_guard_blocks(command: str, tmp_path: Path) -> None:
    assert run_guard("destructive-guard", command, tmp_path) == 2


@pytest.mark.parametrize("command", [
    "Get-ChildItem -Recurse -Force",
    "Remove-Item note.txt -Force",
    "Remove-Item dist -Recurse -Force -Confirm:$false # tidy",
    "$h = @{ a = 'rm -rf /'; b = 2 }",
    'git commit -m "say ""x""; Remove-Item ~ -Recurse -Force"',
    "Remove-Item out\\old -Recurse",
    "Remove-Item C:\\Users\\me\\proj\\old -Recurse",
    "Remove-Item node_modules -Recurse -Force",
    "Remove-Item .\\dist, C:\\proj\\build -Recurse -Force -ErrorAction SilentlyContinue",
    "cmd /c rd /s /q node_modules",
    f"Remove-Item {SCRATCH}\\a -Recurse -Force",
    f"Remove-Item -LiteralPath '{SCRATCH}\\a\\b' -Recurse -Force",
    'git commit -m "Remove-Item C:\\ -Recurse -Force"',
    "git commit -m @'\nrm -rf /\ngit reset --hard\n'@",
    "Write-Output 'git reset --hard; Remove-Item ~ -Recurse -Force'",
    "Select-String -Pattern 'rm -rf /' -Path docs\\*.md",
    "# Remove-Item ~ -Recurse -Force\nGet-Date",
    "<# git reset --hard #> Get-Date",
    "git reset --soft HEAD~1",
    "git clean -n",
    "git clean -n -d",
    "git clean -d --dry-run",
    "git clean -ndx",
    "git clean -n -d out",
    "Remove-Item dist -Recurse -Force -Exclude a.txt,b.txt",
    "Remove-Item dist -Recurse -Force -Include 'a.txt', 'b.txt', c.txt",
    "Remove-Item dist -Exclude @('a.txt','b.txt') -Recurse -Force",
    "Remove-Item dist -Exclude:a.txt,b.txt -Recurse -Force",
    "ssh host 'ls /home'",
    "docker run --rm img ls",
    "docker rm -f web",
    "podman rm -f web db",
    "docker.exe rm -f $id",
    "docker rm -f $(docker ps -aq)",
    "docker ps -aq | % { docker rm -f $_ }",
    "'ls -la' | ssh host bash",
    "git checkout topic -- a,b",
    "git switch topic; Remove-Item note.txt -Force",
    "bash -c 'ls'",
])
def test_destructive_guard_allows(command: str, tmp_path: Path) -> None:
    assert run_guard("destructive-guard", command, tmp_path) == 0


def test_destructive_guard_logs_and_can_be_switched_off(tmp_path: Path) -> None:
    command = "Remove-Item C:\\ -Recurse -Force"
    assert run_guard("destructive-guard", command, tmp_path) == 2
    assert command in (tmp_path / "blocked.log").read_text(encoding="utf-8")
    assert run_guard("destructive-guard", command, tmp_path, CC_ALLOW_DESTRUCTIVE="1") == 0


def test_guards_read_powershell_without_jq(tmp_path: Path) -> None:
    assert run_guard("destructive-guard", "ri ~ -r", tmp_path, CC_JSON_NO_JQ="1") == 2
    assert run_guard("branch-guard", "cd x; git push origin 'main'", tmp_path, CC_JSON_NO_JQ="1") == 2


@pytest.mark.parametrize("command", [
    "git push origin main",
    "& 'C:\\Program Files\\Git\\cmd\\git.exe' push origin main",
    '& "C:/Program Files/Git/cmd/git.exe" push origin "main"',
    "C:\\Git\\cmd\\git.exe push origin HEAD:main",
    "cd x; git push `\n  origin `\n  main",
    "git pu`sh origin 'ma'in",
    "git status && git push --force origin topic",
    "if ($ok) { git push origin main }",
    "$out = git push origin main 2>&1",
    "$out = $(git push origin main)",
    "&{git push origin main}",
    "1..2 | % { git push origin main }",
    "Write-Output 'a',\n 'b'\ngit push origin main",
    'Write-Output "$(git push origin main)"',
    "Start-Process git -ArgumentList 'push','origin','main'",
    "Start-Process 'C:\\Program Files\\Git\\cmd\\git.exe' -ArgumentList 'push origin main' -Wait",
    "Start-Process -WindowStyle Hidden git 'push origin main'",
    "Start-Process -Verb RunAs -WorkingDirectory C:\\x -FilePath git -ArgumentList 'push origin main'",
    "Start-Process -ArgumentList 'push','origin','main' -WindowStyle:Hidden -FilePath git",
    "Start-Process git '-C','repo','push','origin','main'",
    "Start-Process git '-c','k=v','push','origin','main'",
    "Start-Process git \"-p\",'push','origin','main'",
    "Start-Process git -ArgumentList '-verb','push','origin','main'",
    "Start-Process -ArgumentList: '-C','x','push','origin','main' git",
    "Start-Process git @('-C','x','push','origin','main')",
    "Start-Process git '-C','@repo','push','origin','main'",
    "Start-Process git -ArgumentList -C,@repo,push,origin,main",
    "Start-Process -runa X git 'push origin main'",
    "Start-Process -foo git 'push origin main'",
    "Start-Process -foo X -bar git 'push origin main'",
    "Start-Process git -ArgumentList ('push','origin','main')",
    "Start-Process git (('push','origin','main'))",
    "git -C a,b push origin main",
    "git push origin topic,main",
    "bash -c @'\ncd x\ngit push origin main\n'@",
    "Start-Process -Confirm:$false git 'push origin main'",
    *(f"Start-Process {switch} git 'push origin main'" for switch in (
        "-wai", "-wait", "-vb", "-db", "-wh", "-wi", "-confirm", "-cf", "-nnw", "-Verbose", "-win Hidden", "-rso out.txt")),
    "Start-Process git -ArgumentList '-C\','x','push','-f','origin','topic'",
    "cmd /c git push origin main",
    'cmd /c "C:\\Program Files\\Git\\cmd\\git.exe" push origin main',
    "pwsh -c 'git push origin main'",
    "bash -c 'git push origin main'",
    "wsl -d Ubuntu git push origin main",
    "git push origin \u2018main\u2019",
])
def test_branch_guard_blocks(command: str, tmp_path: Path) -> None:
    assert run_guard("branch-guard", command, tmp_path) == 2


@pytest.mark.parametrize("command", [
    "git push origin fix/topic",
    "& 'C:\\Program Files\\Git\\cmd\\git.exe' push -u origin fix/topic",
    "Start-Process -WindowStyle Hidden git 'push origin fix/topic'",
    "git push origin fix/topic; gh pr create --base main --title 'A title'",
    "git commit -m 'then git push origin main'",
    "git commit -m @'\ngit push origin main\n'@",
    "Write-Output \"it's a git push origin main\"",
    "# git push origin main",
])
def test_branch_guard_allows(command: str, tmp_path: Path) -> None:
    assert run_guard("branch-guard", command, tmp_path) == 0


@pytest.mark.parametrize("command", [
    "git add .env",
    "cd x; git add '.env'",
    "& 'C:\\Program Files\\Git\\cmd\\git.exe' add \"my dir\\.env\"",
    "git add `\n  .\\certs\\site.pem",
    "git add .\\",
    "git add -A",
])
def test_secret_guard_blocks(command: str, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    assert run_guard("secret-guard", command, tmp_path) == 2


@pytest.mark.parametrize("command", ["git add README.md", "Get-Content .env", "Write-Output 'git add .env'", "git add ."])
def test_secret_guard_allows(command: str, tmp_path: Path) -> None:
    assert run_guard("secret-guard", command, tmp_path) == 0


@pytest.mark.parametrize("command", [
    f'git commit -m "x`n`n{TRAILER}"',
    f"git commit -m @'\nFix it\n\n{TRAILER}\n'@",
    f"$m = @\"\nFix it\n\n{TRAILER}\n\"@\n& 'C:\\Program Files\\Git\\cmd\\git.exe' commit -m $m",
    "git commit -F note.txt",
    "Set-Location sub; git commit -F ..\\note.txt",
    "sl -Path 'sub dir'; gh pr create --title x --body-file inner.txt",
    "Push-Location 'sub dir'\ngit commit --file=inner.txt",
])
def test_attribution_guard_blocks(command: str, tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text(TRAILER, encoding="utf-8")
    for name in ("sub", "sub dir"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "inner.txt").write_text(TRAILER, encoding="utf-8")
    assert run_guard("attribution-guard", command, tmp_path) == 2


@pytest.mark.parametrize("command", [
    "git commit -m 'Fix it'", "git commit -F clean.txt", f"Select-String '{TRAILER}' log.txt",
])
def test_attribution_guard_allows(command: str, tmp_path: Path) -> None:
    (tmp_path / "clean.txt").write_text("Fix it\n", encoding="utf-8")
    assert run_guard("attribution-guard", command, tmp_path) == 0


@pytest.mark.skipif(os.name != "nt", reason="needs drive letters")
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("slash", ["/", "\\"])
def test_attribution_guard_finds_a_file_by_windows_path(tool: str, slash: str, tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text(TRAILER, encoding="utf-8")
    (tmp_path / "clean.txt").write_text("Fix it\n", encoding="utf-8")
    folder = str(tmp_path).replace("\\", slash)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for flag in ("commit -F", "commit --file"):
        assert run_guard("attribution-guard", f'git {flag} "{folder}{slash}note.txt"', elsewhere, tool) == 2
        assert run_guard("attribution-guard", f'git {flag} "{folder}{slash}clean.txt"', elsewhere, tool) == 0
    assert run_guard("attribution-guard", f'cd "{folder}"; gh pr create --body-file note.txt', elsewhere, tool) == 2


def test_bash_commands_are_not_read_as_powershell(tmp_path: Path) -> None:
    # In Bash the backslash is an escape, and Remove-Item is not a command.
    assert run_guard("destructive-guard", "Remove-Item C:\\\\ -Recurse # PowerShell", tmp_path, "Bash") == 0
    assert run_guard("destructive-guard", "rm -rf / # PowerShell", tmp_path, "Bash") == 2
