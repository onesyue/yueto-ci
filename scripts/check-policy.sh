#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

mode=${1:-quick}
case "$mode" in
  quick|ci) if (( $# )); then shift; fi ;;
  -*) mode=quick ;;
  *) echo 'usage: scripts/check-policy.sh [quick|ci] [--profile|--json] [options]' >&2; exit 2 ;;
esac
if (( $# )); then
  exec python3 scripts/gate_timing.py run "$mode" "$@"
fi

# In a profiled invocation only, the parent times successive step markers.
# Redirect each command so it cannot inherit the marker pipe.
timings=${_POLICY_MODULE_TIMINGS:-}
unset _POLICY_MODULE_TIMINGS
log_fd=1
if [[ -n "$timings" ]]; then
  log_fd=2
fi
policy_step() {
  if [[ -n "$timings" ]]; then printf '%s\n' "$1"; fi
}

policy_step toolchain
for tool in python3 go shellcheck actionlint; do
  command -v "$tool" >/dev/null || { echo "policy requires $tool on PATH" >&2; exit 2; }
done
source scripts/lint-tool-versions.sh
version=$(actionlint -version) && version=${version#v} && [[ ${version%%$'\n'*} == "$ACTIONLINT_VERSION" ]] || {
  echo "policy requires actionlint $ACTIONLINT_VERSION on PATH" >&2
  exit 2
}
python3 scripts/run-policy-tests.py --check-tools >&"$log_fd"

if [[ "$mode" == ci ]]; then
  policy_step flag-manifest
  python3 scripts/check_flag_manifest.py >&"$log_fd"
  policy_step workflow-security
  python3 scripts/check_workflow_security.py >&"$log_fd"
  policy_step step-timeouts
  python3 scripts/check_step_timeouts.py >&"$log_fd"
  policy_step policy-tests
  python3 scripts/run-policy-tests.py ${timings:+--timings "$timings"} >&"$log_fd"
  policy_step python-syntax
  # compileall writes .pyc; keep that cache off a read-only checkout
  # (local official docker replay mounts the tree ro).
  pycache=${TMPDIR:-/tmp}/yueto-policy-pycache
  mkdir -p "$pycache" >&"${log_fd:-1}"
  PYTHONPYCACHEPREFIX=$pycache python3 -m compileall -q scripts tests >&"${log_fd:-1}"
  policy_step shell-syntax
  for script in scripts/*.sh; do
    bash -n "$script"
  done >&"$log_fd"
  policy_step shellcheck
  shellcheck --severity=warning scripts/*.sh >&"$log_fd"
else
  policy_step policy-tests
  python3 scripts/run-policy-tests.py --changed ${timings:+--timings "$timings"} >&"$log_fd"
fi
policy_step actionlint
actionlint .github/workflows/*.yml >&"$log_fd"
