# Workflow pin and artifact audit

Base `902a6c626f9f410fe2954c60252a9439ced73b38` · branch `lane/codex-ytci-w7-workflow-pin-audit`

All 123 references to 15 actions across 15 workflows used full commit IDs. All seven downloads explicitly failed on digest mismatch. No workflow pins changed. The policy suite now checks parsed job and step references, including quoted and inline YAML, and rejects ambiguous keys, noncanonical paths and ignored download errors.

Live handoff selection requires SHA-256 metadata and retries list timeouts. Offline lists may omit the digest. Download actions still verify the archive bytes. Add `--json` to the pin check or either candidate CLI for status and error codes. Locations are one-based. Handoff JSON omits artifact names, digests and paths. Default workflow output is unchanged.

The base exceeded the existing complexity budget for `load_manifest`. Extracting its service catalog check reduced complexity from 52 to 39 and code lines from 81 to 64 without changing the budget.

## Verification

- `python3 scripts/check_workflow_pins.py --json` passed. The counts above cover source references, not upstream commit provenance.
- `GOTOOLCHAIN=go1.27.2 PYTHONPATH="$PWD/__pycache__/w7/quality" python3 scripts/complexity-ratchet.py . --base 902a6c626f9f410fe2954c60252a9439ced73b38` passed with 234 files and 3,071 functions. Analyzers came from `python3 -m pip install --disable-pip-version-check --target __pycache__/w7/quality -r requirements-quality.txt`.
- `ruff check --no-cache --output-format concise scripts/{check_workflow_pins,candidate-artifact,candidate-receipt,lib/policy_cli}.py tests/test_workflow_pins.py` and `ruff format --no-cache --check scripts/check_workflow_pins.py scripts/lib/policy_cli.py tests/test_workflow_pins.py` passed. A separate Ruff comparison found no new diagnostics in modified files.
- `GOTOOLCHAIN=go1.27.2 TZ=UTC PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -q -rs tests scripts` had 1,394 passes, 71 recorder failures and two Linux-only skips on macOS. Disabling plugin loading suppressed the recorder. After confirming this with the same fixture, `GOTOOLCHAIN=go1.27.2 TZ=UTC python3 -m pytest -q -rs tests/test_{ops_shard_workflow,pytest_shards,resume_binding,pytest_timing,pytest_shard_cli}.py` cleared all failures with 87 passes and one Linux-only skip.
- `docker build --platform linux/amd64 -t yueto-policy-test:w7-workflow-pin __pycache__/w7/replay` used a temporary copy of the policy Dockerfile with an HTTPS Debian mirror and a locally downloaded actionlint archive. The original endpoints failed inside Docker. The image pins and hash checks were retained.
- `snap=$(TMPDIR="$PWD/__pycache__/w7" scripts/run-policy-docker.sh --prepare-only --keep-snapshot)`, then `git diff --cached --binary HEAD | git -C "$snap" apply --index` and `(cd "$snap" && scripts/run-policy-docker.sh --image yueto-policy-test:w7-workflow-pin ci)` tested the staged code tree `3c3aaab79f4d2ed04cc507a66716690a340953e3`. Both Linux-only tests ran in their respective modules.
- In a writable copy of the same snapshot, `python3 -m compileall -q scripts tests`, `for script in scripts/*.sh; do bash -n "$script"; done`, `shellcheck --severity=warning scripts/*.sh` and `actionlint .github/workflows/*.yml` passed.
- The read-only mount, a download failure and two timeouts affected four modules. After warming the Go cache and verifying the pinned Gitleaks 8.30.1 archive, `python3 -m unittest discover -s tests -p "$module.py" -v` passed all 38 cases for `test_policy_helper_failures`, `test_siblings_lock`, `test_ci_retry` and `test_gitleaks_current_tree`. No test or timeout settings changed.
- The first Linux run passed 119 of 123 modules. The four targeted reruns bring coverage to 123 of 123. `git diff --cached --check` and `bash scripts/scan-yueto-ci-gitleaks.sh` passed before signing. Quality and Gitleaks run locally for lane pushes. Central policy CI runs on the pushed branch.
