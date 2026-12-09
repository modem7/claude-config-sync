# Shared skill pool for machine profiles

## Problem

A skill that should reach some machines but never the public mirror has to live in each profile's `machines/<profile>/skills/`. Two machines that want the same skill hold two copies that drift.

## Design

- `machines/_shared/skills/<name>/` holds the one real copy. `machines/` is never published, so the publish guard is unchanged.
- `machines/<profile>/skills/<name>.use` is an empty marker: this machine gets pool skill `<name>`. It works like the existing `<name>.disabled` marker.
- A real `machines/<profile>/skills/<name>/` folder still works and wins over a pool skill of the same name.
- `_shared` is a reserved name, so a machine cannot use it as a profile or hostname.
- Only skills use the pool. Agents and hooks keep the profile-only behaviour.

## Behaviour

- **Apply:** for each `.use` marker, copy `_shared/skills/<name>/` over `<agents_home>/skills/<name>/`, the same way a profile skill folder is copied. A marker with no pool skill is an error that names the skill and the profile. It is not skipped silently.
- **Links:** `skilllinks.tracked_skills` counts `.use` names as tracked, so `<claude_home>/skills/<name>` is linked. A `.use` and a `.disabled` marker for one name: `.disabled` wins, as it does for any skill.
- **Owned names:** a `.use` name is owned by the machine, like a profile entry. Capture never copies it into the shared `dot-agents/skills`, and never deletes a shared skill of that name because of it.
- **Capture of edits:** a live `.use` skill that differs from the stamp's snapshot was edited locally. The edit is written back to `machines/_shared/skills/<name>/`, not to the profile. There is no copy in the profile to write to.
- **Unmark:** removing a marker removes the skill from that machine on the next apply, through the stamp, as for a removed profile entry.
- **Stamp:** records `.use` skills like other applied entries, so `status`, `doctor` and `profile_live_mismatches` treat them the same.

## Out of scope

Pools for agents or hooks, profile inheritance, a conf-file list, and per-skill versioning.

## Tests

Apply copies a pooled skill; a missing pool skill fails with its name; a profile folder beats a pool skill; `.disabled` beats `.use`; unmarking removes the skill; capture ignores a `.use` name for the shared copy; a live edit goes back to the pool; `tracked_skills` includes `.use` names; `_shared` is rejected as a profile name; a link in the pool is refused by the same rules as a profile entry.

## Docs

Profile section of the module docstring, `docs/runbook.md` ("Put the file under machines/..."), and the README profile text. Generic wording only: these are published.
