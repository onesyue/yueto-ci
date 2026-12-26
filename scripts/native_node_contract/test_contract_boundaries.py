"""Offline boundary checks for native contract fragments, proto pins and trust roots."""

import json
from pathlib import Path

import pytest

from . import fragments, proto, trust


def test_missing_fragments_keep_declaration_order_and_line_boundaries():
    text = "valid\t  field\njoined\nwords\ntruncated"
    with pytest.raises(RuntimeError) as error:
        fragments.require(
            text, ["truncated suffix", "valid field", "joined words"], "fixture"
        )
    assert str(error.value) == (
        "fixture is missing native contract fragments: "
        "['truncated suffix', 'joined words']"
    )


@pytest.mark.parametrize(
    "guard", [fragments.require, fragments.forbid, fragments.forbid_casefold]
)
@pytest.mark.parametrize("invalid", ["null", "12", "{}", "[]"])
def test_non_string_fragment_cannot_silently_pass(guard, invalid):
    with pytest.raises((TypeError, RuntimeError)):
        guard("active", [json.loads(invalid)], "fixture")


@pytest.mark.parametrize("patterns", [("*.go", "a.*"), ("a.*", "*.go")])
def test_package_and_tree_use_sorted_distinct_runtime_files(tmp_path, patterns):
    for name in ("z.go", "a_test.go", "a.go"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    excluded = ("_test.go",)
    assert (
        fragments.read_package(tmp_path, "*.go", min_files=2, exclude_suffixes=excluded)
        == "a.go\nz.go"
    )

    nested = tmp_path / "b"
    nested.mkdir()
    (nested / "a.go").write_text("nested", encoding="utf-8")
    assert (
        fragments.read_tree(tmp_path, patterns, min_files=3, exclude_suffixes=excluded)
        == "a.go\nnested\nz.go"
    )
    with pytest.raises(RuntimeError, match=r"matched 3 file\(s\) \(floor 4\)"):
        fragments.read_tree(tmp_path, patterns, min_files=4, exclude_suffixes=excluded)


@pytest.mark.parametrize(
    ("record", "error"),
    [
        ("# no pin", "exactly one"),
        ("f" * 64 + "  yuenode.proto", "must pin"),
        ("F" * 64 + "  yuenode/v1/yuenode.proto", "lowercase SHA-256"),
        ("a" * 63 + "  yuenode/v1/yuenode.proto", "lowercase SHA-256"),
    ],
)
def test_malformed_proto_pin(tmp_path, record, error):
    pin = tmp_path / proto.PROTO_DIGEST_PATH
    pin.parent.mkdir()
    pin.write_text(record + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=error):
        proto.canonical_digest(tmp_path)


@pytest.mark.parametrize(
    ("missing", "error"),
    [
        ("keys", r"trust_plane\.keys must name at least one key"),
        ("roster", "plane roster names unknown key roster"),
    ],
)
def test_missing_anchor_fails_before_source_scan(tmp_path, missing, error):
    policy = Path(__file__).resolve().parents[2] / "native-node-contract.json"
    contract = json.loads(policy.read_text(encoding="utf-8"))
    trust.validate_contract_core(contract)
    plane = contract["trust_plane"]
    if missing == "keys":
        del plane["keys"]
    else:
        del plane["keys"]["roster"]
    with pytest.raises(RuntimeError, match=error):
        trust.validate_trust("yuelink", tmp_path, contract)


@pytest.mark.parametrize(
    ("snippet", "ok"),
    [
        ("if (payload['contract_version'] != 8) { throw err; }", True),
        ("if (payload['contract_version'] is! int || payload['contract_version'] < 8) { throw err; }", True),
        ("if (payload['contract_version'] <= 7) { throw err; }", True),
        ("const int _kMinContract = 8;\nif (payload['contract_version'] < _kMinContract) { throw err; }", True),
        ("final cv = payload['contract_version'];\nif (cv is! int || cv < 8) { throw err; }", True),
        ("if (payload['contract_version'] != 9) { throw err; }", False),
        ("if (payload['contract_version'] < 9) { throw err; }", False),
        ("if (payload['contract_version'] < 7) { throw err; }", False),
        ("if (payload['schema_version'] != 1) { throw err; }", False),
    ],
)
def test_yuelink_capabilities_contract_version_guard(snippet, ok):
    if ok:
        trust._check_yuelink_capabilities_version(snippet)
    else:
        with pytest.raises(RuntimeError, match="contract_version|CapabilitiesContract"):
            trust._check_yuelink_capabilities_version(snippet)


@pytest.mark.parametrize(
    ("board_const", "payload_line", "ok"),
    [
        ("CapabilitiesContract = 8", '"contract_version": int64(CapabilitiesContract),', True),
        ("CapabilitiesContract = 9", '"contract_version": CapabilitiesContract,', True),
        ("CapabilitiesContract = 7", '"contract_version": int64(CapabilitiesContract),', False),
        ("CapabilitiesContract = 10", '"contract_version": int64(CapabilitiesContract),', False),
        ('CapabilitiesContract = "8"', '"contract_version": int64(CapabilitiesContract),', False),
        ("CapabilitiesContract = 8", '"contract_version": int64(9),', False),
    ],
)
def test_yueboard_capabilities_contract_version_guard(board_const, payload_line, ok):
    policy = Path(__file__).resolve().parents[2] / "native-node-contract.json"
    contract = json.loads(policy.read_text(encoding="utf-8"))
    source = f"const (\n\t{board_const}\n)\nvar p = map[string]any{{\n\t{payload_line}\n}}\n"
    if ok:
        trust._check_yueboard_capabilities_version(source, contract)
    else:
        with pytest.raises(RuntimeError, match="CapabilitiesContract|contract_version"):
            trust._check_yueboard_capabilities_version(source, contract)
