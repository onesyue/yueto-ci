# Policy gate timing

The quick and CI gates can now report elapsed time for each step and each
parallel test module. The slowest five checks are shown by default. A supplied
per-check budget warns independently of the ranking and preserves the gate exit
code. JSON output stays separate from command logs. Saved JSON Lines reports
can be re-ranked offline, with invalid records counted and skipped.

## Verification

The following checks ran from the lane root against base `c134149`. The Docker
snapshot used the staged implementation. Its Git tree matched the index.
The profiler tests ran on the read-only mount. The Linux quick gate used a
writable copy for the existing sibling lock fixtures.

```sh
GOTOOLCHAIN=go1.27.2 scripts/check-policy.sh quick --json --top 3 --budget-seconds 0.01
for test in test_gate_timing test_check_policy_entry test_literal_classes_20261125; do
  python3 -m unittest discover -s tests -p "$test.py"
done
GOTOOLCHAIN=go1.27.2 scripts/check-policy.sh quick
python3 scripts/check_flag_manifest.py
python3 -m compileall -q scripts tests
bash -n scripts/check-policy.sh
shellcheck --severity=warning scripts/*.sh
actionlint .github/workflows/*.yml
ruff check scripts/run-policy-tests.py scripts/gate_timing.py tests/test_gate_timing.py --output-format=concise
ruff format --check --line-length 100 scripts/gate_timing.py tests/test_gate_timing.py
uv run --no-project --with-requirements requirements-quality.txt python3 scripts/complexity-ratchet.py . --base origin/master
git diff --cached --check
scripts/scan-yueto-ci-gitleaks.sh
mkdir -p .lane-gate-work
snap=$(TMPDIR="$PWD/.lane-gate-work" scripts/run-policy-docker.sh --prepare-only --keep-snapshot)
git diff --cached --binary | git -C "$snap" apply --index
test "$(git write-tree)" = "$(git -C "$snap" write-tree)"
docker run --rm --platform linux/amd64 -v "$snap:/policy:ro" -w /policy yueto-policy-test:w7-ratchet bash -ec "python3 -m unittest discover -s tests -p test_gate_timing.py >&2; cp -R /policy /tmp/candidate; cd /tmp/candidate; scripts/check-policy.sh quick --json --top 3 --budget-seconds 30"
```

All listed checks passed. The initial JSON smoke run passed 9 modules.
The focused modules ran 7 profiler, 5 entry and 4
literal checks. Host quick passed 17 modules, including two extra matches from
a temporary editor ignore file. The clean staged Linux selection passed 15
modules. Its 86.32-second run produced 3 steps, 15 modules, 0 malformed rows
and 5 warnings despite a top-three display. The slowest module was
`test_ops_service_scope` at 79.48 seconds. The complexity ratchet passed for
235 files and 3,153 functions. Verification targeted the changed checks.
The full CI suite was not run.

The marker identifies the signed implementation commit. This report follows
in a separate signed commit.

LANE-DONE a56555a4a781d5fb4d0e733614ae725867166386
