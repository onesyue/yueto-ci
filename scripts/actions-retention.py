#!/usr/bin/env python3
"""Recurring GitHub Actions retention for one repository (t1573u / t1604u / t1608u).

Runs with the job's own GITHUB_TOKEN (permissions: actions: write, contents: read)
and the Python standard library only. It never uses a PAT and never mints a token.

Deleted:
  * completed workflow runs older than RUN_RETENTION_DAYS (30);
  * workflow-run artifacts older than RUN_RETENTION_DAYS (30);
  * Actions caches whose last access is older than CACHE_RETENTION_DAYS (7).

Never deleted:
  * a run that is not ``completed`` (queued / in_progress / waiting / ...), nor the
    artifacts of such a run;
  * each workflow's latest completed success and the run owning its latest
    non-expired successful artifact, including all artifacts of both runs.
    Rank by newest timestamp, then by id. Keep unidentifiable successes;
  * anything younger than the cutoff. A run's age is its NEWEST timestamp
    (created_at, run_started_at, updated_at), so a recent re-run protects it;
  * a run whose id is in KEEP_RUN_IDS or whose head SHA is in KEEP_SHAS, nor the
    artifacts of such a run (env, comma/whitespace separated, default empty;
    a SHA of 7+ hex digits is accepted as a prefix);
  * a cache on refs/heads/master accessed within the last 7 days.

Fail-closed rules: an item whose timestamp cannot be parsed is kept; malformed
KEEP_* values abort before any call is made.

Rate limits: every call is preceded by a pause (reads READ_PAUSE, deletes
WRITE_PAUSE seconds). A 429, or a 403 that is a rate limit (Retry-After header,
x-ratelimit-remaining: 0, or "rate limit" in the message), is retried a bounded
number of times honouring the server's wait; a wait above WAIT_CEILING_SECONDS or
exhausted retries STOP the run (exit 3). A plain 403 is a permission error, not
retried. 5xx / network errors are retried with backoff.

Exit codes: 0 clean; 1 some deletions failed; 2 configuration error; 3 stopped
by rate limiting. Nothing but ids, counts and reasons is logged; the token is
never printed. ``--dry-run`` (or RETENTION_DRY_RUN=1) lists decisions without
deleting. Both this preview and the offline ``--json`` plan report impact by
workflow id, age and decision. ``--summary json`` remains counts only.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from pathlib import Path as _Path
import sys as _sys
_CI_LIB = str(_Path(__file__).resolve().parent / "lib")
if _CI_LIB not in _sys.path:
    _sys.path.insert(0, _CI_LIB)
from ci_constants import (
    GITHUB_API_ORIGIN,
    GH_API_TIMEOUT_SECONDS,
    MAX_VERSION_PAGES,
    RATE_LIMIT_RETRY_CEILING_SECONDS,
)

RUN_RETENTION_DAYS = 30
CACHE_RETENTION_DAYS = 7
PROTECTED_CACHE_REF = "refs/heads/master"
DEFAULT_API_URL = GITHUB_API_ORIGIN
PER_PAGE = MAX_VERSION_PAGES
PAGE_CAP = MAX_VERSION_PAGES
READ_PAUSE = 0.25
WRITE_PAUSE = 1.0
ATTEMPTS = 4
WAIT_CEILING_SECONDS = RATE_LIMIT_RETRY_CEILING_SECONDS
DELETE_CAP = 1000
ROUND_CAP = 5
HTTP_TIMEOUT_SECONDS = GH_API_TIMEOUT_SECONDS
RUN_ID_RE = re.compile(r"^\d+$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConfigError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class RateLimited(ApiError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward the token elsewhere
        return None


def urllib_transport(method: str, url: str, headers: dict):
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}, b""


class Client:
    """Tiny GitHub REST client: pause before every call, bounded retry, no secrets in errors."""

    def __init__(self, token, api_url=DEFAULT_API_URL, transport=urllib_transport, sleep=time.sleep,
                 clock=time.time, read_pause=READ_PAUSE, write_pause=WRITE_PAUSE, quiet=False):
        self._token = token
        self.api_url = api_url.rstrip("/")
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._read_pause = read_pause
        self._write_pause = write_pause
        self.quiet = quiet

    def log(self, message):
        if not self.quiet:
            print(message)

    def request(self, method, path, params=None, allow=(), headers=None):
        """Return (status, parsed_json_or_None). 2xx and statuses in ``allow`` are returned."""
        url = self.api_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "Authorization": f"Bearer {self._token}", "User-Agent": "yueto-ci-retention",
                   **(headers or {})}
        pause = self._read_pause if method == "GET" else self._write_pause
        for attempt in range(ATTEMPTS + 1):
            self._sleep(pause)
            status, response_headers, body = self._transport(method, url, headers)
            response_headers = {str(k).lower(): str(v) for k, v in response_headers.items()}
            if 200 <= status < 300 or status in allow:
                return status, _json(body)
            message = _message(body)
            if status == 429 or (status == 403 and _is_rate_limit(response_headers, message)):
                wait = _rate_limit_wait(response_headers, attempt, self._clock())
                if attempt == ATTEMPTS or wait > WAIT_CEILING_SECONDS:
                    raise RateLimited(status, f"rate limited, stopping (wait {wait:.0f}s): {message}")
                self._sleep(wait)
                continue
            if (status == 0 or status >= 500) and attempt < ATTEMPTS:
                self._sleep(min(2 ** (attempt + 1), 30))
                continue
            raise ApiError(status, message or "request failed")
        raise ApiError(0, "retries exhausted")  # pragma: no cover

    def paginate(self, path, key=None, params=None, *, allow_stale_total=False):
        """Validate the complete listing before exposing any deletion targets."""
        items = []
        seen = set()
        total = None
        for page in range(1, PAGE_CAP + 1):
            status, data = self.request("GET", path, {**(params or {}), "per_page": PER_PAGE, "page": page})
            if key is None:  # GHCR returns an array, Actions wraps it in an object.
                batch = data
            else:
                if not isinstance(data, dict):
                    raise ApiError(status, "invalid listing response")
                batch = data.get(key)
                count = data.get("total_count")
                if type(count) is not int or count < 0:
                    raise ApiError(status, "invalid listing count")
                if total is not None and total != count and not allow_stale_total:
                    raise ApiError(status, "inconsistent listing count")
                total = count
            if not isinstance(batch, list) or len(batch) > PER_PAGE:
                raise ApiError(status, "invalid listing page")
            if total is not None and not allow_stale_total and len(items) + len(batch) > total:
                raise ApiError(status, "listing exceeds reported count")
            for item in batch:
                ident = item.get("id") if isinstance(item, dict) else None
                if type(ident) is not int or ident <= 0:
                    raise ApiError(status, "invalid or duplicate listing id")
                if ident in seen:
                    if allow_stale_total:
                        continue
                    raise ApiError(status, "invalid or duplicate listing id")
                seen.add(ident)
                items.append(item)
            if total is not None and not allow_stale_total and len(items) == total:
                return items
            if len(batch) < PER_PAGE:
                if total is not None and not allow_stale_total and len(items) != total:
                    raise ApiError(status, "incomplete listing")
                return items
        raise ApiError(0, "listing exceeds page limit")


def _json(body):
    try:
        return json.loads(body) if body else None
    except (ValueError, RecursionError):
        return None


def _message(body) -> str:
    data = _json(body)
    text = data.get("message", "") if isinstance(data, dict) else ""
    return str(text)[:200]


def _is_rate_limit(headers, message) -> bool:
    return ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"
            or "rate limit" in message.lower())


def _rate_limit_wait(headers, attempt, now) -> float:
    try:
        if "retry-after" in headers:
            return max(float(headers["retry-after"]), 1.0)
        if headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
            return max(float(headers["x-ratelimit-reset"]) - now, 0.0) + 1.0
    except ValueError:
        pass
    return 60.0 * (attempt + 1)


def parse_ts(value):
    # fromisoformat also accepts bare dates, arbitrary separators and +01:75.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:[0-5]\d)", value
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def newest(*values):
    # An optional timestamp may be absent. Never let a corrupt newer timestamp
    # silently fall back to an old creation date.
    stamps = []
    for value in values:
        if value is None:
            continue
        stamp = parse_ts(value)
        if stamp is None:
            return None
        stamps.append(stamp)
    return max(stamps, default=None)


def action_timestamp(item):
    # A start/update alone cannot establish the age of a partial record.
    if item.get("created_at") is None:
        return None
    return newest(item["created_at"], item.get("run_started_at"), item.get("updated_at"))


def workflow_id(run):
    ident = run.get("workflow_id")
    return ident if type(ident) is int and ident > 0 else None


def artifact_run_id(artifact):
    run = artifact.get("workflow_run")
    ident = run.get("id") if isinstance(run, dict) else None
    return ident if type(ident) is int and ident > 0 else None


def verified_floor(runs, artifacts):
    """Return protected run ids and reasons. A success need not upload anything."""
    successes = {r["id"]: workflow_id(r) for r in runs
                 if r.get("status") == "completed" and r.get("conclusion") == "success"}
    protected = {i: "unknown-workflow" for i, workflow in successes.items() if workflow is None}

    def latest(items, parent_id):
        winners = {}
        for item in items:
            owner = parent_id(item)
            workflow = successes.get(owner)
            if workflow is None:
                continue
            stamp = action_timestamp(item)
            if stamp is None:  # Kept separately. Do not displace a rankable success.
                continue
            rank = (stamp, item["id"], owner)
            if workflow not in winners or rank > winners[workflow]:
                winners[workflow] = rank
        return [owner for _, _, owner in winners.values()]

    available = (a for a in artifacts if a.get("expired") is not True)
    for owner in latest(available, artifact_run_id):
        protected[owner] = "latest-verified-artifact"
    for owner in latest(runs, lambda run: run["id"]):
        protected[owner] = "latest-verified-run"
    return protected


@dataclass(frozen=True)
class Keep:
    run_ids: frozenset = frozenset()
    shas: frozenset = frozenset()

    def sha_matches(self, sha) -> bool:
        sha = str(sha or "").lower()
        return bool(sha) and any(sha == keep or sha.startswith(keep) for keep in self.shas)

    def run_kept(self, run_id, sha) -> str:
        if str(run_id) in self.run_ids:
            return "KEEP_RUN_IDS"
        if self.shas and (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha)):
            return "invalid-sha"
        if self.sha_matches(sha):
            return "KEEP_SHAS"
        return ""


def parse_keep(run_ids_text: str, shas_text: str) -> Keep:
    run_ids = [item for item in re.split(r"[,\s]+", run_ids_text or "") if item]
    shas = [item.lower() for item in re.split(r"[,\s]+", shas_text or "") if item]
    for item in run_ids:
        if not RUN_ID_RE.match(item):
            raise ConfigError("KEEP_RUN_IDS entries must be numeric run ids")
    for item in shas:
        if not SHA_RE.match(item):
            raise ConfigError("KEEP_SHAS entries must be 7-40 hex digits")
    return Keep(frozenset(run_ids), frozenset(shas))


def run_keep_reason(run, now, keep: Keep) -> str:
    """Empty string means the run is deletable."""
    if run.get("status") != "completed":
        return "incomplete"
    kept = keep.run_kept(run.get("id"), run.get("head_sha"))
    if kept:
        return kept
    stamp = action_timestamp(run)
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def artifact_keep_reason(artifact, now, keep: Keep, run_reasons) -> str:
    run = artifact.get("workflow_run")
    if not isinstance(run, dict) or "id" not in run:
        return "invalid-run"
    run_id = artifact_run_id(artifact)
    if run["id"] is not None and run_id is None:
        return "invalid-run"
    kept = keep.run_kept(run_id, run.get("head_sha"))
    if kept:
        return kept
    if run_id is not None and run_id not in run_reasons:
        return "unknown-run"
    if run_reasons.get(run_id):
        return "run-protected"
    stamp = action_timestamp(artifact)
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def cache_keep_reason(cache, now) -> str:
    ref = cache.get("ref")
    if (not isinstance(ref, str)
            or not re.fullmatch(r"refs/(?:(?:heads|tags)/.+|pull/[1-9][0-9]*/(?:head|merge))", ref)
            or re.search(r"[\x00-\x20\x7f~^:?*\\\[]|\.\.|@\{", ref)
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in ref.split("/"))):
        return "invalid-ref"
    stamp = parse_ts(cache.get("last_accessed_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=CACHE_RETENTION_DAYS):
        return "master-fresh" if cache.get("ref") == PROTECTED_CACHE_REF else "fresh"
    return ""


def read_snapshot(keys):
    """Both retention CLIs use a fixed snapshot clock, never wall time."""
    try:
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (ValueError, OSError, RecursionError) as exc:
        raise ConfigError("invalid JSON snapshot") from exc
    if not isinstance(data, dict) or data.keys() - keys - {"now"}:
        raise ConfigError("unexpected snapshot fields")
    now = parse_ts(data.get("now"))
    if "now" in data and (now is None or now.year == 1):
        raise ConfigError("snapshot now must be an ISO timestamp with a timezone")
    return data, now


def snapshot_items(items, now):
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0
        for item in items
    ):
        raise ConfigError("expected an array of objects with positive integer ids")
    if items and now is None:
        raise ConfigError("nonempty snapshot requires now")
    if len({item["id"] for item in items}) != len(items):
        raise ConfigError("duplicate snapshot id")
    return sorted(items, key=lambda item: item["id"])


def retention_plan(items, keep_reason, budget):
    """Apply the per-category budget in the supplied order."""
    decisions = []
    kept = planned = deferred = 0
    for item in items:
        reason = keep_reason(item)
        if reason:
            action = "keep"
            kept += 1
        elif planned < budget:
            action, reason = "would-delete", "expired"
            planned += 1
        else:
            action, reason = "defer", "delete-budget"
            deferred += 1
        decisions.append({"id": item["id"], "action": action, "reason": reason})
    return {"kept": kept, "would_delete": planned, "deferred": deferred, "decisions": decisions}


def plan_actions(runs, artifacts, now, keep, budget, max_rounds):
    """Plan once, before any delete. Both lists are in ascending id order."""
    floor = verified_floor(runs, artifacts)
    reasons = {r["id"]: run_keep_reason(r, now, keep) or floor.get(r["id"], "") for r in runs}
    artifact_plan = retention_plan(
        artifacts, lambda a: artifact_keep_reason(a, now, keep, reasons), budget)
    # Deleting a run also deletes its artifacts, bypassing their age and budget.
    for artifact, decision in zip(artifacts, artifact_plan["decisions"]):
        owner = artifact_run_id(artifact)
        if decision["action"] != "would-delete" and owner in reasons and not reasons[owner]:
            reasons[owner] = "artifact-protected"
    # Preserve the previous upper bound of 1,000 run deletes per search round.
    run_plan = retention_plan(runs, lambda r: reasons[r["id"]], min(budget, 1000 * max_rounds))
    return run_plan, artifact_plan


def age_bucket(item, now):
    """Use the same inclusive upper bounds as the retention cutoffs."""
    stamp = action_timestamp(item)
    if stamp is None:
        return "unknown"
    age = now - stamp
    if age <= timedelta(days=7):
        return "<=7d"
    if age <= timedelta(days=30):
        return "7-30d"
    if age <= timedelta(days=90):
        return "30-90d"
    return ">90d"


def impact_summary(runs, artifacts, run_plan, artifact_plan, now):
    """Sum known bytes after protection and budgets. Caches have no workflow."""
    workflows = {r["id"]: str(workflow_id(r) or "unknown") for r in runs}
    fields = {"keep": "kept", "would-delete": "would_delete", "defer": "deferred"}
    empty = {"runs": 0, "artifacts": 0, "artifact_bytes": 0, "unknown_size_artifacts": 0}
    totals = {field: empty.copy() for field in fields.values()}
    groups = {}
    for kind, items, plan in (("runs", runs, run_plan), ("artifacts", artifacts, artifact_plan)):
        for item, decision in zip(items, plan["decisions"]):
            owner = item["id"] if kind == "runs" else artifact_run_id(item)
            workflow = workflows.get(owner, "unknown")
            bucket = groups.setdefault(workflow, {}).setdefault(age_bucket(item, now), {})
            field = fields[decision["action"]]
            for counts in (totals[field], bucket.setdefault(field, empty.copy())):
                counts[kind] += 1
                if kind == "artifacts":
                    size = item.get("size_in_bytes")
                    if type(size) is int and size >= 0:
                        counts["artifact_bytes"] += size
                    else:
                        counts["unknown_size_artifacts"] += 1
    return {"totals": totals, "by_workflow": groups}


def offline_plan(keep, budget, max_rounds=ROUND_CAP):
    data, now = read_snapshot({"runs", "artifacts", "caches"})
    runs = snapshot_items(data.get("runs", []), now)
    artifacts = snapshot_items(data.get("artifacts", []), now)
    caches = snapshot_items(data.get("caches", []), now)
    run_plan, artifact_plan = plan_actions(runs, artifacts, now, keep, budget, max_rounds)
    return {
        "dry_run": True, "now": data.get("now"), "runs": run_plan,
        "artifacts": artifact_plan,
        "impact": impact_summary(runs, artifacts, run_plan, artifact_plan, now),
        "caches": retention_plan(caches, lambda item: cache_keep_reason(item, now), budget),
    }


@dataclass
class Summary:
    deleted: dict = field(default_factory=lambda: {"artifacts": 0, "runs": 0, "caches": 0})
    kept: dict = field(default_factory=lambda: {"artifacts": 0, "runs": 0, "caches": 0})
    impact: dict = field(default_factory=dict)
    errors: int = 0
    stopped: bool = False


def _delete(client, path, label, ident, summary, kind, dry_run) -> bool:
    if dry_run:
        client.log(f"dry-run: would delete {label} {ident}")
        summary.deleted[kind] += 1
        return True
    try:
        status, _ = client.request("DELETE", path, allow=(404,))
    except RateLimited:
        raise
    except ApiError as exc:
        summary.errors += 1
        client.log(f"error: delete {label} {ident}: {exc}")
        return False
    client.log(f"deleted {label} {ident}" + (" (already gone)" if status == 404 else ""))
    summary.deleted[kind] += 1
    return True


def prune_actions(client, repo, now, keep, summary, dry_run, budget, max_rounds):
    # Filtering by creation date hides newer successes and caps results at 1,000.
    # Validate both listings in full before authorizing the first deletion.
    base = f"/repos/{repo}/actions"
    runs = sorted(client.paginate(f"{base}/runs", "workflow_runs"), key=lambda r: r["id"])
    artifacts = sorted(client.paginate(f"{base}/artifacts", "artifacts"), key=lambda a: a["id"])
    run_plan, artifact_plan = plan_actions(runs, artifacts, now, keep, budget, max_rounds)
    if dry_run:
        summary.impact = impact_summary(runs, artifacts, run_plan, artifact_plan, now)

    failed_parents = set()
    for kind, items, plan in (("artifacts", artifacts, artifact_plan), ("runs", runs, run_plan)):
        summary.kept[kind] = plan["kept"]
        if plan["deferred"]:
            client.log(f"{kind} delete budget reached; {plan['deferred']} deferred")
        for item, decision in zip(items, plan["decisions"]):
            if decision["action"] != "would-delete":
                continue
            ident = item["id"]
            if kind == "runs" and ident in failed_parents:
                summary.kept["runs"] += 1
                continue
            deleted = _delete(client, f"{base}/{kind}/{ident}", kind[:-1], ident, summary, kind, dry_run)
            if not deleted and kind == "artifacts":
                failed_parents.add(artifact_run_id(item))


def prune_caches(client, repo, now, summary, dry_run, budget):
    allow_stale = bool(
        not dry_run and (summary.deleted["artifacts"] or summary.deleted["runs"] or summary.errors)
    )
    caches = client.paginate(f"/repos/{repo}/actions/caches", "actions_caches",
                             {"sort": "last_accessed_at", "direction": "asc"},
                             allow_stale_total=allow_stale)
    for cache in caches:
        if cache.get("id") is None:
            continue
        if cache_keep_reason(cache, now):
            summary.kept["caches"] += 1
            continue
        if summary.deleted["caches"] >= budget:
            client.log("cache delete budget reached; remaining caches wait for the next run")
            return
        _delete(client, f"/repos/{repo}/actions/caches/{cache['id']}", "cache", cache["id"],
                summary, "caches", dry_run)


def run(client, repo, now, keep, dry_run=False, max_deletes=DELETE_CAP,
        max_rounds=ROUND_CAP) -> Summary:
    summary = Summary()
    try:
        prune_actions(client, repo, now, keep, summary, dry_run, max_deletes, max_rounds)
        prune_caches(client, repo, now, summary, dry_run, max_deletes)
    except RateLimited as exc:
        summary.stopped = True
        client.log(f"stopped: {exc}")
    except ApiError as exc:
        summary.errors += 1
        client.log(f"error: {exc}")
    return summary


def parse_retention_args(parser, argv):
    parser.add_argument("--summary", choices=("json",),
                        help="only print redacted counts; use --dry-run to preview or --json for offline input")
    argv = sys.argv[1:] if argv is None else argv
    if any(arg.partition("=")[0] == "--summary" for arg in argv):
        parser.exit_on_error = False
        parser.allow_abbrev = False
    return parser.parse_args(argv)


def emit_summary(code, **counts):
    reason = ("completed", "error", "configuration", "rate-limited")[code]
    print(json.dumps({"ok": code == 0, "reason": reason, **counts}, sort_keys=True))
    return code


def snapshot_summary(plan):
    # Only fixed counter names can cross the diagnostic boundary.
    fields = ("kept", "would_delete", "deferred")
    if "packages" in plan:
        counts = {key: sum(p[key] for p in plan["packages"].values()) for key in fields}
    else:
        counts = {key: {kind: plan[kind][key] for kind in ("runs", "artifacts", "caches")} for key in fields}
    return emit_summary(0, dry_run=True, **counts)


def run_summary(result, dry_run):
    code = 3 if result.stopped else int(bool(result.errors))
    return emit_summary(code, dry_run=dry_run, errors=result.errors, kept=result.kept,
                        **{"would_delete" if dry_run else "deleted": result.deleted})


def main(argv=None, env=None, transport=urllib_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--json", action="store_true",
                        help="offline dry run from stdin: JSON object with ISO now (timezone required) "
                             "and runs, artifacts, caches arrays of GitHub records; budget in ascending id order; "
                             "report impact by workflow id, age bucket and artifact bytes")
    parser.add_argument("--dry-run", action="store_true",
                        default=env.get("RETENTION_DRY_RUN", "").lower() in ("1", "true", "yes"))
    parser.add_argument("--max-deletes", type=int, default=DELETE_CAP,
                        help="per-category deletion budget for one invocation")
    parser.add_argument("--max-rounds", type=int, default=ROUND_CAP,
                        help="limit run deletions in blocks of 1,000 in addition to --max-deletes")
    try:
        args = parse_retention_args(parser, argv)
    except argparse.ArgumentError:
        return emit_summary(2)
    try:
        token = env.get("GITHUB_TOKEN", "")
        if not args.json and not token:
            raise ConfigError("GITHUB_TOKEN is required")
        if not args.json and not re.fullmatch(r"[!-~]+", token):
            raise ConfigError("invalid GITHUB_TOKEN")
        if (not args.json or args.repo) and not REPO_RE.fullmatch(args.repo):
            raise ConfigError("--repo / GITHUB_REPOSITORY must be owner/name")
        api_url = env.get("GITHUB_API_URL", DEFAULT_API_URL)
        if not args.json and not api_url.startswith("https://"):
            raise ConfigError("GITHUB_API_URL must be https")
        if args.max_deletes < 1 or args.max_rounds < 1:
            raise ConfigError("--max-deletes and --max-rounds must be positive")
        keep = parse_keep(env.get("KEEP_RUN_IDS", ""), env.get("KEEP_SHAS", ""))
        if args.json:
            plan = offline_plan(keep, args.max_deletes, args.max_rounds)
            if args.summary:
                return snapshot_summary(plan)
            print(json.dumps(plan, sort_keys=True))
            return 0
    except ConfigError as exc:
        if args.summary:
            return emit_summary(2)
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    client = Client(token, api_url, transport=transport, sleep=sleep, quiet=bool(args.summary))
    when = now or datetime.now(timezone.utc)
    summary = run(client, args.repo, when, keep, args.dry_run, args.max_deletes, args.max_rounds)
    if args.summary:
        return run_summary(summary, args.dry_run)
    print(json.dumps({"repo": args.repo, "dry_run": args.dry_run, "deleted": summary.deleted,
                      "kept": summary.kept, "errors": summary.errors, "stopped": summary.stopped,
                      **({"impact": summary.impact} if args.dry_run else {})}))
    if summary.stopped:
        return 3
    return 1 if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
