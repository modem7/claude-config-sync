# Doc map

Which doc to update for each kind of change. Read it before opening a PR, then run the `docs-sync` agent on the branch to check nothing was missed.

## The docs

| Doc | Role |
|---|---|
| `README.md` | Full README for this repo: what the tool does, usage, synced paths, profiles, plugins. |
| `README.public.md` | README for the public template, published as its `README.md`. Shared sections stay identical to `README.md`; differences are only for private or personal content. |
| `CLAUDE.md` | Rules for Claude working in this repo. |
| `AGENTS.md` | Pointer to `CLAUDE.md` for other coding agents. |
| `CONTRIBUTING.md`, `.github/PULL_REQUEST_TEMPLATE.md` | Contributor process. |
| `docs/risks.md` | Failure modes, each with its guard and test. |
| `docs/runbook.md` | Step-by-step procedures. |
| `docs/agents.md` | Reference for the shared agents. |
| `docs/python-port.md` | The Python entry points and shims, and a record of the deliberate differences from the old bash. |
| `docs/windows-manual-test.md` | Steps to run by hand on a Windows machine for the Windows-only code paths CI does not cover, and what CI does and does not show. |
| `docs/superpowers/` | Dated design specs and plans. A record: add a note if superseded, do not rewrite. |
| `dot-claude/CLAUDE.md` | Global instructions synced to every machine. |
| `machines/<profile>/NOTES.md` | Private notes for one machine profile. Never published. |
| `private/` | Repo-wide private notes. Never published. |
| `weekly-review/README.md` | Private weekly review job. Never published. |
| `.claude/skills/verify/SKILL.md`, `.claude/skills/verify/worker-pytest.sh` | The checks to run before a change is called done, and the script that runs the full suite on the Linux worker. Never published. |

## Change to docs

| When you | Update |
|---|---|
| Add, remove, rename or change a shared agent | `docs/agents.md` (row and note), the agents paragraph in `README.public.md`, any mention of that agent in `dot-claude/CLAUDE.md`. |
| Add, remove or change a profile agent | The profile's `NOTES.md`. If it overrides a shared agent, diff the two. |
| Add or remove a skill | The skills paragraph in `README.public.md`, the profile `NOTES.md` for profile skills, and the whitelist in `claude_sync/publish.py`. |
| Add or change a command, flag or env var | Usage text (`USAGE` in `claude_sync/cli.py` and `claude_sync/install.py`), the installer messages, the usage sections of both READMEs, `docs/runbook.md`, `docs/risks.md`, and the tests. |
| Change sync flow, branches, env vars or failure messages | `USAGE` in `claude_sync/cli.py`, the installer messages in `claude_sync/install.py`, both READMEs, `CLAUDE.md` "How it works" and Rules, `docs/runbook.md`, `docs/risks.md`, the tests, a superseded note on the affected spec, and the sync-flow diagram (`docs/images/sync-flow.svg`, `sync-flow-dark.svg`, edited by hand) with its alt text in both READMEs. |
| Change the cloud setup script or how a cloud session gets the sync repo | The "Claude Code on the web" section of both READMEs (identical text), `docs/runbook.md` ("Use the config in Claude Code on the web") and `docs/risks.md` (row 49). |
| Change what is synced (`claude_sync/syncfiles.py`) | The synced-paths table in both READMEs, `docs/risks.md`, `docs/runbook.md`. |
| Change profiles or overrides | The profile sections of both READMEs, `docs/runbook.md`, "How it works" in `CLAUDE.md`. A name rule change also touches `NAME_RULE` in `claude_sync/profile.py` and the hints that use it (`cli`, `install`, `machinecmd`, `doctor`, `overlay`, `gitflow`, `preview`). |
| Add or change a hook (`dot-claude/hooks/*.sh`, `lib-json.sh`, `session-extra.py`) | Its header comment (WHAT IT BLOCKS, FAILURE MODE), its wiring in `dot-claude/settings.json`, the matching `docs/risks.md` row (5, 6, 33, 52, 61, 71, 73, 74, 77), its bats test, `tests/py/test_session_extra.py`, `tests/py/test_hooks_no_jq.py` or `tests/py/test_project_state_hook.py`. `dot-claude/hooks` is in `PATHS`, so a new hook ships to the public template. |
| Add or change a pool skill (`machines/_shared/skills/`) or a `.use` marker | The profile sections of both READMEs, `docs/runbook.md` ("Share one skill between several profiles"), `CLAUDE.md`, `docs/risks.md` (row 60). The pool is under `machines/`, so it is never published. |
| Add or change `get.sh` or `get.ps1` | Their usage text and header comments, the Option A section and flag table of both READMEs, `docs/runbook.md` ("One-command setup"), `docs/risks.md` (rows 41 to 43), `docs/windows-manual-test.md` (W14) and `tests/py/test_get_scripts.py`. They are published, so keep them generic. |
| Change which tests CI runs (`.github/workflows/ci-pytest.yml`, `ci-windows.yml`) | The guard subset in `ci-pytest.yml` and the short subset in `ci-windows.yml` (private repo, metered minutes) must keep covering the tests `docs/risks.md` names; the full suite and the Windows smoke list run on a public repo. `CONTRIBUTING.md` and `CLAUDE.md` (CI sentence). Risk-row tests that are not in the guard subset (`test_cli.py`, `test_flag_files.py`, `test_preview.py`, `test_gitflow.py` and others) run only in the full suite, on a public repo or by hand. |
| Change what is published | `PATHS` in `claude_sync/publish.py` and the trigger paths in `.github/workflows/publish-public.yml` (in lockstep), the "never published" notes in both READMEs, the publish section of `docs/runbook.md`, `CLAUDE.md` rules, `docs/risks.md`. |
| Change a Windows-only code path (lock, links and junctions, read-only handling, `.cmd` shims, drive-letter paths) | `docs/windows-manual-test.md`, the Windows checklist in `docs/python-port.md`, `docs/risks.md`. |
| Differ from the bash on purpose | `docs/python-port.md`, and the docs above for the kind of change. |
| Find a new failure mode or add a guard | A row in `docs/risks.md` with the guard and the test name. |
| Add or change a rule in `dot-claude/rules/` | The runbook section it points to. Rules stay out of `PATHS` in `claude_sync/publish.py` (`test_synced_rules_commands_and_keybindings_are_not_published`), so a published doc must not link to the rule file. |
| Change a global instruction | `dot-claude/CLAUDE.md` and the live `~/.claude/CLAUDE.md`, which must stay identical. Check `weekly-review/rules.example.toml` for a rule the change contradicts. |
| Disable, hide or remove a plugin, MCP server, skill or agent | `integrations.json` (the bucket: off until asked, enabled per project or uninstalled; ask the user first), and `docs/runbook.md` if the procedure changes. |
| Change the MCP check in `doctor` (`claude_sync/mcpdoctor.py`) or the MCP sync (`claude_sync/mcpsync.py`, `claude_sync/desktopmcp.py`, the `MCP_SYNC=` flag, `mcp/servers.json`, `mcp/desktop-servers.json`) | `docs/runbook.md` ("MCP servers (opt-in sync)"), `docs/risks.md` rows 47 and 48, the MCP section in both READMEs (shared sections identical), `tests/py/test_mcpdoctor.py`, `test_mcpsync.py`, `test_desktopmcp.py`, `test_mcp_wiring.py`, and the Windows smoke line in `.github/workflows/ci-windows.yml`. |
| Change a `machines/<host>.conf` key (TIER, PROFILE, MCP_SYNC, PLUGINS, DESKTOP_PROFILES) | The `machineconf.py` docstring, `CLAUDE.md` "How it works", the "Sync tiers" section of both READMEs, the `machine` lines of `USAGE` in `claude_sync/cli.py`, the runbook section for that key, the matching `docs/risks.md` row, and `tests/py/test_machineconf.py`. |
| Change the push guard (`pr.origin_visibility_problem`) | Runbook "Sync refuses to push", `docs/risks.md` row 50, the `gh` lines of both READMEs, the gh note in `claude_sync/install.py`, and `tests/py/test_pr.py`. |
| Change the secret scan at capture (`claude_sync/secretscan.py`, the call in `gitflow.scan_captured`, the `doctor` report in `claude_sync/secretdoctor.py`, `doctor.capture_first` (used by `override`, `profile`, `tier` and `machinecmd.py`), `machines/<hostname>.secretscan-allow`, `CLAUDE_SYNC_WARN_FILE_MB`, `CLAUDE_SYNC_MAX_FILE_MB`) | `docs/runbook.md` ("Secret scan at capture"), `docs/risks.md` row 51 (the false negatives and false positives too), the secret-scan section, the env var rows, the `doctor` row and the troubleshooting row in both READMEs (shared sections identical), `USAGE` in `claude_sync/cli.py` (the installer text in `claude_sync/install.py` deliberately leaves the scan out), `tests/py/test_secretscan.py`, `test_capture_secretscan.py`, `test_doctor_secretscan.py`, and the Windows smoke line in `.github/workflows/ci-windows.yml`. |
| Change the set-back deletion (`pr.withdraw_tip`, `pr.withdraw_remote_branch`, `gitflow._note_withdrawal`) | `docs/risks.md` row 59 and Known gaps, runbook "Share a machine's changes" and "See what a sync would do", the "How a change travels" bullet in both READMEs, `CLAUDE.md` "How it works", `USAGE` in `claude_sync/cli.py`, `docs/python-port.md`, `tests/py/test_pr.py`. |
| Change plugins or `settings.json` | The plugin list in `README.public.md`. |
| Change the linux-run env (`LINUX_RUN_HOST`, `LINUX_RUN_IMAGE`, `LINUX_RUN_TIMEOUT`, `LINUX_RUN_BACKEND`) or what a job may do | `dot-agents/skills/linux-run/SKILL.md`, runbook "Send Linux-only work to a worker", `docs/risks.md` rows 69 and following, the "Linux-only work goes to the worker" section of `dot-claude/CLAUDE.md`, `machines/<host>.settings.json`, `private/claude-vm-retirement.md`. |
| Change the weekly review job (`weekly-review/`) | `weekly-review/README.md` (flags, env vars, config keys, approval files and the payload version; `schedule/README.md` for scheduling), the `weekly-review/` rows in `docs/risks.md` when a model call, post or guard changes, and the tests under `weekly-review/tests/`. When what leaves the machine changes (prompt contents, comment contents), bump `PAYLOAD_VERSION` in `weekly-review/cli.py` and update the README's approval commands and "What leaves the machine". |
| Change a test command, a CI check or the definition of done | `.claude/skills/verify/SKILL.md` the CI sentence and shellcheck list in `CLAUDE.md`, `CONTRIBUTING.md` and `.github/PULL_REQUEST_TEMPLATE.md`. |
| Add, move or remove a doc | This map, and "Read first" in `CLAUDE.md` if Claude should read it. |
| Pin or unpin a plugin marketplace (`ref` in `dot-claude/settings.json`, `customManagers` in `renovate.json`) | `renovate.json` `matchStrings`, the plugin list in both READMEs, `docs/risks.md` rows 76 and 78; `doctor.repin_marketplaces` if the source shape changes, and for that behaviour the runbook's "Moved marketplace pins", `USAGE` in `cli.py` and `CLAUDE.md`. |

## Twins that must stay in step

- `README.md` and `README.public.md`.
- `docs/images/sync-flow.svg` and `sync-flow-dark.svg`: same text and layout, colours only.
- `dot-claude/CLAUDE.md` and `~/.claude/CLAUDE.md`.
- A profile agent and the shared agent it overrides.
- Each agent file and its row in `docs/agents.md`.
- `dot-claude/hooks/project-state.sh` and `dot-agents/skills/project-lead/SKILL.md`: the location file (`~/.claude/project-lead-state`) and `CC_PROJECT_STATE_DIR`, `status.md`, `decisions.md`, the project key, the `_` prefix on folders the hook skips and the `## Open questions` heading.
- `PATHS` in `claude_sync/publish.py` and the trigger paths in `.github/workflows/publish-public.yml`.
