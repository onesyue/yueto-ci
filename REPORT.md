# Offline fingerprint audit

Run `python3 -m scripts.input_fingerprint.fingerprint --repo PATH --service NAME --verify-cache-key --diagnose-strays --json`. Both flags also work separately.

- The verifier pins one commit, replays it in reverse tree order and checks the canonical input and context hashes. It reports differing reuse fields without exposing build argument values.
- The diagnostic groups Git-untracked and Git-ignored names by input, context-only or excluded impact using committed rules. Excluded paths alone pass. It never hashes local file contents. Existing compute and comparison defaults are unchanged.

## Findings and verification

The acceptance criteria were stable committed keys, detection of injected drift and accurate stray classification. Exit codes are 0 for clean, 1 for drift, 2 for usage or configuration errors and 3 for unknown inputs. The fingerprint lane owned the code, tests and report. Read-only gate discovery and independent review identified the discovery rules, a scoped root ignore case and ambiguous services. Both regression cases now pass.

Local and network-disabled Linux pytest each passed 98 tests and 170 subtests. The quick author gate passed 13 modules. Ruff, flag validation, compilation, whitespace and Gitleaks passed. The ratchet checked 234 files and 3,149 functions with 0 Go and 2 Python dead-code findings within budget. Pyright showed seven existing diagnostics in unchanged functions and no new errors.

```sh
python3 -m pytest -q tests/test_input_fingerprint.py -k 'cache_key or stray or audit' --tb=line
python3 -m pytest -q tests/test_input_fingerprint.py -k 'scoped_unit or ambiguous_service_in_either_order' --tb=line
python3 -m pytest -p no:cacheprovider -q --tb=short scripts/input_fingerprint tests/test_input_fingerprint.py tests/test_fingerprint_reuse.py tests/test_input_shadow_policy.py tests/test_policy_discovery_contract.py
docker run --rm --platform linux/amd64 --network none -v "$PWD:/policy:ro" -w /policy -e PYTHONDONTWRITEBYTECODE=1 -e TZ=UTC yueto-policy-test:w7-ratchet python3 -m pytest -p no:cacheprovider -q --tb=short scripts/input_fingerprint tests/test_input_fingerprint.py tests/test_fingerprint_reuse.py tests/test_input_shadow_policy.py tests/test_policy_discovery_contract.py
GOTOOLCHAIN=go1.27.2 scripts/check-policy.sh quick
ruff check scripts/input_fingerprint/audit.py scripts/input_fingerprint/fingerprint.py tests/test_input_fingerprint.py
python3 scripts/check_flag_manifest.py
python3 -m compileall -q scripts tests
python3 -m pip install --disable-pip-version-check --target "$PWD/.serena/cache/quality" -r requirements-quality.txt --quiet
PYTHONPATH="$PWD/.serena/cache/quality" GOTOOLCHAIN=go1.27.2 python3 scripts/complexity-ratchet.py . --base origin/master
git diff --cached --check
bash scripts/scan-yueto-ci-gitleaks.sh
git verify-commit HEAD
SCAN_BASE=$(git rev-parse origin/master) SCAN_HEAD=$(git rev-parse HEAD) bash scripts/scan-yueto-ci-gitleaks.sh
```

The marker identifies the signed implementation commit. The following commit adds only this report.

LANE-DONE 2251a31748c714f39c33e7b8eabe0c9d5abd6864
