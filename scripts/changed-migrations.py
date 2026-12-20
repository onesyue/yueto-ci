#!/usr/bin/env python3
"""Select YueOps SQL over an explicit, verified ancestor range; emit NUL paths.

The caller supplies a trusted release/validation baseline, never HEAD's parent.
Missing history, a deleted migration or a renamed migration is an error, not an
empty successful lint. Squawk itself remains the workflow's pinned binary.

--json adds advisory findings for the complete verified files. "ok" describes
range verification, while risk is the highest of safe, review and destructive.
Statement lines are one-based. Dynamic SQL requires separate review.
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
SQL_PATH = SQL_PREFIX + "*.sql"
RISKS = ("safe", "review", "destructive")

# PostgreSQL quoted strings/identifiers are opaque. Preserve token boundaries
# across comments (DROP/**/TABLE) and keep semicolons in literals out of the
# statement splitter. Block comments can nest, unlike dollar-quoted strings.
TOKEN = re.compile(
    r"""--[^\n]*|/\*|\s+|[eE]'(?:''|\\.|[^'\\])*'|'(?:''|[^'])*'|"(?:[^"]|"")*"|"""
    r"""\$(?:[^\W\d]\w*)?\$|\w[\w$]*|.""", re.DOTALL,
)
COMMENT = re.compile(r"/\*|\*/")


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


def classify(repo: Path, base: str, paths: dict[str, str], by_path: dict[str, list[dict]]) -> list[dict]:
    if not paths:
        return []
    # Include unchanged siblings in the trusted baseline, never untracked SQL.
    tree = git(repo, "ls-tree", "-rz", "--name-only", base, "--", SQL_PREFIX, offline=True)
    previous = [version(path) for path in tree.decode().split("\0") if path.endswith(".sql")]
    latest = {}
    for key in previous:
        if key:
            latest[key[:2]] = max(latest.get(key[:2], -1), key[2])
    versions = {path: version(path) for path in paths}
    counts = Counter(previous)
    counts.update(versions[path] for path, reason in paths.items() if reason == "added")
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


def git(repo: Path, *args: str, offline=False) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          env=dict(os.environ, GIT_ALLOW_PROTOCOL="") if offline else None,
                          capture_output=True).stdout


def migration_error(message: str, name: str, status: str = "") -> ValueError:
    # Keep ordinary relative SQL paths useful in the human-readable log.
    if re.fullmatch(r"[\w./-]+\.sql", name) and status in ("", "D", "T"):
        return ValueError(f"{message}: {status + ' ' if status else ''}{name}")
    return ValueError(message)


def changed(repo: Path, base: str, *, offline=False,
            by_path: dict[str, list[dict]] | None = None) -> dict[str, str]:
    def read(*args):
        return git(repo, *args, offline=offline)

    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("migration_base must be an explicit full 40-hex commit")
    if read("cat-file", "-t", base).strip() != b"commit":
        raise ValueError("migration_base must identify an existing commit")
    head = read("rev-parse", "--verify", "HEAD").decode().removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("invalid migration HEAD")
    read("merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = read("diff", "--name-status", "-z", "--no-renames", base, head, "--", SQL_PATH)
    if not raw:
        # Only a successful diff of a verified range can establish an empty plan.
        return {}
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2 or not all(fields):
        raise ValueError("malformed migration diff")
    result = {}
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise migration_error("migration deletion/type change requires review", name, status)
        if (not name.startswith(SQL_PREFIX) or not name.endswith(".sql") or "\\" in name
                or any(part in ("", ".", "..") for part in name.split("/")) or name in result):
            raise ValueError("unexpected migration path")
        path = repo / name
        if path.resolve() != repo.resolve() / name or not path.is_file():
            raise migration_error("migration is missing or not a regular file", name)
        content = path.read_bytes()
        if read("show", f"{head}:{name}") != content:
            raise migration_error("migration bytes differ from the checked-out commit", name)
        if by_path is not None:
            by_path[name] = sql_findings(content)
        result[name] = "added" if status == "A" else "modified"
    return dict(sorted(result.items()))


def refuse(message: str, *, as_json: bool) -> None:
    # stdout is reserved for verified plans, even in JSON mode.
    if as_json:
        reason = message.partition(": ")[0]
        print(json.dumps({"ok": False, "checked": 0, "errors": [reason]}), file=sys.stderr)
    else:
        print(f"::error::cannot establish SQL migration coverage: {message}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in sys.argv[1:])
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true",
                        help="show an offline JSON plan with SQL and ordering risks, or a JSON error on stderr")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        refuse("invalid command arguments", as_json=True)
        return 2
    try:
        by_path = {} if args.json else None
        paths = changed(args.repo, args.base, offline=args.json, by_path=by_path)
        if by_path is not None:
            migrations = classify(args.repo, args.base, paths, by_path)
            risk = max((item["risk"] for item in migrations), key=RISKS.index, default="safe")
            print(json.dumps({"ok": True, "checked": len(paths), "errors": [],
                              "dry_run": True, "base": args.base, "count": len(paths),
                              "risk": risk, "migrations": migrations}, sort_keys=True))
            return 0
    except (OSError, subprocess.SubprocessError, RuntimeError):
        refuse("cannot verify migration range or checkout", as_json=args.json)
        return 1
    except UnicodeError:
        refuse("invalid migration diff encoding", as_json=args.json)
        return 1
    except ValueError as exc:
        refuse(str(exc), as_json=args.json)
        return 1
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
