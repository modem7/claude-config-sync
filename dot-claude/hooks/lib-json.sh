#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# Shared by the hooks: read and write the hook JSON with jq when it is
# installed, else with Python. Windows machines often have no jq, and a hook
# that cannot read its input allows everything.
#
# Source it: . "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh"
#
#   json_get PATH JSON      print the value at a dotted PATH (tool_input.command),
#                           nothing if it is missing or the JSON is bad
#   json_valid JSON         exit 0 if JSON parses
#   json_updated_command C  print the PreToolUse output that replaces the command
#   json_allow REASON       print the PreToolUse output that allows the call
#   json_file_valid FILE    exit 0 if FILE parses as JSON
#   is_powershell JSON      exit 0 if the call came from the PowerShell tool
#   json_tools_missing      exit 0 (and say so on stderr) if neither jq nor Python exists
#
# CC_JSON_NO_JQ=1 forces the Python path (the tests use it).

_JSON_PY=""
_json_find_py() {
    [[ -n "$_JSON_PY" ]] && return 0
    local c
    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1 && "$c" -I -X utf8 -c '' >/dev/null 2>&1; then
            _JSON_PY="$c"
            return 0
        fi
    done
    return 1
}

_json_have_jq() {
    [[ -z "${CC_JSON_NO_JQ:-}" ]] && command -v jq >/dev/null 2>&1
}

# Run Python with UTF-8 I/O; the program is argv 1, the rest are its arguments.
# -I: a hook runs in the project's folder, and without it a json.py there would
# be imported and run. It also ignores PYTHONUTF8, hence -X utf8.
_json_py() {
    _json_find_py || return 127
    "$_JSON_PY" -I -X utf8 "$@"
}

json_tools_missing() {
    _json_have_jq && return 1
    _json_find_py && return 1
    echo "$(basename "$0"): neither jq nor python found, check skipped" >&2
    return 0
}

json_get() {
    if _json_have_jq; then
        printf '%s' "$2" | jq -r ".$1 // empty" 2>/dev/null
        return 0
    fi
    printf '%s' "$2" | _json_py -c '
import json, sys
try:
    v = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
except Exception:
    sys.exit(0)
for k in sys.argv[1].split("."):
    v = v.get(k) if isinstance(v, dict) else None
if isinstance(v, bool):
    v = str(v).lower()
if isinstance(v, (str, int, float)):
    # Bytes, not print(): Windows text mode would turn every newline into CRLF.
    sys.stdout.buffer.write(str(v).encode("utf-8", "replace"))
' "$1" 2>/dev/null || true
}

# The text test first: a Bash call then costs no extra process.
is_powershell() {
    [[ "$1" == *PowerShell* ]] || return 1
    local tool
    tool=$(json_get tool_name "$1")
    [[ "${tool%$'\r'}" == PowerShell ]]
}

json_valid() {
    if _json_have_jq; then
        printf '%s' "$1" | jq -e . >/dev/null 2>&1
        return
    fi
    printf '%s' "$1" | _json_py -c 'import json, sys; json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))' >/dev/null 2>&1
}

# Prints the parse error (one line) and returns 1 when FILE is not JSON.
# Returns 0 without checking when no tool is available.
json_file_valid() {
    if _json_have_jq; then
        jq empty "$1" 2>&1
        return
    fi
    _json_find_py || return 0
    _json_py -c '
import json, sys
try:
    json.load(open(sys.argv[1], encoding="utf-8-sig"))
except Exception as e:
    print(e)
    sys.exit(1)
' "$1" 2>&1
}

json_updated_command() {
    if _json_have_jq; then
        jq -n --arg cmd "$1" '{hookSpecificOutput: {hookEventName: "PreToolUse", updatedInput: {command: $cmd}}}'
        return
    fi
    # The command goes in on stdin: argv has a size limit on Windows.
    printf '%s' "$1" | _json_py -c '
import json, sys
cmd = sys.stdin.buffer.read().decode("utf-8", "replace")
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"command": cmd}}}))
'
}

json_allow() {
    if _json_have_jq; then
        jq -n --arg r "$1" '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "allow", permissionDecisionReason: $r}}'
        return
    fi
    printf '%s' "$1" | _json_py -c '
import json, sys
r = sys.stdin.buffer.read().decode("utf-8", "replace")
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "permissionDecisionReason": r}}))
'
}
