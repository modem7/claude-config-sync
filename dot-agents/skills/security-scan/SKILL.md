---
name: security-scan
description: Use when the user asks for a security scan, vulnerability scan or Claude Security run on a repo or branch. Default: runs the review as in-session subagents, so the work bills whichever account the desktop app is on. A headless `claude -p` run (off-until-asked claude-security plugin, switched on for that one process only) is an opt-in for a machine whose CLI login is the intended account, and starts with `claude auth status`. Also runs the Cloudflare security-audit skill (multi-phase audit with independently checked findings) on request, fetched fresh each run, through its native-subagent route, with Docker never run locally (the worker has none for jobs, and cannot run agents).
---

# Security scan

`claude-security@claude-plugins-official` is kept off (`integrations.json`, `off_until_asked`).

## Which account pays: in-session by default

A headless `claude -p` child bills the CLI's own login, which is static and can differ from the account the desktop app is on (the user switches accounts in the app). A fan-out through `claude -p` has hit the CLI account's weekly limit while the desktop account was fine. So agent work runs as **in-session subagents** (the Agent tool, `general-purpose`), which bill the account the session is on. Do not fan agent work out through `claude -p`, and do not offer a CLI re-login as the fix: it only matches until the next account switch.

- **Default (in-session path):** the section "In-session scan" below. No `claude -p` child.
- **Opt-in headless path:** the "Steps" below, only when the user asks for it or says this machine's CLI login is the intended account. Before it starts, run `claude auth status`, tell the user which account the run will bill, and wait for a yes. Never log out or change the CLI login.

Only scan code the user owns. The scan runs under the user's permissions and adds no isolation.

## Which scanner

Ask once, unless the user already named one: Claude Security (the in-session scan, or the headless steps below on opt-in) or the Cloudflare `security-audit` skill (section "Cloudflare security-audit mode", after the Notes). Claude Security is the default and the cheaper one. Cloudflare is slower and costlier (about $17 to $51 and 1 to 2.5 h for a medium repo at effort `medium`) but verifies every finding with a second agent and can go deeper.

## Headless steps (opt-in, bills the CLI login)

Use these only on the opt-in path above, after `claude auth status` has been reported and accepted.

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

## In-session scan

Same scoping as headless steps 0 and 1 (find where to run, size the target, confirm whole repo or branch changes and level, check `git status`). Then, in this session and without installing or enabling the plugin:

1. List the in-scope files (the `scan-files.txt` from step 1, or the branch's changed files for `--changes`) and group them into components: a directory or service each. `low` is one group for the whole scope, `medium` one per component, `high` two reviewers per component with different focus (for example auth and input handling versus secrets and dependencies). Cap at 12 subagents at once and batch the rest; tell the user the count and the cost before starting.
2. Start one `general-purpose` subagent per group through the Agent tool, in parallel, with `model` set to the one the user chose (default: the session's). Each prompt says: READ-ONLY, never edit, write, delete or run the target's code; review the named files for security defects (injection, authn/authz, secrets, unsafe deserialisation, SSRF, path traversal, crypto misuse, dependency and CI risks); report each finding as severity, `file:line`, the defect, how it is reached and a one-line fix idea; say "no findings" rather than invent one.
3. Collect the reports. Start a second round of `general-purpose` subagents, one per CRITICAL or HIGH finding, whose prompt asks them to try to refute it from the code (is the input attacker-controlled, is the path reachable) and answer `confirmed` or `refuted` with the lines they read. Drop refuted findings and say how many.
4. Summarise by severity with file and line, say these are model claims from reading code, and write the report to the scratchpad (never the repo), giving the user the full path.

Nothing is left enabled and no child process exists, so there is nothing to clean up.

## Cloudflare security-audit mode

Source: <https://github.com/cloudflare/security-audit-skill> (MIT). Nothing from it is stored in this repo or synced: fetch it fresh each run, so it is current and the scratch copy is removed afterwards. Only audit code the user owns.

**Docker is never local, and the worker cannot run agents.** This PC has no Docker: never run `docker` here or install Docker Desktop. The claude-work worker (`linux-run`, five verbs, no secrets, no model credentials) is the only place for Docker, but a job there has no Docker socket, so it cannot run upstream's `docker build` or `containers/run.sh`, and it cannot run `claude -p` either. So the agent work runs in this session, read-only on the target, as native subagents (step 3), which bill the account the session is on. Upstream's container kit is not used. Anything in a run that needs Docker or Linux (the six-phase audit's sandbox for target code) goes through `linux-run` (`linux_run.py doctor` first; if `LINUX_RUN_HOST` is unset or the worker does not answer, say so and stop, with no local fallback). Never send a model API key to the worker. If the user insists on the container kit, stop: it needs a Docker-capable host and a key, which is the user's call.

1. Choose the workflow and ask once. Unit review or diff review (the default) runs no target code and needs no Docker. Use the six-phase audit only if the user asks for sandboxed reproduction; its sandbox must run on the worker via `linux-run`, never locally; where that is not possible, findings stay `needs_validation`. The upstream skill asks before it starts agents; relay its estimate (agents, time, cost) to the user before saying yes.
2. Fetch it into a new scratch directory (never the project folder or the target repo) and install a copy with links resolved, as upstream says:

```bash
W=$(mktemp -d); git clone --depth 1 https://github.com/cloudflare/security-audit-skill.git "$W/src"
git -C "$W/src" rev-parse HEAD            # record this commit in your report
mkdir -p "$W/run/.claude/skills" "$W/out"
cp -rL "$W/src/skills/security-audit" "$W/run/.claude/skills/security-audit"
```

3. **In an agent session (default).** Upstream's `UNIT-REVIEW.md` has an "In an agent session" route: the session itself follows the skill and starts the reviewers as native subagents (Agent tool, `general-purpose`, read-only instructions in each prompt). Read `$W/src/skills/security-audit/SKILL.md` and `UNIT-REVIEW.md` and follow that route from this session, with the target by path and `$W/out` as the output directory; do not run `run-agents.cjs --harness claude`, which starts `claude -p` children that bill the CLI login. The target is read, never written; only `$W/out` is written. Tell the user the agent count, time and cost estimate before starting.

   **Opt-in headless route** (`run-agents.cjs --harness claude`, or the command below), only when the user asks or says this machine's CLI login is the intended account: first run `claude auth status`, tell the user which account the run will bill, and wait for a yes. Run Claude Code from `$W/run`, outside the target, so the target's own instructions and settings do not load (a headless run needs a permission mode that lets it read the target and write `$W/out`; do not use a mode that allows writes to the target):

```bash
cd "$W/run" && claude -p "security audit $TARGET_REPO, output to $W/out, at medium effort" \
  --add-dir "$TARGET_REPO" --permission-mode auto --output-format text > "$W/out/run.log" 2>&1
```

   Run it in the background; do not poll. For high-stakes code upstream suggests a second unit pass or two runs merged with `final-report.cjs --also`; offer it, do not assume it.
4. Read `$W/out/.../FINAL-REPORT.md` (or `REPORT.md` for six-phase) and summarise by severity with file and line, the verdicts (`confirmed` or `unclear`) and the "Facts for the owners" questions. Findings are model claims from reading code, not proof; say so. Copy the report folder out of `$W` to the scratchpad and give the user the full path: the report lists unfixed defects, so keep it private.
5. Remove `$W`. If a worker session was used, run `linux_run.py end` for it.

Not yet tested end to end here. If a subagent cannot read the skill or refuses calls, report it and say so rather than claiming a clean audit.
