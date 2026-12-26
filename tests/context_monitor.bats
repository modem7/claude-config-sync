#!/usr/bin/env bats
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

setup() {
  load 'test_helper'
  HOOK="${REPO_ROOT}/dot-claude/hooks/context-monitor.sh"
  export HOME="${BATS_TEST_TMPDIR}/home"
  export XDG_RUNTIME_DIR="${BATS_TEST_TMPDIR}/run"
  export CC_CONTEXT_MISSION_FILE="${BATS_TEST_TMPDIR}/mission.md"
  mkdir -p "$HOME" "$XDG_RUNTIME_DIR"
  TRANSCRIPT="${BATS_TEST_TMPDIR}/transcript.jsonl"
}

# Writes one assistant line (JSONL) with the given usage object.
write_usage() {
  python3 -I -c 'import json, sys
u = json.loads(sys.argv[1])
print(json.dumps({"type": "assistant", "message": {"usage": u}}))' \
    "$1" > "$TRANSCRIPT"
}

run_hook() {
  printf '{"session_id":"s1","transcript_path":"%s"}' "$TRANSCRIPT" | "$HOOK"
}

# Shaped like a real request with an advisor call. Top-level figures
# are the sum of the two "message" iterations.
ADVISOR_USAGE='{
  "input_tokens": 10, "cache_read_input_tokens": 190000,
  "cache_creation_input_tokens": 5345, "output_tokens": 338,
  "iterations": [
    {"type": "message", "input_tokens": 4, "cache_read_input_tokens": 95000,
     "cache_creation_input_tokens": 1990, "output_tokens": 62},
    {"type": "advisor_message", "input_tokens": 3, "cache_read_input_tokens": 96000,
     "cache_creation_input_tokens": 140, "output_tokens": 6160},
    {"type": "message", "input_tokens": 6, "cache_read_input_tokens": 95000,
     "cache_creation_input_tokens": 3355, "output_tokens": 276}
  ]}'

@test "script has valid syntax" {
  run bash -n "$HOOK"
  [ "$status" -eq 0 ]
}

@test "advisor usage does not warn at the doubled figure" {
  write_usage "$ADVISOR_USAGE"
  run run_hook
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "advisor usage reports the last message iteration" {
  write_usage "$ADVISOR_USAGE"
  CC_CONTEXT_CAUTION=90000 run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"CONTEXT CAUTION: about 98k tokens"* ]]
}

@test "no iterations falls back to top-level usage" {
  write_usage '{"input_tokens": 1, "cache_read_input_tokens": 130000,
    "cache_creation_input_tokens": 0, "output_tokens": 500}'
  run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"CONTEXT CAUTION: about 130k tokens"* ]]
}

@test "empty iterations falls back to top-level usage" {
  write_usage '{"input_tokens": 1, "cache_read_input_tokens": 130000,
    "output_tokens": 500, "iterations": []}'
  run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"about 130k tokens"* ]]
}

@test "null iterations falls back to top-level usage" {
  write_usage '{"cache_read_input_tokens": 130000, "iterations": null}'
  run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"about 130k tokens"* ]]
}

@test "malformed iterations fall back to top-level usage" {
  write_usage '{"cache_read_input_tokens": 130000,
    "iterations": ["junk", 5, {"type": "advisor_message", "input_tokens": 1}]}'
  run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"about 130k tokens"* ]]
}

@test "non-object iterations value falls back to top-level usage" {
  write_usage '{"cache_read_input_tokens": 130000, "iterations": "oops"}'
  run run_hook
  [ "$status" -eq 0 ]
  [[ "$output" == *"about 130k tokens"* ]]
}
