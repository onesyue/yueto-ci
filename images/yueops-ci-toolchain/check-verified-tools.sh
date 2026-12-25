#!/bin/bash
# Read expected versions from the copied installers, never a second pin ledger.
set -euo pipefail
scripts=/opt/yueops-ci-tools/.ci-policy/scripts
buildx_version=$(sed -n "s/^readonly BUILDX_VERSION='\([^']*\)'$/\1/p" "$scripts/install-verified-buildx.sh")
cosign_version=$(sed -n "s/^readonly COSIGN_VERSION='\([^']*\)'$/\1/p" "$scripts/install-cosign.sh")
gitleaks_version=$(sed -n "s@^release_url='https://github.com/gitleaks/gitleaks/releases/download/v\([^/]*\)/[^']*'\$@\1@p" "$scripts/ops-validation-gitleaks.sh")
[ -n "$buildx_version" ] && [ -n "$cosign_version" ] && [ -n "$gitleaks_version" ]
test "$(/usr/local/bin/gitleaks version)" = "$gitleaks_version"
syft_version=$(sed -n "s/^readonly SYFT_VERSION='\([^']*\)'$/\1/p" "$scripts/install-verified-syft.sh")
test -n "$syft_version"
actual=$(/usr/local/bin/syft version | awk '$1 == "Version:" {print $2}')
if [[ "$actual" != "$syft_version" ]]; then
  echo "Syft version mismatch: expected $syft_version, got $actual" >&2
  exit 1
fi
test "$(stat -c '%u' /usr/local/bin/gitleaks)" = "$(id -u)"
test "$(cosign version | awk '/^[[:space:]]*GitVersion:/ {print $2}')" = "$cosign_version"
actual=$(docker buildx version)
[[ "$actual" == "github.com/docker/buildx $buildx_version "* ]]
# GitHub container jobs may replace HOME. Prove system-wide plugin discovery.
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
actual=$(HOME="$scratch" DOCKER_CONFIG="$scratch" docker buildx version)
[[ "$actual" == "github.com/docker/buildx $buildx_version "* ]]
# Board lint tools use the same authority as hosted and local executors.
unset LINT_TOOL_VERSIONS_READY
# shellcheck source=scripts/lint-tool-versions.sh
source "$scripts/lint-tool-versions.sh"
[ "${LINT_TOOL_VERSIONS_READY:-}" = 1 ]
govuln_out="$(/usr/local/bin/govulncheck -version)"
grep -qF "$GOVULNCHECK_VERSION" <<<"$govuln_out"
lint_out="$(/usr/local/bin/golangci-lint version)"
grep -qF "$GOLANGCI_LINT_VERSION" <<<"$lint_out"
