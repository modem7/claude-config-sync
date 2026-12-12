---
name: diagram-rules
description: Use when drawing an architecture, flow or dependency diagram (SVG, Mermaid, Artifact or .excalidraw); adds which tool and diagram type to use, evidence rules and an editable Excalidraw output mode.
---

# Diagram rules

Add these to whatever diagram tool you use, including the built-in Artifact diagram skills.

## Which tool when
Unless the user has already named one, ask which tool to use before drawing. Recommend one from this table. The two third-party tools are optional: offer only those installed on this machine.

| Need | Tool |
|---|---|
| A quick or inline diagram | Built-in diagram skills, Mermaid, SVG or `.excalidraw` |
| A polished, branded picture, such as for a README; charts; redrawing a draw.io, Mermaid, Excalidraw or PlantUML file | `diagram-design` plugin, from github.com/cathrynlavery/diagram-design (HTML and SVG) |
| A code-backed interactive diagram checked against the repo, an architecture and coupling analysis, a one-page explainer or a PR walkthrough | `archify` skill, from github.com/tt-a1i/archify (needs Node 18+; its visual check and SVG export need a Chromium-type browser) |

Neither third-party tool writes `.excalidraw`. Built-in tools: draw here. A third-party tool that is turned off:

1. Enable it: `python3 ~/claude-config/scripts/integration.py enable KIND NAME` (`plugin diagram-design@diagram-design` or `skill archify`; `py -3` on Windows). In a cloud session the sync repo is at `/home/user/<repo name>/`, not `~/claude-config`: use `ls -d /home/user/*/claude-sync.sh` to find it.
2. Start a new session to do the drawing, because a subagent here may not load it. Brief it with the task, where to save the output and the rules below. If you cannot start one, ask the user to.
3. When the work is finished, including follow-ups the user wants, run the same command with `disable`. Leave it on if it was already on before step 1.
4. Enabling a plugin edits `settings.json`, which config sync can capture. Check for an open sync PR that still enables it and tell the user; do not merge or close it yourself.

The rules below apply whichever tool draws.

## Which diagram type
Once the tool is chosen, and before drawing or starting the new session, settle the type with the user.

1. Work out what the diagram has to show: structure, order of messages, decisions, states, data, time, ownership or quantities.
2. Read the chosen tool's own list of types, which can be read while the tool is off. Do not pick from memory or default to an architecture diagram.
   - `diagram-design`: "Visual-type guide" and the semantic patterns in `~/.claude/plugins/cache/diagram-design/diagram-design/<version>/skills/diagram-design/SKILL.md` (list `~/.claude/plugins/cache/diagram-design/diagram-design/` for the version).
   - `archify`: "Type router" in its `SKILL.md`, under `~/.claude/skills-disabled/archify/` while off and `~/.claude/skills/archify/` while on.
3. Offer two to four types that fit this task, your recommendation first, each with one line on what it would show here. If a table or a few sentences would do better than any diagram, say so.
4. Put the chosen type and what it should cover in the brief so they are not asked again. For `diagram-design` also give the size, the style, the font choice, what may be left out and the output format: it delivers HTML and exports SVG or PNG only when asked.

Skip the question if the user has already named the type. If you cannot read the list, tell the drawing session to shortlist and ask before it draws.

## Third-party side effects
Put the ones that apply in the brief. Do not install anything (a browser, Playwright) without asking.

- `diagram-design` loads Google Fonts unless you ask for system fonts, and can draft GitHub issues about itself. Never submit one without a yes, and leave `DIAGRAM_DESIGN_AUTO_REPORT` unset.
- `archify` writes `.archify/` in the working folder: leave it uncommitted. Keep `ARCHIFY_UPDATE_CHECK_DISABLED=1`. Its `pr attach` uploads to GitHub or GitLab, so ask first. Do not switch its explainer mode unasked: that edits the global `CLAUDE.md`.

## Explain first, then structure
Write a short architecture explanation (a few sentences) before drawing. Build the nodes and edges from that text, not straight from the files.

## Every edge cites evidence
- Each edge names the file or line that supports it.
- If the code you read does not show a relationship, draw the edge dashed and label it "inferred".
- The caller owns the edge. Do not chain siblings into a pipeline. Labels are 2 to 4 words. Use 3 to 6 groups.

## Editable output: `.excalidraw`
Choose by who will use it: editable or shared for edits goes to a `.excalidraw` file; a polished standalone picture goes to SVG.
- Put each bound text element straight after its container.
- Shapes at least 120 by 60, text 16 px, `roughness: 1`.
