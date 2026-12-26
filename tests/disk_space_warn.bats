#!/usr/bin/env bats
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

setup() {
  load 'test_helper'
  HOOK="${REPO_ROOT}/dot-claude/hooks/disk-space-warn.sh"
  SETTINGS="${REPO_ROOT}/dot-claude/settings.json"
  FAKEBIN="${BATS_TEST_TMPDIR}/bin"
  mkdir -p "$FAKEBIN"
  DF_OUT="${BATS_TEST_TMPDIR}/df.out"
  unset CC_DISK_WARN_PCT
  fake_uname Linux
  DF_ARGS="${BATS_TEST_TMPDIR}/df.args"
  # Fake df logs its arguments, prints DF_OUT and exits with DF_RC
  # (default 0). With DF_NO_L set it rejects -l like an old busybox.
  cat >"$FAKEBIN/df" <<EOF
#!/bin/bash
echo "\$*" >>"$DF_ARGS"
if [ -n "\${DF_NO_L:-}" ] && [[ " \$* " == *" -l "* ]]; then
  echo "df: invalid option -- 'l'" >&2
  exit 1
fi
cat "$DF_OUT"
exit "\${DF_RC:-0}"
EOF
  chmod +x "$FAKEBIN/df"
  export PATH="$FAKEBIN:$PATH"
}

fake_uname() {
  printf '#!/bin/bash\necho %s\n' "$1" >"$FAKEBIN/uname"
  chmod +x "$FAKEBIN/uname"
}

# Write df -P -T output. Each argument: "type|pct|mount", with
# DF_DEVICE as the device column (default /dev/sdx1).
df_rows() {
  local row type pct mount
  echo "Filesystem     Type     1024-blocks     Used Available Capacity Mounted on" >"$DF_OUT"
  for row in "$@"; do
    IFS='|' read -r type pct mount <<<"$row"
    printf '%-14s %-8s 1000000   500000    500000      %s%% %s\n' \
      "${DF_DEVICE:-/dev/sdx1}" "$type" "$pct" "$mount" >>"$DF_OUT"
  done
}

@test "script has valid syntax" {
  run bash -n "$HOOK"
  [ "$status" -eq 0 ]
}

@test "79% is silent" {
  df_rows "ext4|79|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "80% warns with one JSON line" {
  df_rows "ext4|80|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ "$(printf '%s\n' "$output" | wc -l)" -eq 1 ]
  msg="$(printf '%s' "$output" | jq -r '.systemMessage')"
  [[ "$msg" == "Low disk space: / is 80% full. Run the cleanup skill"* ]]
  [ "$(printf '%s' "$output" | jq -r '.hookSpecificOutput.hookEventName')" = "SessionStart" ]
  [ "$(printf '%s' "$output" | jq -r '.hookSpecificOutput.additionalContext')" = "$msg" ]
}

@test "pseudo and network filesystems at 100% are silent" {
  df_rows "tmpfs|100|/run" "efivarfs|100|/sys/firmware/efi/efivars" \
    "squashfs|100|/snap/core/1" "devtmpfs|100|/dev" "nfs4|100|/mnt/nfs" \
    "cifs|100|/mnt/share" "fuse.sshfs|100|/mnt/ssh" "9p|100|/mnt/wsl" \
    "iso9660|100|/media/cd" "ext4|40|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "erofs image at 100% is silent" {
  df_rows "erofs|100|/usr" "ext4|40|/var"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "composefs overlay on / at 100% is silent" {
  DF_DEVICE=composefs df_rows "overlay|100|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "composefs skip leaves other full disks warning" {
  {
    echo "Filesystem     Type     1024-blocks     Used Available Capacity Mounted on"
    echo "composefs      overlay  1000 1000 0 100% /"
    echo "/dev/vda4      xfs      1000 910 90 91% /var"
  } >"$DF_OUT"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == "Low disk space: /var is 91% full."* ]]
}

@test "fuseblk (NTFS) is a real disk" {
  df_rows "fuseblk|95|/mnt/windows"
  run "$HOOK"
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == *"/mnt/windows is 95% full"* ]]
}

@test "overlay on / warns" {
  df_rows "overlay|90|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == "Low disk space: / is 90% full."* ]]
}

@test "overlay elsewhere is silent" {
  df_rows "overlay|90|/var/lib/docker/overlay2/abc/merged" "ext4|40|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "two full disks give one line" {
  df_rows "ext4|85|/" "xfs|92|/data"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ "$(printf '%s\n' "$output" | wc -l)" -eq 1 ]
  msg="$(printf '%s' "$output" | jq -r '.systemMessage')"
  [[ "$msg" == "Low disk space: / is 85% full, /data is 92% full. Run"* ]]
}

@test "df is asked for local filesystems only" {
  df_rows "ext4|40|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ "$(cat "$DF_ARGS")" = "-l -P -T" ]
}

@test "partial df output with exit 1 still warns" {
  df_rows "ext4|95|/"
  export DF_RC=1
  run "$HOOK"
  [ "$status" -eq 0 ]
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == "Low disk space: / is 95% full."* ]]
}

@test "df timeout status is silent with status 0" {
  df_rows "ext4|95|/"
  local code
  for code in 124 137; do
    DF_RC="$code" run "$HOOK"
    [ "$status" -eq 0 ]
    [ -z "$output" ] || { echo "warned on exit $code"; return 1; }
  done
}

@test "df failing with no output is silent with status 0" {
  : >"$DF_OUT"
  DF_RC=1 run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "df without -l is retried without it" {
  df_rows "ext4|95|/"
  DF_NO_L=1 run "$HOOK"
  [ "$status" -eq 0 ]
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == *"/ is 95% full"* ]]
  [ "$(sed -n 2p "$DF_ARGS")" = "-P -T" ]
}

@test "df printing garbage is silent with status 0" {
  printf 'garbage\n\x01\x02 nonsense 99%% here\n' >"$DF_OUT"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "df missing is silent with status 0" {
  rm "$FAKEBIN/df"
  run env PATH="$FAKEBIN" /bin/bash "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "mount path with spaces, quotes and backslash gives valid JSON" {
  df_rows 'ext4|88|/mnt/my "big" disk\x'
  run "$HOOK"
  [ "$status" -eq 0 ]
  msg="$(printf '%s' "$output" | jq -r '.systemMessage')"
  [[ "$msg" == 'Low disk space: /mnt/my "big" disk\x is 88% full.'* ]]
}

@test "control characters in a mount path are dropped" {
  df_rows "$(printf 'ext4|88|/mnt/a\tb')"
  run "$HOOK"
  [ "$status" -eq 0 ]
  msg="$(printf '%s' "$output" | jq -r '.systemMessage')"
  [[ "$msg" == "Low disk space: /mnt/ab is 88% full."* ]]
}

@test "non-Linux is silent" {
  fake_uname MINGW64_NT-10.0
  df_rows "ext4|99|/"
  run "$HOOK"
  [ "$status" -eq 0 ]
  [ -z "$output" ]
  fake_uname Darwin
  run "$HOOK"
  [ -z "$output" ]
}

@test "CC_DISK_WARN_PCT lowers the threshold" {
  df_rows "ext4|42|/"
  CC_DISK_WARN_PCT=40 run "$HOOK"
  [[ "$(printf '%s' "$output" | jq -r '.systemMessage')" == *"/ is 42% full"* ]]
}

@test "CC_DISK_WARN_PCT raises the threshold" {
  df_rows "ext4|85|/"
  CC_DISK_WARN_PCT=90 run "$HOOK"
  [ -z "$output" ]
}

@test "bad CC_DISK_WARN_PCT values fall back to 80" {
  local bad
  for bad in 0 101 abc -5 "" "50 " 1e2 1000; do
    df_rows "ext4|79|/"
    CC_DISK_WARN_PCT="$bad" run "$HOOK"
    [ -z "$output" ] || { echo "79% warned with '$bad'"; return 1; }
    df_rows "ext4|80|/"
    CC_DISK_WARN_PCT="$bad" run "$HOOK"
    [ -n "$output" ] || { echo "80% silent with '$bad'"; return 1; }
  done
}

@test "hook is registered under SessionStart in settings.json" {
  run jq -e '[.hooks.SessionStart[].hooks[] | select(.command == "\"$HOME/.claude/hooks/disk-space-warn.sh\"" and .timeout == 5)] | length == 1' "$SETTINGS"
  [ "$status" -eq 0 ]
}
