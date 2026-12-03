# Shared repository selection for the Kovan shell entry points.
kovan_default_repo=yesvus/ops

kovan_select_repo() {
  case "$1" in
    yesvus/ops|yesvus/titiz|yesvus/birted|yesvus/kule) ;;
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

kovan_check_fetch_url() {
  local fetch_urls
  # Keep the final newline so command substitution cannot hide extra URLs.
  fetch_urls=$(pgit "$@" remote get-url --all origin && printf '.') &&
    [[ "$push_url" != *$'\n'* && "$repo_url" != *$'\n'* ]] &&
    [[ "$fetch_urls" == "$repo_url"$'\n.' || "$fetch_urls" == "$push_url"$'\n.' ]]
}

kovan_read_base() {
  local ref
  ref=$(pgit -C "$checkout" symbolic-ref --quiet refs/remotes/origin/HEAD 2>/dev/null) &&
    [[ $ref == refs/remotes/origin/?* ]] || return 1
  base_branch=${ref#refs/remotes/origin/}
  pgit -C "$checkout" check-ref-format "refs/heads/$base_branch"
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
