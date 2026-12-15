#!/bin/sh
# Azure VM Docker startup gate. Install as root-owned 0755 under /usr/local/libexec.
# The UUID file is created by the operator only after identifying the managed data disk.
set -eu

root=/srv/udyog
uuid_file=/etc/udyog/managed-disk.uuid
sentinel=$root/.managed-disk-sentinel

fail() {
    echo "udyog managed data disk check failed: $1" >&2
    exit 1
}

[ -f "$uuid_file" ] && [ ! -L "$uuid_file" ] || fail 'UUID file missing or symlinked'
[ "$(stat -c '%u:%g:%a' "$uuid_file")" = '0:0:600' ] || fail 'UUID file ownership or mode'
expected=$(cat "$uuid_file")
printf '%s\n' "$expected" | grep -Eq '^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$' || fail 'invalid UUID file'
mountpoint -q "$root" || fail 'mountpoint absent'
[ "$(findmnt -n -o TARGET --mountpoint "$root")" = "$root" ] || fail 'wrong mount target'
[ "$(findmnt -n -o FSTYPE --mountpoint "$root")" = ext4 ] || fail 'wrong filesystem'
actual=$(findmnt -n -o UUID --mountpoint "$root" | tr '[:upper:]' '[:lower:]')
expected=$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')
[ "$actual" = "$expected" ] || fail 'wrong disk UUID'
[ -f "$sentinel" ] && [ ! -L "$sentinel" ] || fail 'sentinel missing or symlinked'
[ "$(stat -c '%u:%g:%a' "$sentinel")" = '0:0:444' ] || fail 'sentinel ownership or mode'
