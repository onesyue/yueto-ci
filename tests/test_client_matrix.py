"""Offline checks for the client_matrix CLI, plans, and input boundaries."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    from client_matrix import __main__ as cli
    from client_matrix import catalog, configs, material, runner

REF = "f" * 40
MATERIAL = material.Material(
    user_uuid="11111111-1111-4111-8111-111111111111",
    obfs_password="ab" * 16,
    reality_private_key="A" * 43,
    reality_public_key="B" * 43,
    short_id="0123456789abcdef",
)


def untyped_inputs(*values: object) -> tuple[Any, ...]:
    """Pass malformed values across the same boundary as an untyped caller."""
    return values


def invoke(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(args))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class PlanTest(unittest.TestCase):
    def test_validate_only_reports_offline_counts(self) -> None:
        with (
            patch.object(cli, "resolve_client") as resolve,
            patch.object(cli, "generate_material") as generate,
            patch.object(cli, "LiveDialer") as dialer,
        ):
            code, out, err = invoke("validate", "--json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(invoke("--json", "validate"), (code, out, err))
            self.assertEqual(
                out,
                json.dumps(
                    {
                        "command": "validate",
                        "exit_code": 0,
                        "summary": json.loads(invoke("plan", "--json")[1])["summary"],
                    },
                    sort_keys=True,
                ) + "\n",
            )
            self.assertIn("20 of 24", invoke("validate")[1])
            resolve.assert_not_called()
            generate.assert_not_called()
            dialer.assert_not_called()

    def test_bad_protocols_fail_before_expanding_the_plan(self) -> None:
        first = catalog.PROTOCOLS[0]
        for protocols in ((), ("",), (None,), ([],), ("private-value",), (first, first)):
            with self.subTest(protocols=protocols), patch.object(catalog, "PROTOCOLS", protocols):
                for command in ("validate", "plan", "catalog"):
                    code, out, err = invoke(command, "--json")
                    self.assertEqual((code, out), (2, ""))
                    self.assertEqual(json.loads(err)["exit_code"], 2)
                    self.assertIn("protocol", json.loads(err)["error"])
                    self.assertNotIn("private-value", err)

    def test_plan_is_offline_complete_and_stable(self) -> None:
        with (
            patch.object(cli, "resolve_client") as resolve,
            patch.object(cli, "generate_material") as generate,
            patch.object(cli, "LiveDialer") as dialer,
        ):
            result = invoke("plan", "--json")
            self.assertEqual(result, invoke("--json", "plan"))
            self.assertEqual(result, invoke("--json"))
            resolve.assert_not_called()
            generate.assert_not_called()
            dialer.assert_not_called()
        code, out, err = result
        self.assertEqual((code, err), (0, ""))
        doc = json.loads(out)
        self.assertEqual(
            doc["summary"], {"total": 24, "supported": 20, "unsupported": 4}
        )
        self.assertEqual(
            [(cell["client_id"], cell["protocol"]) for cell in doc["plan"]],
            [
                (p.client_id, proto)
                for proto in catalog.PROTOCOLS
                for p in catalog.CLIENTS
            ],
        )
        for cell in doc["plan"]:
            self.assertEqual(cell["group"], catalog.node_group(cell["protocol"]))
            self.assertEqual(bool(cell["reason"]), not cell["supported"])

    def test_catalog_keeps_default_pin_list(self) -> None:
        code, out, err = invoke("catalog")
        self.assertEqual((code, err), (0, ""))
        pins = json.loads(out)
        self.assertIsInstance(pins, list)
        self.assertEqual(len(pins), 4)
        self.assertEqual(out, json.dumps(pins, indent=2) + "\n")
        doc = json.loads(invoke("--json", "catalog")[1])
        self.assertEqual(doc["clients"], pins)
        self.assertEqual(doc["plan"], json.loads(invoke("plan", "--json")[1])["plan"])

    def test_invalid_arguments_do_not_echo_values(self) -> None:
        for args in (["run"], ["plan", "--bad=private-value"], ["private-value"]):
            with self.subTest(args=args):
                code, out, err = invoke("--json", *args)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(json.loads(err)["exit_code"], 2)
                self.assertNotIn("private-value", err)

    def test_invalid_sources_fail_before_fetch(self) -> None:
        valid = "yue-mihomo=private-value"
        cases = [
            [],
            ["broken"],
            ["unknown=private-value"],
            ["xray=private-value"],
            ["yue-mihomo=  "],
            [valid, valid],
            ["yue-mihomo=x\nbad"],
            [valid],
        ]
        with patch.object(cli, "resolve_client") as resolve:
            for items in cases:
                with self.subTest(items=items):
                    opts = [
                        word for item in items for word in ("--source-client", item)
                    ]
                    code, out, err = invoke("fetch", "--json", "--cache", ".", *opts)
                    self.assertEqual((code, out), (2, ""))
                    self.assertTrue(json.loads(err)["error"])
                    self.assertNotIn("private-value", err)
            resolve.assert_not_called()


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        binary = root / "private=binary"
        binary.touch()
        self.output = root / "matrix"
        self.common = ["--cache", tmp.name, "--source-client", f"yue-mihomo={binary}"]
        self.args = [
            "run",
            "--yue-node-ref",
            REF,
            "--node-hy2",
            str(binary),
            "--node-vless",
            str(binary),
            "--output",
            str(self.output),
            *self.common,
        ]
        self.resolve = self.enterContext(
            patch.object(cli, "resolve_client", return_value=binary)
        )
        self.generate = self.enterContext(
            patch.object(cli, "generate_material", return_value=MATERIAL)
        )
        self.dialer = self.enterContext(patch.object(cli, "LiveDialer")).return_value

    def test_fetch_default_is_silent_and_json_omits_paths(self) -> None:
        self.assertEqual(invoke("fetch", *self.common), (0, "", ""))
        code, out, err = invoke("fetch", *self.common, "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["clients"], list(catalog.CLIENTS_BY_ID))
        self.assertNotIn("private=binary", out)
        self.assertEqual(
            self.resolve.call_args.args[2], self.common[-1].partition("=")[2]
        )

    def test_run_summary_matches_disk_and_exit_modes(self) -> None:
        self.dialer.dial.return_value = ("fail", " ".join(MATERIAL.secret_values()))
        self.assertEqual(invoke(*self.args, "--report-only"), (0, "", ""))
        for mode, expected in (("--report-only", 0), ("--strict", 1)):
            with self.subTest(mode=mode):
                code, out, err = invoke(*self.args, mode, "--json")
                self.assertEqual((code, err), (expected, ""))
                doc = json.loads(out)
                self.assertEqual(doc["exit_code"], expected)
                self.assertEqual(doc["report_only"], mode == "--report-only")
                self.assertEqual(
                    doc["summary"],
                    {"pass": 0, "fail": 20, "unsupported": 4, "total": 24},
                )
                report = self.output.with_suffix(".json").read_text(encoding="utf-8")
                self.assertEqual(doc["summary"], json.loads(report)["summary"])
                self.assertEqual(report, json.dumps(json.loads(report), indent=2, sort_keys=True) + "\n")
                self.assertTrue(self.output.with_suffix(".md").is_file())
                self.assertNotIn("cells", doc)
                for secret in MATERIAL.secret_values():
                    self.assertNotIn(secret, out + report)
        self.assertEqual(self.dialer.close.call_count, 3)
        self.dialer.dial.return_value = ("pass", "ready")
        self.assertEqual(invoke(*self.args, "--strict", "--json")[0], 0)

    def test_validation_and_write_errors_are_structured(self) -> None:
        for args in (
            self.args,
            [*self.args, "--strict", "--report-only"],
            [*self.args, "--strict", "--yue-node-ref", "private-value"],
        ):
            code, out, err = invoke(*args, "--json")
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(json.loads(err)["exit_code"], 2)
            self.assertNotIn("private-value", err)
        self.resolve.assert_not_called()
        self.dialer.dial.return_value = ("pass", "ready")
        with patch.object(cli, "write_report", side_effect=OSError("private-value")):
            code, out, err = invoke(*self.args, "--report-only", "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(json.loads(err)["error"], "report write failed")
        self.dialer.close.assert_called_once()

    def test_bad_config_directory_stops_before_download(self) -> None:
        for path in ("../cache", "/tmp/invalid directory", "a" * 190):
            code, out, err = invoke(*self.args, "--cache", path, "--strict", "--json")
            self.assertEqual((code, out), (2, ""))
            self.assertIn("config dir", json.loads(err)["error"])
        self.resolve.assert_not_called()

    def test_infrastructure_timeout_aborts_and_closes_dialer(self) -> None:
        timeout = subprocess.TimeoutExpired("private-value", 10)
        self.dialer.dial.return_value = ("pass", "ready")
        for operation in (self.generate, self.dialer.dial, self.dialer.close):
            self.dialer.reset_mock()
            operation.side_effect = timeout
            code, out, err = invoke(*self.args, "--report-only", "--json")
            self.assertEqual((code, out), (2, ""))
            self.assertIn("timed out", json.loads(err)["error"])
            self.assertNotIn("private-value", err)
            if operation is not self.generate:
                self.dialer.close.assert_called_once()
            if operation is self.dialer.dial:
                self.dialer.dial.assert_called_once()
            operation.side_effect = None


class CatalogAndConfigTest(unittest.TestCase):
    def test_rendered_json_configs_have_stable_keys_and_required_sections(self) -> None:
        for cell in runner.plans():
            if not cell.supported or configs.config_suffix(cell.client_id) != ".json":
                continue
            with self.subTest(cell=cell):
                text, reason = configs.render_client(cell.client_id, cell.protocol, MATERIAL)
                self.assertEqual(reason, "")
                assert text is not None
                data = json.loads(text)
                self.assertEqual(text, json.dumps(data, indent=2, sort_keys=True) + "\n")
                self.assertTrue(data["inbounds"])
                self.assertTrue(data["outbounds"])

    def test_reject_malformed_pins_before_planning(self) -> None:
        release, *_, source = catalog.CLIENTS
        for pins in (
            (),
            (release, release),
            (replace(release, client_id="sing-boz"),),
            (replace(release, repository="../repo"),),
            (replace(release, version=""),),
            (replace(release, binary_name="../binary"),),
            (replace(release, asset="/absolute"),),
            (replace(release, archive="rar"),),
            (replace(release, commit="F" * 40),),
            (replace(release, sha256="g" * 64),),
            (replace(release, speaks_hy2=1),),
            (replace(source, asset="bad"),),
        ):
            with self.subTest(pins=pins), patch.object(cli, "CLIENTS", pins):
                code, out, err = invoke("plan", "--json")
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(json.loads(err)["error"])

    def test_malformed_refs_ports_and_command_paths(self) -> None:
        for ref in (None, 123, b"f" * 40, REF.upper(), REF + "\n"):
            self.assertFalse(catalog.is_commit_ref(ref))
        for port in untyped_inputs(True, 0, -1, 65536, 1.5, "443"):
            with self.assertRaises(ValueError):
                catalog.hop_commands(port)
        for value in ("", "  ", "a\0b", "bad\npath"):
            with self.assertRaises(ValueError):
                catalog.client_argv(value, "xray", "client.json")
            with self.assertRaises(ValueError):
                catalog.node_argv("/bin/node", value)

    def test_unknown_names_are_not_unsupported_cells(self) -> None:
        for protocol in untyped_inputs("", "unknown", "hy2-salamander\n", []):
            self.assertFalse(catalog.client_speaks(catalog.CLIENTS[0], protocol))
            for lookup in (
                catalog.listen_endpoint,
                catalog.node_group,
                catalog.node_profile,
            ):
                with self.assertRaises(KeyError):
                    lookup(protocol)
            with self.assertRaises(KeyError):
                configs.render_client("sing-box", protocol, MATERIAL)
            with self.assertRaises(KeyError):
                configs.render_node(protocol, MATERIAL, "state")
        for client in untyped_inputs("", "unknown", []):
            with self.assertRaises(KeyError):
                configs.config_suffix(client)
            with self.assertRaises(KeyError):
                configs.render_client(client, catalog.PROTOCOL_XHTTP, MATERIAL)

    def test_bad_directories_and_material_are_rejected_before_rendering(self) -> None:
        protocol = catalog.PROTOCOL_HY2_GECKO
        for directory in untyped_inputs(
            None, "", "/tmp/../state", "state\n", "a" * 201
        ):
            with self.assertRaises(ValueError):
                configs.render_node(protocol, MATERIAL, directory)
        for field in (
            "user_uuid",
            "obfs_password",
            "short_id",
            "reality_private_key",
            "reality_public_key",
        ):
            for value in (None, "", 42, "private-value\n"):
                bad = replace(MATERIAL, **{field: value})
                with self.assertRaises(ValueError) as caught:
                    configs.render_client("mihomo", protocol, bad)
                self.assertNotIn("private-value", str(caught.exception))
                with self.assertRaises(ValueError):
                    configs.render_node(protocol, bad, "state")

    def test_bad_dial_status_or_detail_never_counts_as_pass(self) -> None:
        for result in untyped_inputs(([], "private-value"), ("pass", None)):
            cells = runner.execute(runner.plans()[:1], lambda _, result=result: result)
            self.assertEqual(runner.strict_exit(cells), 1)
            self.assertNotIn("private-value", cells[0].detail)


class MaterialTest(unittest.TestCase):
    def test_openssl_timeouts_are_bounded_and_sanitized(self) -> None:
        timeout = subprocess.TimeoutExpired(
            "private-value", 10, output=b"private-value"
        )
        for steps in ([timeout], ["private-value", timeout]):
            with patch.object(subprocess, "check_output", side_effect=steps) as command:
                with self.assertRaisesRegex(RuntimeError, "timed out") as caught:
                    material.generate_material()
                self.assertNotIn("private-value", str(caught.exception))
                self.assertEqual(command.call_count, len(steps))
                for call in command.call_args_list:
                    self.assertTrue(0 < call.kwargs["timeout"] <= 30)
                    self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)

    def test_openssl_failures_do_not_expose_command_or_output(self) -> None:
        for exc in (
            OSError("private-value"),
            subprocess.CalledProcessError(1, "private-value"),
        ):
            with patch.object(subprocess, "check_output", side_effect=exc):
                with self.assertRaisesRegex(RuntimeError, "command failed") as caught:
                    material.generate_material()
                self.assertNotIn("private-value", str(caught.exception))

    def test_parse_exact_sections_and_optional_private_padding(self) -> None:
        raw = bytes(range(32))
        key = raw.hex(":")
        text = f"X25519 Private-Key:\npriv:\n  00:{key}\npub:\n  {key}\n"
        self.assertEqual(material._split_key_text(text), (raw, raw))
        for bad in untyped_inputs(
            None,
            "",
            f"priv:\n{key}",
            f"pub:\n{key}\npriv:\n{key}",
            "X25519 Private-Key:\n" + text,
            text.replace("priv:", "priv:\npriv:"),
            text.replace("00:", "zz:", 1),
            text.replace("00:", "ab:", 1),
            text.replace("pub:", "pub:\nextra!"),
            text + "pub:\n",
            text + "01",
            text[:-4],
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(RuntimeError, "parse failed"),
            ):
                material._split_key_text(bad)
