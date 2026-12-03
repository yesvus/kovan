#!/usr/bin/env bash
# Best-effort scratch cleanup before dispatch.
set -uo pipefail
shopt -s nullglob

skip() {
  printf 'sweep-tmp: %s\n' "$1" >&2
  exit 0
}

days=${KOVAN_SWEEP_DAYS-2}
[[ $days =~ ^0*[1-9][0-9]*$ ]] || skip 'KOVAN_SWEEP_DAYS must be a positive integer'
batch=${KOVAN_BATCH_DIR:-$PWD}
[[ $batch == /* ]] || batch=$PWD/$batch
batch_logical=$batch
batch_logical=$(realpath -s -m -- "$batch_logical") ||
  skip 'batch directory unavailable'
batch=$(CDPATH= cd -P -- "$batch" && pwd -P) || skip 'batch directory unavailable'
[[ $batch != //* ]] || batch=${batch:1}
root=${KOVAN_SWEEP_ROOT-/tmp}
[[ -n $root ]] || skip 'sweep root unavailable'
[[ $root == /* ]] || root=./$root
CDPATH= cd -P -- "$root" || skip 'sweep root unavailable'
root=$PWD
[[ $root != //* ]] || root=${root:1}
[[ ! . -ef / && ( $root == /tmp || -v KOVAN_SWEEP_ROOT ) ]] ||
  skip 'refusing unsafe sweep root'
[[ -d /proc/self/fd ]] && command -v readlink >/dev/null &&
  command -v xargs >/dev/null || skip 'process inspection unavailable'
command -v mountpoint >/dev/null || skip 'mount inspection unavailable'

exec {lock}>>"$batch/.sweep-tmp.lock" || skip 'could not open batch lock'
flock -n -E 75 "$lock"
case $? in
  0) ;;
  75) skip 'batch sweep already running' ;;
  *) skip 'could not lock batch sweep' ;;
esac

# Snapshot mount points once. rm --one-file-system still descends into a
# same-device bind mount below the entry, so keep any entry that contains one.
mountinfo=${KOVAN_SWEEP_MOUNTINFO-/proc/self/mountinfo}
mapfile -t mount_lines <"$mountinfo" ||
  skip 'mount inspection unavailable'
declare -a mount_points=()
for line in "${mount_lines[@]}"; do
  read -r -a fields <<<"$line"
  (( ${#fields[@]} >= 5 )) || continue
  printf -v decoded '%b' "${fields[4]}"
  mount_points+=("$decoded")
done
unset mount_lines line fields decoded

# Take one snapshot of visible cwd, fd and exe targets. Processes can exit or
# close descriptors during enumeration. NUL delimiters preserve arbitrary path
# names.
self_cwd=$(readlink -- /proc/$$/cwd 2>/dev/null) ||
  skip 'process inspection unavailable'
[[ -n $self_cwd ]] || skip 'process inspection unavailable'
declare -A in_use=()
while IFS= read -r -d '' target; do
  [[ $target == "$root/"* ]] || continue
  relative=${target#"$root/"}
  name=${relative%%/*}
  [[ -n $name ]] || continue
  in_use["$name"]=1
  # Linux appends this suffix to deleted targets.
  if [[ $name == *' (deleted)' ]]; then
    name=${name%' (deleted)'}
    [[ -z $name ]] || in_use["$name"]=1
  fi
done < <(printf '%s\0' /proc/[0-9]*/cwd /proc/[0-9]*/fd/[0-9]* \
  /proc/[0-9]*/exe |
  xargs -0 -r readlink -z -- 2>/dev/null)

# Tezgah writes tezgah-* runtime files here at startup (sshd pid, Caddy
# configs) and reads them later, so age and open descriptors do not prove them
# unused.
TZ=UTC0 find -P . -mindepth 1 -maxdepth 1 ! -name opencode-runtime \
  ! -name 'tezgah-*' \
  ! -type s ! -newermt "$days days ago" -printf '%f\0' |
  {
    removed=0
    while IFS= read -r -d '' name; do
      entry=$root/$name
      [[ ${in_use["$name"]+yes} || $batch == "$entry" ||
        $batch == "$entry/"* ||
        $batch_logical == "$entry" || $batch_logical == "$entry/"* ||
        ( ! -L $entry && -S $entry ) ]] &&
        continue
      if [[ ! -L $entry && -d $entry ]]; then
        # rm --one-file-system still descends into a same-device bind mount.
        mountpoint -q -- "$entry" && continue
        nested_mount=0
        for mount_point in "${mount_points[@]}"; do
          [[ $mount_point == "$entry" || $mount_point == "$entry/"* ]] ||
            continue
          nested_mount=1
          break
        done
        (( nested_mount )) && continue
        socket=$(find -P "$entry" -xdev -type s -print -quit) ||
          continue
        [[ -z $socket ]] || continue
      fi
      [[ . -ef $root ]] || skip 'sweep root changed during cleanup'
      if rm -rf --one-file-system --preserve-root=all -- "$entry"; then
        printf 'sweep-tmp: removed %q\n' "$entry" >&2
        ((removed += 1))
      else
        printf 'sweep-tmp: could not remove %q\n' "$entry" >&2
      fi
    done
    printf 'sweep-tmp: removed %d entries\n' "$removed" >&2
  } || skip 'candidate scan failed'
exit 0
