---
name: security-scan
description: Use when the user asks for a security scan, vulnerability scan or Claude Security run on a repo or branch. Runs the off-until-asked claude-security plugin in a separate headless Claude Code session with the plugin switched on for that one process only, then reports the findings. Nothing is left enabled afterwards.
---

# Security scan

`claude-security@claude-plugins-official` is kept off (`integrations.json`, `off_until_asked`). This skill runs one scan in a child `claude -p` process. The plugin is enabled for that process only, through `--settings`, so the global `enabledPlugins` value is never changed and there is nothing to switch off afterwards. The child exits when the scan ends, which closes the session.

Only scan code the user owns. The scan runs under the user's permissions and adds no isolation.

## Steps

1. Confirm the target and cost. Ask once: whole codebase or this branch's changes, and effort `low`, `medium` or `high`. A scan costs real tokens; default to `--changes` at `low` if the user has no preference. Check `git status` first: scan a clean, intended checkout.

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
  --settings '{"enabledPlugins":{"claude-security@claude-plugins-official":true}}' \
  --permission-mode auto --output-format text > "$TMPDIR/security-scan.log" 2>&1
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

- A scan that stops early can continue with `/claude-security continue the scan` in the same session, but this skill's child session has ended, so start a new scan instead.
- To fix findings, the plugin's "Suggest patches" job writes patch files. That is a second, separate run; only do it when asked.
- Headless auto mode may still refuse some of the plugin's script calls. If so the log says which; report it and offer to run the scan interactively with `/claude-security` instead.
