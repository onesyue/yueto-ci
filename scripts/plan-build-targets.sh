#!/usr/bin/env bash
set -euo pipefail

service="${1:-}"
ref_override="${2:-}"

[ -n "$service" ] || {
  echo "usage: $0 <service|group|all> [ref]" >&2
  exit 2
}

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"

# Keep Docker build inputs and source-only validators physically separate.
# Consumers must use the returned `matrix` for builds and
# `validation_matrix` for source validation; merging them would make source-only
# validators look like container services.
builds=$(jq -c --arg service "$service" --arg ref "$ref_override" '
  [
    .[]
    | select(
        $service == "all"
        or .service == $service
        or .group == $service
      )
    | if $ref != "" then .ref = $ref else . end
  ]
' "$repo_root/services.json")

validators=$(jq -c --arg service "$service" --arg ref "$ref_override" '
  [
    .[]
    | select(
        $service == "all"
        or .service == $service
        or .group == $service
      )
    | if $ref != "" then .ref = $ref else . end
  ]
' "$repo_root/validation-targets.json")

selected_count=$(jq -n \
  --argjson builds "$builds" \
  --argjson validators "$validators" \
  '($builds | length) + ($validators | length)')
[ "$selected_count" -gt 0 ] || {
  echo "unknown build service or validation target: $service" >&2
  exit 1
}

plan="$(jq -nc \
  --argjson builds "$builds" \
  --argjson validators "$validators" '
    ($builds + $validators
      | unique_by(.repo + "|" + .ref + "|" + .validation)
      | map({repo, ref, validation})
      | map(if .validation == "yue-node" then
          [. + {node_profile: "hy2"}, . + {node_profile: "vless"}]
        elif .validation == "yueboard" then
          (. as $row
           | ["quality", "race", "postgres", "migration", "e2e", "components", "frontends"]
           | map($row + {board_role: .}))
        else [.] end)
      | add) as $validation_matrix
    | {
        matrix: $builds,
        validation_matrix: $validation_matrix,
        has_builds: (($builds | length) > 0)
      }
  ')"

# Path filtering is opt-in. An unset or empty OPS_CHANGED_PATHS keeps this
# document byte-compatible with the unfiltered planner.
if [ -n "${OPS_CHANGED_PATHS:-}" ]; then
  printf '%s\n' "$plan" | python3 "$script_dir/ops-service-scope.py" filter-plan \
    --dispatch "$service" \
    --paths "$OPS_CHANGED_PATHS" \
    --source "${OPS_SOURCE:-}" --base "${OPS_MIGRATION_BASE:-}"
else
  printf '%s\n' "$plan"
fi
