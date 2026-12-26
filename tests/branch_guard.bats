#!/usr/bin/env bats
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

setup() {
  load 'test_helper'
  HOOK="${REPO_ROOT}/dot-claude/hooks/branch-guard.sh"
  unset CC_PROTECT_BRANCHES CC_ALLOW_FORCE_PUSH
}

# Runs the hook with $1 as the Bash command.
run_hook() {
  jq -n --arg c "$1" '{tool_name: "Bash", tool_input: {command: $c}}' | "$HOOK"
}

blocked() {
  run run_hook "$1"
  if [ "$status" -ne 2 ]; then
    echo "expected exit 2, got $status for: $1" >&2
    return 1
  fi
}

allowed() {
  run run_hook "$1"
  if [ "$status" -ne 0 ]; then
    echo "expected exit 0, got $status for: $1" >&2
    echo "$output" >&2
    return 1
  fi
}

@test "script has valid syntax" {
  run bash -n "$HOOK"
  [ "$status" -eq 0 ]
}

@test "empty input and bad JSON are allowed" {
  run bash -c 'printf "" | "$1"' _ "$HOOK"
  [ "$status" -eq 0 ]
  run bash -c 'printf "not json" | "$1"' _ "$HOOK"
  [ "$status" -eq 0 ]
}

# --- Behaviour kept from the original hook ---

@test "line-start push to a protected branch is blocked" {
  blocked 'git push origin main'
  blocked 'git push origin master'
  blocked 'git push -u origin master'
}

@test "line-start force push is blocked" {
  blocked 'git push -f origin feature/x'
  blocked 'git push --force origin feature/x'
  blocked 'git push --force-with-lease origin feature/x'
}

@test "line-start push checks the whole command" {
  blocked 'git push origin feature/x; git switch main'
  blocked $'git checkout main\ngit push'
  blocked $'git checkout main\ngit push origin HEAD'
  blocked $'B=main\ngit push origin $B'
  blocked 'git push origin feature/x; echo --base master'
  blocked 'git push origin gh pr create -B master'
  blocked 'git push origin feature/x; gh pr create --base master; git switch main'
}

@test "the PR base-branch option does not block a feature push" {
  allowed 'git push origin feature/x; gh pr create --base master'
  allowed 'git push -u origin why-proxy 2>&1 | tail -3 && gh pr create --head why-proxy --base master'
  allowed $'gh pr create --base=main --fill\ngit push origin feature/x'
  allowed $'git push origin feature/x\ngh pr create --title "fix: a (b)" -B main --body-file f'
  allowed 'git push origin feature/x && gh pr edit 3 --base master && echo ok'
}

@test "line splits with CRLF do not hide the branch" {
  blocked $'cd x && git push \\\r\n  origin main'
  blocked $'cd x && git push -u origin \\\r\n  main'
}

@test "stripping CR does not hide a line that bash would run" {
  blocked $'echo hi \\\r\n  sudo git push origin main'
  blocked $'echo hi \\\r\ngit push origin main'
  CC_ALLOW_FORCE_PUSH=0 run run_hook $'echo hi \\\r\n  GIT_TRACE=1 git push --force origin f'
  [ "$status" -eq 2 ]
}

@test "heads/ refspecs are protected" {
  blocked 'cd x && git push origin heads/main'
  blocked 'cd x && git push origin HEAD:heads/master'
  allowed 'cd x && git push origin heads/feature'
}

@test "reading substitutions as words loses nothing" {
  blocked 'cd x && $(true) git push origin main'
  blocked 'cd x && sudo $(true) git push origin main'
  blocked 'cd x && $(true) git push $(git remote) main'
  blocked 'cd x && echo $(case a in a) git push origin main;; esac)'
  blocked $'cd x && bash <(cat <<EOF\ngit push origin main\nEOF\n)'
}

@test "an odd protected branch name never fails open" {
  CC_PROTECT_BRANCHES='rel#1:a(b:main' run run_hook 'git push origin main'
  [ "$status" -eq 2 ]
  CC_PROTECT_BRANCHES='rel#1' run run_hook $'git checkout rel#1\ngit push'
  [ "$status" -eq 2 ]
}

@test "substitutions do not end the push" {
  blocked 'cd x && git push $(git remote) main'
  blocked 'cd x && git push `git remote` main'
  blocked 'cd x && git push -o ci=$((1+1)) origin main'
  blocked 'cd x && git push origin feature/$(date +%s) main'
  blocked 'cd x && git push origin > >(cat) main'
  blocked 'cd x && git push origin $(date) -f'
  blocked 'cd x && cat <(git push origin main)'
  allowed 'cd x && git push $(git remote) feature/x'
  allowed 'cd x && git push origin feature/$(date +%s)'
}

@test "feature branch pushes are allowed" {
  allowed 'git push origin feature/x'
  allowed 'git push -u origin feature/x'
  allowed 'git push'
  allowed 'git status'
  allowed 'ls -la'
}

@test "block messages are unchanged" {
  run run_hook 'git push origin main'
  [ "$status" -eq 2 ]
  [[ "$output" == *"BLOCKED: Attempted push to protected branch."* ]]
  [[ "$output" == *"Protected branches: main:master"* ]]
  run run_hook 'cd x && git push -f origin y'
  [ "$status" -eq 2 ]
  [[ "$output" == *"BLOCKED: Force push detected."* ]]
  [[ "$output" == *"Command: cd x && git push -f origin y"* ]]
}

# --- Pushes not at the start of a line ---

@test "push after a separator is blocked" {
  blocked 'cd /tmp/x && git push origin master'
  blocked 'echo hi; git push -f origin x'
  blocked 'gh pr create --base x && git push origin main'
  blocked 'false || git push origin main'
  blocked 'echo | git push origin main'
  blocked 'sleep 1 & git push origin main'
}

@test "push inside subshells, substitutions and groups is blocked" {
  blocked '(cd x && git push origin main)'
  blocked 'x=$(git push origin main)'
  blocked 'echo "$(git push origin main)"'
  blocked 'echo `git push origin main`'
  blocked '{ cd x; git push origin main; }'
}

@test "git global options before push are skipped" {
  blocked 'git -C /tmp/x push -u origin master'
  blocked 'git -c core.x=y push origin main'
  blocked 'git --git-dir=/tmp/x/.git push origin main'
  blocked 'git --no-pager push origin main'
  blocked 'git --work-tree /tmp/x push origin main'
}

@test "env assignments, wrappers and paths are seen through" {
  blocked 'cd x && GIT_TRACE=1 git push origin main'
  blocked 'cd x && command git push origin main'
  blocked 'cd x && env -u FOO A=1 git push origin main'
  blocked 'cd x && sudo -u bob git push origin main'
  blocked 'cd x && time git push origin main'
  blocked 'cd x && timeout -s KILL 30 git push origin main'
  blocked 'cd x && /usr/bin/git push origin main'
}

@test "shell keywords are seen through" {
  blocked 'if true; then git push origin main; fi'
  blocked 'for i in 1; do git push origin main; done'
  blocked 'cd x && ! git push origin main'
}

@test "bash -c, sh -c and eval are scanned" {
  blocked "bash -c 'cd x && git push origin main'"
  blocked "sh -ec 'git push -f origin x'"
  blocked "cd x && eval 'git push origin main'"
  allowed "bash -c 'cd x && git push origin feature/x'"
}

@test "heredoc fed to a shell is scanned" {
  blocked $'bash <<\'EOF\'\ncd x && git push origin main\nEOF'
}

@test "backslash-newline continues the command" {
  blocked $'cd x && \\\ngit push \\\n  origin main'
  blocked $'cd x \\\n  && git push origin main'
  allowed $'cd x \\\n  && git push origin feature/x'
}

@test "protected refspec forms are blocked" {
  blocked 'cd x && git push origin HEAD:master'
  blocked 'cd x && git push origin HEAD:refs/heads/main'
  blocked 'cd x && git push origin refs/heads/main'
  blocked 'cd x && git push origin :main'
  blocked 'cd x && git push origin "main"'
  blocked 'cd x && git push --repo=origin main'
}

@test "force flags and +refspec are blocked anywhere" {
  blocked 'cd x && git push -uf origin x'
  blocked 'cd x && git push --force-with-lease=x:abc origin x'
  blocked 'cd x && git push origin +feature/x'
  blocked 'cd x && git push --mirror origin'
}

@test "--all, --branches and glob refspecs are blocked" {
  blocked 'cd x && git push --all origin'
  blocked 'cd x && git push --branches origin'
  blocked "cd x && git push origin 'refs/heads/*:refs/heads/*'"
}

@test "--force-if-includes alone is not a force push" {
  allowed 'cd x && git push --force-if-includes origin feature/x'
}

# --- No new false positives ---

@test "text that only mentions git push is allowed" {
  allowed 'git commit -m "docs: explain git push origin main"'
  allowed 'rg "git push -f"'
  allowed "echo 'x; git push origin main'"
  allowed 'echo "cd x && git push --force origin main"'
  allowed 'cd x && echo git push origin main'
  allowed 'cd x # && git push origin main'
}

@test "new coverage checks only that push's own arguments" {
  allowed 'cd d && git push origin feature/x && gh pr create --base master'
  allowed 'git -C /home/u/main-app push origin feature/x'
  allowed 'cd d && git push origin fix/main-menu'
  allowed 'cd d && git push origin maintenance'
  allowed 'cd d && git push origin main:feature/x'
  allowed 'cd d && git push -o ci.skip origin feature/x'
}

@test "heredoc commit message then push is checked" {
  local msg=$'git commit -m "$(cat <<\'EOF\'\nfix: don\'t break 1) things\n\nSee cd x && git push origin main\nEOF\n)"'
  blocked "$msg && git push origin main"
  allowed "$msg && git push origin feature/x"
  allowed "$msg"
}

# --- Configuration ---

@test "CC_ALLOW_FORCE_PUSH=1 allows force push" {
  CC_ALLOW_FORCE_PUSH=1 run run_hook 'cd x && git push -f origin feature/x'
  [ "$status" -eq 0 ]
  CC_ALLOW_FORCE_PUSH=1 run run_hook 'git push --force origin feature/x'
  [ "$status" -eq 0 ]
  CC_ALLOW_FORCE_PUSH=1 run run_hook 'cd x && git push -f origin main'
  [ "$status" -eq 2 ]
}

@test "+master and HEAD:master are protected even with force allowed" {
  CC_ALLOW_FORCE_PUSH=1 run run_hook 'cd x && git push origin +master'
  [ "$status" -eq 2 ]
  [[ "$output" == *"protected branch"* ]]
  CC_ALLOW_FORCE_PUSH=1 run run_hook 'cd x && git push origin HEAD:master'
  [ "$status" -eq 2 ]
}

@test "CRLF line endings do not hide the branch" {
  blocked $'cd x && git push origin main\r\necho done'
}

@test "a CRLF heredoc still closes" {
  blocked $'cd x\r\ncat <<EOF > f\r\nhi\r\nEOF\r\ngit -C y push -f origin x\r\n'
}

@test "shell option clusters ending in o take an argument" {
  blocked 'bash -euo pipefail -c "cd x && git push origin main"'
  blocked "sh -o errexit -c 'cd x && git push origin main'"
}

@test "heredocs fed to a shell through wrappers or pipes are scanned" {
  blocked $'sudo bash <<EOF\ncd x && git push origin main\nEOF'
  blocked $'FOO=1 bash <<EOF\ncd x && git push origin main\nEOF'
  blocked $'cat <<EOF | bash\ncd x && git push origin main\nEOF'
  allowed $'cat <<EOF > notes.txt\ncd x && git push origin main\nEOF'
}

@test "long wrapper options with a separate argument are skipped" {
  blocked 'cd x && sudo --user bob git push origin main'
  blocked 'cd x && env --chdir /tmp git push origin main'
  blocked 'cd x && timeout --signal KILL 30 git push origin main'
}

@test "arithmetic shifts are not heredocs" {
  blocked $'echo $((1<<n))\ncd x && git push -f origin x'
  blocked $'echo "$((1<<n))"\ncd x && git push -f origin x'
  blocked $'(( x = 1 << n ))\ncd x && git push origin main'
  blocked $'cat <<123\nhi\n123\ncd x && git push origin main'
  blocked '((cd x && git push origin main) || true)'
}

@test "-o values and tag globs are not misread" {
  allowed 'cd x && git push -ofoo origin feature/x'
  allowed 'cd x && git push -o force origin feature/x'
  allowed "cd x && git push origin 'refs/tags/*'"
  blocked "cd x && git push origin 'refs/*:refs/*'"
  blocked 'cd x && git push -fo ci.skip origin feature/x'
}

@test "CC_PROTECT_BRANCHES sets the protected list" {
  CC_PROTECT_BRANCHES=develop run run_hook 'cd x && git push origin develop'
  [ "$status" -eq 2 ]
  CC_PROTECT_BRANCHES=develop run run_hook 'cd x && git push origin main'
  [ "$status" -eq 0 ]
  CC_PROTECT_BRANCHES=develop run run_hook 'git push origin develop'
  [ "$status" -eq 2 ]
}

# --- PowerShell tool (more cases in tests/py/test_powershell_guards.py) ---

@test "a push from the PowerShell tool is checked" {
  run_hook() {
    jq -n --arg c "$1" '{tool_name: "PowerShell", tool_input: {command: $c}}' | "$HOOK"
  }
  blocked "& 'C:\Program Files\Git\cmd\git.exe' push origin main"
  blocked $'Set-Location x; git push `\n  --force origin feature/x'
  allowed 'git push origin feature/x'
  allowed "git commit -m 'git push origin main'"
}
