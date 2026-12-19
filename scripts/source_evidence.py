"""Read owner-authorized evidence from an exact Git object, without executing it.

This is an authenticity/input binding primitive, NOT test admission. Callers must
still verify complete role receipts, outcomes and immutable native obligations.
The trust anchor belongs to the public validator, never the candidate checkout.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
import sys

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GIT_OBJECT_TIMEOUT_SECONDS, GPGV_TIMEOUT_SECONDS

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "ci/evidence/pytest-skip-baseline.json"
INPUTS = "ci/evidence/shared-inputs.json"
EVIDENCE_PATHS = frozenset((BASELINE, INPUTS))
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class Rejected(ValueError):
    """Missing, unauthenticated or mismatched candidate evidence."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def evidence_decoder():
    """Use the same unambiguous JSON rules for records and cosign streams."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    def invalid_number(_):
        raise Rejected("JSON 数值无效")

    return json.JSONDecoder(object_pairs_hook=unique, parse_constant=invalid_number)


def decode_json(data):
    try:
        text = data.decode("utf-8") if isinstance(data, bytes) else data
        return evidence_decoder().decode(text)
    except (ValueError, TypeError, RecursionError):
        raise Rejected("invalid evidence JSON") from None


def _json(data):
    record = decode_json(data)
    require(isinstance(record, dict), "invalid evidence JSON")
    return record


def _directory(value):
    require(isinstance(value, (str, Path)), "证据目录无效")
    path = str(value)
    require(path.strip() and "\0" not in path, "证据目录无效")
    return Path(path)


def _environment(home):
    # Do not inherit GIT_CONFIG, replace objects, GPG, loader or shell hooks.
    return {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(repo, *args, input_data=None):
    repo = _directory(repo)
    executable = shutil.which("git", path=os.defpath)
    if executable is None:
        raise Rejected("git unavailable")
    with tempfile.TemporaryDirectory(prefix="source-git-") as home:
        result = subprocess.run([executable, "--no-replace-objects", "-C", str(repo),
                                 *args], env=_environment(home), input=input_data, capture_output=True,
                                timeout=GIT_OBJECT_TIMEOUT_SECONDS, check=False)
    require(result.returncode == 0, "Git object unavailable")
    return result.stdout


def _signature(commit):
    header, separator, body = commit.partition(b"\n\n")
    require(bool(separator), "invalid commit")
    unsigned, signature = [], []
    active = False
    count = 0
    for line in header.split(b"\n"):
        if line.startswith(b"gpgsig "):
            count += 1
            active = True
            signature.append(line[len(b"gpgsig "):])
        elif active and line.startswith(b" "):
            signature.append(line[1:])
        else:
            active = False
            unsigned.append(line)
    require(count == 1 and signature and signature[0] == b"-----BEGIN PGP SIGNATURE-----",
            "exactly one OpenPGP signature required")
    return b"\n".join(signature) + b"\n", b"\n".join(unsigned) + b"\n\n" + body


def _verify(commit, policy_dir):
    try:
        policy = _json((policy_dir / "yueops-owner-signers.json").read_bytes())
        keyring = (policy_dir / "yueops-owner.gpg").read_bytes()
    except OSError:
        raise Rejected("invalid trusted keyring") from None
    require(type(policy.get("schema")) is int and policy["schema"] == 1
            and keyring and digest(keyring) == policy.get("keyring_sha256"),
            "invalid trusted keyring")
    signature, payload = _signature(commit)
    # Resolve from the validator's environment, not candidate configuration.
    executable = shutil.which("gpgv")
    if executable is None:
        raise Rejected("gpgv unavailable")
    with tempfile.TemporaryDirectory(prefix="source-signature-") as temporary:
        home = Path(temporary)
        (home / "keyring.gpg").write_bytes(keyring)
        (home / "signature.asc").write_bytes(signature)
        (home / "commit").write_bytes(payload)
        result = subprocess.run([executable, "--homedir", str(home), "--keyring",
                                 str(home / "keyring.gpg"), "--status-fd", "1",
                                 str(home / "signature.asc"), str(home / "commit")],
                                env=_environment(home), capture_output=True,
                                timeout=GPGV_TIMEOUT_SECONDS, check=False)
    valid = [line.split() for line in result.stdout.decode("utf-8", "replace").splitlines()
             if line.startswith("[GNUPG:] VALIDSIG ")]
    require(result.returncode == 0 and len(valid) == 1 and len(valid[0]) == 12
            and valid[0][2] == policy.get("signer")
            and valid[0][-1] == policy.get("primary"), "unauthorized source signature")


def tree_inputs(repo, revision):
    require(isinstance(revision, str) and HEX40.fullmatch(revision), "exact source SHA required")
    commit = _object(repo, "commit", revision)
    tree_lines = [line for line in commit.split(b"\n\n", 1)[0].splitlines()
                  if line.startswith(b"tree ")]
    require(len(tree_lines) == 1, "invalid commit tree")
    root_tree = tree_lines[0][5:].decode("ascii")
    # ls-tree supplies batching hints only. Every returned raw tree is hashed,
    # and traversal below follows only links from the authenticated root tree.
    tree_ids = {root_tree}
    for row in _git(repo, "ls-tree", "-rzt", "--full-tree", revision).split(b"\0"):
        if row:
            metadata = row.split(b"\t", 1)[0].split()
            if len(metadata) == 3 and metadata[1] == b"tree":
                tree_ids.add(metadata[2].decode("ascii"))
    trees = _objects(repo, "tree", sorted(tree_ids))
    result = {}

    def visit(oid, prefix, depth):
        require(depth < 100, "source tree nesting limit")
        require(oid in trees, "missing linked tree object")
        raw = trees[oid]
        offset = 0
        names = set()
        while offset < len(raw):
            end = raw.find(b"\0", offset)
            require(end >= offset and len(raw) >= end + 21, "invalid tree entry")
            metadata = raw[offset:end]
            mode, separator, name_bytes = metadata.partition(b" ")
            name = name_bytes.decode("utf-8")
            require(separator and name and name not in (".", "..") and "/" not in name
                    and name not in names, "invalid tree path")
            names.add(name)
            child = raw[end + 1:end + 21].hex()
            offset = end + 21
            path = prefix + name
            if mode == b"40000":
                visit(child, path + "/", depth + 1)
            else:
                require(mode in (b"100644", b"100755", b"120000", b"160000"),
                        "invalid tree mode")
                result[path] = {"mode": mode.decode(),
                                "kind": "commit" if mode == b"160000" else "blob",
                                "git_blob": child}

    visit(root_tree, "", 0)
    return result


def _object(repo, kind, oid):
    require(HEX40.fullmatch(oid), "invalid object identity")
    raw = _git(repo, "cat-file", kind, oid)
    header = kind.encode() + b" " + str(len(raw)).encode() + b"\0"
    require(hashlib.sha1(header + raw).hexdigest() == oid, "Git object identity mismatch")
    return raw


def _objects(repo, kind, ids):
    require(all(HEX40.fullmatch(oid) for oid in ids), "invalid batch object identity")
    stream = _git(repo, "cat-file", "--batch", input_data=("\n".join(ids) + "\n").encode())
    offset, result = 0, {}
    for expected in ids:
        end = stream.find(b"\n", offset)
        require(end >= offset, "missing batch object")
        header = stream[offset:end].split()
        require(len(header) == 3 and header[0].decode() == expected
                and header[1].decode() == kind and header[2].isdigit(), "wrong batch object")
        size = int(header[2])
        raw = stream[end + 1:end + 1 + size]
        offset = end + 2 + size
        require(len(raw) == size and stream[offset - 1:offset] == b"\n", "truncated batch object")
        identity = hashlib.sha1(kind.encode() + b" " + str(size).encode() + b"\0" + raw).hexdigest()
        require(identity == expected, "Git object identity mismatch")
        result[expected] = raw
    require(offset == len(stream), "unexpected batch objects")
    return result


def load(repo, revision):
    """Return bound records; never read policy or evidence from the worktree."""
    return _load(repo, revision, ROOT / "policy")


def verify_commit(commit, policy_dir=None):
    """Require one OpenPGP signature by policy/yueops-owner-signers.json.

    ``commit`` is the raw commit object. The keyring is the validator's,
    never a file from the candidate tree.
    """
    _verify(commit, _directory(policy_dir) if policy_dir is not None else ROOT / "policy")

def optional(repo, revision):
    """Legacy trees remain on historical policy; partial enrollment is an error."""
    tree = tree_inputs(repo, revision)
    if not EVIDENCE_PATHS.intersection(tree):
        return None
    return load(repo, revision)


def _commit_tree(commit):
    header = commit.split(b"\n\n", 1)[0]
    trees = [line[5:].decode("ascii") for line in header.split(b"\n")
             if line.startswith(b"tree ")]
    require(len(trees) == 1 and HEX40.fullmatch(trees[0]), "invalid commit tree")
    return trees[0]


def _commit_parents(commit):
    header = commit.split(b"\n\n", 1)[0]
    parents = []
    for line in header.split(b"\n"):
        if line.startswith(b"parent "):
            sha = line[7:].decode("ascii")
            require(HEX40.fullmatch(sha), "invalid parent")
            parents.append(sha)
    return parents


def verify_signed_commit(repo, revision):
    """Require one owner signature on this exact revision. Branch membership is not an input."""
    require(isinstance(revision, str) and HEX40.fullmatch(revision), "exact source SHA required")
    _verify(_object(repo, "commit", revision), ROOT / "policy")


def verify_signed_tree(repo, revision, policy_dir=None):
    """Admit a revision whose tree bytes are owner-signed.

    A direct owner signature on the revision is sufficient. A merge
    wrapper (including a GitHub merge) is admitted only when a parent
    with an identical tree carries the owner signature. A different
    tree still requires a direct signature. This authenticates contract
    fixture bytes; it does not admit a product tip for ship.
    """
    require(isinstance(revision, str) and HEX40.fullmatch(revision), "exact source SHA required")
    policy = _directory(policy_dir) if policy_dir is not None else ROOT / "policy"
    commit = _object(repo, "commit", revision)
    try:
        _verify(commit, policy)
        return
    except Rejected as error:
        if str(error) == "gpgv unavailable":
            raise
    tree = _commit_tree(commit)
    for parent in _commit_parents(commit):
        parent_commit = _object(repo, "commit", parent)
        if _commit_tree(parent_commit) != tree:
            continue
        _verify(parent_commit, policy)
        return
    raise Rejected("unauthorized source signature")


def validate_baseline(bound, module_blobs):
    require(isinstance(bound, dict) and isinstance(bound.get("baseline"), dict)
            and isinstance(module_blobs, dict), "invalid source skip baseline")
    baseline = bound["baseline"]
    require(set(baseline) == {"schema", "status", "inputs_sha256", "context", "cases",
                              "collection_skips"}, "unexpected source baseline fields")
    require(type(baseline["schema"]) is int and baseline["schema"] == 1
            and baseline["status"] == "HISTORICAL_SKIPS_NOT_PASSES"
            and isinstance(baseline["inputs_sha256"], str) and HEX64.fullmatch(baseline["inputs_sha256"])
            and baseline["inputs_sha256"] == bound.get("inputs_sha256", baseline["inputs_sha256"])
            and isinstance(baseline["cases"], dict) and isinstance(baseline["collection_skips"], dict),
            "invalid source skip baseline")
    context = baseline["context"]
    require(isinstance(context, dict) and set(context) == {"platform", "uid"}
            and context["platform"] == "linux" and type(context["uid"]) is int
            and context["uid"] >= 0, "invalid skip platform")
    for nodeid, records in baseline["cases"].items():
        require(isinstance(nodeid, str) and "::" in nodeid
                and all(part.strip() for part in nodeid.split("::", 1)), "invalid skip case")
        variants = records if isinstance(records, list) else [records]
        require(variants and len({canonical(item) for item in variants}) == len(variants),
                "empty or duplicate skip variants")
        for case in variants:
            require(isinstance(case, dict), "invalid skip case")
            fields = {"outcome", "reason", "when", "module_blob", "disposition"}
            native = case.get("disposition") == "SAME_RUN_NATIVE_REQUIRED"
            require(set(case) == fields | ({"native_target"} if native else set())
                    and case["outcome"] in ("skipped", "xfail")
                    and isinstance(case["reason"], str) and case["reason"].strip()
                    and case["when"] in ("setup", "call", "teardown")
                    and case["disposition"] in ("HISTORICAL_UNEXECUTED", "OWNER_CANCELED",
                                                 "SAME_RUN_NATIVE_REQUIRED")
                    and case["module_blob"] == module_blobs.get(nodeid.split("::", 1)[0])
                    and isinstance(case["module_blob"], str)
                    and HEX40.fullmatch(case["module_blob"]), "invalid or stale skip case")
            if native:
                require(case["native_target"] == nodeid.split("::", 1)[0], "native target differs")
    for module, case in baseline["collection_skips"].items():
        require(isinstance(module, str) and module.strip()
                and isinstance(case, dict) and set(case) == {"reason", "module_blob"}
                and isinstance(case["reason"], str) and case["reason"].strip()
                and case["module_blob"] == module_blobs.get(module)
                and isinstance(case["module_blob"], str)
                and HEX40.fullmatch(case["module_blob"]), "invalid collection skip")
    return baseline


def admit_skips(bound, module_blobs, result, native, mandatory_modules, mandatory_nodes=()):
    """Check observed facts; this does not replace the caller's native/role join."""
    baseline = validate_baseline(bound, module_blobs)
    evidence = bound.get("evidence")
    record = evidence.get(BASELINE) if isinstance(evidence, dict) else None
    if (not isinstance(record, dict) or not isinstance(record.get("sha256"), str)
            or not HEX64.fullmatch(record["sha256"]) or not isinstance(bound.get("source_revision"), str)
            or not HEX40.fullmatch(bound["source_revision"])):
        raise Rejected("来源证据绑定无效")
    require(isinstance(result, dict) and isinstance(result.get("reference"), dict)
            and result["reference"].get("assignment_id") == "reference"
            and isinstance(result.get("shards"), list), "测试分片证据无效")
    counts = {"HISTORICAL_UNEXECUTED": 0, "OWNER_CANCELED": 0, "SAME_RUN_NATIVE_REQUIRED": 0}
    collection = {}
    assignments = set()
    for session in [result["reference"], *result["shards"]]:
        require(isinstance(session, dict) and isinstance(session.get("assignment_id"), str)
                and session["assignment_id"].strip()
                and isinstance(session.get("nonpassing_outcomes"), list)
                and isinstance(session.get("collection_skips"), dict), "测试会话证据无效")
        require(session["assignment_id"] not in assignments, "测试分片标识重复")
        assignments.add(session["assignment_id"])
        require(session.get("execution_context") == baseline["context"]
                and type(session["execution_context"]["uid"]) is int, "skip platform differs")
        require(isinstance(session.get("junit_sha256"), str)
                and HEX64.fullmatch(session["junit_sha256"]), "missing JUnit evidence")
        for row in session["nonpassing_outcomes"]:
            require(isinstance(row, dict) and isinstance(row.get("nodeid"), str)
                    and row["nodeid"].strip(), "invalid skip case")
            nodeid = row["nodeid"]
            records = baseline["cases"].get(nodeid, [])
            variants = records if isinstance(records, list) else [records]
            matching = [case for case in variants if all(row.get(key) == case[key]
                        for key in ("outcome", "reason", "when"))]
            require(len(matching) == 1, "unregistered or ambiguous skip/xfail")
            case = matching[0]
            module = nodeid.split("::", 1)[0]
            if module in mandatory_modules or nodeid in mandatory_nodes:
                require(case["disposition"] == "SAME_RUN_NATIVE_REQUIRED",
                        "cannot waive native obligation")
            if case["disposition"] == "SAME_RUN_NATIVE_REQUIRED":
                obligations = native.get("obligations") if isinstance(native, dict) else None
                target = obligations.get(case["native_target"]) if isinstance(obligations, dict) else None
                require(isinstance(target, dict) and isinstance(target.get("passed"), list)
                        and nodeid in target["passed"], "missing same-run native evidence")
            counts[case["disposition"]] += 1
        for module, reason in session["collection_skips"].items():
            require(isinstance(module, str) and module.strip(), "invalid collection skip")
            require(module not in mandatory_modules
                    and not any(nodeid.startswith(module + "::") for nodeid in mandatory_nodes),
                    "cannot collection-skip native module")
            require(baseline["collection_skips"].get(module) == {
                "reason": reason, "module_blob": module_blobs.get(module)}, "unregistered collection skip")
            if session["assignment_id"] != "reference":
                require(module not in collection, "duplicate collection skip")
                collection[module] = reason
    require(collection == result["reference"]["collection_skips"], "collection evidence differs")
    return {"status": "NO_NEW_SKIPS", "baseline_sha256": record["sha256"],
            "baseline_source_revision": bound["source_revision"], "skips_are_passes": False,
            "disposition_counts": counts, "host_native_acceptance": "INDEPENDENT"}


def _load(repo, revision, policy_dir):
    # Explicit private injection exists only for isolated signing-fixture tests.
    require(isinstance(revision, str) and HEX40.fullmatch(revision), "exact source SHA required")
    commit = _object(repo, "commit", revision)
    _verify(commit, policy_dir)
    tree = tree_inputs(repo, revision)
    records, bindings = {}, {}
    for path in sorted(EVIDENCE_PATHS):
        entry = tree.get(path, {})
        require(entry.get("kind") == "blob" and entry.get("mode") == "100644",
                "missing or nonregular evidence: " + path)
        data = _object(repo, "blob", entry["git_blob"])
        records[path] = _json(data)
        bindings[path] = entry | {"sha256": digest(data)}
    actual = {path: entry for path, entry in tree.items() if path not in EVIDENCE_PATHS}
    require(actual, "empty source inputs")
    manifest = records[INPUTS]
    require(isinstance(manifest, dict) and set(manifest) == {"schema", "inputs", "inputs_sha256"}
            and type(manifest["schema"]) is int and manifest["schema"] == 1 and manifest["inputs"] == actual
            and manifest["inputs_sha256"] == digest(canonical(actual)),
            "source input manifest mismatch")
    baseline = records[BASELINE]
    require(type(baseline.get("schema")) is int and baseline["schema"] == 1
            and baseline.get("inputs_sha256") == manifest["inputs_sha256"]
            and baseline.get("status") == "HISTORICAL_SKIPS_NOT_PASSES"
            and isinstance(baseline.get("cases"), dict)
            and isinstance(baseline.get("collection_skips"), dict), "invalid source skip baseline")
    return {"schema": 1, "status": "BOUND_SOURCE_EVIDENCE", "source_revision": revision,
            "inputs_sha256": manifest["inputs_sha256"], "evidence": bindings,
            "baseline": baseline, "admission": False}
