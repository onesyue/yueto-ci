"""Unit and mutation coverage for the YueLink native device-identity validator."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from native_node_contract.yuelink import read_dart_library, validate_yuelink  # noqa: E402

CONTRACT = json.loads((ROOT / "native-node-contract.json").read_text(encoding="utf-8"))
LIVE_YUELINK = next(
    (
        candidate
        for candidate in (ROOT.parent / "yuelink", *[(p / "yuelink") for p in ROOT.parents[:4]])
        if (candidate / "lib/infrastructure/datasources/panel/api.dart").is_file()
    ),
    ROOT.parent / "yuelink",
)


def _seed_yuelink_fixture(
    root: Path,
    *,
    subscribe_call: str = "_subscriptionHttp.getRawData('/api/v1/user/getSubscribe', token: token)",
    use_parts: bool = True,
    extra_part: str = "generated/api_generated.dart",
) -> None:
    files: dict[str, str] = {
        "lib/domain/account/device_summary.dart": (
            "// Never infer devices from IP cardinality\n"
            "// shared_online presence_source database_projection\n"
            "void check(int onlineIdentities, bool sharedOnline, bool pending, int count) {\n"
            "  final floor = onlineIdentities > (sharedOnline ? 1 : 0) ? onlineIdentities : 0;\n"
            "  if (!pending && count < floor) { throw StateError('bad'); }\n"
            "}\n"
        ),
        "test/domain/account/device_summary_test.dart": (
            "// five IP observations still represent only one identity\n"
            "// unattributed presence is explicit even when IPs are empty\n"
            "// an identity and a network line are one device, not two\n"
        ),
        "lib/domain/account/subscription_reset_outcome.dart": (
            "// applied_user_ids\n"
            "// rawUserIds.length != 1\n"
            "// jsonToInt(rawUserIds.single) != expectedUserId\n"
            "// device reset response disclosed a secret\n"
        ),
        "test/domain/account/subscription_reset_outcome_test.dart": (
            "// no account or device authority is accepted on this boundary\n"
            "// the account-wide reset parser remains the sole public outcome\n"
        ),
        "lib/infrastructure/account/account_center_repository.dart": (
            "class AccountCenterRepository {\n"
            "  AccountCenterRepository(this._api, this._token, this._accountId);\n"
            "  void reset() { final x = (expectedUserId: _accountId); }\n"
            "}\n"
        ),
        "lib/modules/account/providers/account_center_providers.dart": (
            "void check(int? accountId) {\n"
            "  if (accountId == null || accountId <= 0) return;\n"
            "}\n"
        ),
    }
    account_body = (
        "part of 'api.dart';\n"
        "/// Calls `/api/v1/user/overview`.\n"
        "/// It deliberately never returns account `token`, `uuid`, or subscription\n"
        "/// URL. The account subscription is fetched only at the import boundary.\n"
        f"Future<void> sub(String token) async {{ await {subscribe_call}; }}\n"
    )
    if use_parts:
        part_lines = ["part 'api_account.dart';"]
        if extra_part:
            part_lines.append(f"part '{extra_part}';")
            files[f"lib/infrastructure/datasources/panel/{extra_part}"] = (
                "part of '../api.dart';\n// generated part\n"
            )
        files["lib/infrastructure/datasources/panel/api.dart"] = "\n".join(part_lines) + "\n"
        files["lib/infrastructure/datasources/panel/api_account.dart"] = account_body
    else:
        files["lib/infrastructure/datasources/panel/api.dart"] = account_body

    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


class YueLinkNativeContractTest(unittest.TestCase):
    def test_split_dart_parts_and_whitespace_variants_pass(self) -> None:
        for call in (
            "_subscriptionHttp.getRawData('/api/v1/user/getSubscribe', token: token)",
            '_subscriptionHttp.getRawData(\n  "/api/v1/user/getSubscribe",\n  token: token,\n)',
            "getRawData(\n      '/api/v1/user/getSubscribe',\n      token: token,\n    )",
        ):
            with self.subTest(call=call), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _seed_yuelink_fixture(root, subscribe_call=call, use_parts=True)
                validate_yuelink(root, CONTRACT)

    def test_mutations_fail_closed(self) -> None:
        # 1. Missing GET /getSubscribe call site
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_yuelink_fixture(root, subscribe_call="_http.get('/api/v1/user/other')")
            with self.assertRaisesRegex(RuntimeError, "YueLink account subscription verb"):
                validate_yuelink(root, CONTRACT)

        # 2. Retired POST /getSubscribe (both single-line and multiline)
        for bad_post in (
            "_subscriptionHttp.postRawData('/api/v1/user/getSubscribe')",
            "_subscriptionHttp.postRawData(\n      '/api/v1/user/getSubscribe',\n    )",
            "_http.postOneShot('/api/v1/user/getSubscribe')",
        ):
            with self.subTest(bad_post=bad_post), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _seed_yuelink_fixture(
                    root,
                    subscribe_call=(
                        "getRawData('/api/v1/user/getSubscribe'); " + bad_post
                    ),
                )
                with self.assertRaisesRegex(
                    RuntimeError, "YueLink retired account subscription verb"
                ):
                    validate_yuelink(root, CONTRACT)

        # 3. Missing declared part file fails closed instead of silently skipping
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_yuelink_fixture(root)
            (root / "lib/infrastructure/datasources/panel/api_account.dart").unlink()
            with self.assertRaisesRegex(RuntimeError, "required contract file is unavailable"):
                validate_yuelink(root, CONTRACT)

        # 4. Path traversal in part directive is rejected
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = root / "panel/api.dart"
            entry.parent.mkdir(parents=True)
            (root / "escape.dart").write_text("// outside\n", encoding="utf-8")
            entry.write_text("part '../escape.dart';\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "escapes"):
                read_dart_library(entry)

        # 5. Overview credential-free boundary mutation fails closed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_yuelink_fixture(root)
            part = root / "lib/infrastructure/datasources/panel/api_account.dart"
            part.write_text(
                part.read_text(encoding="utf-8").replace(
                    "/api/v1/user/overview", "/api/v1/user/info"
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                RuntimeError, "YueLink credential-free account overview"
            ):
                validate_yuelink(root, CONTRACT)

    def test_live_yuelink_checkout_passes_when_present(self) -> None:
        if not (LIVE_YUELINK / "lib/infrastructure/datasources/panel/api.dart").is_file():
            return
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "validate-native-node-contract.py"),
                "--kind",
                "yuelink",
                "--source",
                str(LIVE_YUELINK),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("verified for yuelink", proc.stdout)


if __name__ == "__main__":
    unittest.main()
