#!/usr/bin/env python3
"""Audit merged PRs via gh api. Exit 0 clean/accepted history, 1 findings, 2 incomplete.

GitHub REST exposes current check runs, not a complete history of overwritten
runs. Missing or ambiguous evidence fails closed. Local receipts never replace
native evidence.
This retrospective audit does not override GitHub branch rules.
"""
import argparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import RATE_LIMIT_BACKOFF_SECONDS, RATE_LIMIT_RETRY_CEILING_SECONDS

REPOS = ("yueops", "yueboard", "yueto", "yueto-ci", "yuelink", "yuelink-ci", "yue-node")
# Owner decision 2026-11-23 10:26 SGT (t1396u): independent PR approval is
# optional in every repository. Signed no-ff merges and check evidence are required.
ROOT = Path(__file__).resolve().parents[1]
# Bump when the interpretation of cached remote evidence changes.
CACHE_VERSION = 3
_CREDENTIAL = re.compile(
    r"gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{16,}|\bbasic\s+\S+|://[^/\s]+@|[\x00-\x1f\x7f\ud800-\udfff]|"
    r"(?:token|password|passwd|secret|authorization|bearer|api[-_ ]?key|credential|cookie)['\"]?\s*[:= ]",
    re.IGNORECASE,
)


class RateFloorError(ValueError):
    pass


def cache_path(kind, key):
    root = Path(os.environ.get("MERGE_HYGIENE_CACHE_DIR", "~/.cache/yueto/merge-hygiene")).expanduser()
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return root / f"v{CACHE_VERSION}" / kind / f"{digest}.json"


def read_cache(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        # A missing, corrupt or incompatible entry is a miss, never a clean audit.
        return None


def write_cache(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def response_parts(output):
    headers, separator, body = output.replace("\r\n", "\n").partition("\n\n")
    lines = headers.splitlines()
    match = re.fullmatch(r"HTTP/\S+ (\d{3})(?: .*)?", lines[0] if lines else "")
    if not separator or not match:
        raise ValueError("invalid GitHub HTTP response; audit incomplete")
    return int(match[1]), {key.lower(): value.strip() for key, value in
                          (line.split(":", 1) for line in lines[1:] if ":" in line)}, body


def retry_delay(headers, attempt):
    delay = RATE_LIMIT_BACKOFF_SECONDS * 2 ** attempt
    if "retry-after" in headers:
        value = headers["retry-after"]
        delay = float(value) if value.isdigit() else parsedate_to_datetime(value).timestamp() - time.time()
    if headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
        delay = max(delay, float(headers["x-ratelimit-reset"]) - time.time() + 1)
    return max(1, delay)


def timestamp(value):
    if not isinstance(value, str):
        raise TypeError("时间戳无效")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return result


def api(endpoint):
    floor = int(os.environ.get("MERGE_HYGIENE_RATE_FLOOR", "300"))
    if floor < 0:
        raise ValueError("invalid rate floor")
    path = cache_path("http", endpoint)
    cached = read_cache(path)
    if not (isinstance(cached, dict) and cached.get("endpoint") == endpoint
            and isinstance(cached.get("etag"), str) and cached["etag"]
            and "\n" not in cached["etag"] and "\r" not in cached["etag"] and "body" in cached):
        cached = None
    command = ["gh", "api", endpoint, "--include"]
    if cached:
        command += ["-H", "If-None-Match: " + cached["etag"]]
    for attempt in range(3):
        # Never echo headers, bodies or gh stderr: they may contain secrets.
        result = subprocess.run(command, capture_output=True, encoding="utf-8", check=False)
        try:
            status, headers, body = response_parts(result.stdout)
        except ValueError:
            # A truncated/absent gh response is not evidence. Retry the read
            # within the same three-attempt budget, then remain incomplete.
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
            continue
        remaining = headers.get("x-ratelimit-remaining")
        if remaining is not None and int(remaining) < floor:
            raise RateFloorError("incomplete: rate-floor")
        if status == 304:
            if cached is None:
                raise ValueError("304 without cached body; audit incomplete")
            return cached["body"]
        if status in (403, 429):
            if attempt == 2:
                break
            delay = retry_delay(headers, attempt)
            # Avoid holding a premerge gate for an entire hourly reset window.
            # Exiting incomplete is preferable to retrying before GitHub allows it.
            if delay > RATE_LIMIT_RETRY_CEILING_SECONDS:
                break
            time.sleep(delay)
            continue
        if result.returncode or status != 200:
            break
        data = json.loads(body)
        if headers.get("etag"):
            write_cache(path, {"endpoint": endpoint, "etag": headers["etag"], "body": data})
        else:
            path.unlink(missing_ok=True)
        return data
    raise ValueError("GitHub API request failed; audit incomplete")


def pages(endpoint, key=None):
    page = 1
    while True:
        data = api(f"{endpoint}{'&' if '?' in endpoint else '?'}per_page=100&page={page}")
        rows = data[key] if key else data
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("unexpected GitHub API response")
        yield rows
        if len(rows) < 100:
            break
        page += 1


def all_rows(endpoint, key=None):
    return [row for batch in pages(endpoint, key) for row in batch]


def findings(pr, checks, statuses):
    merged = timestamp(pr["merged_at"])
    reasons = []

    # Only checks from the same app/suite/name can replace one another.
    # Without suite identity, preserve each run rather than hide an independent
    # failure. REST started_at is execution time, not queue creation time.
    latest_checks = {}
    observed_checks = {}
    for check in checks:
        check_suite = check.get("check_suite")
        if check_suite is not None and not isinstance(check_suite, dict):
            raise ValueError("检查套件无效")
        suite = (check_suite or {}).get("id")
        identity = ("suite", suite) if suite is not None else ("run", check["id"])
        key = (check["app"]["id"], identity, check["name"])
        observed_checks[key] = check["name"]
        created = check.get("created_at")
        started = check.get("started_at")
        if created:
            existed = timestamp(created)
        elif started and timestamp(started) <= merged:
            existed = timestamp(started)
        else:
            # Even an older green run cannot establish whether this attempt
            # was queued at merge. Do not suppress this ambiguity by key.
            reasons.append("check_history_unavailable:" + check["name"])
            continue
        if existed > merged:
            continue
        if key not in latest_checks or (existed, check["id"]) > latest_checks[key][0]:
            latest_checks[key] = ((existed, check["id"]), check)
    for key in observed_checks.keys() - latest_checks.keys():
        reasons.append("check_history_unavailable:" + observed_checks[key])
    latest_statuses = {}
    for status in statuses:
        created = timestamp(status["created_at"])
        if created <= merged:
            key = status["context"]
            if key not in latest_statuses or (created, status["id"]) > latest_statuses[key][0]:
                latest_statuses[key] = ((created, status["id"]), status)
    if not latest_checks and not latest_statuses:
        reasons.append("no_check_evidence_at_merge")
    for _, check in latest_checks.values():
        completed = check.get("completed_at")
        if check["status"] != "completed" or not completed or timestamp(completed) > merged:
            reasons.append("check_pending_at_merge:" + check["name"])
        elif check["conclusion"] not in ("success", "neutral", "skipped"):
            reasons.append("check_nonpassing_at_merge:" + check["name"])
    for _, status in latest_statuses.values():
        if status["state"] != "success":
            reasons.append("status_nonpassing_at_merge:" + status["context"])
    return sorted(set(reasons))


def baseline(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate baseline key")
            result[key] = value
        return result

    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    contents = path.read_bytes()
    value = json.loads(contents, object_pairs_hook=unique)
    if (not isinstance(value, dict) or set(value) != {"schema", "frozen_at", "approver", "entries"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or not nonempty(value["frozen_at"]) or not nonempty(value["approver"])
            or not isinstance(value["entries"], list)):
        raise ValueError("invalid baseline schema")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
                        value["frozen_at"]):
        raise ValueError("baseline frozen_at must be an ISO timezone timestamp")
    frozen_at = timestamp(value["frozen_at"])
    result = {}
    for entry in value["entries"]:
        if (not isinstance(entry, dict) or set(entry) != {"repo", "pr", "head", "findings", "reason"}
                or entry["repo"] not in REPOS or type(entry["pr"]) is not int or entry["pr"] <= 0
                or not isinstance(entry["head"], str) or not re.fullmatch(r"[0-9a-fA-F]{40}", entry["head"])
                or not isinstance(entry["findings"], list) or not all(map(nonempty, entry["findings"]))
                or len(set(entry["findings"])) != len(entry["findings"]) or not nonempty(entry["reason"])):
            raise ValueError("invalid baseline entry")
        key = (entry["repo"], entry["pr"], entry["head"])
        if key in result:
            raise ValueError("duplicate baseline entry")
        result[key] = entry
    return frozen_at, result


def merge_commit_evidence(prefix, merge_sha):
    if not isinstance(merge_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", merge_sha):
        raise ValueError("invalid PR merge commit SHA")
    commit = api(f"{prefix}/git/commits/{merge_sha}")
    parents = commit["parents"]
    if (commit["sha"] != merge_sha or not isinstance(parents, list)
            or any(not isinstance(p, dict) or not isinstance(p.get("sha"), str)
                   or not re.fullmatch(r"[0-9a-f]{40}", p["sha"]) for p in parents)
            or len({p["sha"] for p in parents}) != len(parents)):
        raise ValueError("invalid merge parent evidence")
    verified = commit["verification"]["verified"]
    if not isinstance(verified, bool):
        raise TypeError("合并提交签名状态无效")
    return parents, verified


def merged_findings(owner, repo, pr):
    prefix = f"repos/{owner}/{repo}"
    sha = pr["head"]["sha"]
    # Revalidate native evidence through HTTP/ETag. Cache evidence, never verdicts.
    parents, signature_verified = merge_commit_evidence(prefix, pr["merge_commit_sha"])
    reasons = findings(
        pr, all_rows(f"{prefix}/commits/{sha}/check-runs?filter=all", "check_runs"),
        all_rows(f"{prefix}/commits/{sha}/statuses"))
    if not signature_verified:
        reasons.append("merge_commit_signature_unverified")
    if len(parents) != 2:
        reasons.append("merge_commit_not_no_ff")
    return sorted(reasons)


def merged_row(owner, repo, pr):
    return {"repo": repo, "pr": pr["number"], "url": pr["html_url"],
            "head": pr["head"]["sha"], "merged_at": pr["merged_at"],
            "findings": merged_findings(owner, repo, pr)}


def indirect_merge(owner, repo, pr):
    """Attribute automatic ancestor closure to its independently admitted merge source."""
    prefix = f"repos/{owner}/{repo}"
    merge_sha, old_head = pr["merge_commit_sha"], pr["head"]["sha"]
    parents, signature_verified = merge_commit_evidence(prefix, merge_sha)
    if len(parents) != 2 or not signature_verified:
        return None  # Keep findings tied to the actual merge commit.
    first, second = (p["sha"] for p in parents)
    if old_head == second:
        return None  # A direct source's red/missing evidence is never transferable.
    associated = all_rows(f"{prefix}/commits/{merge_sha}/pulls")
    if any(not isinstance(p, dict) for p in associated):
        raise ValueError("invalid associated PR response")
    direct = [p for p in associated if p.get("merged_at") and p.get("merge_commit_sha") == merge_sha
              and p["head"]["sha"] == second]
    if len(direct) != 1:
        raise ValueError("indirect merge requires one unambiguous associated direct PR")
    direct = direct[0]
    expected_repo = f"{owner}/{repo}"
    if (type(direct["number"]) is not int or direct["number"] <= 0
            or not isinstance(direct.get("merged_at"), str)
            or not isinstance(pr.get("merged_at"), str)
            or direct["number"] == pr["number"] or direct.get("state") != "closed"
            or pr.get("state") != "closed"
            or direct["base"]["repo"]["full_name"] != expected_repo
            or pr["base"]["repo"]["full_name"] != expected_repo
            or not pr["base"]["ref"] or direct["base"]["ref"] != pr["base"]["ref"]
            or timestamp(direct["merged_at"]) > timestamp(pr["merged_at"])):
        raise ValueError("indirect merge target or timestamp mismatch")
    # Both immutable comparisons still use authenticated fresh HTTP/ETag evidence.
    for target, ancestor in ((second, True), (first, False)):
        comparison = api(f"{prefix}/compare/{old_head}...{target}")
        if not isinstance(comparison, dict):
            raise ValueError("invalid indirect merge comparison response")
        ahead, behind = comparison.get("ahead_by"), comparison.get("behind_by")
        merge_base = comparison["merge_base_commit"]["sha"]
        if (comparison["base_commit"]["sha"] != old_head
                or not isinstance(merge_base, str) or not re.fullmatch(r"[0-9a-f]{40}", merge_base)
                or type(ahead) is not int or type(behind) is not int or min(ahead, behind) < 0
                or type(comparison.get("total_commits")) is not int
                or comparison["total_commits"] != ahead):
            raise ValueError("incomplete indirect merge ancestry evidence")
        if ancestor:
            valid = comparison.get("status") == "ahead" and merge_base == old_head and behind == 0 and ahead > 0
        else:
            valid = (comparison.get("status") in ("behind", "diverged")
                     and merge_base != old_head and behind > 0
                     and (comparison["status"] == "behind") == (ahead == 0))
        if not valid:
            raise ValueError("old head is not newly introduced ancestry of this merge")
    # Evaluate the actual source normally, at its own merge time. No recursion,
    # baseline exception or post-merge green substitution.
    direct_row = merged_row(owner, repo, direct)
    if direct_row["findings"]:
        raise ValueError("indirect merge direct source lacks native merge admission")
    return {"direct_pr": direct["number"], "direct_head": second, "merge_sha": merge_sha,
            "direct_merged_at": direct["merged_at"], "indirect_merged_at": pr["merged_at"]}


def audit(owner, repos, cutoff, now, *, include_clean=False):
    # The caller explicitly selects the historical observation window.
    results = []
    for repo in repos:
        prefix = f"repos/{owner}/{repo}"
        merged = []
        rows = []
        for batch in pages(prefix + "/pulls?state=closed&sort=updated&direction=desc"):
            for pr in batch:
                if pr["merged_at"] is None or not cutoff <= timestamp(pr["merged_at"]) <= now:
                    continue
                sha = pr["head"]["sha"]
                if not re.fullmatch(r"[0-9a-f]{40}", sha):
                    raise ValueError("invalid PR head SHA")
                row = merged_row(owner, repo, pr)
                merged.append(pr)
                rows.append(row)
            if batch and timestamp(batch[-1]["updated_at"]) < cutoff:
                break
        for pr, row in zip(merged, rows):
            # Only investigate observed collateral closures, never turn a lone
            # bad merge into an ancestry search for some unrelated green PR.
            siblings = [p for p in merged if p["merge_commit_sha"] == pr["merge_commit_sha"]]
            if row["findings"] and len(siblings) > 1:
                binding = indirect_merge(owner, repo, pr)
                if binding:
                    row["indirect_merge"] = binding | {"historical_findings": list(row["findings"])}
                    row["findings"] = []
            if include_clean or row["findings"] or row.get("indirect_merge"):
                results.append(row)
    return results


def premerge(owner, repo, number):
    prefix = f"repos/{owner}/{repo}"
    pr = api(f"{prefix}/pulls/{number}")
    if pr["number"] != number or pr["state"] != "open" or pr.get("merged_at"):
        raise ValueError("premerge requires an open PR")
    head_sha, base_sha = pr["head"]["sha"], pr["base"]["sha"]
    if any(not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
           for sha in (head_sha, base_sha)):
        raise ValueError("invalid PR base or head SHA")
    checks = all_rows(f"{prefix}/commits/{head_sha}/check-runs?filter=all", "check_runs")
    statuses = all_rows(f"{prefix}/commits/{head_sha}/statuses")
    now = datetime.now(timezone.utc)
    candidate = pr | {"merged_at": now.isoformat()}
    refreshed = api(f"{prefix}/pulls/{number}")
    if refreshed["head"]["sha"] != head_sha or refreshed["base"]["sha"] != base_sha:
        raise ValueError("PR head or base changed while fetching evidence; audit incomplete")
    return {"repo": repo, "pr": number, "url": pr["html_url"], "head": head_sha,
            "merged_at": None, "findings": findings(candidate, checks, statuses)}


def summary_report(result):
    """按拉取请求计数，历史豁免和间接合并均单列，不能作为检查通过的证据。"""
    if not result["complete"]:
        error = "接口配额不足" if result["error"] == "incomplete: rate-floor" else "无法获取审计证据或输入无效"
        return {"schema": 1, "complete": False, "error": error}
    rows = result["findings"]
    failed = result["unregistered"]
    accepted = result["accepted_history"]
    indirect = sum(bool(row.get("indirect_merge")) for row in rows)
    return {"schema": 1, "complete": True, "summary": {
        "total": len(rows), "passed": len(rows) - failed - accepted - indirect,
        "failed": failed, "accepted_history": accepted, "indirect_merge": indirect,
    }}


def public_evidence(data: dict) -> dict:
    """只在输出时隐藏远端名称、链接或基线备注中的凭据，匹配历史记录仍使用原值。"""
    def redact(value):
        if isinstance(value, dict):
            return public_evidence(value)
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, str) and _CREDENTIAL.search(value):
            return "[已隐藏]"
        return value

    return {key: redact(value) for key, value in data.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="onesyue")
    parser.add_argument("--repos", nargs="+", choices=REPOS, default=list(REPOS))
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--format", choices=("json", "text"), default="text")
    parser.add_argument("--json", action="store_true", help="以 JSON 汇总通过、失败、已登记历史问题和间接合并的数量")
    parser.add_argument("--premerge", nargs=2, metavar=("REPO", "PR"),
                        help="also require passing current checks for an open PR")
    args = parser.parse_args()
    if args.premerge and (args.premerge[0] not in REPOS or not args.premerge[1].isdigit()
                          or int(args.premerge[1]) <= 0):
        parser.error("--premerge requires a supported repo and positive PR number")
    if args.hours <= 0 or not re.fullmatch(r"[A-Za-z0-9-]+", args.owner):
        parser.error("positive --hours and valid GitHub --owner required")
    now = datetime.now(timezone.utc)
    try:
        if args.baseline is None:
            frozen_at = datetime.min.replace(tzinfo=timezone.utc)
            accepted = {}
        else:
            frozen_at, accepted = baseline(args.baseline)
        rows = audit(args.owner, args.repos, now - timedelta(hours=args.hours), now, include_clean=args.json)
        # Apply only to merged history, before the open premerge candidate exists.
        for row in rows:
            if args.json and not row["findings"]:
                continue
            entry = accepted.get((row["repo"], row["pr"], row["head"]))
            if (row["merged_at"] and entry and timestamp(row["merged_at"]) <= frozen_at
                    and set(row["findings"]) <= set(entry["findings"])):
                row["accepted_history"] = entry
        if args.premerge:
            rows.append(premerge(args.owner, args.premerge[0], int(args.premerge[1])))
        result = {"schema": 2, "complete": True, "findings": rows,
                  "accepted_history": sum(bool(r.get("accepted_history")) for r in rows),
                  "unregistered": sum(bool(r["findings"]) and not r.get("accepted_history")
                                      for r in rows)}
    except RateFloorError:
        result = {"schema": 2, "complete": False, "error": "incomplete: rate-floor"}
    except (ValueError, OSError, KeyError, TypeError, OverflowError, RecursionError):
        # Never turn inaccessible private repositories or malformed evidence into green.
        result = {"schema": 2, "complete": False,
                  "error": "API/evidence/baseline input unavailable or invalid; audit incomplete"}
    if args.json:
        print(json.dumps(summary_report(result), ensure_ascii=False))
    elif args.format == "json":
        print(json.dumps(public_evidence(result), indent=2))
    elif not result["complete"]:
        print(result["error"])
    else:
        for row in map(public_evidence, result["findings"]):
            if row.get("indirect_merge"):
                binding = row["indirect_merge"]
                print(f'INDIRECT {row["url"]}: actual-source PR{binding["direct_pr"]} '
                      f'head={binding["direct_head"]} merge={binding["merge_sha"]}')
                print(f'  historical old-head findings (not passed): {", ".join(binding["historical_findings"])}')
                continue
            if row.get("accepted_history"):
                print(f'INFO accepted-history {row["url"]}: {", ".join(row["findings"])}')
                print(f'  {row["accepted_history"]["reason"]}')
                continue
            if row["findings"]:
                print(f'UNREGISTERED {row["url"]}: {", ".join(row["findings"])}')
        print(f'{result["unregistered"]} unregistered merge hygiene violation(s)')
    return 2 if not result["complete"] else int(result["unregistered"] > 0)


if __name__ == "__main__":
    sys.exit(main())
