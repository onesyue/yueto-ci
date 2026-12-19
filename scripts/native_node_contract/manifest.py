"""Strict JSON decoding for contract manifests and workflow receipts."""

import json


class ManifestError(ValueError):
    """The input is not a valid contract document."""


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ManifestError("duplicate JSON field")
    return fields


def _invalid_number(_value: str) -> None:
    raise ManifestError("non-finite JSON number")


def parse_manifest(text: str):
    try:
        return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ManifestError("malformed JSON manifest") from exc
