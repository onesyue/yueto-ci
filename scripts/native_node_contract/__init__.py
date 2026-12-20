"""Native-node contract validators, one module per product.

Use python -m scripts.native_node_contract with the validation arguments
from scripts/validate-native-node-contract.py. Add --json for component
counts and the first mismatch in each failed check.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .fragments import FragmentMismatch


class ContractReport:
    """Collect the first mismatch in each independent validation component."""

    def __init__(self) -> None:
        self.checks: dict[str, str] = dict.fromkeys(
            ("proto", "fragments", "trust"), "not_run"
        )
        self.mismatches: dict[str, dict[str, Any]] = {}
        self._first_error = ""

    def check(
        self, component: str, validate: Callable[..., None], *args, **kwargs
    ) -> None:
        """Only the reporting path continues after a component fails."""
        try:
            validate(*args, **kwargs)
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
        ) as exc:
            self.checks[component] = "failed"
            if not self._first_error:
                prefix = (
                    "native node contract failed"
                    if isinstance(exc, RuntimeError)
                    else type(exc).__name__
                )
                self._first_error = f"{prefix}: {exc}"
            detail: dict[str, Any] = {"message": str(exc), "type": type(exc).__name__}
            if isinstance(exc, FragmentMismatch):
                detail.update(
                    source=exc.source, reason=exc.reason, fragments=exc.fragments
                )
            self.mismatches.setdefault(component, detail)
        else:
            if component not in self.mismatches:
                self.checks[component] = "passed"

    def result(self, exit_code: int, message: str) -> dict[str, Any]:
        """Keep the CLI's first error as the summary, including pre-check failures."""
        mismatches = self.mismatches.copy()
        if self._first_error:
            exit_code, message = 1, self._first_error
        elif exit_code:
            component = "usage" if exit_code == 2 else "input"
            mismatches[component] = {"message": message}
        return {
            "checks": self.checks.copy(),
            "summary": {
                status: list(self.checks.values()).count(status)
                for status in ("passed", "failed", "not_run")
            },
            "exit_code": exit_code,
            "message": message,
            "mismatches": mismatches,
        }
