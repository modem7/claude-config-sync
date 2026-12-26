#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# ================================================================
# disk-space-warn.sh - Low Disk Space Warning
# ================================================================
# PURPOSE:
#   A full disk breaks builds, package installs and git in confusing
#   ways. This hook checks the local disks when a session starts and,
#   when one is nearly full, says so in ONE line and points to the
#   cleanup skill. Below the threshold it prints nothing, so it costs
#   no tokens. It never deletes or writes anything.
#
# HOW IT WORKS:
#   1. Does nothing unless uname -s says Linux (the same settings
#      file also runs under Git Bash on Windows and on macOS).
#   2. Runs "df -l -P -T" under timeout. -l keeps df away from
#      remote mounts, and timeout stops a hung df from holding up
#      the session start. A df without -l (some busybox builds) is
#      retried without it. df exits 1 when one mount is unreadable
#      but still prints the rest, so only a timeout or no usable
#      rows means give up.
#   3. Skips pseudo filesystems (tmpfs, devtmpfs, efivarfs, proc,
#      ...), read-only images that are always 100% (squashfs, erofs,
#      iso9660, udf) and network filesystems (nfs*, cifs, smb*, 9p,
#      fuse.*; fuseblk, which is NTFS, is kept). Also skips rows
#      whose device is "composefs" (the read-only / of Fedora Atomic
#      and bootc). overlay counts only when mounted on "/", so a
#      container still warns but Docker host overlay mounts do not.
#   4. Uses df's own Capacity figure. Every disk at or above the
#      threshold goes into a single line, printed as SessionStart
#      hook JSON (systemMessage for the user, additionalContext for
#      Claude). Plain stdout would not reach the user.
#
# TRIGGER: SessionStart
#
# CONFIGURATION (environment variables, optional):
#   CC_DISK_WARN_PCT=N  - warn at N% full (integer 1-100, default
#                         80; any other value means 80)
#
# NEVER BLOCKS: always exits 0. A missing, timed-out or
#   unparseable df is a silent no-op. Does not need jq.
# ================================================================
set -euo pipefail
set +x

# Filesystem types that are never a real local disk.
skip_type() {
  case "$1" in
    tmpfs | devtmpfs | efivarfs | squashfs | erofs | ramfs | iso9660 | udf) return 0 ;;
    proc | sysfs | devpts | devfs | cgroup | cgroup2 | autofs | mqueue) return 0 ;;
    debugfs | tracefs | securityfs | pstore | bpf | configfs | hugetlbfs) return 0 ;;
    nfs* | cifs | smb* | 9p | afs | ceph | glusterfs | lustre) return 0 ;;
    fuseblk) return 1 ;;
    fuse | fuse.* | fusectl) return 0 ;;
  esac
  return 1
}

# JSON string body: escape backslash and quote, drop control chars.
json_escape() {
  local s="$1"
  s="${s//[[:cntrl:]]/}"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s"
}

main() {
  local os
  os="$(uname -s 2>/dev/null)" || return 0
  [ "$os" = "Linux" ] || return 0
  command -v df >/dev/null 2>&1 || return 0
  command -v timeout >/dev/null 2>&1 || return 0

  local limit="${CC_DISK_WARN_PCT:-}"
  if [[ "$limit" =~ ^[0-9]{1,3}$ ]] && ((10#$limit >= 1 && 10#$limit <= 100)); then
    limit=$((10#$limit))
  else
    limit=80
  fi

  local out
  # Keep going on a non-zero exit: the rows df did print still count.
  local rc=0
  out="$(LC_ALL=C timeout 3 df -l -P -T 2>/dev/null)" || rc=$?
  if [ -z "$out" ] && [ "$rc" -ne 0 ] && [ "$rc" -ne 124 ] && [ "$rc" -ne 137 ]; then
    # No output at all: perhaps this df has no -l.
    rc=0
    out="$(LC_ALL=C timeout 3 df -P -T 2>/dev/null)" || rc=$?
  fi
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    return 0
  fi
  [ -n "$out" ] || return 0

  # device type blocks used avail pct% mount (mount may hold spaces)
  local re='^([^ ]+) +([^ ]+) +[0-9]+ +[0-9]+ +[0-9]+ +([0-9]{1,3})% +(/.*)$'
  local line device fstype pct mount parts="" seen=$'\n'
  while IFS= read -r line; do
    [[ "$line" =~ $re ]] || continue
    device="${BASH_REMATCH[1]}"
    fstype="${BASH_REMATCH[2]}"
    pct="$((10#${BASH_REMATCH[3]}))"
    mount="${BASH_REMATCH[4]}"
    [ "$device" = "composefs" ] && continue
    skip_type "$fstype" && continue
    if [ "$fstype" = "overlay" ] && [ "$mount" != "/" ]; then
      continue
    fi
    ((pct >= limit)) || continue
    # A mount point can be listed twice (bind mounts); report it once.
    [[ "$seen" == *$'\n'"$mount"$'\n'* ]] && continue
    seen+="$mount"$'\n'
    parts+="${parts:+, }${mount} is ${pct}% full"
  done <<<"$out"

  [ -n "$parts" ] || return 0

  local msg
  msg="$(json_escape "Low disk space: ${parts}. Run the cleanup skill to see what can be removed (nothing is deleted without your approval).")"
  printf '{"systemMessage": "%s", "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "%s"}}\n' "$msg" "$msg"
}

main || true
exit 0
