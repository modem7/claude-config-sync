# Claude confidence: state how sure, act on it

Status: plan (issue 255; it and the follow-up issues below are in the private source repo). Nothing here is built yet; the follow-up issues at the end carry the work.

## Problem

Claude hands over a decision or a script with the same assurance whether it checked it or guessed. A weak result (an unverified assumption, a script never run, a guessed API) is found later, at review, in CI or in production. Nothing today compares one handover with another, so nothing can act on the difference.

## Decisions in short

| Question | Decision |
|---|---|
| Mechanism | One short always-on rule. Wire `verify` and the "say when it is done" instruction into it. No new agent, no skill, no hook in phase 1. |
| Score format | Three bands, `high`, `medium`, `low`, each defined by the checks done. No percentages. |
| Producing the score | A rubric of evidence with caps. The line must name the evidence. |
| Threshold | `high` to present as final. Below it: rethink, at most 2 rounds, then stop and say so. A risky tier also needs an independent review for `high`. |
| What is exempt | Reads, answers from knowledge, trivial or mechanical edits, chat. |
| Enforcement | Prompt-level, measured. A warning hook only if the measurement shows the rule is ignored. |
| Calibration | The periodic transcript review reads the `Confidence:` lines and the outcomes. No separate log, and Claude writes nothing. |
| Trial | Four weeks of scoring without acting on it, then keep, change or drop on numbers. |

## 1. Mechanism: a rule first

Options compared:

| Option | For | Against |
|---|---|---|
| Rule in `dot-claude/rules/` | Always in context at the moment of scoring; cheap to write; synced to every machine and kept out of the public mirror; easy to remove. | Costs tokens every session; instruction only. |
| Skill | Loads only when used; can hold a long rubric. | Skills trigger unreliably, so the score would be skipped exactly when forgotten. The rubric must be visible when Claude writes the score, so loading it on demand defeats the purpose. A new skill must also pass the keep-or-drop test in `docs/agents.md`. |
| Agent | Separate context. | It would mostly repeat `advisor`, `code-reviewer`, `shell-reviewer` and `audit`, which already are the evidence sources. |
| Hook | The only thing that can enforce. | Brittle: it can check that a line exists, not that it is true, and a token `high` passes it. |
| `CLAUDE.md` section | Always loaded, synced. | The rule file does the same job and keeps the topic in one removable file. Only a one-line pointer goes in `CLAUDE.md`. |
| Command | Manual. | Nobody runs it on every handover. |

Recommendation: **the rule**, plus two small edits that point at it: one sentence in "Say when it is done" in the global `CLAUDE.md`, and a final step in the `verify` skill that turns the checks it ran into the band. This differs from the suggestion in the issue comments (rule plus skill): the rubric is about 8 lines and the rethink procedure is 4, so a skill adds a trigger risk and no saving. Add a skill later only if the rule grows past about 250 words.

Constraints met: the rule file is not in `PATHS` in `claude_sync/publish.py`, so it may be specific to this setup. The `verify` skill is not published. Nothing generic needs to ship in `dot-claude/` or `dot-agents/`.

## 2. What gets a score

Score at a **handover point**, not in every message:

1. A claim that something is done, fixed or working.
2. An artefact handed over to run: a script, hook, config or workflow change.
3. A decision the user will act on: a design choice, a root-cause diagnosis, a recommendation.

Exempt (no score, no ceremony):

- Reading, searching, listing, explaining, answering from stable knowledge.
- Edits of a few lines to prose or docs, renames, formatting, a typo, mechanical changes where the diff is the proof.
- Conversation and clarifying questions.

If unsure whether it is exempt, it is exempt. The rule must not make a small task longer.

Risky tier (stricter threshold), based on the "hard code" row of the model table in the global `CLAUDE.md` (hooks, data loss, security, concurrency, cross-platform), plus sync capture and apply and anything outward-facing:

- data loss or overwrite (delete, force push, mirror apply, migrations)
- security, secrets, permissions, hooks
- sync capture and apply
- concurrency and cross-platform behaviour
- anything outward-facing (PR, message, publish, deploy, a post on the user's behalf)

A project may add its own risky paths in its `CLAUDE.md`. That is the configuration point: no new settings file.

## 3. Score format and rubric

One line at the handover:

```text
Confidence: high. Ran pytest (412 passed) and the docs-sync agent; no open assumptions.
Confidence: medium. Not run on Windows; assumes `gh` 2.40+ (unverified).
```

Bands, defined by evidence rather than feeling:

| Band | Means |
|---|---|
| `high` | Run or tested for real and it passed; every claim about a library, API or CLI checked against a current source (Context7, the tool's own `--help`, the file itself); no open assumption. Risky tier: also an independent review with no unresolved finding. |
| `medium` | Reasoned and partly checked. At least one assumption open, or one check not run. The line lists them. |
| `low` | A guess, a skipped or failing check, or something the user must decide first. The line says what is missing. |

Caps (the main guard against inflation; the lowest cap wins):

- Never run or tested: at most `medium`.
- A claim about an external library, API or CLI not checked against a current source: at most `medium`.
- Risky tier with no independent review (`advisor`, `code-reviewer`, `shell-reviewer`): at most `medium`.
- A check that was skipped, or `verify` not run where the repo has it: at most `medium`.
- A check that failed and was not fixed: `low`.
- Any listed assumption not yet verified: at most `medium`.

Why bands and not percentages: a self-reported 88% against 93% is false precision, and a number can be written without evidence. Bands tied to checks can be audited from the transcript. The percentage idea survives as a mapping: `high` is the "90 to 95%" the issue asks for, but only because the checks are in. Calibration (section 6) later says what each band actually delivers.

Unknowns are part of the output: a `medium` or `low` line lists its open assumptions, so a rethink resolves named items instead of re-guessing.

## 4. Thresholds and actions

| Tier | Needed to present as final | Below it |
|---|---|---|
| Exempt | nothing | nothing |
| Standard | `high` | Rethink. |
| Risky | `high`, with independent review | Rethink. Do not take the risky action (commit, push, apply, delete, publish) until `high`, or the user says to go ahead. |

Rethink procedure:

1. List the open assumptions and missing checks.
2. Resolve the cheapest first: run it, read the source, query the docs, run `verify`. Ask for an independent review when the tier calls for it or when `medium` stays after local checks.
3. Re-score from the new evidence, not from a changed mind.
4. At most **2 rounds**. Then stop looping: present the result with its band and the open items, and ask the user the one question that unblocks it. A standard-tier `medium` handed over this way is fine; it is labelled, not hidden. Never go on to a risky action on a `low` or `medium`.

At `high`, proceed and state the line. No rethink, no extra review.

Configuring the threshold: the table lives in the rule file, so a stricter or looser setting is an edit to one place. A project raises a path to risky in its own `CLAUDE.md`. There is no per-run switch.

## 5. Enforcement

- **Phase 1: prompt level.** The rule, the `verify` step and the "say when it is done" sentence. `verify` is where the band is easiest to make honest: its output lists the checks run, and the final line maps them onto the caps above, so the score comes from the proof rather than a separate self-assessment.
- **Measure, do not guard.** The weekly review reads the lines (section 6) and reports compliance: the share of handover points that carry a line.
- **Phase 2, conditional: a warning hook.** Only if compliance after the trial is below 80%, add a `Stop` hook that warns (it does not block) when the last turn claimed done and carries no `Confidence:` line. Blocking is rejected: a hook can test that a line exists, not that it is true, so it would reward a token `high`. Hooks ship to the public template, so it must be generic (no setup-specific logic) and follow the hook row in `docs/doc-map.md` and `docs/risks.md`.

## 6. Calibration

Aim: show whether `high` really fails less than `medium`, and where overconfidence is.

Decision: **no separate log.** Claude does not write one (it would cost tokens, be forgotten, and be gamed). The private periodic transcript review already reads every main session, already finds corrections, interrupts and rejected tool calls, and already redacts and filters. It gains one extractor and one table.

- **Input:** `Confidence: <band>` lines in assistant turns, with session and time.
- **Outcome labels**, heuristic and noisy on purpose, each from a signal the review or `gh` already has: `held` (no correction after the line, and CI passed on any PR from it), `reworked` (a correction, an interrupt or a CI failure after the line), `reverted` (a later revert commit, optional).
- **Output:** a table of band by outcome with counts and `n`. Counts only, nothing sensitive.
- **Where it lives:** nowhere new. Transcripts are the source. Nothing is written into a project.
- **Small numbers:** one user produces few handovers a week. A band with fewer than 20 samples is reported as inconclusive, and thresholds are not changed on it.
- **Timing:** built only after the review's first real run has succeeded, so it extends a job known to work. The extractor details belong to the private job and are in the follow-up issue.

## 7. Cost

- The rule is capped at about 250 words, loaded each session. That is a fixed cost, and it counts against the per-session overhead work already done; it is the main price of the system.
- A score line is about 25 to 40 tokens, only at handover points.
- Rethink rounds and independent reviews are real spend, so they are limited: only when the band is below the threshold, at most 2 rounds, and a second-model review only in the risky tier or when `medium` persists.
- A small task costs nothing: it is exempt.

Measured in the trial against a baseline (`usage-audit` skill, tokens per task).

## 8. Trial and the definition of done

Run the rule for four weeks with a trial line at its top: score and state it, but do not rethink on it. Removing that line starts enforcement, so there is no new switch to build.

Keep it if, after four weeks:

1. Compliance is at least 80% of handover points.
2. The `high` band has a clearly lower `reworked` rate than `medium` and `low` combined (each band with at least 20 samples; otherwise extend the trial).
3. Tokens per task have not risen by more than 5% against the baseline.
4. Fewer scripts and hooks needed rework than in the four weeks before, by the same measure.

If it fails these, drop or shorten it, as `docs/agents.md` says for any new skill or agent. If compliance alone fails, add the warning hook once. A system that cannot show it helps is removed.

## Risks of the system itself

- **Inflated scores.** A bare `high` with no evidence. Mitigation: the line must name the evidence, the caps, and calibration, which exposes a band that fails as often as the one below it.
- **Theatre.** A score replacing a check. Mitigation: the score is derived from checks run, and a `high` needs them.
- **Ceremony creep.** Mitigation: exempt list, handover points only, the rule's word cap, the trial metric on tokens.
- **Rethink loops.** Mitigation: 2 rounds, then ask.
- **Rule goes stale or is ignored.** Mitigation: compliance is measured weekly.

## Out of scope

A dedicated agent, a skill (until the rule outgrows its cap), a blocking hook, percentages, per-run threshold switches, scoring subagent output, and a separate calibration store.

## Follow-ups

Tooling check: the shared tooling repo holds PDF, lint, CI and image tools and nothing that fits, so no tooling issue is raised.

- Phase 1, the rule, the `verify` step and the `CLAUDE.md` sentence, in trial mode: issue 276.
- Calibration extractor and table in the weekly review, after its first run: issue 277.
- Trial review after four weeks, and the keep, change or drop decision, with the conditional hook: issue 278.
