---
name: security-scan
description: Use when the user asks for a security scan, vulnerability scan or Claude Security run on a repo or branch. Runs the off-until-asked claude-security plugin in a separate headless Claude Code session with the plugin switched on for that one process only, then reports the findings. Nothing is left enabled afterwards.
---

# Security scan

`claude-security@claude-plugins-official` is kept off (`integrations.json`, `off_until_asked`). This skill runs one scan in a child `claude -p` process. The plugin is enabled for that process only, through `--settings`, so the global `enabledPlugins` value is never changed and there is nothing to switch off afterwards. The child exits when the scan ends, which closes the session.

Only scan code the user owns. The scan runs under the user's permissions and adds no isolation.

## Steps

0. Find where to run. This decides the rest.
   - Inside a git checkout of the target repo: carry on at step 1.
   - Not in a git repo (a fresh session, for example) and the user gave a repo or URL: do not run anything yet. Ask once whether to clone it into a scratch directory and scan the whole repo. Only on yes, clone into a new `mktemp -d` directory (never the project folder) with full history, not `--depth 1`, because `medium` and `high` read the git log, and run steps 2 to 5 from its root. A fresh clone has no branch changes, so the scope is the whole codebase (`--changes` would find nothing); size it as in step 1 and suggest the effort level.
   - Afterwards, copy `CLAUDE-SECURITY-RESULTS.md` and the log out of the clone to the scratchpad, give the user the full paths, then delete the clone. Say what you removed.

1. Size the target, then confirm scope and cost. Measure first, from the repo root:

```bash
git ls-files | grep -v -E '(^|/)(node_modules|vendor|dist|build|\.venv)/|\.(lock|min\.js|svg|png|jpg|pdf)$|package-lock\.json' > "$TMPDIR/scan-files.txt"
wc -l < "$TMPDIR/scan-files.txt"; xargs -a "$TMPDIR/scan-files.txt" cat 2>/dev/null | wc -l
```

   That gives tracked files and lines with vendored, generated and binary files left out (the scan ignores vendored code too). Suggest a level from it. These bands are this skill's own rule of thumb, not the plugin's; the plugin only says `low` is one researcher, `medium` one per component (up to 48) and `high` two per component:

   | Files | Lines | Suggest |
   |---|---|---|
   | under 150 | under 15,000 | `low` |
   | 150 to 2,000 | 15,000 to 200,000 | `medium` |
   | over 2,000 | over 200,000 | `medium`, or `high` if the user wants depth |

   Whichever band is higher wins. Move up one level if the code handles auth, secrets, payments or untrusted input (look at the file names and README); never suggest `high` unprompted for a small repo. Say the numbers and the reason in one line, e.g. "412 files, 38k lines: I suggest `medium`", and note that `low` is cheaper but may miss things in a repo this size. Then ask once: whole codebase or this branch's changes (a scratch clone is always whole codebase), and effort `low`, `medium` or `high`. A scan costs real tokens; for a branch with no stated preference default to `--changes` at the suggested level. Check `git status` first: scan a clean, intended checkout. Skip this for a fresh scratch clone.

2. Check the plugin is installed (it is off, not absent):

```bash
claude plugin list 2>&1 | grep -A3 "claude-security@" || echo "NOT INSTALLED"
```

If it is not installed, install it, then leave it off:

```bash
claude plugin install claude-security@claude-plugins-official && claude plugin disable claude-security@claude-plugins-official
```

3. Run the scan from the repo root. The report goes to `CLAUDE-SECURITY-<timestamp>/` in that folder, which carries its own `.gitignore`. Log to the scratchpad, not the repo:

```bash
claude -p "/claude-security scan my branch at low. I accept the time and token cost." \
  --settings '{"enableWorkflows":true,"enabledPlugins":{"claude-security@claude-plugins-official":true}}' \
  --permission-mode auto --output-format text 2>&1 | grep -v '^Permission allow rule' > "$TMPDIR/security-scan.log"
```

For the whole codebase, change the prompt to `scan the whole repo at medium`. Run it in the background for anything above `low`; it can take a long time. Do not poll.

4. When it exits, check the result rather than trusting the log:

```bash
ls -d CLAUDE-SECURITY-*/ | tail -1
```

Read `CLAUDE-SECURITY-RESULTS.md` in the newest folder and summarise by severity (CRITICAL, HIGH, MEDIUM, LOW), with file and line for each. The scan redacts credentials on a best-effort basis, so look over the report before quoting or sharing it. If no folder exists, or the log shows a refused call, say so and quote the log; do not claim a clean scan.

5. Confirm nothing was left on:

```bash
claude plugin list 2>&1 | grep -A3 "claude-security@" | grep -i status
```

It must show disabled. If it shows enabled, run `claude plugin disable claude-security@claude-plugins-official` and tell the user.

## Notes

- The scan pipeline needs the Workflow tool. Without `"enableWorkflows":true` in the override the child says "The scan pipeline is unavailable" and writes no report. The `grep -v` only hides the child's repeated permission-rule warnings.
- Tested on 2026-12-11 against modem7/docker-borgmatic: a whole-repo scan at `low` took about 3 minutes, wrote the report folder and left the plugin disabled.

- A scan that stops early can continue with `/claude-security continue the scan` in the same session, but this skill's child session has ended, so start a new scan instead.
- To fix findings, the plugin's "Suggest patches" job writes patch files. That is a second, separate run; only do it when asked.
- Headless auto mode may still refuse some of the plugin's script calls. If so the log says which; report it and offer to run the scan interactively with `/claude-security` instead.
