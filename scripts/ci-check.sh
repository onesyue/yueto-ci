#!/bin/bash
# ci-check.sh <repo> <sha> [--local] [--board-ref SHA]: validation, never publication.
set -euo pipefail
unset CDPATH
ROOT=$(cd -- "$(dirname "$0")/.." && pwd)
fail() { echo "ci-check: $*" >&2; exit 2; }
usage() { fail 'usage: ci-check.sh <repo> <sha> [--local] [--board-ref SHA] [--prepare-only | --prepared RECEIPT]'; }
[ "$#" -ge 2 ] || usage
repo=$1
raw_sha=$2
shift 2
mode=remote
board_sha=""
board_ref_given=false
prepare_only=false
prepared=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --local) mode=--local; shift ;;
    --prepare-only) prepare_only=true; shift ;;
    --prepared) [ "$#" -ge 2 ] || usage; prepared=$2; shift 2 ;;
    --board-ref) [ "$#" -ge 2 ] || usage; board_sha=$2; board_ref_given=true; shift 2 ;;
    *) usage ;;
  esac
done
case "$repo" in
  yueops) ;;
  yueboard)
    [ "$prepare_only" = false ] && [ -z "$prepared" ] && [ -z "$board_sha" ] &&
      [ -z "${CI_CHECK_MIGRATION_BASE:-}" ] || fail 'Board/base/prepared options apply only to yueops'
    ;;
  yue-node)
    [ "$prepare_only" = false ] && [ -z "$prepared" ] &&
      [ -z "${CI_CHECK_MIGRATION_BASE:-}" ] || fail 'base/prepared options apply only to yueops'
    ;;
  *) fail "unsupported validation repository: $repo" ;;
esac
[[ "$raw_sha" =~ ^[0-9a-f]{7,40}$ ]] || fail 'sha must be 7 to 40 lowercase hex characters'
if [ "$prepare_only" = true ] || [ -n "$prepared" ]; then
  [ "$mode" = --local ] || usage
  [ "$prepare_only" = false ] || [ -z "$prepared" ] || usage
  [[ "$raw_sha" =~ ^[0-9a-f]{40}$ ]] && [[ "$board_sha" =~ ^[0-9a-f]{40}$ ]] &&
    [[ "${CI_CHECK_MIGRATION_BASE:-}" =~ ^[0-9a-f]{40}$ ]] || fail 'prepared phases require exact source, Board and migration base inputs'
fi
# ci-check is always validation-only. Explicit historical context is never a
# publication default; ordinary use resolves the signed desired Board snapshot.
if [ "$repo" = yueops ] || [ "$repo" = yue-node ]; then
  if [ "$board_ref_given" = false ]; then
    export YUETO_ROOT=${YUETO_ROOT:-$(dirname "$ROOT")}
    board_sha=$(python3 "$ROOT/scripts/ci_check_board.py" --root "$YUETO_ROOT") ||
      fail 'could not resolve the signed desired Board revision; supply --board-ref SHA'
  fi
  [[ "$board_sha" =~ ^[0-9a-f]{40}$ ]] || fail 'board ref must be an exact 40-hex commit SHA'
fi
[ "$mode" = remote ] || [ "$mode" = --local ] || usage
if [ "$repo" = yue-node ] && [ "$mode" = --local ]; then
  for tool in bash git python3; do
    command -v "$tool" >/dev/null || fail "$tool is required for yue-node --local"
  done
  if [ "${#raw_sha}" -lt 40 ]; then
    command -v gh >/dev/null || fail 'gh is required to resolve a short source SHA'
  fi
fi
if [[ "$raw_sha" =~ ^[0-9a-f]{40}$ ]]; then
  full_sha=$raw_sha
else
  full_sha=$(gh api --method GET "repos/onesyue/$repo/commits/$raw_sha" --jq .sha)
fi
[[ "$full_sha" =~ ^[0-9a-f]{40}$ ]] || fail 'could not resolve exact source SHA'
base=""
if [ "$repo" = yueops ]; then
  base=${CI_CHECK_MIGRATION_BASE:-}
  base_source="CI_CHECK_MIGRATION_BASE"
  if [ -z "$base" ]; then
    export YUETO_ROOT=${YUETO_ROOT:-$(dirname "$ROOT")}
    if base=$(python3 "$ROOT/scripts/ci_check_ops_base.py" --root "$YUETO_ROOT" \
         --candidate "$full_sha" --checkout "${YUEOPS_CHECKOUT:-}" 2>/dev/null) &&
       [[ "$base" =~ ^[0-9a-f]{40}$ ]]; then
      base_source="signed release.yaml"
    else
      base=$(gh api --method GET "repos/onesyue/$repo/commits/$full_sha" --jq '.parents[0].sha // empty')
      base_source="first parent"
    fi
  fi
  [[ "$base" =~ ^[0-9a-f]{40}$ ]] || fail 'migration base must be a full commit SHA'
  echo "ci-check: migration_base=$base ($base_source)" >&2
fi
[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ] || fail 'commit policy edits before validation'
policy_sha=$(git -C "$ROOT" rev-parse HEAD)
# Keep every failure log and intent receipt; cleanup removes only owned clones.
output=${CI_CHECK_OUTPUT:-$ROOT/.lane/ci-check-$(date -u +%Y%m%dT%H%M%SZ)-$$}
mkdir -p "$output"
output=$(cd "$output" && pwd)
echo "ci-check: evidence $output" >&2
if [ "$mode" = remote ]; then
  branch=$(git -C "$ROOT" symbolic-ref --quiet --short HEAD) || fail 'remote validation needs a named policy branch'
  exec python3 "$ROOT/scripts/ci_check_remote.py" --repo "$repo" --branch "$branch" --policy "$policy_sha" \
    --source "$full_sha" --base "$base" --board "$board_sha" --output "$output"
fi
checkouts=""
cleanup() { if [ -n "$checkouts" ]; then rm -rf -- "$checkouts"; fi; }
trap cleanup EXIT
clone_at() {
  local repository=$1 revision=$2 destination=$3 local_checkout=$4
  if [ -n "$local_checkout" ]; then
    git clone --quiet --no-hardlinks --dissociate "$local_checkout" "$destination"
    git -C "$destination" cat-file -e "${revision}^{commit}" 2>/dev/null || \
      git -C "$destination" fetch --quiet "https://github.com/onesyue/$repository.git" "$revision"
  else
    git clone --quiet "https://github.com/onesyue/$repository.git" "$destination"
  fi
  git -C "$destination" remote set-url origin "https://github.com/onesyue/$repository.git"
  # A developer clone is an object cache, never the default-branch authority.
  if [ "$repository" = yueto-ci ]; then
    git -C "$destination" -c credential.helper= -c http.extraheader= fetch --quiet origin refs/heads/master:refs/remotes/origin/master
  else
    git -C "$destination" fetch --quiet origin refs/heads/master:refs/remotes/origin/master
  fi
  git -C "$destination" checkout --quiet --detach "$revision"
}
if [ "$repo" = yue-node ]; then
  checkouts=$(mktemp -d "$output/checkouts.XXXXXX")
  clone_at yueto-ci "$policy_sha" "$checkouts/policy" "$ROOT"
  clone_at yue-node "$full_sha" "$checkouts/source" "${YUE_NODE_CHECKOUT:-}"
  clone_at yueboard "$board_sha" "$checkouts/board" "${YUEBOARD_CHECKOUT:-}"
  python3 "$checkouts/policy/scripts/ci_check_node_local.py" "$checkouts/source" "$full_sha" \
    "$checkouts/board" "$output"
  exit
fi
if [ "$repo" = yueboard ]; then
  command -v docker >/dev/null || fail 'docker is required for --local'
  checkouts=$(mktemp -d "$output/checkouts.XXXXXX")
  clone_at yueboard "$full_sha" "$checkouts/source" "${YUEBOARD_CHECKOUT:-}"
  clone_at yueto-ci "$policy_sha" "$checkouts/policy" "$ROOT"
  python3 "$checkouts/policy/scripts/ci_check_board_local.py" \
    --source "$checkouts/source" --policy "$checkouts/policy" \
    --source-sha "$full_sha" --policy-sha "$policy_sha" --output "$output/local"
  exit
fi
identity_args=(--source "$full_sha" --board "$board_sha" --policy "$policy_sha" --base "$base")
if [ -n "$prepared" ]; then
  # The execution phase must never inherit the preparation credential.
  for secret in GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN; do
    [ -z "${!secret:-}" ] || fail "credential environment is not allowed in prepared execution: $secret"
  done
  checkouts=$(python3 "$ROOT/scripts/ci_check_prepared.py" claim --receipt "$prepared" \
    --directory "$output" "${identity_args[@]}")
else
  checkouts=$(mktemp -d "$output/checkouts.XXXXXX")
fi
source=$checkouts/source
board=$checkouts/board
policy=$checkouts/policy
if [ -z "$prepared" ]; then
  clone_at yueops "$full_sha" "$source" "${YUEOPS_CHECKOUT:-}"
  clone_at yueboard "$board_sha" "$board" "${YUEBOARD_CHECKOUT:-}"
  clone_at yueto-ci "$policy_sha" "$policy" "$ROOT"
  if [ "$prepare_only" = true ]; then
    python3 "$ROOT/scripts/ci_check_prepared.py" prepare --receipt "$output/prepared.json" \
      --directory "$checkouts" "${identity_args[@]}"
    # Transfer ownership only after all clones and the receipt are complete.
    checkouts=""
    exit 0
  fi
fi
command -v docker >/dev/null || fail 'docker is required for --local'
export GITHUB_SHA=$policy_sha GITHUB_RUN_ID=1 GITHUB_RUN_ATTEMPT=1
export GITHUB_REPOSITORY=onesyue/yueto-ci RUNNER_OS=Linux RUNNER_ARCH=X64
export ImageVersion=ci-check-local
python3 - "$full_sha" "$output/targets.json" <<'PY'
import json, sys
sha, dest = sys.argv[1:]
json.dump({'matrix': [], 'validation_matrix': [{'validation': 'yueops', 'repo': 'onesyue/yueops', 'ref': sha}],
           'has_builds': False}, open(dest, 'w'))
PY
if [ -f "$policy/scripts/ops-service-scope.py" ] &&
   python3 "$policy/scripts/ops-service-scope.py" changed-paths \
     --source "$source" --base "$base" > "$output/ops-changed-paths.txt" 2>/dev/null; then
  python3 "$policy/scripts/ops-service-scope.py" filter-plan \
    --dispatch yueops --source "$source" --base "$base" \
    --paths "$output/ops-changed-paths.txt" \
    --selection-output "$output/ops-selection-matrix.json" \
    < "$output/targets.json" > "$output/targets.next.json"
  mv -- "$output/targets.next.json" "$output/targets.json"
fi
python3 "$policy/scripts/pytest-shards.py" expand --targets "$output/targets.json" \
  --source "$source" --board "$board_sha" --runner ubuntu-24.04 --capacity 20 --shards 16 \
  --validation-only > "$output/admission.json" 2> "$output/planner.log"
python3 "$policy/scripts/ci_check_local.py" --source "$source" --board "$board" \
  --policy "$policy" --admission "$output/admission.json" --output "$output/local" --base "$base"
