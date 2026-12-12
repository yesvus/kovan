# Shared repository selection for the Kovan shell entry points.
kovan_default_repo=yesvus/ops

kovan_select_repo() {
  case "$1" in
    yesvus/ops|yesvus/titiz|yesvus/birted|yesvus/kule|\
    yesvus/yesvus-landing|yesvus/birtedcom|yesvus/personal|yesvus/leotron-yesvus|\
    yesvus/kovan) ;;
    *) printf 'repository is not allow-listed\n' >&2; return 1 ;;
  esac
  checkout=/workspace/${1#*/}
  repo_url=https://github.com/$1.git
  push_url=https://github.com/$1.git
  # Preserve the existing ops transport override. Non-ops jobs require the
  # canonical HTTPS destination regardless of the batch environment.
  if [[ $1 == "$kovan_default_repo" ]]; then
    push_url=${KOVAN_PUSH_URL:-$push_url}
  fi
}

kovan_read_job_repo() {
  if [[ -e "$1/repo" || -L "$1/repo" ]]; then
    [[ -f "$1/repo" && ! -L "$1/repo" ]] && cat -- "$1/repo"
  else
    printf '%s\n' "$kovan_default_repo"
  fi
}

kovan_check_push_url() {
  local push_urls
  # Keep the final newline so command substitution cannot hide extra URLs.
  push_urls=$(pgit "$@" remote get-url --push --all origin && printf '.') &&
    [[ "$push_url" != *$'\n'* && "$push_urls" == "$push_url"$'\n.' ]]
}

kovan_resolve_fetch_url() {
  local fetch_urls fetch_url effective_urls
  # Resolve with the same hardened configuration the fetch uses, then expand
  # insteadOf again via ls-remote --get-url (offline) to reject multi-step or
  # repository-local rewrites that git fetch would apply to the resolved URL.
  # Keep the final newline so command substitution cannot hide extra URLs.
  fetch_urls=$(
    unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
    export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1
    pgit -c protocol.ext.allow=never "$@" remote get-url --all origin && printf '.'
  ) || return
  [[ "$fetch_urls" == *$'\n.' ]] || return 1
  fetch_url=${fetch_urls%$'\n.'}
  [[ -n "$fetch_url" && "$fetch_url" != *$'\n'* ]] || return 1
  effective_urls=$(
    unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
    export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1
    pgit -c protocol.ext.allow=never "$@" ls-remote --get-url -- "$fetch_url" && printf '.'
  ) || return
  [[ "$effective_urls" == "$fetch_url"$'\n.' ]] || return 1
  [[ "$push_url" != *$'\n'* && "$repo_url" != *$'\n'* ]] &&
    [[ "$fetch_url" == "$repo_url" || "$fetch_url" == "$push_url" ]] || return 1
  printf '%s\n' "$fetch_url"
}

kovan_check_fetch_url() {
  local fetch_urls
  # Keep the final newline so command substitution cannot hide extra URLs.
  fetch_urls=$(pgit "$@" remote get-url --all origin && printf '.') &&
    [[ "$push_url" != *$'\n'* && "$repo_url" != *$'\n'* ]] &&
    [[ "$fetch_urls" == "$repo_url"$'\n.' || "$fetch_urls" == "$push_url"$'\n.' ]]
}

kovan_read_base() {
  local ref target=${1:-$checkout}
  ref=$(pgit -C "$target" symbolic-ref --quiet refs/remotes/origin/HEAD 2>/dev/null) &&
    [[ $ref == refs/remotes/origin/?* ]] || return 1
  base_branch=${ref#refs/remotes/origin/}
  pgit -C "$target" check-ref-format "refs/heads/$base_branch"
}

kovan_verify_parent_pr() {
  local pulls verdict
  base_sha=$(git -C "$checkout" rev-parse --verify "refs/remotes/origin/$requested_base^{commit}" 2>> "$setup_log") ||
    refuse_setup "could not resolve base branch $requested_base"
  pulls=$(github pulls-open json -- gh api -X GET "repos/$repository/pulls" \
    -f state=open -f "head=${repository%%/*}:$requested_base" -F per_page=100 2>> "$setup_log") ||
    refuse_setup "could not list pull requests for base branch $requested_base"
  verdict=$(python3 -I -c '
import json
import sys

repository, branch, sha = sys.argv[1:]
pulls = json.load(sys.stdin)
if not isinstance(pulls, list):
    raise ValueError("expected a list of pull requests")
heads = [pr["head"] for pr in pulls]
matching_shas = [
    head["sha"] for head in heads
    if head["ref"] == branch and (head["repo"] or {}).get("full_name") == repository
]
print("match" if sha in matching_shas else "moved" if matching_shas else "missing")
' "$repository" "$requested_base" "$base_sha" <<< "$pulls" 2>> "$setup_log") ||
    refuse_setup "could not list pull requests for base branch $requested_base"
  case "$verdict" in
    match) ;;
    moved) refuse_setup "base branch $requested_base moved since its pull request head" ;;
    missing) refuse_setup "base branch $requested_base has no open pull request in $repository" ;;
    *) refuse_setup "could not list pull requests for base branch $requested_base" ;;
  esac
}

kovan_snapshot_https_helpers() {
  local url=$1 helper_key helper
  local -a helpers=()
  kovan_credential_args=()
  if [[ "$url" =~ ^(https?://)([^/?\#]+) ]]; then
    helper_key="credential.${BASH_REMATCH[1]}${BASH_REMATCH[2]##*@}.helper"
    # Git returns 1 when the key has no values. NUL delimiters preserve helper commands.
    mapfile -d '' -t helpers < <(pgit config --global --null --get-all "$helper_key" 2>/dev/null)
    wait "$!" || [[ $? == 1 ]] || return $?
    # Replay every snapshot entry in order; an empty value resets the helper list.
    kovan_credential_args=(-c "$helper_key=")
    for helper in "${helpers[@]}"; do
      kovan_credential_args+=(-c "$helper_key=$helper")
    done
  fi
}

kovan_fetch_origin() {
  kovan_origin_transport "$1" fetch "${@:2}"
}

kovan_remote_head() {
  local out
  out=$(kovan_origin_transport "$1" ls-remote --timeout 20) || return
  awk '$1 == "ref:" && $2 ~ /^refs\/heads\// && $3 == "HEAD" {print substr($2, 12)}' <<< "$out"
}

kovan_remote_branch_exists() {
  [[ -n ${2:-} ]] || return 1
  kovan_origin_transport "$1" branch-exists --timeout 20 "$2" >/dev/null
}

kovan_origin_transport() (
  local target=$1 operation=$2 limit= fetch_url rc
  shift 2
  if [[ ${1:-} == --timeout && -n ${2:-} ]]; then
    limit=$2
    shift 2
  fi
  # Resolve and validate the effective destination in the environment the fetch
  # will use. The helper snapshot still needs the real global config, so it runs
  # before the export below.
  fetch_url=$(kovan_resolve_fetch_url -C "$target") || {
    rc=$?
    [[ $operation == branch-exists && $rc == 2 ]] && return 1
    return "$rc"
  }
  kovan_snapshot_https_helpers "$fetch_url" || {
    rc=$?
    [[ $operation == branch-exists && $rc == 2 ]] && return 1
    return "$rc"
  }
  unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
  export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1
  local -a cmd=(
    git -c core.hooksPath=/dev/null -c core.fsmonitor=false
    "${kovan_credential_args[@]}" -c protocol.ext.allow=never
    -C "$target"
  )
  case "$operation" in
    fetch) cmd+=(fetch -q --no-tags -- "$fetch_url" "$@") ;;
    ls-remote) cmd+=(ls-remote --symref -- "$fetch_url" HEAD) ;;
    branch-exists) cmd+=(ls-remote --exit-code --heads -- "$fetch_url" "refs/heads/$1") ;;
  esac
  if [[ -n "$limit" ]]; then
    timeout "$limit" "${cmd[@]}"
  else
    "${cmd[@]}"
  fi
)
