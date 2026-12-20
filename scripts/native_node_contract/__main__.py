"""Run the native node contract CLI with optional JSON diagnostics.

    python -m scripts.native_node_contract --kind yuelink --source PATH --json
"""

import importlib.util
import io
import json
import runpy
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

VALIDATOR = Path(__file__).resolve().parents[1] / "validate-native-node-contract.py"


def _replay_with_report(validator: Path) -> int:
    spec = importlib.util.spec_from_file_location("contract_under_test", validator)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    from native_node_contract import ContractReport

    # Share the real parser and dispatch. Only this private CLI instance
    # continues to the next component if a validator detects drift.
    report = ContractReport()

    def observe(name, group):
        validate = getattr(cli, name)

        def record(*args, **kwargs):
            report.check(group, validate, *args, **kwargs)

        setattr(cli, name, record)

    observe("validate_canonical_proto_mirror", "proto")
    for product in ("node", "yueboard", "yuelink", "yueops"):
        observe(f"validate_{product}", "fragments")
    observe("validate_trust", "trust")

    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        try:
            code = cli.main()
        except SystemExit as exc:  # argparse help or usage error
            code = int(exc.code or 0)
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
        ) as exc:
            # Unhandled input errors also exit 1. Keep the failure and its type
            # in the report even when loading the policy fails before dispatch.
            code = 1
            print(f"{type(exc).__name__}: {exc}")
    result = report.result(code, output.getvalue().strip())
    print(json.dumps(result, sort_keys=True))
    return result["exit_code"]


def main(validator: Path = VALIDATOR) -> int:
    if "--json" not in sys.argv[1:]:
        # Keep the original parser, output and resolve-yueboard-ref subcommand.
        runpy.run_path(str(validator), run_name="__main__")
        return 0
    sys.argv.remove("--json")
    sys.argv[0] = str(validator)
    return _replay_with_report(validator)


if __name__ == "__main__":
    raise SystemExit(main())
