#!/usr/bin/env bats
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# Tests the inline PreToolUse Read hook exactly as it is in settings.json.

setup() {
  load 'test_helper'
  CMD="$(jq -r '.hooks.PreToolUse[] | select(.matcher == "Read") | .hooks[0].command' \
    "${REPO_ROOT}/dot-claude/settings.json")"
  [ -n "$CMD" ]
}

# Runs the hook under $SHELL_BIN (default sh) for file $1 and optional limit $2.
run_hook() {
  local json
  if [ -n "${2:-}" ]; then
    json="$(jq -n --arg f "$1" --argjson l "$2" '{tool_name: "Read", tool_input: {file_path: $f, limit: $l}}')"
  else
    json="$(jq -n --arg f "$1" '{tool_name: "Read", tool_input: {file_path: $f}}')"
  fi
  printf '%s' "$json" | "${SHELL_BIN:-sh}" -c "$CMD"
}

# Writes $2 newlines after a header $3 to file $1.
make_file() {
  { printf '%s' "${3:-}"; for _ in $(seq 1 "$2"); do printf 'x\n'; done; } > "$1"
}

@test "600-line text file without limit is blocked" {
  make_file "$BATS_TEST_TMPDIR/big.txt" 600
  run run_hook "$BATS_TEST_TMPDIR/big.txt"
  [ "$status" -eq 2 ]
  [[ "$output" == *"File is 600 lines. Pass a limit/offset instead of reading it whole."* ]]
}

@test "600-line text file is blocked under bash too" {
  make_file "$BATS_TEST_TMPDIR/big.txt" 600
  SHELL_BIN=bash run run_hook "$BATS_TEST_TMPDIR/big.txt"
  [ "$status" -eq 2 ]
}

@test "600-line text file with limit is allowed" {
  make_file "$BATS_TEST_TMPDIR/big.txt" 600
  run run_hook "$BATS_TEST_TMPDIR/big.txt" 100
  [ "$status" -eq 0 ]
}

@test "short text file is allowed" {
  make_file "$BATS_TEST_TMPDIR/small.txt" 10
  run run_hook "$BATS_TEST_TMPDIR/small.txt"
  [ "$status" -eq 0 ]
}

@test "PNG with over 500 newlines is allowed" {
  make_file "$BATS_TEST_TMPDIR/shot.png" 600 $'\x89PNG\r\n'
  run run_hook "$BATS_TEST_TMPDIR/shot.png"
  [ "$status" -eq 0 ]
}

@test "PDF with over 500 newlines is allowed" {
  make_file "$BATS_TEST_TMPDIR/doc.pdf" 600 '%PDF-1.7'
  run run_hook "$BATS_TEST_TMPDIR/doc.pdf"
  [ "$status" -eq 0 ]
}

@test "uppercase extension is allowed" {
  make_file "$BATS_TEST_TMPDIR/SHOT.PNG" 600 $'\x89PNG\r\n'
  run run_hook "$BATS_TEST_TMPDIR/SHOT.PNG"
  [ "$status" -eq 0 ]
  make_file "$BATS_TEST_TMPDIR/Doc.Pdf" 600 '%PDF-1.7'
  run run_hook "$BATS_TEST_TMPDIR/Doc.Pdf"
  [ "$status" -eq 0 ]
}

@test "PNG is allowed under bash too" {
  make_file "$BATS_TEST_TMPDIR/shot.png" 600 $'\x89PNG\r\n'
  SHELL_BIN=bash run run_hook "$BATS_TEST_TMPDIR/shot.png"
  [ "$status" -eq 0 ]
}

@test "missing file and empty input are allowed" {
  run run_hook "$BATS_TEST_TMPDIR/nope.txt"
  [ "$status" -eq 0 ]
  run bash -c 'printf "" | sh -c "$1"' _ "$CMD"
  [ "$status" -eq 0 ]
}

@test "500 lines is allowed and 501 is blocked" {
  make_file "$BATS_TEST_TMPDIR/at.txt" 500
  run run_hook "$BATS_TEST_TMPDIR/at.txt"
  [ "$status" -eq 0 ]
  make_file "$BATS_TEST_TMPDIR/over.txt" 501
  run run_hook "$BATS_TEST_TMPDIR/over.txt"
  [ "$status" -eq 2 ]
}

@test "path with spaces is blocked" {
  make_file "$BATS_TEST_TMPDIR/big file.txt" 600
  run run_hook "$BATS_TEST_TMPDIR/big file.txt"
  [ "$status" -eq 2 ]
}

@test "null limit counts as no limit" {
  make_file "$BATS_TEST_TMPDIR/big.txt" 600
  run run_hook "$BATS_TEST_TMPDIR/big.txt" null
  [ "$status" -eq 2 ]
}
