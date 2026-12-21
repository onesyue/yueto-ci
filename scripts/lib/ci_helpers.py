"""Checked commands and strict JSON inputs for POSIX CI jobs."""

from __future__ import annotations

import errno
import json
import math
import os
import stat
import subprocess
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

MAX_JSON_BYTES = 1024 * 1024


class CIError(RuntimeError):
    """Stable error codes and numeric context, without arguments or input data."""

    def __init__(self, code: str, message: str, **details: float):
        super().__init__(message)
        self.code = code
        self.details = details

    def diagnostic(self) -> dict[str, str | int | float]:
        return {"code": self.code, "message": str(self), **self.details}


def _utf8(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CIError(
            "invalid_utf8", "输入不是有效的 UTF-8", offset=exc.start
        ) from None


def run_checked(
    argv: Sequence[str], *, timeout: float, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run an argv without a shell. Require UTF-8 stdout, tolerate noisy stderr."""
    if (
        isinstance(argv, (str, bytes))
        or not argv
        or not argv[0]
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
    ):
        raise CIError("invalid_command", "命令参数无效")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 0 < timeout < math.inf
    ):
        raise CIError("invalid_timeout", "超时时间必须是有限正数")
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise CIError("timeout", "命令执行超时", seconds=timeout) from None
    except OverflowError:
        raise CIError("invalid_timeout", "超时时间超出系统范围") from None
    except (OSError, ValueError):
        raise CIError("start_failed", "无法启动命令") from None
    if result.returncode:
        raise CIError("command_failed", "命令执行失败", returncode=result.returncode)
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        _utf8(result.stdout),
        result.stderr.decode("utf-8", "replace"),
    )


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise CIError("duplicate_key", "JSON 字段重复")
    return fields


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise CIError("invalid_number", "JSON 数值必须是有限数")
    return number


def parse_json_object(data: str | bytes) -> dict[str, object]:
    """Decode a single object from command stdout or UTF-8 file contents."""
    text = _utf8(data) if isinstance(data, bytes) else data
    try:
        value = json.loads(
            text,
            object_pairs_hook=_unique_fields,
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    except json.JSONDecodeError as exc:
        raise CIError(
            "invalid_json", "JSON 格式错误", line=exc.lineno, column=exc.colno
        ) from None
    except (ValueError, RecursionError):
        raise CIError("invalid_json", "JSON 超出解析限制") from None
    if not isinstance(value, dict):
        raise CIError("expected_object", "JSON 顶层必须是对象")
    return value


def read_json_object(root: Path, relative: str | Path) -> dict[str, object]:
    """Read a small regular file beneath a trusted root, refusing linked components."""
    path = Path(relative)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise CIError("unsafe_path", "需要根目录内的相对路径")

    # Anchor every lookup to the opened parent, even if a directory is replaced.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            parent = None
            for directory in (root, *path.parts[:-1]):
                parent = os.open(directory, flags | os.O_DIRECTORY, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CIError("unsafe_path", "需要普通文件")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_JSON_BYTES + 1)
    except FileNotFoundError:
        raise CIError("missing_file", "找不到 JSON 文件") from None
    except ValueError:
        # Embedded NULs and unencodable path components fail before the syscall.
        raise CIError("unsafe_path", "文件路径无效") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise CIError("unsafe_path", "路径中包含链接或无效目录") from None
        raise CIError("read_failed", "无法读取 JSON 文件") from None
    if len(data) > MAX_JSON_BYTES:
        raise CIError("file_too_large", "JSON 文件过大", limit=MAX_JSON_BYTES)
    return parse_json_object(data)
