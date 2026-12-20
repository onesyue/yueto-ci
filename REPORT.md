# Quality ratchet diagnostics

Compared with `902a6c6`, the text and `--json` reports group failures by file,
line, function and metric. Each delta is the measured value minus its allowed
limit. Dead-code budgets remain per language, with current findings counted by
file. The baseline and thresholds are unchanged.

The original checkout failed on `load_manifest` at 52 CCN and 81 NLOC against
42 and 69. The new JSON report reproduced both deltas (+10 and +12) on a clean
base snapshot. Extracting the shared-input checks reduced the function to
39 CCN and 65 NLOC without changing the validation order.

## Verification

Pytest passed 235 tests and 205 subtests, then 14 tests and 6 subtests in
the final ratchet suite including the new encoding case. The quick gate
passed 13 modules. Both ratchet formats passed for 231 files and 3,065
functions, with zero Go and one Python dead-code finding. Ruff, Pyright
with the runtime import paths, the base-relative toolchain check and the
working-tree Gitleaks scan passed.

```sh
export GOTOOLCHAIN=go1.27.2 TZ=UTC
python3 -m pip install --disable-pip-version-check --no-cache-dir --target .lane/quality -r requirements-quality.txt
python3 -m pytest -q tests/test_complexity_ratchet.py tests/test_ops_service_scope.py tests/test_input_shadow_policy.py scripts
python3 -m pytest -q tests/test_complexity_ratchet.py
ruff check scripts/complexity-ratchet.py tests/test_complexity_ratchet.py scripts/ops-service-scope.py
ruff format --check scripts/complexity-ratchet.py tests/test_complexity_ratchet.py
printf '%s\n' '{"extraPaths":["../scripts/lib","quality"],"typeCheckingMode":"basic","pythonVersion":"3.13"}' >.lane/pyrightconfig.json
pyright --project .lane/pyrightconfig.json scripts/complexity-ratchet.py tests/test_complexity_ratchet.py scripts/ops-service-scope.py
git merge-base --is-ancestor origin/master HEAD
PYTHONPATH="$PWD/.lane/quality" python3 scripts/complexity-ratchet.py . --base origin/master
PYTHONPATH="$PWD/.lane/quality" python3 scripts/complexity-ratchet.py . --base origin/master --json
scripts/check-policy.sh quick
docker build --platform linux/amd64 -f images/policy-test/Dockerfile -t yueto-policy-test:w7-ratchet .
TMPDIR="$PWD/.lane" scripts/run-policy-docker.sh --prepare-only --keep-snapshot >.lane/snapshot
snapshot=$(cat .lane/snapshot)
PYTHONPATH="$PWD/.lane/quality" python3 scripts/complexity-ratchet.py "$snapshot" --base HEAD --json
git checkout-index --all --force --prefix="$snapshot/"
GITHUB_WORKSPACE="$snapshot" BEFORE="$(git rev-parse origin/master)" bash scripts/verify-selected-toolchain.sh
(cd "$snapshot" && scripts/run-policy-docker.sh --image yueto-policy-test:w7-ratchet --preflight)
(cd "$snapshot" && scripts/run-policy-docker.sh --image yueto-policy-test:w7-ratchet ci)
TMPDIR="$PWD/.lane" bash scripts/scan-yueto-ci-gitleaks.sh
git diff --cached --check
```

The Docker replay overlaid staged files on the HEAD snapshot. The wrapper
exited 1 with 119 of 122 modules passing. Two modules needed writable fixtures,
and Gitleaks installation and cold Go compilation timed out. All three modules
(17 tests) passed in a writable copy in the same Linux/amd64 image, as did the
remaining compile and lint steps. Gitleaks 8.30.1 was verified against the
pinned archive hash. The full suite was run once.

```sh
python3 -m compileall -q scripts tests
for script in scripts/*.sh; do bash -n "$script"; done
shellcheck --severity=warning scripts/*.sh
actionlint .github/workflows/*.yml
go build -o /tmp/list-integration-tests scripts/list-integration-tests.go
python3 -m unittest discover -s tests -p "test_policy_helper_failures.py"
python3 -m unittest discover -s tests -p "test_siblings_lock.py"
GITLEAKS_BIN=/tmp/gitleaks python3 -m unittest discover -s tests -p "test_gitleaks_current_tree.py"
```
