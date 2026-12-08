---
name: diagram-rules
description: Use when drawing an architecture, flow or dependency diagram (SVG, Mermaid, Artifact or .excalidraw); adds which tool to use, evidence rules and an editable Excalidraw output mode.
---

# Diagram rules

Add these to whatever diagram tool you use, including the built-in Artifact diagram skills.

## Which tool when
Unless the user has already named one, ask which tool to use before drawing. Recommend one from this table. The two third-party tools are optional: offer only those installed on this machine.

| Need | Tool |
|---|---|
| A quick or inline diagram | Built-in diagram skills, Mermaid, SVG or `.excalidraw` |
| A polished, branded picture, such as for a README | `diagram-design` plugin |
| A code-backed interactive diagram checked against the repo, or an architecture and coupling analysis | `archify` skill, from github.com/tt-a1i/archify (needs Node; its visual check needs a Chromium-type browser) |

Built-in tools: draw here. A third-party tool that is turned off:

1. Enable it: `python3 ~/claude-config/scripts/integration.py enable KIND NAME` (`plugin diagram-design@diagram-design` or `skill archify`; `py -3` on Windows).
2. Start a new session to do the drawing, because a subagent here may not load it. Brief it with the task, where to save the output and the rules below. If you cannot start one, ask the user to.
3. When the work is finished, including follow-ups the user wants, run the same command with `disable`. Leave it on if it was already on before step 1.
4. Enabling a plugin edits `settings.json`, which config sync can capture. Check for an open sync PR that still enables it and tell the user; do not merge or close it yourself.

The rules below apply whichever tool draws.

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
