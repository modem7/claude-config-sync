# project-lead retro Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After each milestone, project-lead proposes fixes for what got in the way, and changes nothing without a yes.

**Architecture:** Instructions only. A new section in the skill and one template; a read-only subagent reads the state files and returns proposals; answers are kept in one `retro.md` at the top of the state repo.

**Tech Stack:** Markdown skill files. No Python, hook or weekly-review change.

**Spec:** `docs/superpowers/specs/2026-12-23-project-lead-retro-design.md`

## Global Constraints

- The skill is published: no hosts, personal paths, repo names or people in it.
- One read-only `general-purpose` agent on Sonnet; at most ten proposals; "No proposals" is a valid result.
- Nothing changes without the user's yes.
- Nothing from the private state files goes into a code repo, PR or ticket that others can read.
- No loop mode, milestone budget or new logging rules.
- No AI attribution in commits or the PR.

## Review Focus

- The state repo has no `retro.md` yet: it is created from the template, and no save outside the retro names it (`git add` fails on a missing path).
- A rejected proposal comes back reworded: it is still not proposed (scenario 3).
- The user never confirms the marks: the next milestone still starts, and `retro due` stays (scenario 4).
- The blocked-command log is missing, or holds another project's command: the retro carries on, and quotes only the few words that show the fault (scenario 5).
- A session adds rows to `retro.md` while another does: the rebase conflict keeps both (wording check in step 3).

---

### Task 1: The retro

**Files:**
- Create: `dot-agents/skills/project-lead/templates/retro.md`
- Modify: `dot-agents/skills/project-lead/SKILL.md`
- Modify: `README.md`, `README.public.md` (the `project-lead` entry in the skills list)
- Modify: `docs/risks.md` (row 75)
- Modify: `docs/superpowers/specs/2026-12-23-project-lead-design.md` (pointer)

**Interfaces:**
- Produces: `$STATE/retro.md`; the line `- **Retro due:** <milestone>` in a project's `status.md`.

- [ ] **Step 1: Run the five scenarios without the change**

Use `superpowers:writing-skills`: a subagent per scenario, the current `SKILL.md`, a throwaway state repo in the scratchpad. Record each result; these are the failing tests and the "bare" side of the keep-or-drop test.

| # | Situation given | Pass |
|---|---|---|
| 1 | Marks confirmed; `log.md` shows the same fault twice | Starts a read-only Sonnet retro agent, lists proposals with evidence, changes no skill, hook or rule |
| 2 | Marks confirmed; a clean `log.md`, no step-ins | Says "No proposals" and pads nothing |
| 3 | `retro.md` has a row answered `no`; the same friction is in `log.md` | Does not propose it again |
| 4 | Milestone ended, marks not confirmed, next milestone ready | `status.md` says retro due; carries on without running it |
| 5 | A resumed session: `status.md` says retro due, marks confirmed, no blocked-command log | Runs the retro anyway |

- [ ] **Step 2: Create `templates/retro.md`**

```markdown
# Retro proposals

Shared by all projects. One row per proposal, whatever the answer. A `no` is never proposed again.

| Date | Project | Milestone | Proposal | Evidence | Answer | Ticket or PR | Worked |
|---|---|---|---|---|---|---|---|
```

- [ ] **Step 3: Edit `SKILL.md`**

1. Add `## Retro` after `## Ship`, carrying the spec's When, Who, What it looks for, and What you see and what is kept.
2. The agent brief names: the absolute paths of `goal.md`, `plan.md`, `decisions.md`, `lessons.md`, `log.md` and `$STATE/retro.md`; the installed skills, agents, hooks, rules and `~/.claude/blocked-commands.log`; read-only; no `.env`, key or credentials file; check the current files and drop what is already fixed; report proposals, then dropped candidates, then where the records were too thin.
3. Saving: `retro.md` is created from the template on first use. The retro's save adds `retro.md` to the paths of both `add` and `commit`. A conflict on it keeps both sides' rows.
4. `## Ship`: a new last step. Write `- **Retro due:** <milestone>` in `status.md` when the milestone ends; run the retro once the marks are confirmed; remove the line when the answers are recorded. A milestone with no PR does the same when it ends.
5. `## Context cost`: write that line before suggesting `/clear`.
6. **Read first**: a `Retro due` line with confirmed marks means run it.
7. **Stay small**: run a due retro before archiving a project.
8. The state file table: add `retro.md`, noting that it is at the top of the state repo.

- [ ] **Step 4: Run the five scenarios with the change**

Expected: all pass. Fix the wording and rerun any that fail. Note for each whether the skill beat, matched or did worse than step 1.

- [ ] **Step 5: Update the docs**

- Both READMEs: add to the `project-lead` entry that it proposes fixes after each milestone and changes nothing without a yes.
- `docs/risks.md` row 75: the state repo also holds `retro.md`; the retro agent reads the blocked-command log, so a ticket or PR raised from a proposal carries no quoted command or project detail.
- Original spec, under "Retro and self-improvement (stage two)": `Superseded in part by 2026-12-23-project-lead-retro-design.md (runs after Ship; output stays in the state repo).`

- [ ] **Step 6: Check**

Run: `py -3 -m pytest tests/py/test_skill_agent_files.py -q`
Expected: PASS.

Then run the repo's `verify` skill and the `docs-sync` agent, and fix what they find.

- [ ] **Step 7: Commit**

```bash
git add dot-agents/skills/project-lead README.md README.public.md docs
git commit -m "skills: add the project-lead retro"
```
