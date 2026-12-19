#!/usr/bin/env python3
"""Plan optional Go caches; no cache observation authorizes skipping a gate."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GIT_COMMAND_TIMEOUT_SECONDS, GITHUB_HTTPS_ORIGIN


POLICY = Path(__file__).resolve().parents[1]
TRUSTED_ENV = {
    "GITHUB_REPOSITORY": "onesyue/yueto-ci",
    "GITHUB_REF": "refs/heads/master",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "CACHE_RUNNER": "ubuntu-24.04",
    "RUNNER_ENVIRONMENT": "github-hosted",
}
GO_FIELDS = (
    "GOVERSION GOOS GOARCH GOHOSTOS GOHOSTARCH GOAMD64 GOARM64 GOEXPERIMENT "
    "CGO_ENABLED CC CXX CGO_CFLAGS CGO_CPPFLAGS CGO_CXXFLAGS CGO_LDFLAGS "
    "GOFLAGS GOTOOLCHAIN GOMODCACHE GOCACHE"
).split()


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=GIT_COMMAND_TIMEOUT_SECONDS).strip()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def valid_cache_path(value: object) -> bool:
    if not isinstance(value, str) or not value.isprintable() or value != value.strip():
        return False
    # The cache action treats path inputs as patterns.
    if any(char in value for char in "*?[]\\"):
        return False
    path = Path(value)
    return path.is_absolute() and len(path.parts) > 1 and ".." not in path.parts


def plan(details: dict | None = None) -> dict[str, str]:
    def disabled(reason: str) -> dict[str, str]:
        if details is not None:
            details["reason"] = reason
        return {"enabled": "false"}

    if any(os.environ.get(key) != value for key, value in TRUSTED_ENV.items()):
        return disabled("运行环境不满足可信缓存条件")
    kind = os.environ.get("VALIDATION_KIND")
    profile = os.environ.get("NODE_PROFILE", "")
    if kind not in ("yueboard", "yue-node") or (
        (kind == "yueboard" and profile) or (kind == "yue-node" and profile not in ("hy2", "vless"))
    ):
        return disabled("验证类型或构建配置无效")
    repo = f"onesyue/{kind}"
    if os.environ.get("SOURCE_REPOSITORY") != repo:
        return disabled("源仓库不匹配")
    remote = command("git", "remote", "get-url", "origin").removesuffix(".git")
    if remote != f"{GITHUB_HTTPS_ORIGIN}/{repo}":
        return disabled("远端仓库不匹配")
    source = command("git", "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", source):
        return disabled("源提交无效")
    # Checkout fetches all heads. Missing ancestry fails cold, never fetches or
    # admits arbitrary branch code as a writer of the shared trusted cache.
    command("git", "merge-base", "--is-ancestor", source, "refs/remotes/origin/master")
    command("git", "diff-index", "--quiet", "HEAD", "--")
    runner = {key: os.environ.get(key, "") for key in ("RUNNER_OS", "RUNNER_ARCH", "ImageOS", "ImageVersion")}
    if any(not value for value in runner.values()):
        return disabled("运行器信息不完整")
    go = json.loads(command("go", "env", "-json", *GO_FIELDS))
    if not isinstance(go, dict) or not isinstance(go["CC"], str) or not go["CC"].strip():
        return disabled("编译器信息无效")
    module_path = go.pop("GOMODCACHE")
    compiler_path = go.pop("GOCACHE")
    if not all(valid_cache_path(path) for path in (module_path, compiler_path)):
        return disabled("缓存路径无效")
    compiler = command(*shlex.split(go["CC"]), "--version")
    paths = ["go.mod", "go.sum"]
    if kind == "yue-node":
        paths.append("vendor/modules.txt")
    dependencies = {}
    for path in paths:
        try:
            dependencies[path] = command("git", "cat-file", "blob", f"HEAD:{path}")
        except subprocess.CalledProcessError:
            if details is not None:
                return disabled(f"依赖文件缺失或不可读（{path}）")
            raise
    workload = digest({
        "workflow": (POLICY / ".github/workflows/build.yml").read_text(),
        "planner": Path(__file__).read_text(),
        "lint_tools": (POLICY / "scripts/lint-tool-versions.sh").read_text(),
        "profile": profile,
    })
    inputs = {
        "repo": repo, "runner": runner, "go": go,
        "dependencies": dependencies, "workload": workload,
    }
    compatible = digest({**inputs, "cc": compiler})
    prefix = f"yue-go-build-v1-{kind}-{profile or 'backend'}-{compatible}-"
    if details is not None:
        # Only return allowlisted identifiers and digests, never paths, flags or file contents.
        details["components"] = {
            "repo": repo, "profile": profile or "backend", "source": source,
            "runner": digest(runner), "go": digest(go), "cc": digest(compiler),
            "dependencies": {path: digest(value) for path, value in dependencies.items()},
            "workload": workload, "compatible": compatible,
        }
    return {
        "enabled": "true",
        "module_path": module_path,
        "module_key": "yue-go-mod-v1-" + digest(inputs),
        "compiler_path": compiler_path,
        "compiler_key": prefix + source,
        # One compatible prefix only: never fall back across trust, toolchain,
        # dependency, workload or runner-image boundaries.
        "compiler_restore": prefix,
    }


def main() -> None:
    details = {} if "--json" in sys.argv[1:] else None
    try:
        outputs = plan(details)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        # Cache metadata is optional. The ordinary validation steps still
        # diagnose unavailable tools/source inputs and remain authoritative.
        outputs = {"enabled": "false"}
        if details is not None:
            details["reason"] = "缓存元数据不可用"
        else:
            print("::notice::Go cache metadata unavailable; validation will run without remote cache")
    if details is not None:
        details["enabled"] = outputs["enabled"] == "true"
        for key in ("module_key", "compiler_key", "compiler_restore"):
            if key in outputs:
                details[key] = outputs[key]
        print(json.dumps(details, ensure_ascii=False, sort_keys=True))
        return
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            stream.write(f"{key}={value}\n")
    print(f"Go remote cache enabled={outputs['enabled']}; validation gates are unchanged")


if __name__ == "__main__":
    main()
