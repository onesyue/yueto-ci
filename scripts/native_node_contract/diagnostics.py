"""Field-level diagnostics shared by the offline contract checks."""

import argparse
import json
import sys
from typing import NoReturn


class Diagnostics:
    def __init__(self, command: str):
        self.command = command
        self.summary: dict = {}
        self.issues: list[dict[str, str]] = []

    def add(self, field: str, reason: str) -> None:
        self.issues.append({"field": field, "reason": reason})

    def compare(self, actual: dict, expected: dict, prefix: str = "") -> None:
        """Use only trusted field names. Never echo arbitrary manifest values."""
        for key, value in expected.items():
            if key not in actual:
                self.add(prefix + key, "missing")
            elif type(actual[key]) is not type(value):
                self.add(prefix + key, "wrong type")
            elif actual[key] != value:
                self.add(prefix + key, "mismatch")
        if actual.keys() - expected.keys():
            self.add(prefix.rstrip(".") or "$", "unexpected field")

    def emit(self, as_json: bool, code: int = 0) -> int:
        if self.issues and not code:
            code = 1
        if as_json:
            print(json.dumps({"command": self.command, "ok": code == 0,
                              "summary": self.summary, "issues": self.issues}, sort_keys=True))
        elif self.command == "explain":
            if not self.issues:
                print("contract matches")
            for issue in self.issues:
                print(f"{issue['field']}: {issue['reason']}")
        return code


class _JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        check = Diagnostics(self.prog.split()[-1])
        # Invalid choices and unknown arguments can include user-supplied values.
        reason = message if message.startswith("the following arguments are required:") else "invalid arguments"
        check.add("arguments", reason)
        self.exit(check.emit(True, 2))


def argument_parser(argv: list[str] | None = None, **kwargs) -> argparse.ArgumentParser:
    args = sys.argv[1:] if argv is None else argv
    parser = _JsonParser if "--json" in args else argparse.ArgumentParser
    return parser(**kwargs)
