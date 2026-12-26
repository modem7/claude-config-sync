#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Countable checks on this machine's Claude Code setup. Reads only, prints Markdown."""

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

SKILL_LINES = 500
GUIDE_LINES = 200
DESCRIPTION_CHARS = 1536
HOOK_SUFFIXES = {".sh", ".py", ".js", ".ps1"}

COMMAND_NAME = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
HOME_SCRIPT = re.compile(
    r"(?:\$\{?HOME\}?|~)/(\.(?:claude|agents)/[\w./-]+\.(?:sh|py|js|ps1))(?!\w)")
MENTION = re.compile(r"(?<![\w/])~/(\.(?:claude|agents)/[\w./-]+\.(?:md|sh|py))(?![\w<*{])")
LINK = re.compile(r"\]\(([^)\s]+)\)")
CODE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1|`[^`\n]*`", re.M | re.S)


def read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


def load_json(path, broken=None):
    """The file as a dict. A file that is there but cannot be parsed is added to broken."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        if broken is not None:
            broken.append(path)
        return {}
    return data


def declared_name(path, fallback):
    head = re.match(r"\ufeff?---\n(.*?)\n---", read(path), re.S)
    name = re.search(r"^name:\s*['\"]?([^'\"\n]+)", head.group(1), re.M) if head else None
    return name.group(1).strip() if name else fallback


def description(text):
    """The description and when_to_use of a frontmatter block, folded lines joined."""
    if not text.startswith("---"):
        return ""
    parts, keep = [], False
    for line in text.split("\n")[1:]:
        if line.strip() == "---":
            break
        key = re.match(r"^([\w-]+):\s*(.*)$", line)
        if key:
            keep = key.group(1) in ("description", "when_to_use")
            line = key.group(2)
            if line[:1] in ("|", ">"):
                continue
        if keep and line.strip():
            parts.append(line.strip().strip("\"'"))
    return " ".join(parts)


class Setup:
    def __init__(self, home):
        self.home = home
        self.claude = home / ".claude"
        self.skills = {}
        # One level down only: deeper SKILL.md files are templates or the app's own copies.
        # iterdir, unlike rglob, also follows a linked skill folder.
        for root in (self.claude / "skills", home / ".agents" / "skills"):
            for folder in sorted(root.iterdir()) if root.is_dir() else []:
                path = folder / "SKILL.md"
                if path.is_file():
                    self.skills.setdefault(declared_name(path, folder.name), path)
        self.agents = {declared_name(p, p.stem): p
                       for p in sorted((self.claude / "agents").rglob("*.md"))}
        self.guides = [p for p in [self.claude / "CLAUDE.md"] if p.is_file()]
        self.guides += sorted((self.claude / "rules").rglob("*.md"))
        self.broken = []
        self.settings = [load_json(self.claude / n, self.broken)
                         for n in ("settings.json", "settings.local.json")]

    def show(self, path):
        try:
            return "~/" + path.relative_to(self.home).as_posix()
        except ValueError:
            return str(path)


def calls(setup, cutoff):
    """(names called since cutoff, transcripts read, oldest timestamp seen)."""
    names, files, oldest = set(), 0, None
    for path in (setup.claude / "projects").rglob("*.jsonl"):
        files += 1
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                # Parsing every line is slow, and only these can hold a call.
                if '"tool_use"' not in line and "<command-name>" not in line:
                    continue
                try:
                    record = json.loads(line)
                    when = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                    content = record["message"]["content"]
                    oldest = when if oldest is None or when < oldest else oldest
                    if when < cutoff:
                        continue
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                names.update(called(record.get("type"), content))
    return names, files, oldest


def called(kind, content):
    if kind == "user" and isinstance(content, str) and content.startswith("<command-"):
        yield from COMMAND_NAME.findall(content)
    if kind != "assistant" or not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        inp = block.get("input") if isinstance(block.get("input"), dict) else {}
        if block.get("name") == "Skill" and inp.get("skill"):
            yield str(inp["skill"])
        elif block.get("name") in ("Agent", "Task"):
            yield str(inp.get("subagent_type") or "general-purpose")


def idle_plugins(setup, names):
    """Enabled plugins that ship only skills, agents or commands, none of them called."""
    installed = as_dict(load_json(setup.claude / "plugins" / "installed_plugins.json").get("plugins"))
    enabled = {}
    for settings in setup.settings:
        enabled.update(as_dict(settings.get("enabledPlugins")))
    for key, on in sorted(enabled.items()):
        entries = as_list(installed.get(key))
        path = as_dict(entries[-1]).get("installPath") if entries else None
        if not on or not isinstance(path, str) or not path:
            continue
        root = Path(path)
        manifest = load_json(root / ".claude-plugin" / "plugin.json")
        if any((root / n).exists() for n in ("hooks", ".mcp.json", ".lsp.json", "output-styles")) \
                or any(k in manifest for k in ("hooks", "mcpServers", "lspServers")):
            continue
        items = {p.parent.name for p in root.glob("skills/**/SKILL.md")}
        items |= {p.stem for d in ("agents", "commands") for p in root.glob(f"{d}/**/*.md")}
        plugin = key.split("@")[0]
        if items and not any(n.startswith(plugin + ":") or n in items for n in names):
            yield plugin


def unused(setup, days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    names, files, oldest = calls(setup, cutoff)
    if oldest is None:
        return [], "Not judged: no calls found in this machine's transcripts."
    # A prefixed name is a plugin's item, not the user's own of the same short name.
    found = [f"skill `{n}`: no call seen" for n in sorted(setup.skills) if n not in names]
    found += [f"agent `{n}`: no call seen" for n in sorted(setup.agents) if n not in names]
    found += [f"plugin `{n}`: nothing from it called" for n in idle_plugins(setup, names)]
    seen = (datetime.now(timezone.utc) - oldest).days
    note = f"Window {days} days, {files} transcripts, the oldest record is {seen} days old."
    return found, note


def too_long(setup):
    found = []
    for name, path in sorted(setup.skills.items()):
        text = read(path)
        lines, chars = len(text.splitlines()), len(description(text))
        if lines > SKILL_LINES:
            found.append(f"`{setup.show(path)}`: {lines} lines (limit {SKILL_LINES})")
        if chars > DESCRIPTION_CHARS:
            found.append(f"skill `{name}`: description is {chars} characters (limit {DESCRIPTION_CHARS})")
    for path in [*setup.guides, *setup.agents.values()]:
        lines = len(read(path).splitlines())
        if lines > GUIDE_LINES:
            found.append(f"`{setup.show(path)}`: {lines} lines (limit {GUIDE_LINES})")
    return found


def hook_commands(setup):
    for settings in setup.settings:
        status = as_dict(settings.get("statusLine")).get("command")
        if status:
            yield str(status)
        for groups in as_dict(settings.get("hooks")).values():
            for group in as_list(groups):
                for hook in as_list(as_dict(group).get("hooks")):
                    hook = as_dict(hook)
                    args = map(str, as_list(hook.get("args")))
                    yield " ".join([str(hook.get("command", "")), *args])


def dangling(setup):
    found = [f"`{setup.show(p)}` cannot be read as JSON settings" for p in setup.broken]
    commands = list(hook_commands(setup))
    for command in commands:
        for rel in sorted(set(HOME_SCRIPT.findall(command))):
            guarded = re.search(r"-[efx] \"?[^\"\s]*" + re.escape(rel), command)
            if not guarded and not (setup.home / rel).is_file():
                found.append(f"a hook or status line runs `~/{rel}`, which does not exist")

    hooks = [p for p in sorted((setup.claude / "hooks").glob("*")) if p.suffix in HOOK_SUFFIXES]
    # Skills and agents can declare hooks of their own.
    declared = [read(p) for p in [*setup.skills.values(), *setup.agents.values()]]
    for path in hooks if not setup.broken else []:
        name = re.compile(r"(?<![\w-])" + re.escape(path.name) + r"(?!\w)")
        others = commands + declared + [read(p) for p in hooks if p != path]
        if not any(name.search(text) for text in others):
            found.append(f"`{setup.show(path)}`: no setting, hook, skill or agent refers to it")

    for path in sorted(setup.skills.values()):
        for link in LINK.findall(CODE.sub("", read(path))):
            target = unquote(link.split("#")[0])
            # A backslash can start a UNC path, and asking whether that exists contacts the host.
            if not target or ":" in target or "\\" in target or target.startswith(("/", "~", "<", "$")):
                continue
            if not (path.parent / target).exists():
                found.append(f"`{setup.show(path)}` links to `{target}`, which does not exist")

    for path in [*setup.guides, *sorted(setup.skills.values()), *setup.agents.values()]:
        for rel in sorted(set(MENTION.findall(read(path)))):
            if not (setup.home / rel).exists():
                found.append(f"`{setup.show(path)}` mentions `~/{rel}`, which does not exist")
    return found


def render(title, found, note=""):
    lines = [f"## {title}", ""]
    if note:
        lines += [note, ""]
    if found:
        lines += [f"- {item}" for item in found]
    elif not note.startswith("Not judged"):
        lines.append("Nothing found.")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--days", type=int, default=28)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    setup = Setup(args.home)
    print(render("Unused", *unused(setup, args.days)))
    print(render("Too long", too_long(setup)))
    print(render("Dangling", dangling(setup)))


if __name__ == "__main__":
    main()
