# Config health check

An on-request config health check.

## Intent

One command, run when asked, that says what in this machine's Claude setup needs pruning or fixing. It reports and changes nothing.

## Approaches

1. **Skill plus script (chosen).** A script does the countable checks, the session judges overlaps and contradictions. Repeatable and cheap; there is code to test.
2. **Skill only.** Quickest to build; dearer each run and counts vary.
3. **Extend the weekly review.** Reuses the most code; judging contradictions would change what that job sends out.

## What gets built

`dot-agents/skills/config-health/` with `SKILL.md` and `health.py` (standard library, Linux and Windows). Run as `/config-health`.

### Checked

The installed skills, agents, hooks and rules under `~/.claude` and `~/.agents`, plus the global `CLAUDE.md`.

| Check | Done by | Flags |
|---|---|---|
| Unused | script | Skills (not the app's own `synced/` copies) and agents with no call in 28 days (`--days`), counting Skill and Agent tool calls and typed `/name` commands in this machine's transcripts. Enabled plugins whose skills and agents had no call. |
| Too long | script | `SKILL.md` over 500 lines, a skill description over 1536 characters, `CLAUDE.md`, a rule or an agent over 200 lines. |
| Dangling | script | A hook in `settings.json` whose script is missing; a hook script nothing refers to; a skill's link to a file it does not have; a mention of a `~/.claude` path that does not exist. |
| Overlap, contradiction | the session | Read from the descriptions, `CLAUDE.md` and rules. Each finding quotes both sides with file and line. |

The skill also reads the newest saved weekly review report, if there is one, as extra context for the judged findings. It says when there is none.

### Output

A short report in chat: findings by check, each with the evidence and a suggested action. "Nothing found" is a valid result. No file is edited.

## Non-goals

- Fixing or deleting anything.
- Reviewing the contents of plugin skills or project `.claude/` folders.
- Judging a hook "unused": one that never blocks may be working.
- Running on a schedule, or calling `claude -p`.

## My calls (change any)

- **`subagent-activity.log` is not used.** It was suggested as a source, but most of its entries have no agent name. Transcripts are the better source.
- **The script does not import `weekly-review/`.** That folder is private and may be absent; the skill is published to the public template.
- A count of zero means "no call seen on this machine", and the report says so.

## Tests

`tests/py/test_config_health.py`: a fake HOME with one planted fault per script check, and a clean one that reports nothing.

## Docs

The skills lists in both READMEs and whatever else `docs/doc-map.md` lists for adding a skill.
