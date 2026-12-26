#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" 2>/dev/null || { echo "$(basename "$0"): lib-json.sh missing, check skipped" >&2; exit 0; }
INPUT=$(cat)
REASON=$(json_get stop_reason "$INPUT")
if [[ -z "$REASON" ]] && json_valid "$INPUT"; then REASON=unknown; fi
HOOK_EVENT=$(json_get hook_event_name "$INPUT")
if [[ "$REASON" == "user" || "$REASON" == "normal" || -z "$REASON" ]]; then
    exit 0
fi
LOG="${CC_ERROR_ALERT_LOG:-$HOME/.claude/session-errors.log}"
MISSION="${CC_CONTEXT_MISSION_FILE:-$HOME/mission.md}"
TS=$(date -Iseconds)
mkdir -p "$(dirname "$LOG")" 2>/dev/null
echo "[$TS] Session stopped: reason=$REASON event=$HOOK_EVENT" >> "$LOG"
if [ -z "$WSL_DISTRO_NAME" ]; then
    notify-send "Claude Code" "Session stopped: $REASON" 2>/dev/null || true
    osascript -e "display notification \"Session stopped: $REASON\" with title \"Claude Code\"" 2>/dev/null || true
else
    powershell.exe -Command "Write-Host 'Claude Code: Session stopped - $REASON'" 2>/dev/null || true
fi
exit 0
