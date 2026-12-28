#!/usr/bin/env python3
"""Select YueOps SQL over an explicit, verified ancestor range; emit NUL paths.

The caller supplies a trusted release/validation baseline, never HEAD's parent.
Missing history, a deleted migration or a renamed migration is an error, not an
empty successful lint. Squawk itself remains the workflow's pinned binary.

--json adds advisory findings for the complete verified files. "ok" describes
range verification. risk is pass or warn for ordering diagnostics, or block
when history, filenames, or duplicate versions cannot be trusted. sql_risk is
the highest of safe, review, and destructive. Statement lines are one-based.
Dynamic SQL requires separate review.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

SQL_PREFIX = "telegram-bot/yue/migrations/"
POST_DEPLOY_PREFIX = SQL_PREFIX + "post-deploy/"
LEGACY_BASELINE_SQL = frozenset({SQL_PREFIX + "add_sticker_tables.sql"})
# Include case variants in the diff so that .SQL cannot silently bypass validation.
SQL_PATH = SQL_PREFIX + "*.[sS][qQ][lL]"
SQL_NAME = re.compile(r"([0-9]+)_[^\W_][\w-]*\.sql")
RISKS = ("safe", "review", "destructive")
HINTS = {
    "arguments": "指定 --repo 和 --base，使用完整的 40 位基线提交哈希。",
    "range": "核对 --base，确认本地有完整历史且基线是 HEAD 的祖先。",
    "diff": "检查本地 Git 对象和迁移路径编码，重新生成完整的迁移差异。",
    "destructive_change": "恢复已发布的迁移文件，用新版本迁移代替删除、重命名或类型变更。",
    "checkout": "在干净的检出目录中重试，确认迁移文件为普通文件且内容与 HEAD 一致。",
    "invalid_filename": "迁移应直接放在 migrations 目录，使用数字版本号、下划线和名称，例如 224_add_index.sql。",
    "duplicate_version": "检查基线和本批次的版本号，为新增迁移选择未使用的更高版本，前导零不区分版本。",
    "non_monotonic_version": "确认迁移执行顺序，将未发布的迁移编号调整到基线最大版本之后。",
    "modified_migration": "核对已部署环境的迁移记录，优先保留原文件并新增修正迁移。",
}
_SQL_PARSE_ERRORS = {
    "unterminated SQL comment",
    "unterminated SQL dollar quote",
    "unterminated SQL quote",
    "unclosed SQL parentheses",
    "invalid SQL encoding",
}

# PostgreSQL quoted strings/identifiers are opaque. Preserve token boundaries
# across comments (DROP/**/TABLE) and keep semicolons in literals out of the
# statement splitter. Block comments can nest, unlike dollar-quoted strings.
TOKEN = re.compile(
    r"""--[^\n]*|/\*|\s+|[eE]'(?:''|\\.|[^'\\])*'|'(?:''|[^'])*'|"(?:[^"]|"")*"|"""
    r"""\$(?:[^\W\d]\w*)?\$|\w[\w$]*|.""", re.DOTALL,
)
COMMENT = re.compile(r"/\*|\*/")


def git(repo: Path, *args: str, offline=False) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          env=dict(os.environ, GIT_ALLOW_PROTOCOL="") if offline else None,
                          capture_output=True).stdout


class MigrationError(ValueError):
    """Only the fixed reason and code are safe for the JSON error channel."""

    def __init__(self, code: str, reason: str, name: str = "", status: str = ""):
        self.code = code
        self.reason = reason
        if re.fullmatch(r"[\w./-]+\.sql", name) and status in ("", "D", "T"):
            reason += f": {status + ' ' if status else ''}{name}"
        super().__init__(reason)


def canonical_version(name: str) -> int:
    match = SQL_NAME.fullmatch(name.removeprefix(SQL_PREFIX))
    if not match:
        raise MigrationError("invalid_filename", "unexpected migration path or filename")
    return int(match[1])


def version(path: str) -> tuple[str, str, int] | None:
    """Compare sequence numbers and calendar timestamps separately per directory."""
    parent, _, name = path.rpartition("/")
    match = re.match(r"([0-9]{8}_[0-9]{6}|[0-9]+)(?=[_.-])", name)
    if not match:
        return None
    prefix = match[1].replace("_", "")
    if len(prefix) in (8, 12, 14):
        stamp = prefix.ljust(14, "0")
        try:
            datetime.fromisoformat(f"{stamp[:8]}T{stamp[8:]}")
        except ValueError:
            return None
        return parent, "timestamp", int(stamp)
    return parent, "sequence", int(prefix)


def statements(sql: str) -> Iterator[tuple[int, str]]:
    """Yield normalized top-level words, including writable CTE bodies."""
    pos, line, start = 0, 1, 1
    words: list[str] = []
    parents: list[tuple[int, list[str]]] = []
    while pos < len(sql):
        match = TOKEN.match(sql, pos)
        assert match is not None
        token, end = match.group(), match.end()
        if token == "/*":
            depth = 1
            for marker in COMMENT.finditer(sql, end):
                depth += 1 if marker.group() == "/*" else -1
                if not depth:
                    end = marker.end()
                    break
            else:
                raise ValueError("unterminated SQL comment")
        elif not (token.isspace() or token.startswith("--")):
            if not words:
                start = line
            if token.startswith("$") and len(token) > 1:
                close = sql.find(token, end)
                if close < 0:
                    raise ValueError("unterminated SQL dollar quote")
                end = close + len(token)
                token = "?"
            elif token in ("'", '"'):
                raise ValueError("unterminated SQL quote")
            elif token.endswith(("'", '"')):
                token = "?"

            if token == "(":
                # A WHERE inside a subquery does not bound the outer write.
                words.append("()")
                parents.append((start, words))
                words = []
            elif token == ")" and parents:
                if words and words[0] in ("WITH", "UPDATE", "DELETE"):
                    yield start, " ".join(words)
                elif words in (["TRUE"], ["1", "=", "1"]):
                    # Preserve simple tautologies in WHERE (TRUE), etc.
                    parents[-1][1][-1] = "TRUE"
                start, words = parents.pop()
            elif token == ";" and not parents:
                if words:
                    yield start, " ".join(words)
                    words = []
            else:
                words.append(token.upper())
        line += sql.count("\n", pos, end)
        pos = end
    if parents:
        raise ValueError("unclosed SQL parentheses")
    if words:
        yield start, " ".join(words)


def statement_risk(statement: str) -> tuple[str, str] | None:
    if statement.startswith("DROP "):
        kind = statement.split(" ", 2)[1]
        if kind not in ("TABLE", "DATABASE", "SCHEMA", "INDEX", "VIEW", "TYPE", "FUNCTION"):
            kind = "OBJECT"
        return "destructive", f"drop_{kind.lower()}"
    if statement.startswith("TRUNCATE "):
        return "destructive", "truncate"
    if statement.startswith("ALTER TABLE "):
        # COLUMN is optional. ALTER COLUMN ... DROP DEFAULT / NOT NULL
        # changes metadata and does not drop the column.
        if re.search(r" DROP (?!DEFAULT\b|NOT NULL\b|IDENTITY\b|EXPRESSION\b|CONSTRAINT\b)", statement):
            return "destructive", "drop_column"
        if " DROP CONSTRAINT " in statement:
            return "destructive", "drop_constraint"
        if " RENAME " in statement or re.search(r" ALTER .*? TYPE ", statement):
            return "review", "alter_table"
    if statement.startswith(("DO ", "CALL ", "EXECUTE ")):
        return "review", "procedural_sql"
    # After collapsing parentheses a WITH clause ends in the last CTE body.
    if statement.startswith("WITH "):
        statement = re.sub(r"^WITH .*?\(\) (?=(?:DELETE|UPDATE|SELECT|INSERT|MERGE) )", "", statement)
    if statement.startswith("MERGE INTO ") and re.search(r" THEN (DELETE|UPDATE)\b", statement):
        return "review", "merge_write"
    if statement.startswith("DELETE FROM ") or (statement.startswith("UPDATE ") and " SET " in statement):
        action = statement.split(" ", 1)[0].lower()
        _, where, condition = statement.partition(" WHERE ")
        if not where:
            return "destructive", f"{action}_without_where"
        if condition.partition(" RETURNING ")[0] in ("TRUE", "1 = 1"):
            return "destructive", f"{action}_where_true"
        if action == "delete":
            return "review", "delete_with_where"
    return None


def sql_findings(content: bytes) -> list[dict]:
    try:
        sql = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError as error:
        raise ValueError("invalid SQL encoding") from error
    findings = []
    for line, statement in statements(sql):
        result = statement_risk(statement)
        if result:
            risk, code = result
            findings.append({"risk": risk, "code": code, "line": line})
    return findings


def parsed_sql(content: bytes) -> list[dict]:
    try:
        return sql_findings(content)
    except ValueError as exc:
        message = str(exc)
        if message not in _SQL_PARSE_ERRORS:
            message = "invalid SQL migration"
        raise MigrationError("diff", message) from exc


def _is_exempt_historical_baseline_sql(path: str) -> bool:
    if path in LEGACY_BASELINE_SQL:
        return True
    if path.startswith(POST_DEPLOY_PREFIX):
        return bool(SQL_NAME.fullmatch(path.removeprefix(POST_DEPLOY_PREFIX)))
    return False


def baseline_sql(repo: Path, base: str, *, offline=False) -> list[str]:
    raw = git(repo, "ls-tree", "-r", "-z", "--name-only", base, "--", SQL_PREFIX, offline=offline)
    if raw and not raw.endswith(b"\0"):
        raise MigrationError("diff", "malformed migration baseline")
    paths = raw.decode().split("\0") if raw else []
    return [
        path
        for path in paths
        if path.lower().endswith(".sql") and not _is_exempt_historical_baseline_sql(path)
    ]


def migration_risks(repo: Path, base: str, paths: dict[str, str], *, offline=False) -> list[dict]:
    # Git sorts by path, not version. Compare additions to the committed baseline
    # of the same directory and kind, never to a modified file or another path
    # in this diff. Timestamp migrations do not move the sequence floor.
    used = set()
    ceilings: dict[tuple[str, str], int] = {}
    if paths:
        for path in baseline_sql(repo, base, offline=offline):
            canonical_version(path)
            key = version(path)
            if not key:
                continue
            used.add(key)
            ceilings[key[:2]] = max(ceilings.get(key[:2], -1), key[2])
    diagnostics = []
    for path, reason in paths.items():
        number = canonical_version(path)
        if reason == "modified":
            diagnostics.append({"code": "modified_migration", "path": path, "version": number,
                                "hint": HINTS["modified_migration"]})
            continue
        key = version(path)
        if not key:
            continue
        if key in used:
            raise MigrationError("duplicate_version", "duplicate migration version", path)
        used.add(key)
        base_max = ceilings.get(key[:2], -1)
        if key[2] < base_max:
            diagnostics.append({"code": "non_monotonic_version", "path": path, "version": number,
                                "base_max": base_max, "hint": HINTS["non_monotonic_version"]})
    return diagnostics


def classify(repo: Path, base: str, paths: dict[str, str], by_path: dict[str, list[dict]],
             *, offline=False) -> list[dict]:
    if not paths:
        return []
    previous = [version(path) for path in baseline_sql(repo, base, offline=offline)]
    latest: dict[tuple[str, str], int] = {}
    for key in previous:
        if key:
            latest[key[:2]] = max(latest.get(key[:2], -1), key[2])
    versions = {path: version(path) for path in paths}
    counts = Counter(key for key in previous if key)
    counts.update(versions[path] for path, reason in paths.items() if reason == "added" and versions[path])
    migrations = []
    for path, reason in paths.items():
        findings = []
        key = versions[path]
        if not key:
            findings.append({"risk": "review", "code": "invalid_version"})
        elif counts[key] > 1:
            findings.append({"risk": "review", "code": "duplicate_version"})
        elif reason == "added" and key[2] < latest.get(key[:2], -1):
            findings.append({"risk": "review", "code": "out_of_order"})
        findings.extend(by_path[path])
        risk = max((item["risk"] for item in findings), key=RISKS.index, default="safe")
        migrations.append({"path": path, "reason": reason, "risk": risk, "findings": findings})
    return migrations


def changed(repo: Path, base: str, *, offline=False,
            by_path: dict[str, list[dict]] | None = None) -> dict[str, str]:
    def read(*args):
        return git(repo, *args, offline=offline)

    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise MigrationError("range", "migration_base must be an explicit full 40-hex commit")
    if read("cat-file", "-t", base).strip() != b"commit":
        raise MigrationError("range", "migration_base must identify an existing commit")
    head = read("rev-parse", "--verify", "HEAD").decode().removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise MigrationError("range", "invalid migration HEAD")
    read("merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = read("diff", "--name-status", "-z", "--no-renames", base, head, "--", SQL_PATH)
    if not raw:
        # Only a successful diff of a verified range can establish an empty plan.
        return {}
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2 or not all(fields):
        raise MigrationError("diff", "malformed migration diff")
    result = {}
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise MigrationError("destructive_change", "migration deletion/type change requires review", name, status)
        if (not name.startswith(SQL_PREFIX) or "\\" in name
                or any(part in ("", ".", "..") for part in name.split("/")) or name in result):
            raise MigrationError("diff", "unexpected migration path")
        canonical_version(name)
        path = repo / name
        if path.resolve() != repo.resolve() / name or not path.is_file():
            raise MigrationError("checkout", "migration is missing or not a regular file", name)
        content = path.read_bytes()
        if read("show", f"{head}:{name}") != content:
            raise MigrationError("checkout", "migration bytes differ from the checked-out commit", name)
        if by_path is not None:
            by_path[name] = parsed_sql(content)
        result[name] = "added" if status == "A" else "modified"
    return dict(sorted(result.items()))


def refuse(error: MigrationError, *, as_json: bool) -> None:
    # stdout is reserved for verified plans, even in JSON mode.
    if as_json:
        print(json.dumps({"ok": False, "checked": 0, "errors": [error.reason], "risk": "block",
                          "diagnostics": [{"code": error.code, "hint": HINTS[error.code]}]},
                         sort_keys=True), file=sys.stderr)
    else:
        print(f"::error::cannot establish SQL migration coverage: {error}｜{HINTS[error.code]}", file=sys.stderr)


def main() -> int:
    as_json = "--json" in sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__, add_help=not as_json,
                                     exit_on_error=not as_json, allow_abbrev=False)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true",
                        help="输出离线检查清单、风险等级和修复建议，阻断时将 JSON 写入标准错误")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        refuse(MigrationError("arguments", "invalid command arguments"), as_json=True)
        return 2
    try:
        by_path: dict[str, list[dict]] | None = {} if args.json else None
        paths = changed(args.repo, args.base, offline=args.json, by_path=by_path)
        diagnostics = migration_risks(args.repo, args.base, paths, offline=args.json)
        if args.json:
            assert by_path is not None
            migrations = classify(args.repo, args.base, paths, by_path, offline=True)
            sql_risk = max((item["risk"] for item in migrations), key=RISKS.index, default="safe")
            print(json.dumps({"ok": True, "checked": len(paths), "errors": [],
                              "risk": "warn" if diagnostics else "pass", "sql_risk": sql_risk,
                              "diagnostics": diagnostics, "dry_run": True, "base": args.base,
                              "count": len(paths), "migrations": migrations}, sort_keys=True))
            return 0
    except (OSError, RuntimeError):
        refuse(MigrationError("checkout", "cannot verify migration checkout"), as_json=args.json)
        return 1
    except subprocess.SubprocessError:
        refuse(MigrationError("range", "cannot verify migration range or checkout"), as_json=args.json)
        return 1
    except UnicodeError:
        refuse(MigrationError("diff", "invalid migration diff encoding"), as_json=args.json)
        return 1
    except MigrationError as exc:
        refuse(exc, as_json=args.json)
        return 1
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for item in diagnostics:
        print(f"  {item['path']}｜{item['hint']}", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
