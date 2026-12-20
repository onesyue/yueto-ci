"""只读校验策略和告警链合同。运行 python3 -B policy/validate_contracts.py [--root 目录]。

使用本仓的清单解析器及 GnuPG。只核对本地文件，不获取上游提交，也不替代签名验证。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # Import helpers from this checkout, never from the inspected --root.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from deadman.canonical.scripts import deadman_producer as producer
from scripts import check_flag_manifest as manifest

MIRROR = Path("deadman/canonical")
CHECKER, CONTRACT = (copy for _, copy in producer.COPIES)
WORKFLOW = ".github/workflows/alert-chain-deadman.yml"
SCANNERS = {
    "govulncheck",
    "pip-audit",
    "npm-audit",
    "pnpm-audit",
    "dart-outdated",
    "syft",
}
CLASSES = ["tunable", "host-path", "domain", "port"]


class Violation(ValueError):
    """Only trusted field paths and fixed explanations may reach the console."""


def require(condition, message):
    if not condition:
        raise Violation(message)


def local(root: Path, relative: str | Path, *, directory=False, at="关联文件") -> Path:
    path = root
    for part in Path(relative).parts:
        path /= part
        require(not path.is_symlink(), f"{at} 禁止使用符号链接")
    require(
        path.is_dir() if directory else path.is_file(),
        f"{at} 缺少目录" if directory else f"{at} 缺少普通文件",
    )
    return path


def invalid_number(_value):
    raise Violation("JSON 不允许非有限数字")


def document(path: Path):
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=producer.unique_fields,
            parse_constant=invalid_number,
        )
    except Violation:
        raise
    except producer.DuplicateField:
        raise Violation("JSON 对象包含重复字段") from None
    except json.JSONDecodeError as exc:
        raise Violation(f"JSON 语法错误，第 {exc.lineno} 行第 {exc.colno} 列") from None
    except (ValueError, RecursionError):
        raise Violation("请检查 UTF-8 编码、数字长度和嵌套深度") from None


def fields(value, at, required, optional=()):
    require(isinstance(value, dict), f"{at} 应为对象")
    for key in required:
        require(key in value, f"{at}.{key} 缺失")
    require(not value.keys() - set(required) - set(optional), f"{at} 存在未知字段")


def fixed(value, at, expected, extra=()):
    fields(value, at, [*expected, *extra])
    for key, target in expected.items():
        actual = value[key]
        require(
            type(actual) is type(target) and actual == target,
            f"{at}.{key} 与已审定合同不符",
        )


def rows(value, at):
    require(isinstance(value, list) and value, f"{at} 应为非空数组")
    return enumerate(value)


def matches(value, pattern, at):
    require(isinstance(value, str) and re.fullmatch(pattern, value), f"{at} 格式错误")


def flags(root, data):
    fields(data, "$", ["flags"])
    bindings = {}
    for index, row in rows(data["flags"], "flags"):
        at = f"flags[{index}]"
        fields(
            row,
            at,
            ["name", "kind", "default"],
            ["description", "input", "workflows", "scripts"],
        )
        matches(row["name"], r"(?:vars\.)?[A-Z_][A-Z_0-9]*", f"{at}.name")
        require(row["kind"] in ("switch", "value"), f"{at}.kind 应为 switch 或 value")
        require(isinstance(row["default"], str), f"{at}.default 应为字符串")
        if "description" in row:
            require(isinstance(row["description"], str), f"{at}.description 应为字符串")
        require("workflows" in row or "scripts" in row, f"{at} 缺少来源")
        names = [row["name"]]
        if "input" in row:
            matches(row["input"], r"[a-zA-Z_]\w*", f"{at}.input")
            require("scripts" not in row, f"{at}.input 只能绑定工作流")
            names.append("inputs." + row["input"])
        for group, pattern in (
            ("workflows", r"[\w.-]+\.ya?ml"),
            ("scripts", r"[\w.-]+\.sh"),
        ):
            if group not in row:
                continue
            for pos, source in rows(row[group], f"{at}.{group}"):
                field = f"{at}.{group}[{pos}]"
                matches(source, pattern, field)
                for name in names:
                    key = (source, name)
                    require(
                        key not in bindings,
                        f"{field} 重复绑定，首次见 {bindings.get(key)}",
                    )
                    bindings[key] = field

    # The existing checker scans all workflows and shell scripts, even unlisted ones.
    for folder, patterns in (
        (".github/workflows", ("*.yml", "*.yaml")),
        ("scripts", ("*.sh",)),
    ):
        directory = local(root, folder, directory=True)
        for pattern in patterns:
            for file in directory.glob(pattern):
                local(root, file.relative_to(root))
    try:
        errors = manifest.check(root)
    except (ValueError, OSError):
        raise Violation("无法解析来源，请检查工作流环境变量和默认值表达式") from None
    for error in errors:
        path, _, message = error.partition(": ")
        name = message.removeprefix("missing reviewed source for ").split(" ", 1)[0]
        field = bindings.get((Path(path).name, name))
        if field:
            raise Violation(f"{field} 来源缺失或默认值不符")
        raise Violation("发现未登记的来源，请核对工作流变量和脚本清单")


def scanner_list(value, at):
    found = set()
    for index, kind in rows(value, at):
        require(isinstance(kind, str) and kind in SCANNERS, f"{at}[{index}] 未知扫描器")
        require(kind not in found, f"{at}[{index}] 重复扫描器")
        found.add(kind)
    return found


def weekly(_root, data):
    fixed(
        data,
        "$",
        {"schema_version": 1, "report_only": True, "minimum_repositories": 7},
        ["minimum_scanner_runs", "required_kinds", "repositories"],
    )
    minimum = data["minimum_scanner_runs"]
    require(
        type(minimum) is int and minimum >= 10,
        "minimum_scanner_runs 应为至少 10 的整数",
    )
    required = scanner_list(data["required_kinds"], "required_kinds")
    require(required == SCANNERS, "required_kinds 未覆盖全部扫描器")
    names, used = set(), set()
    for index, row in rows(data["repositories"], "repositories"):
        at = f"repositories[{index}]"
        fields(row, at, ["name", "private", "scanners"])
        matches(row["name"], r"[a-z][a-z0-9-]*", f"{at}.name")
        require(row["name"] not in names, f"{at}.name 仓库重复")
        names.add(row["name"])
        require(type(row["private"]) is bool, f"{at}.private 应为布尔值")
        used.update(scanner_list(row["scanners"], f"{at}.scanners"))
    require(len(names) >= data["minimum_repositories"], "repositories 未达到仓库数下限")
    require(used == required, "required_kinds 存在未分配给任何仓库的扫描器")


def literals(root, data):
    fixed(data, "$", {"schema": 1, "area": "scripts", "classes": CLASSES}, ["files"])
    require(isinstance(data["files"], dict), "files 应为对象")
    for index, (path, counts) in enumerate(data["files"].items()):
        at = f"files[{index}]"
        matches(path, r"scripts/[\w.-]+\.py", at)
        local(root, path, at=at)
        fields(counts, at, [], CLASSES)
        for key, count in counts.items():
            require(type(count) is int and count >= 0, f"{at}.{key} 应为非负整数")


def check_keyring(keyring: bytes, primary: str, signer: str):
    # List only, with an isolated temporary home. Signature verification stays in gpgv.
    try:
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [
                    "gpg",
                    "--no-options",
                    "--homedir",
                    home,
                    "--batch",
                    "--no-autostart",
                    "--no-keyring",
                    "--with-colons",
                    "--with-fingerprint",
                    "--with-subkey-fingerprint",
                    "--show-keys",
                ],
                input=keyring,
                capture_output=True,
                timeout=10,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        raise Violation("无法运行 GnuPG，请检查本地安装和超时") from None
    require(result.returncode == 0, "GnuPG 无法读取公钥环")
    primaries, signing_keys = [], []
    pending = None
    for line in result.stdout.splitlines():
        parts = line.split(b":")
        if parts[0] in (b"sec", b"ssb"):
            raise Violation("公钥环不得包含私钥")
        if parts[0] in (b"pub", b"sub"):
            require(len(parts) > 11 and pending is None, "公钥环记录不完整")
            require(parts[0] == b"pub" or len(primaries) == 1, "公钥环存在孤立的子密钥")
            usable = parts[1] not in (b"r", b"e", b"d", b"i") and b"D" not in parts[11]
            pending = (parts[0], usable, b"s" in parts[11])
        elif parts[0] == b"fpr":
            if len(parts) <= 9 or pending is None:
                raise Violation("公钥环指纹记录不完整")
            kind, usable, signing = pending
            if kind == b"pub":
                require(usable, "primary 主密钥不可用")
                primaries.append(parts[9])
            elif usable and signing and primaries == [primary.encode()]:
                signing_keys.append(parts[9])
            pending = None
    require(
        pending is None and primaries == [primary.encode()], "primary 未唯一匹配公钥环"
    )
    require(
        signing_keys.count(signer.encode()) == 1,
        "signer 未匹配主密钥下可用的签名子密钥",
    )


def signers(root, data):
    fixed(data, "$", {"schema": 1}, ["signer", "primary", "keyring_sha256"])
    for key in ("signer", "primary"):
        matches(data[key], r"[0-9A-F]{40}", key)
    require(data["signer"] != data["primary"], "signer 不应与 primary 相同")
    matches(data["keyring_sha256"], r"[0-9a-f]{64}", "keyring_sha256")
    ring = local(root, "policy/yueops-owner.gpg", at="yueops-owner.gpg").read_bytes()
    require(
        ring and hashlib.sha256(ring).hexdigest() == data["keyring_sha256"],
        "keyring_sha256 与本地公钥环不符",
    )
    check_keyring(ring, data["primary"], data["signer"])


def pin(root, data):
    fixed(data, "$", {"repository": producer.REPOSITORY}, ["sha", "copies"])
    matches(data["sha"], r"[0-9a-f]{40}", "sha")
    require(data["sha"] != "0" * 40, "sha 不能是空提交标识")
    copies = data["copies"]
    require(
        isinstance(copies, list) and len(copies) == len(producer.COPIES),
        "copies 副本数量不符",
    )
    for index, (source, copy) in enumerate(producer.COPIES):
        at = f"copies[{index}]"
        fixed(copies[index], at, {"source": source, "copy": copy}, ["sha256"])
        digest = hashlib.sha256(
            local(root, MIRROR / copy, at=at).read_bytes()
        ).hexdigest()
        require(copies[index]["sha256"] == digest, f"{at}.sha256 与 {copy} 不符")


def host_key(data):
    fixed(
        data,
        "transport.host_key",
        {"algorithm": "ssh-ed25519"},
        ["public_key", "sha256_fingerprint"],
    )
    key = data["public_key"]
    matches(key, r"[A-Za-z0-9+/]{68}", "transport.host_key.public_key")
    wire = base64.b64decode(key, validate=True)
    require(
        wire.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20"),
        "host_key.public_key 编码与算法不符",
    )
    fingerprint = base64.b64encode(hashlib.sha256(wire).digest()).decode().rstrip("=")
    require(
        data["sha256_fingerprint"] == "SHA256:" + fingerprint,
        "host_key.sha256_fingerprint 不符",
    )
    return key


def observer(root, data):
    fixed(data, "$", {"schema_version": 1}, ["canonical", "receiver", "transport"])
    checker = local(root, MIRROR / CHECKER, at="canonical.checker_path").read_bytes()
    fixed(
        data["canonical"],
        "canonical",
        {
            "repository": producer.REPOSITORY,
            "emitter_path": "scripts/alert-chain-heartbeat.sh",
            "checker_path": CHECKER,
            "checker_sha256": hashlib.sha256(checker).hexdigest(),
        },
    )
    receiver = data["receiver"]
    fixed(
        receiver,
        "receiver",
        {
            "repository": "onesyue/yueto-ci",
            "workflow_path": WORKFLOW,
            "schedule_cron": "17,47 * * * *",
            "max_age_seconds": 2700,
            "manual_missing_drill_input": "drill_missing",
            "schedule_liveness_audit_days": 45,
            "local_manual_fallback_workflow": "retired",
        },
    )
    transport = data["transport"]
    receipt = "/var/lib/yue-alert-heartbeat/heartbeat.json"
    fixed(
        transport,
        "transport",
        {
            "host_role": "panel_host_public",
            "port": 22,
            "user": "deadman-reader",
            "receipt_path": receipt,
            "secret_name": "DEADMAN_SSH_KEY_B64",
            "authorized_keys_forced_command": "/usr/bin/cat -- " + receipt,
        },
        ["host_key"],
    )
    key = host_key(transport["host_key"])
    workflow = local(root, WORKFLOW, at="receiver.workflow_path").read_text(
        encoding="utf-8"
    )
    check_workflow(workflow, receiver, transport, key)


def check_workflow(workflow, receiver, transport, key):
    # Match only the receiver's named steps. Never execute candidate shell or YAML.
    fetch = "Fetch heartbeat receipt from " + transport["host_role"]
    decide = "Decide using the canonical YueOps policy"
    drill = (
        "on",
        "workflow_dispatch",
        "inputs",
        receiver["manual_missing_drill_input"],
    )
    expected = {
        ("on", "schedule", "cron"): receiver["schedule_cron"],
        (*drill, "type"): "boolean",
        (*drill, "default"): "false",
        (fetch, "env", "DEADMAN_USER"): transport["user"],
        (fetch, "env", "SSH_KEY_B64"): "${{ secrets."
        + transport["secret_name"]
        + " }}",
    }
    step = ""
    values = {}
    for path, value in manifest.workflow_fields(workflow):
        if path[:3] == ("jobs", "deadman", "steps"):
            if path[3:] == ("name",):
                step = value
            path = (step, *path[3:])
        values.setdefault(path, []).append(value)
    for path, value in expected.items():
        label = "schedule_cron" if path[-1] == "cron" else path[-1]
        require(values.get(path) == [value], f"工作流 {label} 与合同不符")

    command = [
        "python3",
        f".ci-receiver/{MIRROR}/{CHECKER}",
        "--receipt",
        "receipt.json",
        "--max-age-seconds",
        str(receiver["max_age_seconds"]),
    ]
    decisions = values.get((decide, "run"), [])
    require(
        len(decisions) == 1 and decisions[0].split() == command,
        "工作流检查器路径或 max_age_seconds 与合同不符",
    )
    reads = values.get((fetch, "run"), [])
    require(len(reads) == 1, "工作流缺少唯一的心跳读取步骤")
    lines = [line.strip() for line in reads[0].replace("\\\n", "").splitlines()]
    try:
        commands = [
            shlex.split(line, comments=True)
            for line in lines
            if line.startswith(("printf ", "timeout "))
        ]
    except ValueError:
        raise Violation("心跳读取步骤的引号不匹配") from None
    known = "~/.ssh/known_hosts_deadman"
    pins = [args for args in commands if args[0] == "printf" and known in args]
    require(
        pins
        == [["printf", r"%s %s %s\n", "${PANEL_HOST}", "ssh-ed25519", key, ">", known]],
        "transport.host_key.public_key 与工作流不符",
    )
    calls = [args for args in commands if args[0] == "timeout" and "ssh" in args]
    tail = [
        "${DEADMAN_USER}@${PANEL_HOST}",
        transport["authorized_keys_forced_command"],
        ">",
        "receipt.json",
        "2>",
        "ssh.err",
        "||",
        "{",
    ]
    require(
        len(calls) == 1
        and calls[0][-len(tail) :] == tail
        and "StrictHostKeyChecking=yes" in calls[0]
        and f"UserKnownHostsFile={known}" in calls[0],
        "工作流主机校验或 transport.receipt_path 与合同不符",
    )


CONTRACTS = {
    Path("policy/flags.json"): flags,
    Path("policy/literal-classes.json"): literals,
    Path("policy/weekly-vuln-scan-targets.json"): weekly,
    Path("policy/yueops-owner-signers.json"): signers,
    MIRROR / producer.PIN_NAME: pin,
    MIRROR / CONTRACT: observer,
}


def check(root: Path) -> list[str]:
    """每份合同报告首个错误，避免单处损坏掩盖其他文件的问题。"""
    errors = []
    for relative, validate in CONTRACTS.items():
        try:
            validate(root, document(local(root, relative, at="合同")))
        except Violation as exc:
            errors.append(f"{relative}　{exc}")
        except (OSError, UnicodeError):
            errors.append(f"{relative}　无法读取关联文件，请检查权限和编码")
    return errors


def main(argv: list[str]) -> int:
    if argv in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv and (len(argv) != 2 or argv[0] != "--root" or not argv[1]):
        print(__doc__, file=sys.stderr)
        return 2
    errors = check(Path(argv[1]) if argv else ROOT)
    if errors:
        print(*errors, sep="\n", file=sys.stderr)
        return 1
    print("策略和告警链合同校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
