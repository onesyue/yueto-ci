"""Official Yue.to URL and bot-handle literals for CI helpers.

Copied from yueto ``design/sources/brand.json`` at 9976072b
(``telegram.bot`` is ``yuetoo_bot``). This module does not import or read
the yueto repository.
"""

from __future__ import annotations

import re

# urls.panel
PANEL_URL = "https://app.yue.to"
PANEL_HOST = "app.yue.to"

# security.origins.widget
WIDGET_URL = "https://bot.yue.to"
WIDGET_HOST = "bot.yue.to"

# telegram.bot. The retired username is not a value here.
TELEGRAM_BOT = "yuetoo_bot"
TELEGRAM_BOT_HANDLE = "@" + TELEGRAM_BOT
TELEGRAM_BOT_URL = "https://t.me/" + TELEGRAM_BOT

# mirrors.panel[0]
PANEL_MIRROR_PRIMARY_URL = "https://app.xn--jdu596h.com"
PANEL_MIRROR_PRIMARY_HOST = "app.xn--jdu596h.com"

# security.origins.panelMirrorAlternate
PANEL_MIRROR_ALTERNATE_URL = "https://app.xn--9kq451mn9g.com"
PANEL_MIRROR_ALTERNATE_HOST = "app.xn--9kq451mn9g.com"

# Sealed CI needles. Same registrable domain as the panel mirrors, Mini label.
RETIRED_MINI_PRIMARY_HOST = "mini.xn--jdu596h.com"
RETIRED_MINI_ALTERNATE_HOST = "mini.xn--9kq451mn9g.com"


def _host(url: str) -> str:
    prefix = "https://"
    if not url.startswith(prefix):
        raise ValueError("brand URL must be https://host")
    rest = url[len(prefix):]
    _domain(rest)
    return rest


def _domain(host: str) -> str:
    labels = host.split(".")
    if (len(labels) < 2 or len(host) > 253
            or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                   for label in labels)):
        raise ValueError("brand host must be a DNS name")
    return ".".join(labels[1:])


def _require_pair(url: str, host: str) -> None:
    if _host(url) != host:
        raise ValueError("brand URL and host disagree")


_PAIRS = ("PANEL", "WIDGET", "PANEL_MIRROR_PRIMARY", "PANEL_MIRROR_ALTERNATE")
_LITERALS = {prefix + suffix for prefix in _PAIRS for suffix in ("_URL", "_HOST")} | {
    "TELEGRAM_BOT", "RETIRED_MINI_PRIMARY_HOST", "RETIRED_MINI_ALTERNATE_HOST",
}


def _validate(values: dict[str, str]) -> None:
    for prefix in _PAIRS:
        _require_pair(values[prefix + "_URL"], values[prefix + "_HOST"])
    if values["TELEGRAM_BOT"] == "yue_" + "to_bot":
        raise ValueError("retired bot username")
    for suffix in ("PRIMARY", "ALTERNATE"):
        if (_domain(values[f"RETIRED_MINI_{suffix}_HOST"])
                != _domain(values[f"PANEL_MIRROR_{suffix}_HOST"])):
            raise ValueError("Mini needle drifted from the panel mirror")
    if _domain(values["PANEL_HOST"]) != _domain(values["WIDGET_HOST"]):
        raise ValueError("panel and widget hosts drifted apart")


_validate(globals())
if TELEGRAM_BOT_URL != "https://t.me/" + TELEGRAM_BOT:
    raise ValueError("bot URL disagrees with the official username")
if TELEGRAM_BOT_HANDLE != "@" + TELEGRAM_BOT:
    raise ValueError("bot handle disagrees with the official username")


def _inspect_tree(root):
    """Read fixture assignments without importing or running fixture code."""
    import ast
    import warnings
    from collections import Counter

    home = root / "scripts/brand_literals.py"
    if home.is_symlink() or home.parent.is_symlink():
        raise ValueError("样例常量文件不能是符号链接")
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        warnings.simplefilter("error", DeprecationWarning)
        tree = ast.parse(home.read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id not in _LITERALS:
                continue
            if (target.id in values or not isinstance(node.value, ast.Constant)
                    or not isinstance(node.value.value, str) or not node.value.value.strip()):
                raise ValueError("品牌常量重复或无效")
            values[target.id] = node.value.value

    buckets = Counter()
    missing = _LITERALS - values.keys()
    if missing:
        buckets["missing_literal"] = len(missing)
    else:
        try:
            _validate(values)
        except ValueError:
            buckets["inconsistent_literal"] += 1
    checked = 0
    for folder in ("scripts", "tests", ".github"):
        directory = root / folder
        if directory.is_symlink():
            raise ValueError("样例目录不能是符号链接")
        for path in directory.rglob("*"):
            if path == home or "__pycache__" in path.relative_to(root).parts or path.suffix == ".pyc":
                continue
            if path.is_symlink():
                raise ValueError("样例文件不能是符号链接")
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                checked += 1
                if any(needle in text for needle in values.values()):
                    buckets["literal_leak"] += 1
    if not checked:
        buckets["no_files"] += 1
    return checked, buckets


def main():
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="检查品牌常量和重复字面量")
    parser.add_argument("--summary-json", action="store_true", help="离线输出品牌检查的分类统计")
    parser.add_argument("root", type=Path, nargs="?", help="合成样例的根目录")
    args = parser.parse_args()
    if not args.summary_json:
        if args.root:
            parser.error("指定样例目录需要 --summary-json")
        return 0
    try:
        checked, buckets = _inspect_tree(args.root or Path(__file__).resolve().parents[1])
        code = int(bool(buckets))
    except (OSError, ValueError, SyntaxError, SyntaxWarning, DeprecationWarning, RecursionError):
        checked, buckets, code = 0, {"input_error": 1}, 2
    print(json.dumps({"tool": "brand_literals", "checked": checked,
                      "buckets": buckets, "exit_code": code}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
