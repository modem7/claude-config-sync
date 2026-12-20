---
name: usage-audit
description: Use when the user asks about token use, Claude Code cost, ccusage, or whether the token-optimisation changes (18 Oct 2026) worked. Runs ccusage here and reports cost per day, top sessions and model mix against a baseline.
---

# Usage audit

Run the commands yourself; do not ask the user to paste output. ccusage figures are list-price estimates, not what the plan charges, and cover this machine only.

## Steps

1. Get the data as JSON into a file (`npx` prints notices that break parsing). `jq` and `$TMPDIR` may be missing on Windows: use `mktemp -d` and Python.

```bash
d=$(mktemp -d); npx -y ccusage@latest daily --json --since 20261008 2>/dev/null > $d/daily.json
npx -y ccusage@latest session --json --since 20261008 2>/dev/null > $d/session.json
```

2. Daily JSON: `.daily[]` has `period` (the date, not `date`), `totalCost`, `modelBreakdowns[]` (`modelName`, `cost`). Session JSON: `.session[]` has `period` (id), `totalCost`, `modelsUsed`, `metadata.lastActivity`. Report cost per active day for the period asked (default last 7 days), the three dearest days and sessions with models, and the model mix.
3. Delete `$d` when done.

## Baseline (Claude-Code VM, before the change, 8 to 18 Oct)

About $29 a day over 11 days ($321 in 180 sessions; Opus in 16, Sonnet in 166). Top 3 sessions were 29% of spend, top 10 were 56%; the dearest read about 291M cache tokens.

## How to read the result

- The baseline came from another machine and ccusage counts each subagent as its own session, so compare cost per active day, not session counts or top-3 share.
- The 18 Oct changes: Sonnet default with an Opus advisor, compaction window 300000, github and context7 MCP denied, trimmed plugins, split memory, context warnings at 120k, 180k and 225k. From 10 Dec the default is `opusplan`; report data from before and after 10 Dec separately.
- Spend is driven by days with many long sessions re-reading cache. Say what is verified and what is not (ccusage cannot say what a session did). Do not claim a saving the numbers do not show.
