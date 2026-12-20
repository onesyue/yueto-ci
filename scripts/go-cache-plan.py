#!/usr/bin/env python3
"""Plan optional Go caches; no cache observation authorizes skipping a gate."""

from __future__ import annotations

import argparse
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
GO_FIELDS = (
    "GOVERSION GOOS GOARCH GOHOSTOS GOHOSTARCH GOAMD64 GOARM64 GOEXPERIMENT "
    "CGO_ENABLED CC CXX CGO_CFLAGS CGO_CPPFLAGS CGO_CXXFLAGS CGO_LDFLAGS "
    "GOFLAGS GOTOOLCHAIN GOMODCACHE GOCACHE"
).split()


def command(*args: str, env=None) -> str:
    output = subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL,
                                     timeout=GIT_COMMAND_TIMEOUT_SECONDS, env=env)
    if args[:2] in (("git", "remote"), ("git", "rev-parse")):
        return output.removesuffix("\n")
    return output.strip()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def valid_cache_path(path) -> bool:
    return (isinstance(path, str) and path.startswith("/") and not path.startswith("//")
            and path != "/" and not any(part in (".", "..") for part in path.split("/"))
            and not re.search(r"[\x00-\x1f\x7f]", path))


def _plan(offline=False) -> tuple[dict[str, str], str]:
    disabled = {"enabled": "false"}
    if os.environ.get("GITHUB_REPOSITORY") != "onesyue/yueto-ci":
        return disabled, "untrusted-repository"
    if os.environ.get("GITHUB_REF") != "refs/heads/master":
        return disabled, "untrusted-ref"
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return disabled, "untrusted-event"
    if (os.environ.get("CACHE_RUNNER") != "ubuntu-24.04"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        return disabled, "untrusted-runner"
    kind = os.environ.get("VALIDATION_KIND")
    profile = os.environ.get("NODE_PROFILE", "")
    if kind not in ("yueboard", "yue-node") or (
        (kind == "yueboard" and profile) or (kind == "yue-node" and profile not in ("hy2", "vless"))
    ):
        return disabled, "unsupported-workload"
    repo = f"onesyue/{kind}"
    if os.environ.get("SOURCE_REPOSITORY") != repo:
        return disabled, "source-mismatch"

    # Block lazy Git fetches and Go toolchain downloads during local previews.
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0",
               GOPROXY="off", GOSUMDB="off") if offline else None

    def run(*args):
        return command(*args, env=env)

    remote = run("git", "remote", "get-url", "origin").removesuffix(".git")
    if remote != f"{GITHUB_HTTPS_ORIGIN}/{repo}":
        return disabled, "remote-mismatch"
    source = run("git", "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", source):
        return disabled, "invalid-head"
    # Checkout fetches all heads. Missing ancestry fails cold, never fetches or
    # admits arbitrary branch code as a writer of the shared trusted cache.
    run("git", "merge-base", "--is-ancestor", source, "refs/remotes/origin/master")
    run("git", "diff-index", "--quiet", source, "--")
    runner = {key: os.environ.get(key, "") for key in ("RUNNER_OS", "RUNNER_ARCH", "ImageOS", "ImageVersion")}
    if any(not value.strip() for value in runner.values()):
        return disabled, "missing-runner-metadata"
    go = json.loads(run("go", "env", "-json", *GO_FIELDS))
    if not isinstance(go, dict):
        return disabled, "metadata-unavailable"
    module_path = go.pop("GOMODCACHE")
    compiler_path = go.pop("GOCACHE")
    if not valid_cache_path(module_path) or not valid_cache_path(compiler_path):
        return disabled, "invalid-cache-path"
    if not isinstance(go.get("CC"), str) or not go["CC"].strip():
        raise ValueError("missing Go compiler")
    compiler = run(*shlex.split(go["CC"]), "--version")
    dependencies = {
        path: run("git", "show", f"{source}:{path}") for path in ("go.mod", "go.sum")
    }
    if kind == "yue-node":
        dependencies["vendor/modules.txt"] = run("git", "show", f"{source}:vendor/modules.txt")
    workload = digest({
        "workflow": (POLICY / ".github/workflows/build.yml").read_text(),
        "planner": Path(__file__).read_text(),
        "lint_tools": (POLICY / "scripts/lint-tool-versions.sh").read_text(),
        "profile": profile,
    })
    compatible = digest({
        "repo": repo, "runner": runner, "go": go, "cc": compiler,
        "dependencies": dependencies, "workload": workload,
    })
    prefix = f"yue-go-build-v1-{kind}-{profile or 'backend'}-{compatible}-"
    return {
        "enabled": "true",
        "module_path": module_path,
        "module_key": "yue-go-mod-v1-" + digest({
            "repo": repo, "runner": runner, "go": go,
            "dependencies": dependencies, "workload": workload,
        }),
        "compiler_path": compiler_path,
        "compiler_key": prefix + source,
        # One compatible prefix only: never fall back across trust, toolchain,
        # dependency, workload or runner-image boundaries.
        "compiler_restore": prefix,
    }, "eligible"


def plan() -> dict[str, str]:
    return _plan()[0]


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true",
                        help="explain the local cache plan without writing GITHUB_OUTPUT")
    args = parser.parse_args(argv)
    try:
        outputs, reason = _plan(offline=args.json)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        # Cache metadata is optional. The ordinary validation steps still
        # diagnose unavailable tools/source inputs and remain authoritative.
        outputs = {"enabled": "false"}
        reason = "metadata-unavailable"
    if args.json:
        # Cache paths and raw tool output may embed credentials.
        keys = {k: outputs[k] for k in ("module_key", "compiler_key", "compiler_restore") if k in outputs}
        print(json.dumps({**keys, "enabled": outputs["enabled"] == "true",
                          "dry_run": True, "reason": reason}, sort_keys=True))
        return
    if reason == "metadata-unavailable":
        print("::notice::Go cache metadata unavailable; validation will run without remote cache")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            stream.write(f"{key}={value}\n")
    print(f"Go remote cache enabled={outputs['enabled']}; validation gates are unchanged")


if __name__ == "__main__":
    main()
