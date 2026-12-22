# Yue.to server CI

Public build and release control for Yue.to server components. Private source
is checked out with scoped credentials; images publish only to `ghcr.io/onesyue/*`.
Client packages use [yuelink-ci](https://github.com/onesyue/yuelink-ci).
The central `service=yuelink` validation target is retired; use that repository's
validation entrypoints. The workspace native-contract validator remains available
for its existing root caller.

[services.json](services.json) defines image targets. Frontends ship inside
their backend images (负责人 decision AX03-A, 2026-10-30); the former scratch
UI units `ui-*` are retired and must not be re-registered.
[validation-targets.json](validation-targets.json) defines the source-only
`yue-node-validation` target, which never enters the image matrix.
The only release workflow is [build.yml](.github/workflows/build.yml): validate,
build, sign, attest, then explicitly promote. Candidate builds may overlap
validation, but publication requires both the complete validation matrix and its
current-run evidence to succeed. Failed, skipped or cancelled prerequisites
cannot write built/source/latest tags. Publication is never interrupted to react
to an already-failed validation; that failure prevents it from starting.
Board release E2E compares committed Linux snapshots and refuses missing baselines;
use the separate `board-visual-capture.yml` workflow to author reviewed baselines. yueops Linux baselines (public-page and Mini App local specs) come from `yueops-visual-capture.yml`; use `mode=verify` to compare the committed ones.

The Web image includes the CN admission reader. Its release validation also
runs the host installer and recovery tests for the explicitly listed files in
`ops-service-scope.json`. The host controller still uses its own installation,
service and readback procedure. An automatic group build adds any sibling whose
native Docker inputs changed or cannot be proved unchanged.

## Recover interrupted server delivery

Image promotion is not deployment. Use the workspace's
[release and recovery procedure](../docs/release-chain-runbook.md) and
[native ship driver](../scripts/ship.sh), preserving the original receipt and
release owner. Once all exact selected Ops images are promoted, resume from the
workspace root without starting another build:

```sh
scripts/ship.sh yueops --from-promoted --detach
```

Use `yueboard` for the panel. `yue-node` verifies and records image publication;
fleet rollout remains a separate operation. These paths retain signed desired-state
and applicable deployment verification. An incomplete promotion or changed source
is not permission to substitute another revision into the interrupted release.

## Run validation or promotion

```sh
# Any exact YueBoard commit: validate and build a candidate.
gh workflow run build.yml -R onesyue/yueto-ci \
  -f service=yueboard -f ref=<40-hex-yueboard-sha>

# Validate all targets and build registry-eligible candidate images (no promotion).
# Supply the trusted predecessor required by Ops SQL lint.
gh workflow run build.yml -R onesyue/yueto-ci -f service=all \
  -f migration_base=<40-hex-trusted-yueops-previous-revision>

# Source-only validation: no image or registry writes.
gh workflow run build.yml -R onesyue/yueto-ci \
  -f service=yue-node-validation -f ref=<40-hex-yue-node-sha> -f promote=false

# Promotion additionally requires the conditions below.
gh workflow run build.yml -R onesyue/yueto-ci \
  -f service=yueboard -f ref=<40-hex-yueboard-sha> -f promote=true
```

Validation accepts full branch/tag names or full 40-character commit SHAs;
7–39-character commit abbreviations are rejected. `promote=true` requires a
full 40-character source SHA and this workflow's `refs/heads/master`. Validation
and build check out independently, so movable refs cannot authorize promotion.

Promotion also requires source default-branch ancestry, build inputs identical
to HEAD, no regression behind `:latest`, and the computed checks in
[verify-yueboard-commit.py](scripts/verify-yueboard-commit.py) at the commit
being built: schema floor does not regress against the previous promoted floor,
`schema-compat.txt` is at or below that floor, the proto breaking check passes,
and the OpenAPI snapshot is fresh. `YUEBOARD_BASELINE_REV`, or a yueto release
ledger passed as `YUEBOARD_RELEASE_LEDGER`, supplies the previous revision.
When neither is set, baseline-relative checks log a warning and today's checks
still run. The retired `yueboard_contract_pin` has been removed from
[native-node-contract.json](native-node-contract.json), which records only the
monotonic `schema_floor` minimum (`candidate >= schema_floor`).
[promote-source-gate.py](scripts/promote-source-gate.py) repeats the ancestry
checks immediately before changing tags. `promote=false` and validation-only
runs stay non-promotable: no registry write is authorized.
Source-only targets reject promotion; ordinary `service=yue-node` still builds
an image, while `yue-node-validation` runs both complete native profiles only.

Ops builds require `migration_base=<full40-characterSHA>`, an existing ancestor.
SQL lint covers baseline through candidate and rejects deleted/renamed SQL;
there is no `HEAD^` or full-history fallback. Workspace `scripts/ship.sh yueops`
derives the predecessor from verified signed `release.yaml`. Manual validation
must use the same trusted basis, never the candidate itself. Squawk
version/digest, PG15 and rule exclusions remain pinned in the workflow.

## Explicit validation and cache reuse

Use `scripts/ci-check.sh` for validation-only runs, or the root workspace's
signed `scripts/ship.sh` flow for an authorized release. A source push alone
is not a promise that validation or publication will run automatically.

Go installs use pinned compilers with `setup-go`'s combined cache disabled.
Explicit module/compiler caches are available only to hosted master runs whose
source is reachable from registered `origin/master`. Missing trust, runner or
toolchain facts use cold validation. Compiler restore retains exact repository,
profile, workflow, dependencies, Go/C compilers and runner image; keys also name
the actual source SHA. There is no broad fallback, run-ID key or cache-based gate
skip. `go clean -testcache` expires results, not compiled objects. Local runners
keep local caches and never upload hosted caches; cache download failure is
nonfatal. Configuration alone does not establish a pipeline speedup.

## Credentials and publication boundaries

| Credential | Purpose and boundary |
|---|---|
| `YUETO_CI_PAT` | Required. Private source reads: checkout and GitHub API access to private sibling repositories. |
| Job `GITHUB_TOKEN` | GHCR login and package API reads. The job `permissions` block is the scope (`packages: read` or `packages: write`). |
| `DEADMAN_SSH_KEY_B64` | Dedicated read-only key forced to `command="/bin/cat /var/lib/yue-alert-heartbeat/heartbeat.json",restrict`; never a deployment key. |

Do not configure a GitHub App or `YUETO_CI_APP_*` credentials for this repository.
A policy test fails the build if a workflow mints an App installation token or names those credentials.

Grant `onesyue/yueto-ci` access under each package's **Manage Actions access**:
Write for push/sign/provenance and at least Read for poll/rescan. The fork-tag
verification step also reads quic-go; Node validation itself has no credentials
and uses vendored dependencies with `GOFLAGS=-mod=vendor`. Failure reports use
workflow summaries and error annotations without Issue or PR creation. Poll
dispatch uses GITHUB_TOKEN with actions:write.
Source repositories no longer need
`YUETO_CI_DISPATCH_PAT`. The `repository_dispatch` trigger has been removed;
builds enter through `workflow_dispatch`, including requests from the poller.
The plan accepts only `workflow_dispatch` and rejects every other event name.
[Credential tests](tests/test_credential_policy.py)
protect these boundaries.

Production accepts only this signing workflow and provenance source ref:

```text
^https://github.com/onesyue/yueto-ci/\.github/workflows/build\.yml@refs/heads/master$
```

`release.yaml` in the private workspace is the signed desired-state authority.
`scripts/ship.sh` verifies the promoted digest, signature, SBOM and provenance,
then writes, signs and pushes that root record with the owner key. The public workflow retains the promoted image receipt for that transaction.

Keep public logs concise and free of sensitive values or environment dumps.
Private source and images are never uploaded as artifacts. Only explicitly
allowlisted diagnostic evidence and candidate identity metadata may be published.
Product outputs go to GHCR.

The plan freezes every selected source ref before validation and candidate image
preparation start in parallel. Candidate preparation retains all vulnerability,
SBOM, signature and provenance gates. Its write-once artifact contains only the
verified digest and service, source, workflow, run and attempt identities. The
publication job requires successful candidate builds, validators and the complete
validation-evidence join; it checks that receipt against the frozen plan and
uses the exact digest without resolving a mutable candidate tag. Only then may
it write `built-<sha>` or perform the existing authorized promotion. Failed,
canceled or skipped required jobs block publication. Source-only plans keep an
empty image matrix and skip both candidate build and publication.
Receipts belong to one run attempt; retry the complete workflow when a failed
publication needs a fresh attempt, rather than reusing a prior candidate receipt.

## Validation and diagnostic evidence

### Ops corpus and timing

[pytest-shards.py](scripts/pytest-shards.py) admits a skip or xfail when pytest
recorded a non-empty reason, and it reports that skip. validation-evidence fails
when a selected shard did not run, or when a skip has no reason. A reason is not
a pass: host and root skips are not Linux acceptance, and admission never reuses
a prior successful job or replaces same-run native, reference, serial and ordinary
execution.

Plan admission for a commit without source evidence is an owner signature on the
default branch: `policy/yueops-owner-signers.json` plus ancestry of `origin/master`.
Shared-input successor seals are not that gate. A new test helper or conftest does
not need a yueto-ci seal. Shards still come from the timing file. Hash syntax does
not authenticate a review; the commit signature does.

[ops-pytest-skip-baseline.json](ops-pytest-skip-baseline.json) remains hashed by
envelope and expand. Deleting the file here would make a missing baseline look
like an open gate. Skip comparison no longer treats that file, or the dated
`reviews/ops-ordinary-skip-evidence-*.json` chain, as an allow-list. Those dated
files are deleted.

Before a yueops release, run
`python3 scripts/pytest-shards.py skip-blob-precheck --ops-checkout <yueops-checkout> --ops-rev <40-character sha>`.
A moved test-module blob is not a rejection. Exit 2 means the commit is
unreadable, a requested historical policy commit is missing, or
`tests/admission/ordinary-skip-evidence.json` is malformed or does not succeed
an admitted skip. A missing evidence path adds no successor. Malformed JSON
fails the precheck.
The owner's 2026-11-03 Nezha retirement removes two active skip IDs. Historical
seal verification reconstructs their exact predecessor bytes; admission rejects
skips from the retired module, and historical review artifacts stay unchanged.

The serial pytest entry records collection and every setup/call/teardown phase.
[lens_report.py](scripts/lens_report.py) is a generated projection; use root
`python3 scripts/sync-lens-report.py --apply|--check --ci-root <central-checkout>`.
The installer validates its canonical-path/hash manifest; the workspace also
compares actual canonical bytes.

The run/attempt-specific `yueops-pytest-timing-*` artifact retains test identities,
phase/outcome metadata, source/policy/recorder/entry identities, tool versions and
the original pytest exit for 14 days, including failures. Missing starts, phases,
records or exit receipts remain MISSING/PARTIAL. COMPLETE timing can describe
failed tests and is not release acceptance. Nested pytest does not claim the
parent stream; subtest durations are excluded from parent-phase totals. CPU and
process-tree peak memory remain UNKNOWN. Nginx/PostgreSQL/systemd keep their
separate gates. Gather timing on the next required run, not a profiling-only
full-suite dispatch.

Native Ops PG18 admission uses Ubuntu 24.04 amd64, isolated temporary APT
sources/indexes, HTTPS Ubuntu/security/PGDG repositories and fingerprint-verified
Signed-By keys. Fetch, update, tool, major-version and non-root checks remain
mandatory even for an existing installation. Shell-fixture tests do not replace
native public validation.

### Board PostgreSQL integration

Run domain fixtures against fresh PostgreSQL first, then `clean-pg-gate.sh` in
a separate fresh database in that cluster, serial module suites, and full
DB/nativeproto migration and production-scale suites. Earlier migrations can
mask fixture-role bugs; early deviceidentity/nodesync can clear needed schema.

[validate-yueboard-postgres.py](scripts/validate-yueboard-postgres.py) discovers
Go-selected suites through AST and reconciles actual run/pass/package events.
Commands use `-count=1 -p 1 -tags integration -json -v` with full logs. Any top-level
or subtest SKIP, missing execution, nonzero exit or unscheduled discovered package
fails. Run/attempt receipts bind all stages to the same source manifest. All four
DSNs must match loopback `yueboard_test`; reset confirmation and production-scale
switch remain required. Required packages follow the validator's floor and source
capability rules: floor 130 adds user/referencelock/nativeproto, floor 138 adds
subscribe, and floor 139 adds statcron. Reminder and usage-policy suites depend
on their source capability markers; the operator command suite is required when
its owned Linux gate exists. Every discovered suite must execute, including on
older sources; these compatibility rules grant no SKIP exemption. Review
schema-reset behavior before changing execution order.

### Input fingerprint and verification helpers

[input-fingerprint.py](scripts/input-fingerprint.py) derives actual COPY/ADD/bind
inputs for polling and publication admission. Its optional feedback CLI retains
complete/unknown reports. Hosted promotion can reuse a successful validation from
the previous 24 hours when the source SHA, yueto-ci commit, workflow SHA-256,
hosted runner image version and effective validation inputs match. Set the repository
variable `YUETO_REUSE_YUE_NODE`, `YUETO_REUSE_YUEOPS` or `YUETO_REUSE_YUEBOARD` to `false` to force full
validation for that service group. All default to on (2026-11-27, t1525u; yueboard 2026-11-28): a ship
of the exact SHA a premerge already validated no longer re-runs that validation. Missing evidence, a changed input, or a
lookup failure runs full validation. Freshness runs on every promotion. The plan
summary records the original run and attempt when evidence is reused.
The former non-gating `input-shadow` reporting job is retired. No release job
consumes its diagnostic artifacts, so no scheduled probe or artifact upload remains.

## Observers outside production

[alert-chain-deadman.yml](.github/workflows/alert-chain-deadman.yml) reads the
heartbeat from the native `panel_host_public` role with the canonical evaluator
and records failures in the workflow summary and error annotations, keeping a
failed run. Its nominal 30-minute GitHub cron is supplementary evidence,
not the alert SLA. The dated 100-run September11–26 sample had 1.72–6.93-hour
gaps (median3.53h, P90 5.36h); it is not a current measurement. The panel's native
`panel-alert-chain-deadman.timer`, every ten minutes with direct Telegram and
VERSION3 issue-code-set deduplication, owns the ≤45min +10min detection target.
`--max-age-seconds 2700` is freshness, not cadence; the emitter writes every five
minutes. Keep the 30-minute cron and freshness threshold; scheduling delay is
not a reason to weaken stale-heartbeat detection. The maintained runbook is
`docs/runbook/panel-alert-chain-deadman.md` in YueOps.

[yueops-master-validate.yml](.github/workflows/yueops-master-validate.yml) dispatches the official `build.yml` `validation_only` path against current yueops `origin/master` every hour, and again at 00:30 Asia/Singapore. Private yueops has no hosted Actions, so native and ordinary reds previously appeared only at ship time. The job resolves the default-branch SHA, the newest promoted `yueops-web` revision as `migration_base`, and the reviewed Board contract pin, then waits for that validate run. It skips or attaches when that SHA already has a successful or in-flight official validate. It does not build, sign, or promote images.

[image-rescan.yml](.github/workflows/image-rescan.yml) scans every declared platform
of each latest image plus the three most recent promoted revision/digest markers.
Those markers bound current/rollback coverage because this public repository has
no credential for private `release.yaml`. Enumeration fails closed; scan/plan
failure or cancellation records a workflow summary and error annotation and
fails the reporting job. There is no private checkout, registry write or public artifact.

[weekly-vuln-sbom.yml](.github/workflows/weekly-vuln-sbom.yml) runs a report-only
first-party source scan every Monday. For each catalogued repository it runs the
native scanner (govulncheck, pip-audit, npm/pnpm audit, `dart pub outdated`) and
Syft, then uploads one SBOM plus findings artifact. Findings are recorded; they
do not fail the job, block `build.yml`, or open pull requests. Missing checkouts,
missing pins, or a scan-floor miss fails the reporting job. Scanner versions are
SHA-256 pinned; the govulncheck module-zip pin closes the previous version-only gap.

[plan-rescan-targets.py](scripts/plan-rescan-targets.py) paginates 100 versions per
page, at most100 pages, using only the reviewed owner/package. A full page requires
another request even without a Link header. Malformed/duplicate/error/truncated
listings fail. An extra empty final page may point `last` to the immediately
preceding page only when it has no `next`; other backward jumps fail.

## Toolchains and runner boundaries

Hosted jobs pin `ubuntu-24.04`; implicit `ubuntu-latest` drift is rejected.
Review runner major, Python/toolchains and evidence identity together.
[Verified Buildx](scripts/install-verified-buildx.sh) and
[verified Trivy](scripts/install-verified-trivy.sh) installers own exact versions
and independently anchored SHA-256 pins. HTTPS download, hash verification before
execution and actual command resolution are mandatory; environment overrides
cannot replace these pins. Buildx creates the pinned OCI BuildKit builder only
for builds. Rescan needs CLI imagetools only. Trivy actions use the verified
installation with `skip-setup-trivy: true`; SBOM keeps its own Syft path.
Buildx, Cosign and Gitleaks installers download the already pinned upstream
artifacts, with the existing release-asset API fallback and checksum verification.
Their binary copies are no longer stored in `third_party/`; a download failure
remains a failure rather than admitting an unverified replacement.

The toolchain recipe reuses those same three installers during its image build.
Only explicit recipe scripts enter the root build context, constrained by its
Dockerfile-specific ignore file. Gitleaks is installed as the runner evidence
owner; verified Cosign is copied onto PATH, and Buildx is installed in Docker's
[system plugin directory](https://github.com/docker/buildx#manual-download)
so container jobs with a different HOME can resolve it.
The non-root selfcheck reads expected versions from the installer sources and
checks ownership plus actual Buildx lookup with both ordinary and empty user
configuration.

This recipe change does not switch the consumer image digest or remove runtime
bootstraps. A published image, successful non-root image selfcheck and three
Board/Node acceptance runs are still required before that later migration;
offline installer fixtures and policy tests do not establish those results.

While this repository is public, do not register a persistent self-hosted runner.
Never attach production hosts. Before using a local release runner, make the
control repository private, protect branches and establish the Actions allowlist.
Only then use a dedicated disposable Debian13 x86_64 VM without production
credentials or network access and an `--ephemeral --disableupdate` runner.
Registration must retain `self-hosted`, `Linux`, `X64` and add `yue-local-release`.
All four labels must match. It takes one job; export permitted diagnostics and
destroy the VM/Docker state. Only an authorized manual dispatch can select it;
default manual runs and poll-triggered builds use hosted runners. Bootstrap GNU make,
required Go/C toolchains and gettext-base; Debian13 verifies system Python3.13,
while hosted jobs use the toolchain image Python at /usr/local/bin/python3. Manual runner state is not validation evidence.

## Actions allowlist closure

Selected-actions covers direct actions and nested composite dependencies.
The exact external closure is:

- `anchore/sbom-action@*`
- `aquasecurity/setup-trivy@3fb12ec12f41e471780db15c232d5dd185dcb514`
- `aquasecurity/trivy-action@*`
- `astral-sh/setup-uv@*`
- `bufbuild/buf-action@*`
- `docker/build-push-action@*`
- `docker/login-action@*`
- `docker/setup-buildx-action@*`
- `docker/setup-qemu-action@*`

Retain `github_owned_allowed=true` and `verified_allowed=false`. Source references
must still use full 40-character SHAs; `@*` permissions never authorize mutable
tags in workflow source. Review permission changes before adding a new action.

## Local policy checks

Build the Linux/amd64 toolchain used to replay the local premerge policy stage:

```sh
docker build --platform linux/amd64 -f images/policy-test/Dockerfile -t yueto-policy-test .
scripts/run-policy-docker.sh
```

The official policy entry is [check-policy.sh](scripts/check-policy.sh) `ci`,
which runs each `tests/test_*.py` module in its own process via
[run-policy-tests.py](scripts/run-policy-tests.py). Do not use a single
`unittest discover` sweep as a substitute: an intentional import-error fixture
used by the discovery contract would otherwise look like a suite failure, and
sibling modules would not be isolated. [run-policy-docker.sh](scripts/run-policy-docker.sh)
replays that official command in the Linux/amd64 policy-test image, with a
read-only mount. A git worktree is not mounted naively (`.git` is a pointer
outside the tree); the script builds a disposable, credential-free snapshot
with verifiable `.git` metadata and does not rewrite the user's gitdir. The
script never pushes the image or publishes a tag.

Use the rebuilt image for the Linux `yt-premerge` wrapper when replaying an
exact candidate bundle. It runs as UID/GID 1000, so any mounted evidence
directory must be writable by that identity. For a host run, install
[requirements-policy.txt](requirements-policy.txt) and run
`python3 scripts/run-policy-tests.py` to check PATH and run the policy modules.
Discovery rejects unreachable test cases and import failures. Policy CI also
compiles Python, checks shell syntax, runs pinned actionlint and ShellCheck.
See [policy-ci.yml](.github/workflows/policy-ci.yml) for exact commands and pins.

### Policy gate timing

Add `--profile` to `scripts/check-policy.sh quick` or `ci` for a step-by-step
report. Use `--json` for a single JSON object on stdout. Gate logs and warnings
go to stderr during profiling. For example, to measure the changed checks and
then inspect the same run with a different per-check budget, run

```sh
scripts/check-policy.sh quick --json --top 3 --budget-seconds 30 --timings /tmp/policy.jsonl
python3 scripts/gate_timing.py summary /tmp/policy.jsonl --budget-seconds 10
python3 scripts/run-policy-tests.py --changed --json
```

The live report includes the gate's `exit_code`, wall time in `elapsed_seconds`,
all `records`, the `slowest` five checks by default, and `warnings` for **all**
checks strictly over the optional budget. Equal durations sort by name and
then kind. The gate stops at the first failed step and retains its exit code.
The parallel module runner still finishes sibling modules. Each module timer
starts in its worker. Module times overlap inside the `policy-tests` step, so
adding them to the step times would double-count work.

`--timings` writes a new JSON Lines file without overwriting an existing one.
Each record contains `kind` (`step` or `module`), `name`, `duration_seconds`
and `exit_code`. Offline summaries skip blank lines, count invalid rows in
`malformed_records`, and leave the overall exit code and wall time null.
Budget warnings and timing file write errors do not change gate results.

### Complexity and dead-code reports

The public CI runs a non-blocking quality report on policy PRs and pushes to
`master`. Dispatch **Quality ratchet report** for a public target checkout with
its exact source and base commit SHAs. Private targets can use the same command
against an existing local checkout.

Install `requirements-quality.txt` and
`golang.org/x/tools/cmd/deadcode@v0.51.0` before running the check:

```bash
python3 scripts/complexity-ratchet.py /path/to/target --base BASE_SHA
```

The base commit supplies `.quality/complexity-baseline.json`. Lizard measures
tracked Python, Go, TypeScript, TSX and Dart functions. A new or edited
function exceeds the budget above 30 CCN or 200 NLOC. An existing budgeted
function may shrink or hold steady in both metrics. Go `deadcode -test`
counts findings in tracked Go files. Vulture counts Python findings at 100%
confidence. Capture and compare Go baselines on the same platform and Go
version so build tags select the same files.

The default report groups failures by file and source line. For example,
`L18 parse()#1 (changed): ccn 34 > 30 (+4)` means the edited function is
four points over the limit. Each failing metric has its own row. The limit
comes from the reviewed function budget for `budget_growth`, or the standard
threshold for `new` and `changed` functions.

Add `--json` to write a single JSON object to stdout. It includes the resolved
`base`, scan `summary`, and a `files` map keyed by repository-relative path.
Each row contains `line`, `function`, `reason`, `metric`, `limit`, `current`
and `delta` (current minus limit). The separate `dead_code` map reports
over-budget languages with the same numeric fields and current counts
`by_file`. The baseline only tracks language totals. Comparison status is
`pass` or `fail`. Scan errors return `status` set to `error` and an `error`
message. Successful baseline writes return `initialized` or `updated`.

Use `--init-baseline` once in a clean target checkout and commit the reviewed
baseline. Use `--update-baseline` to remove resolved entries or tighten
existing budgets. Run the check against the reviewed base to confirm that
the change meets its budgets before committing an update. A report exits 1
for regressions and 2 when the scan or baseline is unavailable.

### I33 A13 toolchain and PostgreSQL pin coverage

The workspace guard `scripts/check-toolchain-pin-agreement.py` in `onesyue/yueto`
compares YueLink's `core/go.mod` toolchain with its build workflows and benchmark
image, in addition to the native services. It also checks the PostgreSQL Alpine
18.6 pins in the clean-PG gate, e2e harness, workspace PG gate and i18n clients.
Run that guard from an assembled workspace containing the companion PR revisions;
a single central-CI checkout cannot establish cross-repository agreement.

Central validation retains its reviewed `mirror.gcr.io/library/postgres:18@sha256:…` service image (same digest as Docker Hub; anonymous Hub pulls are rate-limited).
It is digest-pinned and uses a different image variant from the Alpine helpers;
changing its tag to Alpine while retaining that digest would mislabel the bytes.
`python3 -m unittest discover -s tests -p 'test_postgres_image_pin.py'` rejects
service-pin removal, mutable replacements and unreviewed digest changes.

### Admission precheck and merge hygiene

Run admission from a trusted **yueto-ci** checkout before requesting a build.
The source checkout must contain the commit and `refs/heads/master` or
`refs/remotes/origin/master`:

```sh
python3 scripts/admission-precheck.py --repo yueops --source ../yueops --base "$BASE_SHA" --head "$HEAD_SHA"
```

The precheck reads the committed object without executing Ops code. Head is
admitted when it is an ancestor of the default branch (or the tip) and its
OpenPGP signature matches `policy/yueops-owner-signers.json`. A new helper or
conftest is not a seal. Exit codes: **0** admitted, **1** rejected, **2**
invalid input. This does not certify the rest of the build gates.

The build workflow's `pytest-shards.py expand` emits a single-line
`ADMISSION_REJECTED: <reason>` Actions error annotation and step summary on
rejection. Ship callers can surface that reason instead of reporting “no build
found”. Existing JSON rejection diagnostics remain available.

```sh
python3 scripts/merge-hygiene-audit.py --hours 24
python3 scripts/merge-hygiene-audit.py --hours 24 --format json
```

The audit reads native GitHub commit metadata, checks and statuses using
authenticated `gh api`. It defaults to all seven repositories: `yueops`,
`yueboard`, `yueto`, `yueto-ci`, `yuelink`, `yuelink-ci`, and `yue-node`.
Independent PR approval is optional in every repository under the 2026-11-23
owner decision (t1396u). Merged PRs require a GitHub-verified merge commit
signature and two parents. Checks and statuses are evaluated at merge time.
Later green reruns cannot erase observed failures. Completed `success`, `neutral`, and
`skipped` checks retain GitHub's passing-conclusion semantics; this does not
claim that skipped work executed. Missing, pending, red or ambiguous evidence
remains a finding. API/input failures exit **2**, never clean.

`--hours` explicitly controls the retrospective window (default 24 hours).
There is no implicit PR-71 activation date that extends it indefinitely. This
bounded report does not certify older history or replace GitHub branch rules.
Optional `--baseline PATH` still accepts only exact historical repo/PR/head
findings at or before its frozen timestamp; it cannot waive an open candidate
or the direct source of an indirect merge.

For an open candidate, run:

```sh
python3 scripts/merge-hygiene-audit.py --premerge yueboard 123
```

This also evaluates the current candidate using native evidence and rechecks
head/base after fetching it. Rerun after changes and use GitHub's expected-head
merge option plus branch protection. Indirect ancestor closures require a
unique direct PR, matching target and times, verified ancestry, and independent
native admission of the direct head. Old-head findings stay visible as history;
the audit does not relabel them as passing tests.

JSON output is **schema 2**, with `complete`, `findings`, `accepted_history`, and
`unregistered`. Findings exit **1**; clean or explicitly accepted historical
findings exit **0**. Schema 2 removes `receipt`, `satisfied_by_receipt`,
`exception`, and `evidence_only` fields and text states. The retired `--exceptions`
argument is rejected. Local receipt files, companion evidence PRs, and exception
registrations no longer substitute for GitHub evidence. Repository parity and
independent review remain required by the delivery process.

HTTP ETags and response bodies are cached under `~/.cache/yueto/merge-hygiene/`
(override with `MERGE_HYGIENE_CACHE_DIR`). Every page is revalidated on every
run; cached verdicts and immutable file-comparison waivers are gone. Cache
version 3 ignores older snapshots. A warm audit still needs authenticated HTTP
and fails closed if an endpoint becomes unavailable. The cache contains private
repository metadata and should remain local to its user. Pagination stops when
an updated-at-sorted page is older than the requested cutoff.

Below `MERGE_HYGIENE_RATE_FLOOR` (default 300), the audit exits **2** with
`incomplete: rate-floor`. HTTP 403/429 above that floor receive at most two
retries honoring server retry/reset times; waits longer than five minutes remain
incomplete. Transport diagnostics and authenticated headers are never printed.
GitHub cannot expose every overwritten check or review state, so missing history
remains unknown. No workflow or private-repository Actions job is added.

Historical receipt/parity artifacts are archived at
`archive/merge-receipts-20261112` (pre-removal commit
`539ab94ea15230045ff48ff5e29190cc471357a3`). The archive is evidence history,
not a continuing audit input.

### Validate an exact candidate without publication

The existing `build.yml` manual dispatch accepts `validation_only: true` with
`service` selecting one source repository and `ref` set to its full lowercase
40-hex commit SHA. For example, select `yueboard`, `yue-node`, or `yueops`; `all` is rejected because one SHA cannot identify several repositories.
YueOps still requires an exact trusted `migration_base`; the existing optional
`yueboard_contract_ref` retains its ACL validation meaning. Set `promote: false`.

This mode uses the same planner, complete selected validation matrix, Ops
admission/skip-blob checks, and validation-evidence join as a build. It has its
own `validate-only` concurrency group. Image builds, signing, registry publication
and cancellation jobs are skipped, including when planning or validation fails;
its executable jobs have only `contents: read` workflow permissions. Source
checkout retains the existing read-only credential mechanism. The evidence join
runs after failed validation so a failed gate is visible without publication.
The default remains `validation_only: false`, preserving ordinary candidate builds.
Validation success is not release approval and does not move any image tag.

### Evidence-only promotion resume

An explicit resume dispatch uses `ref` for the replacement signed Ops evidence
source and `resume_build_run_id`, `resume_build_attempt`, `resume_build_source`
for the original image build. It requires `promote=true`, `validation_only=false`,
hosted Linux and an explicit Ops service/group. The existing planner and all
validation roles run against the new source. The build job is skipped only on
this path; promotion still requires successful complete validation and join.

`scripts/resume-binding.py inspect` verifies exact GitHub run/attempt/jobs,
immutable artifact archive digests, original image provenance, Board/migration
context and actual Docker input/recipe equality. A candidate artifact includes
its unchanged schema-1 receipt plus `candidate-context.json`; older artifacts
without this context are refused rather than reconstructed from local claims.
Evidence files are not unconditionally excluded: if Docker consumes them, their
change invalidates reuse. The original image source revision remains unchanged.

The trusted policy can be exported without `.git` and invoked using `python -I`
with explicit `--policy-sha`. `prepare` binds a new validation run; `resolve`
checks its canonical join before publication; `publication` reads back the
registry digest/revision and retains an immutable per-service receipt.
`verify-publication` independently reads those exact API artifacts and returns
both original build and new publication identities. The protocol marker is
`resume-protocol.json`. No helper dispatches or publishes on its own.

This protocol does not relax existing default-branch, fingerprint, signature,
SBOM or rollback rules. The root caller currently restricts resume to the Ops
group with `--no-deploy`; deployment consumers must separately validate the old
image/new evidence identity binding before deployment resume can be enabled.

### Validate Board or Node remotely (B10-2)

`scripts/ci-check.sh yueboard <sha>` and `scripts/ci-check.sh yue-node <sha>`
reuse the existing hosted validation roles on the current pushed policy branch.
Every request fixes `validation_only=true` and `promote=false`, resolves an exact
source commit, and binds its run to that source, policy commit and unique nonce.
`remote.log` retains all job logs; `result.json` retains the terminal GitHub result.
`failures.txt` summarizes pytest, Go test and Go compiler/lint diagnostics, including
S1009. An empty summary never overrides a failed workflow conclusion.

Board/Node local execution is not implemented: `--local` is rejected before any
network request. Board context, migration base and prepared execution options
remain YueOps-only. This interface does not establish local/remote equivalence.

The hosted Board quality and race roles execute `scripts/board-validation.sh`
with explicit source, policy and temporary directories. This shared executor
contains the existing backend/protocol and race commands; workflow admission,
checkout, toolchain and cache setup still run before it. The other five Board
roles and local CLI support are unchanged. Extracting these commands alone does
not establish a complete local/remote validation engine.

The hosted Node `hy2` and `vless` roles execute
`scripts/node-validation.sh PROFILE SOURCE` with `CGO_ENABLED=1` and
`GOFLAGS=-mod=vendor`. Native contract validation, canonical Board context,
Go/cache setup and the separate signed-fork credential gate remain outside this
credential-free executor. It preserves each profile's full race suite and Linux
subset; only vless runs the default selector/both-profile bundle build and
vulnerability scan. The scan may bootstrap govulncheck and fetch advisories;
vendored tests do not make the whole executor network-free. Results remain
stdout/stderr and exit status; there is no new receipt or local CLI mode.

Standalone lint versions and existing archive digests live in
`scripts/lint-tool-versions.sh`: golangci-lint, govulncheck, Squawk and actionlint.
The Board installer, shared Ops migration phase (CI and local), and Policy
workflow consume that exact policy file; Go cache identity includes its bytes.
Board local execution uses the same shared installer. These pins are shared
without upgrading tools. Ruff and
frontend tools retain source lockfile authority; gitleaks/cosign/buildx retain
their existing verified installers. ShellCheck still uses the runner's tool;
this change does not establish a new ShellCheck pin or complete B10-2 parity.

### Reproduce a signed YueOps validation (B9-9)

`scripts/ci-check.sh yueops <sha>` dispatches validation only from the current
pushed policy branch. The source can be any owner-signed branch commit. The
command verifies the policy head and binds the new run by a unique nonce, then
prints failing pytest node IDs from all job logs. It never selects an image build
or publication. `CI_CHECK_MIGRATION_BASE` can supply the exact historical baseline;
otherwise the source commit's first parent is used.

Add `--local` to use the same planner, immutable toolchain image, locked dependency
installation, owned pytest selection, native obligations and final evidence join.
Each admitted role gets an isolated container and complete Git clones. Source,
Board and policy clones retain exact revisions; they are removed at exit. Set
`YUEOPS_CHECKOUT` / `YUEBOARD_CHECKOUT` to existing clones to avoid downloading their
history again. The local Docker engine must support privileged Linux amd64 containers. Each
role starts its own disposable Docker daemon; the shared host daemon socket is
never passed to test code. The command does
not build a replacement toolchain image.

Receipts, role logs, planner output and `failures.txt` remain under
`.lane/ci-check-<time>-<pid>/` (or `CI_CHECK_OUTPUT`). A failing role does not cancel
its siblings. Missing logs, incomplete execution, unsigned sources and failed
native/evidence gates cannot produce success. Historical comparison must use the
same Board contract revision and migration baseline; differences are reported,
not silently treated as matching failures.

Local `ci-check.sh --local` uses native Git HTTPS cloning. Configure an existing
Git credential helper or askpass for private repository reads; `gh auth login`
alone does not necessarily configure Git authentication. The CLI does not
change the user's global Git configuration. Hosted replay supplies its own
isolated, temporary askpass as described below.

### Node Board validation context

A standalone Node dispatch defaults to the YueBoard commit in the dispatch's
builder revision of `ci/siblings.lock`. It does not consult the Board image tag
or wait for a Board deployment. Node validation checks the proto mirror and
committed digest against that exact Board checkout. The selected SHA is part
of the validation matrix and therefore the validation-evidence identity.
Node-only validation or candidate builds can pass an exact
`yueboard_contract_ref` for historical reproduction. Promotion must use the
builder lock. In a multi-service run, the explicit input keeps its existing
Ops/Board meaning; Node still uses the lock.

### B9-8 Board validation context (requires paired ship change)

Ops dispatches must provide `yueboard_contract_ref`: the exact production Board
revision read from the signed root `release.yaml`. Missing input fails closed.
The planner seals this revision into admission; shards and native obligations
verify its owner signature and clean checkout, and evidence joins bind the same
revision. Board's own publication pin remains unchanged.

`ci-check.sh` resolves the default via `YUETO_ROOT/scripts/release-yaml.py`'s
`verified_desired()` snapshot API. Set `YUETO_ROOT` when CI is in a worktree rather
than a sibling of root. To reproduce a historical environment, pass
`--board-ref <40-hex-SHA>`; ci-check always dispatches `validation_only=true` and
`promote=false`. There is no fallback to a central pin or unsigned desired.

This CI batch must remain draft until root ship passes signed desired Board
identity and its resume verifier uses the original admission identity. The Ops
`board_contract` marker/consumer contracts (LANE-A A9-4) and their execution by
Board candidate CI are separate required B9-8 work. This batch does not establish
historical replay success or completion of B9-8.

### Hosted execution of the local replay engine

Central policy CI has a manual-only `local-replay` job. Supply exact
`source_ref`, `board_ref`, and `migration_base` SHAs, and dispatch the frozen
policy branch. It calls the same `ci-check.sh --local` engine for every role in
admission and the final join; it does not replace the run with a smoke test.
Only one manual local replay runs at a time, independently of PR policy checks.

Preparation uses `--local --prepare-only` to fetch standalone clones and save
`prepared.json`. `secrets.YUETO_CI_PAT` is required for contents:read on
yueops/yueboard. The prepare step uses that token only to clone, then deletes
the temporary credential directory before execution. A missing or empty PAT
stops the job.

The credential is masked and exists only in the trusted preparation step's
environment. A temporary askpass script reads that environment; its file has no
token bytes. Git uses HTTPS URLs without embedded credentials, no stored helper,
and no system/global Git configuration. Persisted checkout HTTP headers are
rejected before clone, and prepared clones reject any credential configuration.
The App token is revoked before execution. Askpass cleanup failure or remaining
files stops execution. No source code runs while the credential is available; tokens never enter receipts, logs, output variables,
Git configuration or remote URLs.
The next step consumes `--prepared <receipt>` without credentials or the
preparation Git/gh configuration. Input identities, clean clone state, origin,
default-branch refs and single ownership are checked before source planning.

The hosted controller reserves 330 minutes of the 360-minute job limit for
execution. It requires 8 GiB free initially and checks a 2 GiB operational disk
reserve while running; these are failure thresholds, not a measured bound on
native test disk use. Time or resource exhaustion yields an incomplete
infrastructure failure. Source execution waits for a durable owned-session receipt;
all exit paths stop that process group, including descendants whose leader exits
early. The always-step can recover a surviving authenticated session if the
controller itself was killed. It also reads exact controller/Docker
container ID receipts, verifies the per-replay owner label, retains logs and
removes only those owned containers. Evidence upload excludes source clones and
authentication directories and retains logs, admission, resource samples,
per-role exits and the complete-role/join receipt for seven days.

Resource reference: the fixed toolchain reports 642,314,601 bytes via Docker
image inspect. Historical remote run 43313724086 selected 35 validation roles,
whose summed job durations were 140.83 minutes (maximum 16.75 minutes), plus a
separate join. Its native job failed early, so this is not proof that the full
local replay fits the limit. Role counts always come from admission. Compare
local and remote failures only at identical policy/source/Board/baseline SHAs;
actual full local execution remains required for B9-9 acceptance.

### Board PostgreSQL address adapters

The hosted PostgreSQL phase calls explicitly select `--database-adapter github-service`.
It accepts only `postgres://postgres:ci@postgres:5432/yueboard_test` (or the
`postgresql` scheme), with all five integration DSNs identical. This describes
the existing disposable service address; it is not physical ownership proof.
The workflow still provisions a fresh PostgreSQL 18 service per role and runs
health and exact service-ID lock-diagnostic checks before source execution.

The default adapter remains loopback; `GITHUB_ACTIONS=true` never broadens it.
Loopback supports normal `sslmode`, connection timeout and application-name
parameters, but rejects query parameters or nonempty `PG*` variables that can
redirect the target, credentials or session. Neither adapter relaxes the
production-scale or explicit migration-reset requirements. Fixture validation
does not establish actual PostgreSQL 18 integration success.

The Board executor also delegates `postgres` and `migration` to the existing
PostgreSQL phase engine, with explicit adapter and receipt arguments. The
separate `postgres-clean` invocation validates its fixed admin/clean database
addresses with the same address checker, requires matching connection identity
(only database names may differ), creates the clean database and keeps
throwaway keys inside its child environment. Clean rejects integration receipt
arguments because it has no such receipt contract. The workflow retains three
separate steps and environment scopes, plus job-owned service teardown and
failure diagnostics; no new DROP cleanup or local-equivalence claim is added.

The Board frontend roles use the same executor with explicit `--frontend-phase`
values: prepare for all three roles, lint/design for frontends, and test for
components/e2e. The workflow keeps its original stage IDs, workspace-only
conditions and E2E report predicate. Legacy layouts still build/audit both apps
and run design contracts; they do not run workspace-only suites.

`board-validation-output.py` is only a workflow adapter. Each invocation owns a
fresh result directory beneath the supplied temporary directory and forwards
only a valid layout/visual marker to GITHUB_OUTPUT. Source stdout is not parsed,
and the shared executor itself works without GitHub output files. Markers retain
the original timing: layout precedes audit, and visual=compared precedes the
comparison command; neither means the phase passed. Nonzero source status is
preserved even when output validation fails.

E2E database/reset variables remain scoped to its test step. Before DROP/CREATE,
the shared address checker requires fixed admin/e2e database names, the same
connection authority, no PG environment redirects, and explicit disposable reset
consent. Only the existing SSL difference is accepted: admin may omit SSL mode
or disable it, and E2E must explicitly use sslmode=disable. Extra query options
are rejected. No snapshot authoring or local CLI authorization is introduced;
complete prerequisite integration and real Board validation remain pending.

Board common prerequisites now use `board-validation-preflight.sh` in two phases.
`dependencies` runs after the existing tool setup and before optional caches;
`contract` clears Go test cache and runs the original pin authorizer and native
contract validator after cache restoration. Hosted promotion intent is preserved
through explicit PROMOTE; the local adapter supplies PROMOTE=false.
Missing dependencies or credentials in the execution environment fail closed.

### Board local validation adapter (B10-2)

`scripts/ci-check.sh yueboard <exact-sha> --local` prepares independent source and
policy clones, then uses the native Board planner and authorizer. The seven
roles run separately in owned Linux amd64 containers through the same prerequisite,
backend and frontend executors as hosted validation. The resulting build matrix
is always empty. The source follows Board's existing admission rules, including
the reviewed pin/native contract; this does not introduce Ops-only signature
admission for Board. Delivery commits remain signed.

The host needs Python with PyYAML, Git HTTPS access to the source, and Docker with
privileged Linux amd64 support. The immutable validation image must provide the
workflow's exact Go and Buf versions/checksum, Node major, Python, Docker daemon,
sudo, and the shared executors' dependencies. No image is built or published by
this command. A missing tool or mismatched version fails; the adapter does not
claim that the current image already satisfies all Board prerequisites.

Each role has a private daemon, source copy and temporary directory. Neither
host Docker sockets nor clone credentials are passed to source execution.
PostgreSQL roles create the workflow's immutable PostgreSQL 18 service inside
that daemon, expose it only on loopback, wait for health, and retain diagnostics
and remove only its exact container ID. Integration, migration, clean-lifecycle
and E2E environments stay distinct. Frontend layout outputs use the shared
adapter; only failed E2E tests retain safe report paths.

`CI_CHECK_OUTPUT` selects the receipt directory. `targets.json`, per-role logs,
`role-result.json`, `execution.json` and `failures.txt` record the exact source,
policy and role outcomes. Validation failures allow other roles to run;
infrastructure failures or missing/mismatched receipts cannot yield success.
Exit 0 means complete successful validation, 1 means completed validation failed,
and 2 means infrastructure or lifecycle evidence is incomplete.

Offline lifecycle and shell controls do not establish actual Board validation
parity. A real complete local run and matching hosted run at identical source
and policy inputs remain required for B10-2 acceptance; PostgreSQL/browser and
historical S1009 replay evidence remain outstanding.


Node dependency and cross-repository contract checks use
`node-validation-preflight.sh dependencies|contract SOURCE POLICY BOARD` at their
original hosted positions. The Board argument is the separately reviewed canonical
checkout. Go test-cache clearing remains its own step after cache restoration;
private fork signature verification remains a separate credential-bearing step.
The shared preflight rejects inherited credentials and Git configuration variables,
then uses the original tool inventory, Docker health check and native validator.
This extraction does not enable Node local execution or establish access to its
private source/forks; those preparation and identity boundaries remain required.


The validation image recipe also invokes the shared Board quality installer during
image assembly, then installs its verified govulncheck and golangci-lint outputs
system-wide. The image selfcheck reads `lint-tool-versions.sh`, the same authority
used by hosted/local Board validation. Runtime setup can reuse those binaries
without rebuilding govulncheck. This recipe change does not publish an image or
advance the consumer digest; a real image build/selfcheck and product validation
remain required before switching consumers.


Board quality invokes the source-owned `make check-http-contract` in both hosted
and local execution. The baseline is the merge base with the fetched
`origin/master`; when validating master itself, its first parent is used when
present. An explicit `HTTP_CONTRACT_BASE` resolves through Git before being
passed to Make as a commit ID. Missing baseline history fails closed. This adds
the existing snapshot/prior-deprecation compatibility gate; it does not replace
the remaining migration-number allocation or accessibility checks required
before retiring the disabled Board workflow.


The shared Board frontend design phase also runs the source accessibility smoke
gate after both SPA builds, audits its locked tooling and installs the source
lock's playwright-core Chromium. Browser system dependencies follow the same
root/sudo policy as component/E2E phases. The smoke script retains its existing
serious/critical checks and baseline ratchet; source failure, missing browser,
missing script or an explicit skip cannot succeed. This wiring is shared by
hosted and local execution, but actual browser results still require a full run.

### Offline Board UA parser gate

The shared Board `quality` executor runs the source-owned UA matrix after the
existing full Go quality checks and before the protocol gate. Both hosted and
local callers use this entry. `scripts/validate-board-ua-cores.sh` prepares
only checksum-verified official archives with `--download-only`, then executes
the entire source gate in Docker with `--network none`. The Board helper also
requires loopback to be the only interface UP, rejects non-loopback routes,
and requires an unprivileged process before forcing offline core
verification. There is no host parser execution or connected fallback.

The runtime is the reviewed Go 1.27.5 Bookworm multiarch index
`mirror.gcr.io/library/golang@sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f`.
The source toolchain, host cache toolchain and container must agree; a toolchain
change requires reviewing the image pin. Go auto-download and module-network
access are disabled inside the gate. The source is read-only; verified core,
module and compiler snapshots remain writable for locks and offline compilation.
The wrapper copies only these four explicit input directories into fresh Docker
volumes through a stopped seed container with the same UID/GID as the parser,
so copied cache roots remain writable. It never assumes job-container paths exist on the host daemon and never mounts a parent
container's full volumes or host home. Source is mounted read-only; each cache
is private to this run. Copying the module and compiler caches costs temporary
storage and I/O, and changes made inside those snapshots are not written back.
The native job architecture must agree with Go's host architecture; pull, seed
and parser explicitly select the same Linux amd64 or arm64 platform.
The temporary tmpfs explicitly permits test-binary execution while retaining
nosuid/nodev. Only fixed non-secret environment settings enter the container. Execution is
bounded to two CPUs, 4 GiB, and an 18-minute attach timeout. The shared quality
phase also applies a 30-minute overall timeout, with a cleanup grace period,
covering download, pull, copies and execution. Cleanup removes only recorded
containers and anonymous volumes created by this invocation; cleanup failure
cannot report success. Resource IDs and removal outcomes remain in the owned
temporary directory's `resources.jsonl`. No image is built or published.

The source-owned receipt remains authoritative for coverage: Stash transport
projections do not certify native Stash, and structural-only client rows remain
native-check unavailable. Missing source helpers, incomplete receipt coverage,
invalid archives, unavailable Docker and failed isolation are failures, not
optional skips. This gate requires the companion Board offline-helper change.

### Browser origin authority in validation

Every Board and Ops validation row checks generated origin projections against
the pinned yueto root. The workflow checks out `onesyue/yueto` `master` and
passes that checkout's HEAD to `--authority-ref`. There is no commit literal
in the workflow, so merging the root forward does not require a yueto-ci edit.
Dispatch inputs and candidate-provided digests cannot select another root.
Only the validator's existing source token gains contents-read access to
`yueto`; plan, image build, publication, polling and signing permissions stay
unchanged. The App switch retains its fail-closed behavior and existing PAT
fallback.

The sparse root checkout contains the source and the zero-dependency Node
generator. After Node setup, the mandatory check compares that HEAD with the
source and generator Git object bytes, then the component's generated files
and marked blocks. Missing files, authority mismatch and drift fail validation.
There is no missing-input skip or projection fallback. The source-owned
tests remain responsible for runtime CSP, CORS, widget and nginx behavior.

This check passes only after the root generator is on yueto master (yueto
#179/#180) and the component projections match that root (Board #248). Earlier candidates
without those projections fail. This does not authorize merging, deploying or
modifying runtime configuration.
