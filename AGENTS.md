# yueto-ci Agent Guidelines

`onesyue/yueto-ci` is the public CI and supply-chain control repository for Yue.to server components (`yueboard`, `yue-node`, `yueops-web`, `checkin-api`, `yue-bot`). Workflows check out private sibling repositories using `YUETO_CI_PAT` (`contents: read`) and publish signed, attested container images exclusively to `ghcr.io/onesyue/*`. Client builds live in `onesyue/yuelink-ci`.

## Policy & Verification Commands

Run policy checks before committing changes to workflows, manifests, or scripts:

- **Fast changed-target check**:
  ```sh
  python3 scripts/run-policy-tests.py --changed
  bash scripts/check-policy.sh quick
  ```
- **Full policy gate** (discovers all tracked `tests/test_*.py` modules and `scripts/**/test_*.py` suites, verifies `policy/flags.json`, compiles Python, and runs `bash -n`, `shellcheck`, and pinned `actionlint`):
  ```sh
  python3 scripts/run-policy-tests.py
  bash scripts/check-policy.sh ci
  ```
- **Linux/amd64 container replay** (matches `policy-ci.yml` toolchain pins on a read-only worktree snapshot):
  ```sh
  bash scripts/run-policy-docker.sh
  ```

Keep literal-class budgets in `policy/literal-classes.json` at `0` (one-way `<=` ceiling ratchets only), and keep edited/new Python functions within `.quality/complexity-baseline.json` thresholds (`scripts/complexity-ratchet.py`).

## Critical `build.yml` & Supply-Chain Invariants

1. **`run-name` display-title contract**:
   Do not alter the `run-name` format in `.github/workflows/build.yml`:
   ```text
   Build & publish images <service> <ref>[ [nonce:<32hex>]]
   ```
   Release drivers and receipt verifiers (`ship_ready/premerge_receipt.py`, `scripts/match-build-run.py`, `land_guard/receipt.py`) enforce exact `fullmatch` on `display_title`.
2. **Cosign & SLSA provenance trust anchor**:
   Production verifiers accept only keyless signatures and provenance minted from:
   ```text
   ^https://github\.com/onesyue/yueto-ci/\.github/workflows/build\.yml@refs/heads/master$
   ```
   with OIDC issuer `https://token.actions.githubusercontent.com`. `promote=true` requires a full 40-hex commit SHA, source default-branch ancestry, build-input parity with default-branch `HEAD`, and `refs/heads/master` on `yueto-ci`.
3. **Public-repository & credential boundaries**:
   - Never upload private source trees, container tarballs, or secrets as GitHub Actions artifacts.
   - Never re-introduce GitHub App credentials (`YUETO_CI_APP_*`), `repository_dispatch`, or automated PR creation; desired-state updates flow through GPG-signed `release.yaml` in the root workspace.
   - Keep `ops-service-scope.json` aligned with `yueops/services/*/Dockerfile` `COPY` closures, and list non-validator observer/policy files in `scripts/verification-evidence.py` (`POST_VALIDATION_PATHS` / `POST_VALIDATION_PREFIXES`) so unrelated `yueto-ci` commits do not invalidate reusable premerge validation evidence.
