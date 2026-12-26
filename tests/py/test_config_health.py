# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot-agents" / "skills" / "config-health" / "health.py"


def write(home, rel, text):
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def skill(home, name, body="Body.\n", description="Use when testing.", root=".claude/skills"):
    write(home, f"{root}/{name}/SKILL.md", f"---\nname: {name}\ndescription: {description}\n---\n{body}")


def agent(home, name, body="Body.\n"):
    write(home, f".claude/agents/{name}.md", f"---\nname: {name}\ndescription: d\n---\n{body}")


def stamp(days_ago):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def tool_use(name, days_ago=1, **inp):
    return {"type": "assistant", "timestamp": stamp(days_ago),
            "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}


def typed(text, days_ago=1):
    return {"type": "user", "timestamp": stamp(days_ago), "message": {"content": text}}


def transcript(home, records, rel="p/s.jsonl"):
    write(home, f".claude/projects/{rel}", "".join(json.dumps(r) + "\n" for r in records) + "not json\n")


def health(home, *args):
    done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--home", str(home), *args],
                          capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return done.stdout


def section(out, title):
    _, _, rest = out.partition(f"## {title}\n")
    return rest.partition("\n## ")[0]


def test_skills_and_agents_with_no_call_are_unused(tmp_path):
    for name in ("by-tool", "by-typing", "shadowed", "idle", "old"):
        skill(tmp_path, name)
    skill(tmp_path, "pooled", root=".agents/skills")
    skill(tmp_path, "app-managed", root=".claude/skills/synced/abc")
    agent(tmp_path, "busy")
    agent(tmp_path, "lazy")
    transcript(tmp_path, [
        tool_use("Skill", skill="by-tool"),
        tool_use("Skill", skill="other:shadowed"),
        typed("<command-message>by-typing</command-message>\n<command-name>/by-typing</command-name>"),
        typed("please explain <command-name>/idle</command-name>"),
        tool_use("Skill", days_ago=40, skill="old"),
    ])
    transcript(tmp_path, [tool_use("Agent", subagent_type="busy")], rel="p/s/subagents/a.jsonl")

    unused = section(health(tmp_path), "Unused")

    for name in ("idle", "old", "pooled", "lazy", "shadowed"):
        assert f"`{name}`" in unused
    for name in ("by-tool", "by-typing", "busy"):
        assert f"`{name}`" not in unused
    assert "app-managed" not in unused


def test_no_transcripts_means_unused_is_not_judged(tmp_path):
    skill(tmp_path, "idle")

    unused = section(health(tmp_path), "Unused")

    assert "Not judged" in unused
    assert "`idle`" not in unused


def test_only_plugins_that_ship_nothing_but_skills_can_be_unused(tmp_path):
    plugins = {}
    for name, extra in (("quiet", None), ("used", None), ("hooked", "hooks/hooks.json"),
                        ("server", ".mcp.json"), ("disabled", None)):
        root = tmp_path / "cache" / name
        write(tmp_path, f"cache/{name}/skills/{name}-skill/SKILL.md", "x\n")
        if extra:
            write(tmp_path, f"cache/{name}/{extra}", "{}")
        plugins[f"{name}@market"] = [{"installPath": str(root)}]
    write(tmp_path, ".claude/plugins/installed_plugins.json", json.dumps({"plugins": plugins}))
    write(tmp_path, ".claude/settings.json", json.dumps(
        {"enabledPlugins": {key: key != "disabled@market" for key in plugins}}))
    transcript(tmp_path, [tool_use("Skill", skill="used:used-skill")])

    unused = section(health(tmp_path), "Unused")

    assert "`quiet`" in unused
    for name in ("used", "hooked", "server", "disabled"):
        assert f"`{name}`" not in unused


def test_too_long(tmp_path):
    skill(tmp_path, "long-skill", body="line\n" * 501)
    skill(tmp_path, "wordy", description=">-\n  " + "word " * 200 + "\n  " + "word " * 120)
    skill(tmp_path, "fine", body="line\n" * 100)
    agent(tmp_path, "long-agent", body="line\n" * 201)
    write(tmp_path, ".claude/CLAUDE.md", "line\n" * 201)
    write(tmp_path, ".claude/rules/big.md", "line\n" * 201)

    long = section(health(tmp_path), "Too long")

    for name in ("long-skill", "wordy", "long-agent.md", "CLAUDE.md", "big.md"):
        assert name in long
    assert "fine" not in long


def test_dangling(tmp_path):
    hook = {"type": "command", "command": '"$HOME/.claude/hooks/gone.sh"'}
    used = {"type": "command", "command": '"$HOME/.claude/hooks/used.sh"'}
    guarded = {"type": "command",
               "command": '[ -f "$HOME/.claude/hooks/optional.py" ] && py "$HOME/.claude/hooks/optional.py"'}
    write(tmp_path, ".claude/settings.json",
          json.dumps({"hooks": {"Stop": [{"hooks": [hook, used, guarded]}]}}))
    write(tmp_path, ".claude/hooks/used.sh", '. "$(dirname "$0")/lib.sh"\n')
    write(tmp_path, ".claude/hooks/lib.sh", "true\n")
    write(tmp_path, ".claude/hooks/orphan.sh", "true\n")
    skill(tmp_path, "linker", body=(
        "[ok](there.md) [bad](missing.md#top) [web](https://example.test/a.md)\n"
        "Run `~/.claude/hooks/vanished.sh` then `~/.claude/hooks/<name>.sh`.\n"
        "```\n[example](in-a-fence.md)\n```\n"))
    write(tmp_path, ".claude/skills/linker/there.md", "x\n")

    dangling = section(health(tmp_path), "Dangling")

    for name in ("gone.sh", "orphan.sh", "missing.md", "vanished.sh"):
        assert name in dangling
    for name in ("used.sh", "lib.sh", "optional.py", "there.md", "example.test", "<name>", "in-a-fence"):
        assert name not in dangling


def test_clean_setup_finds_nothing(tmp_path):
    skill(tmp_path, "good")
    transcript(tmp_path, [tool_use("Skill", skill="good")])

    out = health(tmp_path)

    for title in ("Unused", "Too long", "Dangling"):
        assert "Nothing found" in section(out, title)


def test_nothing_is_written(tmp_path):
    skill(tmp_path, "idle")
    transcript(tmp_path, [tool_use("Skill", skill="x")])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    health(tmp_path)

    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_links_that_could_leave_the_skill_machine_are_not_followed(tmp_path):
    skill(tmp_path, "linker", body=(
        "[a](\\\\host.invalid\\share\\unc.md) [b](\\rooted.md) [c](//host.invalid/share/slashes.md)\n"))

    dangling = section(health(tmp_path), "Dangling")

    assert "Nothing found" in dangling


def settings_hook(command):
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}


def test_names_come_from_frontmatter_and_agents_may_be_nested(tmp_path):
    write(tmp_path, ".claude/agents/reviewer.md", "---\nname: real-name\n---\n")
    write(tmp_path, ".claude/agents/team/nested.md", "---\nname: nested\n---\n")
    skill(tmp_path, "outer")
    write(tmp_path, ".claude/skills/outer/templates/demo/SKILL.md", "x\n")
    transcript(tmp_path, [tool_use("Agent", subagent_type="real-name"), tool_use("Skill", skill="outer")])

    unused = section(health(tmp_path), "Unused")

    assert "`nested`" in unused
    for name in ("real-name", "reviewer", "demo"):
        assert f"`{name}`" not in unused


def test_settings_that_cannot_be_read_are_reported_not_guessed(tmp_path):
    write(tmp_path, ".claude/settings.json", "{broken")
    write(tmp_path, ".claude/hooks/a.sh", "true\n")

    dangling = section(health(tmp_path), "Dangling")

    assert "settings.json" in dangling
    assert "a.sh" not in dangling


def test_settings_with_a_byte_order_mark_are_read(tmp_path):
    write(tmp_path, ".claude/settings.json",
          "\ufeff" + json.dumps(settings_hook('"$HOME/.claude/hooks/a.sh"')))
    write(tmp_path, ".claude/hooks/a.sh", "true\n")

    assert "Nothing found" in section(health(tmp_path), "Dangling")


def test_odd_shapes_do_not_crash(tmp_path):
    transcript(tmp_path, [tool_use("Skill", skill="x")])
    for settings in ({"hooks": ["x"], "enabledPlugins": ["x"]},
                     {"hooks": {"Stop": None}},
                     {"hooks": {"Stop": ["x", {"hooks": None}, {"hooks": ["x", {"args": 3}]}]}},
                     {"enabledPlugins": {"a@m": True, "b@m": True, "c@m": True}}):
        write(tmp_path, ".claude/settings.json", json.dumps(settings))
        for installed in ({"plugins": None},
                          {"plugins": {"a@m": {}, "b@m": [{"installPath": None}], "c@m": ["x"]}}):
            write(tmp_path, ".claude/plugins/installed_plugins.json", json.dumps(installed))
            health(tmp_path)


def test_hook_references_are_matched_whole(tmp_path):
    settings = settings_hook('jq . "$HOME/.claude/settings.json"; "$HOME/.claude/hooks/branch-guard.sh"')
    settings["statusLine"] = {"type": "command", "command": '"$HOME/.claude/hooks/status.sh"'}
    write(tmp_path, ".claude/settings.json", json.dumps(settings))
    for name in ("branch-guard.sh", "guard.sh", "status.sh", "by-agent.sh"):
        write(tmp_path, f".claude/hooks/{name}", "true\n")
    agent(tmp_path, "hooked", body="command: ~/.claude/hooks/by-agent.sh\n")

    dangling = section(health(tmp_path), "Dangling")

    assert "`~/.claude/hooks/guard.sh`" in dangling
    for name in ("settings.js`", "hooks/branch-guard.sh", "status.sh", "by-agent.sh"):
        assert name not in dangling


def test_link_look_alikes_are_not_broken_links(tmp_path):
    skill(tmp_path, "linker", body=(
        "Write `[text](inline.md)`.\n  ```\n  [x](indented.md)\n  ```\n"
        "[spaced](my%20file.md) [sneaky](%5C%5Chost.invalid%5Cshare)\n"))
    write(tmp_path, ".claude/skills/linker/my file.md", "x\n")

    assert "Nothing found" in section(health(tmp_path), "Dangling")
