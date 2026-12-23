# project-lead: the retro (stage two, part one)

> Superseded in part (2026-12-23): each retro is also recorded in one `Project-lead retros` ticket in the config repo, so its output no longer stays only in the state repo.

Status: approved, 2026-12-23. Tracked in issue 306. Builds on `2026-12-23-project-lead-design.md`, "Retro and self-improvement".

## Intent

After each milestone, project-lead looks at what got in the way and proposes fixes to the skills, agents, hooks and rules. You decide each one. The aim is that the same friction does not come back.

## Goals

- At most ten proposals per milestone, each with its evidence and one change.
- "No proposals" is a normal result.
- Nothing changes without your yes.
- The one that did the work does not judge it.

## Non-goals and anti-goals

- Loop mode and the milestone budget: left on issue 306 until a project needs them. The two finished projects showed no need.
- No Python, hook or weekly-review change.
- Failure even if it "works": it pads the list, repeats a rejected proposal, or holds up the next milestone.

## Constraints

- The skill is published in the public template, so it stays generic.
- Nothing from the private state files goes into a code repo, PR or ticket that others can read.

## Approaches

1. The lead does it. Cheapest, but it grades its own work.
2. **A fresh subagent reads the state files (chosen).** One extra agent run per milestone; it knows only what was written down.
3. Extend the weekly review. One place for proposals, but Python work and weekly rather than per milestone.

## Design

### When

After you have confirmed the step-in marks at the end of Ship. A milestone that ends without a PR gets it when it ends. If the marks are not confirmed yet, it waits, and the next milestone carries on.

When a milestone ends, the lead writes `retro due: <milestone>` in `status.md` before it suggests `/clear`, and removes it once the answers are recorded. A resumed session that finds it, with the marks confirmed, runs the retro.

### Who

One read-only `general-purpose` agent on Sonnet. It gets the absolute paths of `goal.md`, `plan.md`, `decisions.md`, `lessons.md`, `log.md` and the state repo's `retro.md`, and may read the installed skills, agents, hooks and rules, and the hooks' blocked-command log (`~/.claude/blocked-commands.log`, if there is one; the trial's best find came from it). That log holds commands from every project: quote only the few words that show the fault.

### What it looks for

- Gaps: a prompt used a third time, a manual step, a correction that keeps coming.
- Poor performers: a skill or agent that did not trigger or did badly, a wrong model, a hook that blocked good work or missed bad work, an ignored rule.

It keeps a proposal only if it can cite a file and row, and a capable agent with the current instructions would still fail this way. A new `CLAUDE.md` rule needs evidence from two milestones or sessions.

### What you see and what is kept

The lead shows the list in chat and asks yes, no or later for each. Every proposal and answer goes in one `retro.md` at the top of the state repo, shared by all projects, because most friction comes from shared skills and hooks:

| Date | Project | Milestone | Proposal | Evidence | Answer | Ticket or PR | Worked |
|---|---|---|---|---|---|---|---|

- **Yes:** search open and closed tickets in your config repo and add to an existing one, else raise a ticket, or a PR if small. Ask where that repo is if nothing says.
- **No:** never proposed again, in any project.
- **Later:** may come back with new evidence.

The skill's save block gains this file in its `add` and `commit`. Two sessions adding rows at once is an ordinary rebase conflict: keep both.

The next retro fills in `Worked` for accepted proposals that have landed: did the friction recur?

Changes that come out of it follow the existing rules: keep-or-drop test (`docs/agents.md`), tests for hooks, and `integrations.json` before anything is removed or disabled.

## Trial before building

Run the retro brief by hand on the records of the two finished projects. You judge whether the proposals are worth having. If they are filler, change the brief or drop the feature before writing any of it. Thin logs found this way are noted; no new logging rules until then.

## Deliverables

- A retro section in `dot-agents/skills/project-lead/SKILL.md`, replacing nothing else.
- `templates/retro.md`.
- A pointer from the original spec to this one.
- Any doc that `docs/doc-map.md` says the change touches.

## Done when

Scenario tests (subagents, throwaway state repo) show: it proposes a change without making it; a clean log gives no proposals; a rejected proposal does not come back. The keep-or-drop comparison with a bare run is recorded.

Result, 2026-12-23: without the change none of five dry runs ran a retro; with it all five passed. The clean-log and rejected-proposal cases ran the retro agent from the skill's brief rather than through the lead.

## Changes from the original spec

- The retro runs after Ship, not before, so the step-in marks are confirmed.
- Its output stays in the state repo, not in the PR.

## Calls made for you (check these)

- Sonnet for the retro agent, since you vet every proposal.
- A shared `retro.md` rather than a section in `decisions.md`, which is per project and read every session.
- From the research list on issue 306: cite evidence, the "would it still fail" test, two sessions before `CLAUDE.md`, and following up accepted proposals.
- Duplicates are caught by the ticket search, not by reading weekly-review output.

## Left to the builder

The wording of the skill, the template and the agent brief.
