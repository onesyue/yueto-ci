"""The retired three-stage panel deployer may be absent.

When scripts/deploy-yueboard-panel.sh still exists, the frozen retirement
marker stays mandatory. Once that file is gone, scripts/panel-deploy.sh is
the native one-phase deployer and must still read signed release.yaml.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from native_node_contract.fragments import FragmentMismatch  # noqa: E402
from native_node_contract.yueops import _validate_yueops_account  # noqa: E402


IDENTITY = {
    "devices_endpoint": "/api/v1/devices",
    "reset_endpoint": "/api/v1/reset",
    "reset_identity_field": "device_key",
}

WIDGET = "\n".join((
    "function scParseDevices(response)",
    "var countFloor = Math.max(onlineRows, data.shared_online ? 1 : 0);",
    IDENTITY["devices_endpoint"],
    IDENTITY["reset_endpoint"],
    IDENTITY["reset_identity_field"],
    "data.applied_user_ids.length === 1",
    "data.applied_user_ids[0] === expectedUserId",
    "/api/client/account/overview",
))


def _sources() -> dict[str, object]:
    return {
        "migrator": 'nodes[1]["kernel"] != "hysteria"\n',
        "ai_runtime": 'raise RuntimeError("yue_ai cursor provider is not configured")\n',
        "widget": WIDGET,
        "widget_source": WIDGET,
        "widget_test": "\n".join((
            "test_identity_rows_and_network_projection_are_not_added_together",
            "test_network_projection_is_authoritative_and_identities_contract_is_strict",
            "test_widget_loads_only_the_credential_free_account_projection",
        )),
        "account_api": "\n".join((
            "immutable_user_id = user.get('id')",
            "immutable_user_id != user_id",
            "'user_id':                  immutable_user_id",
        )),
        "identity": IDENTITY,
    }


class PanelDeployerContract(unittest.TestCase):
    def setUp(self) -> None:
        holding = TemporaryDirectory()
        self.addCleanup(holding.cleanup)
        self.root = Path(holding.name)
        (self.root / "scripts").mkdir()

    def test_present_retired_script_keeps_the_frozen_marker(self) -> None:
        script = self.root / "scripts/deploy-yueboard-panel.sh"
        script.write_text("# RETIRED (P2 §4 A3 — frozen three-stage deployer\n", encoding="utf-8")
        _validate_yueops_account(self.root, _sources())

    def test_present_retired_script_without_marker_still_fails(self) -> None:
        script = self.root / "scripts/deploy-yueboard-panel.sh"
        script.write_text("#!/bin/bash\necho still live\n", encoding="utf-8")
        with self.assertRaisesRegex(FragmentMismatch, "retired YueBoard deployer"):
            _validate_yueops_account(self.root, _sources())

    def test_absent_retired_script_accepts_native_one_phase_deployer(self) -> None:
        native = self.root / "scripts/panel-deploy.sh"
        native.write_text("#!/bin/bash\n# apply signed release.yaml\n", encoding="utf-8")
        _validate_yueops_account(self.root, _sources())

    def test_absent_retired_script_requires_the_native_deployer(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "panel-deploy.sh"):
            _validate_yueops_account(self.root, _sources())

    def test_native_deployer_must_read_signed_release_yaml(self) -> None:
        native = self.root / "scripts/panel-deploy.sh"
        native.write_text("#!/bin/bash\necho unsigned\n", encoding="utf-8")
        with self.assertRaisesRegex(FragmentMismatch, "one-phase YueBoard deployer"):
            _validate_yueops_account(self.root, _sources())


if __name__ == "__main__":
    unittest.main()
