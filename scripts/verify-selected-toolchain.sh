#!/usr/bin/env bash
# Exercise the immutable image used by validation when the selected image or its gate changes.
set -euo pipefail
image=$(PYTHONPATH=scripts python3 -c 'from ci_check_local import image_from_workflow; print(image_from_workflow())')
base=${BEFORE:-}
if [[ "$base" =~ ^0{40}$ ]]; then
  # A new lane push has a zero before SHA. Its first parent is the merge baseline.
  base=$(git rev-parse --verify --quiet HEAD^ || true)
elif [[ -z "$base" ]] || ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
  # A shallow checkout can omit the start of a multi-commit push.
  base=''
fi
if [[ -n "$base" ]] && git diff --quiet "$base" HEAD -- \
    scripts/verify-selected-toolchain.sh scripts/ops-validation-gitleaks.sh; then
  # The policy suite requires this plain image to match both other consumers.
  previous=$(git show "$base:.github/workflows/build.yml" | python3 -c \
    'import sys, yaml; print(yaml.safe_load(sys.stdin)["jobs"]["ops-service-selection"]["container"]["image"])')
  if [[ "$image" == "$previous" ]]; then
    echo "Validation image and offline checks are unchanged."
    exit 0
  fi
fi

docker run --rm --platform linux/amd64 --network none --read-only \
  --user 1001:1001 --tmpfs /tmp:rw,exec,mode=1777 --shm-size=256m \
  --mount "type=bind,src=$GITHUB_WORKSPACE,dst=/work/.ci-policy,readonly" \
  --env GITHUB_WORKSPACE=/work --env RUNNER_TEMP=/tmp "$image" bash -euc '
    test -x /usr/local/bin/gitleaks
    test "$(stat -c %u /usr/local/bin/gitleaks)" = "$(id -u)"
    bash "$GITHUB_WORKSPACE/.ci-policy/scripts/ops-validation-gitleaks.sh"
    yueops-ci-toolchain-selfcheck
  '
