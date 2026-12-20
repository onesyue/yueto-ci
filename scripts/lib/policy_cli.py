"""Keep opt-in policy diagnostics separate from workflow outputs."""

import argparse
import json
import sys


class PolicyParser(argparse.ArgumentParser):
    def __init__(self, description):
        super().__init__(description=description, allow_abbrev=False)
        self.add_argument(
            "--json", action="store_true", help="print a JSON report on stdout"
        )

    def error(self, message):
        # argparse's message may include entire user-supplied values.
        if "--json" in sys.argv[1:]:
            print(json.dumps({"ok": False, "errors": [{"code": "invalid_arguments"}]}))
            self.exit(2)
        super().error(message)


class HandoffError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def run_handoff(args, operation, label):
    """The JSON mode reports status only. Keep names and digests out of logs."""
    try:
        outputs = operation(args)
    except (ValueError, OSError) as error:
        if not args.json:
            raise SystemExit(f"{label} refused: {error}") from error
        code = "io_error" if isinstance(error, OSError) else "invalid_evidence"
        if isinstance(error, HandoffError):
            code = error.code
        print(json.dumps({"ok": False, "errors": [{"code": code}]}))
        return 1
    if args.json:
        print(json.dumps({"ok": True, "errors": []}))
    else:
        for key, value in outputs.items():
            print(f"{key}={value}")
    return 0
