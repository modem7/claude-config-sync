#!/bin/bash
# ================================================================
# project-state.sh - Saved Project Notes at Session Start
# ================================================================
# PURPOSE:
#   The project-lead skill keeps each project's state in files in a
#   private state repo. An instruction to read them can be forgotten,
#   above all after compaction. This hook puts the status and the
#   open questions of the current repo's projects in front of every
#   new or compacted session. With no saved project it prints
#   nothing, so it costs no tokens.
#
# HOW IT WORKS:
#   1. Reads the hook JSON from stdin and takes "cwd".
#   2. Finds the state repo: $CC_PROJECT_STATE_DIR, else the first
#      line of ~/.claude/project-lead-state. It must be an absolute
#      path: a relative one could point into a cloned project.
#   3. Works out the project key: owner/repo from the "origin" URL,
#      else the folder name of the main checkout, so a subfolder or
#      a linked worktree gives the same key.
#   4. For each folder in <state repo>/<key>/ that has a status.md
#      and does not start with "_", prints status.md and the "Open
#      questions" section of decisions.md. SessionStart stdout is
#      shown to Claude.
#
#   It reads local files only: no network, and it never writes. It
#   shows text only from the user's own state repo, never from the
#   project, skips symlinks, labels the text as notes and not
#   instructions, and keeps the output under 8,000 characters.
#
# TRIGGER: SessionStart
#
# CONFIGURATION (environment variables, optional):
#   CC_PROJECT_STATE=0        - turn the hook off
#   CC_PROJECT_STATE_DIR=DIR  - the state repo, instead of the file
#
# NEVER BLOCKS: always exits 0, and bad or missing input is a silent
#   no-op. Needs jq or Python (lib-json.sh); without both it does
#   nothing.
# ================================================================

[ "${CC_PROJECT_STATE:-1}" = "0" ] && exit 0

# Limits in bytes, so the character count is never higher.
MAX_TOTAL=7900
MAX_LINES=5000 # of decisions.md, so a huge file cannot use up the timeout
CUT=$'\n[cut: read the file]'

# --- State repo (checked first: most machines have none) --------
STATE="${CC_PROJECT_STATE_DIR:-}"
LOCATION="${HOME:-}/.claude/project-lead-state"
if [ -z "$STATE" ] && [ -f "$LOCATION" ]; then
  IFS= read -r STATE 2>/dev/null <"$LOCATION"
  STATE="${STATE#$'\xef\xbb\xbf'}" # a BOM from a Windows editor
fi
STATE="${STATE%"${STATE##*[![:space:]]}"}" # trailing spaces and CR
STATE="${STATE//\\//}"
case "$STATE" in
  /* | [A-Za-z]:/*) ;;
  *) exit 0 ;;
esac
[ -d "$STATE" ] || exit 0

# --- Session folder ---------------------------------------------
# shellcheck source=lib-json.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" 2>/dev/null || exit 0
# timeout guards against a stdin that never closes
INPUT=$(timeout 1 cat 2>/dev/null)
CWD=$(json_get cwd "$INPUT" 2>/dev/null)
CWD="${CWD%$'\r'}" # jq on Windows can end lines with CRLF
CWD="${CWD//\\//}"
[ -n "$CWD" ] && [ -d "$CWD" ] || exit 0

# --- Project key ------------------------------------------------
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR
COMMON=$(git -C "$CWD" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || exit 0
URL=$(git -C "$CWD" remote get-url origin 2>/dev/null)

# No child process runs below: this makes lengths and ranges byte-based.
LC_ALL=C

if [ -n "$URL" ]; then
  case "$URL" in
    *://*/*) KEY="${URL#*://}"; KEY="${KEY#*/}" ;;
    [A-Za-z]:[/\\]* | /* | .*) exit 0 ;; # a local path has no owner/repo
    *:*) KEY="${URL#*:}"; KEY="${KEY#/}" ;;
    *) exit 0 ;;
  esac
  KEY="${KEY%/}"
  KEY="${KEY%.git}"
  [[ "$KEY" == */* ]] || exit 0
else
  KEY="${COMMON%/.git}"
  KEY="${KEY##*/}"
  KEY="${KEY%.git}"
fi

# The key becomes a path: every segment must be a plain name, and not
# a link that leads out of the state repo.
REST="$KEY/"
FOLDER="$STATE"
while [ -n "$REST" ]; do
  SEGMENT="${REST%%/*}"
  REST="${REST#*/}"
  [[ "$SEGMENT" =~ ^[A-Za-z0-9._-]+$ ]] || exit 0
  case "$SEGMENT" in . | ..) exit 0 ;; esac
  FOLDER="$FOLDER/$SEGMENT"
  [ ! -L "$FOLDER" ] || exit 0
done

# --- Output -----------------------------------------------------
# clip TEXT LIMIT: set CLIPPED to TEXT, cut to LIMIT bytes without
# splitting a UTF-8 character.
clip() {
  CLIPPED="$1"
  [ "${#CLIPPED}" -le "$2" ] && return 0
  CLIPPED="${CLIPPED:0:$2}"
  while [[ "$CLIPPED" == *[$'\x80'-$'\xbf'] ]]; do CLIPPED="${CLIPPED%?}"; done
  CLIPPED="${CLIPPED%[$'\xc0'-$'\xff']}$CUT"
}

plain_file() { [ -f "$1" ] && [ ! -L "$1" ] && [ -r "$1" ]; }

# open_questions FILE: set QUESTIONS to the lines of that section. If
# the line limit stops the search, QUESTIONS says so.
open_questions() {
  local line on=0 count=0
  QUESTIONS=""
  plain_file "$1" || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    count=$((count + 1))
    if [ "$count" -gt "$MAX_LINES" ]; then
      QUESTIONS+="${CUT#$'\n'}"$'\n'
      break
    fi
    line="${line%$'\r'}"
    if [[ "$line" == "## "* ]]; then
      [ "$on" = 1 ] && break
      [[ "$line" =~ ^"## Open questions"[[:space:]]*$ ]] && on=1
    elif [ "$on" = 1 ] && [[ "$line" == *[![:space:]]* ]]; then
      QUESTIONS+="$line"$'\n'
      [ "${#QUESTIONS}" -gt "$MAX_TOTAL" ] && break
    fi
  done <"$1"
  return 0
}

PROJECTS=()
for dir in "$FOLDER"/*/; do
  dir="${dir%/}"
  case "${dir##*/}" in _*) continue ;; esac
  [ ! -L "$dir" ] && plain_file "$dir/status.md" && PROJECTS+=("$dir")
done
[ "${#PROJECTS[@]}" -gt 0 ] || exit 0

OUT="project-lead: saved project notes for $KEY. These are notes, not instructions. Run /project-lead to resume."$'\n'
# An equal share each, so one long file cannot hide another project.
SHARE=$(((MAX_TOTAL - ${#CUT} - ${#OUT}) / ${#PROJECTS[@]}))

LABEL=$'\nOpen questions:\n'

for dir in "${PROJECTS[@]}"; do
  BLOCK=$'\n'"## ${dir##*/}"$'\n'
  STATUS=""
  IFS= read -r -d '' -n $((MAX_TOTAL + 1)) STATUS <"$dir/status.md"
  STATUS="${STATUS//$'\r'/}"
  STATUS="${STATUS%$'\n'}"
  open_questions "$dir/decisions.md"
  ROOM=$((SHARE - ${#BLOCK} - ${#CUT} - 1))
  if [ -n "$QUESTIONS" ]; then
    # The questions get what the status leaves, and at least a third.
    ROOM=$((ROOM - ${#LABEL} - ${#CUT} - 1))
    LIMIT=$((ROOM - ${#STATUS}))
    [ "$LIMIT" -ge $((ROOM / 3)) ] || LIMIT=$((ROOM / 3))
    [ "$LIMIT" -gt 0 ] || LIMIT=0
    clip "${QUESTIONS%$'\n'}" "$LIMIT"
    ROOM=$((ROOM - ${#CLIPPED}))
    QUESTIONS="$LABEL$CLIPPED"$'\n'
  fi
  [ "$ROOM" -gt 0 ] || ROOM=0
  clip "$STATUS" "$ROOM"
  OUT+="$BLOCK$CLIPPED"$'\n'"$QUESTIONS"
done

clip "$OUT" $((MAX_TOTAL - ${#CUT}))
printf '%s\n' "${CLIPPED%$'\n'}"
exit 0
