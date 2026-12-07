"""Adversarial inputs through the shared Tapir generation and loading boundaries."""

from __future__ import annotations

import json
from decimal import Decimal, localcontext

import pytest

from archicad_mcp.schemas import tapir_source as ts
from archicad_mcp.schemas.github_release import ObservedAssets
from tests.unit.test_direct_updater import LICENSE_BYTES, VERSION_COMMAND, full_command

COMMIT = "a" * 40
COMMON = b'var gSchemaDefinitions = {"ElementType":{"enum":["Wall"]},"A/B":{"type":"number"}};'


def commands(*records: dict[str, object]) -> bytes:
    return (
        b"var gCommands = "
        + json.dumps([{"name": "C", "commands": list(records)}]).encode()
        + b";\r\n"
    )


def build(
    command_js: bytes, common_js: bytes = COMMON, *, cached: bool = False
) -> ts.ValidatedSnapshot:
    return ts.build_snapshot(
        command_js,
        common_js,
        LICENSE_BYTES,
        version="3.1.0",
        commit=COMMIT,
        observed_assets=ObservedAssets((29,), ("windows",)) if cached else None,
    )


def test_generation_preserves_wire_numbers_references_and_command_fields() -> None:
    command = {
        **full_command("Measure", "3.0.0"),
        "inputScheme": {"$ref": "#/A~1B", "maximum": 6.283185307179587, "default": 0.1},
    }
    with localcontext() as context:
        context.prec = 2
        candidate = build(commands(VERSION_COMMAND, command))
    loaded = ts.load_packaged_snapshot(candidate.payload)
    assert loaded.identity.version == "3.1.0"
    assert loaded.identity.upstream_commit == COMMIT
    root = json.loads(candidate.payload, parse_float=Decimal)
    assert root["commands"]["Measure"] == {
        "category": "C",
        "name": "Measure",
        "api": "tapir",
        "version": "3.0.0",
        "description": "Measure description.",
        "parameters": {
            "$ref": "#/A~1B",
            "maximum": Decimal("6.283185307179587"),
            "default": Decimal("0.1"),
        },
        "returns": None,
    }
    assert root["element_types"] == ["Wall"]


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("9007199254740991.0", 9007199254740991),
        ("1.5e2", 150),
        ("5e-324", 5e-324),
    ],
)
def test_exact_number_normalization_is_independent_of_decimal_context(
    literal: str, expected: int | float
) -> None:
    with localcontext() as context:
        context.prec = 2
        value = ts.strict_json_bytes(literal.encode())
    assert type(value) is type(expected)
    assert value == expected


@pytest.mark.parametrize(
    ("literal", "reason"),
    [
        ("9007199254740992", "integer-out-of-range"),
        ("9007199254740993.0", "integer-out-of-range"),
        ("9007199254740992.5", "fractional-out-of-range"),
        ("1.00000000000000001", "fractional-precision-loss"),
        ("1e-324", "fractional-underflow"),
        ("1e999999999999999999999", "numeric-literal-out-of-range"),
        ("1" * 129, "numeric-literal-too-long"),
    ],
)
def test_unsafe_numbers_fail_closed(literal: str, reason: str) -> None:
    with localcontext() as context, pytest.raises(ts.TapirSourceError, match=f"^{reason}$"):
        context.prec = 2
        ts.strict_json_bytes(literal.encode())


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (b"const gCommands = [];", "input-envelope-prefix"),
        (b"var gCommands = [1,2] extra;", "malformed-json"),
        (b"var gCommands = [];evil();", "malformed-json"),
        (b"var gCommands = [];\n\n", "input-envelope-trailing"),
        (b'var gCommands = ["\xff"];', "invalid-utf8"),
        (b'var gCommands = [{"a":1,"a":2}];', "duplicate-json-key"),
        (b"var gCommands = [NaN];", "forbidden-constant:NaN"),
        (b"var gCommands = {};", "input-envelope-container"),
    ],
)
def test_hostile_command_envelopes_never_generate_a_snapshot(source: bytes, reason: str) -> None:
    with pytest.raises(ts.TapirSourceError) as caught:
        build(source)
    assert caught.value.code.startswith(reason)


@pytest.mark.parametrize(
    ("records", "reason"),
    [
        ([VERSION_COMMAND, VERSION_COMMAND], "duplicate-command"),
        ([{**VERSION_COMMAND, "extra": 1}], "command-shape"),
        ([VERSION_COMMAND, full_command("Bad Name", "1.0.0")], "command-name"),
        ([VERSION_COMMAND, full_command("Future", "4.0.0")], "command-version-above-provider"),
        ([full_command("Other", "1.0.0")], "missing-command:GetAddOnVersion"),
        ([{**VERSION_COMMAND, "inputScheme": {"type": "object"}}], "invalid-version-input"),
        (
            [
                {
                    **VERSION_COMMAND,
                    "outputScheme": {
                        "type": "object",
                        "properties": {"version": {"type": "integer"}},
                        "required": ["version"],
                    },
                }
            ],
            "missing-version-output",
        ),
    ],
)
def test_drifted_command_layout_is_refused(records: list[dict[str, object]], reason: str) -> None:
    with pytest.raises(ts.TapirSourceError, match=f"^{reason}$"):
        build(commands(*records))


@pytest.mark.parametrize(
    ("reference", "reason"),
    [
        ("https://example.invalid/schema", "external-reference"),
        ("#/Missing", "dangling-reference"),
        ("#/A~2B", "invalid-json-pointer"),
    ],
)
def test_upstream_references_must_resolve_locally(reference: str, reason: str) -> None:
    command = {**full_command("Measure", "1.0.0"), "inputScheme": {"$ref": reference}}
    with pytest.raises(ts.TapirSourceError, match=f"^{reason}$"):
        build(commands(VERSION_COMMAND, command))


def test_invalid_common_schema_and_duplicate_categories_are_refused() -> None:
    command_js = commands(VERSION_COMMAND)
    with pytest.raises(ts.TapirSourceError, match=r"missing-ElementType-enum"):
        build(command_js, b'var gSchemaDefinitions = {"ElementType":{"enum":["Wall","Wall"]}};')
    with pytest.raises(
        ts.TapirSourceError, match=r"input-envelope-container:common_schema_definitions\.js"
    ):
        build(command_js, b"var gSchemaDefinitions = [];")
    duplicate = command_js.replace(b"}];", b'},{"name":"C","commands":[]}];')
    with pytest.raises(ts.TapirSourceError, match=r"^category-shape$"):
        build(duplicate)


def test_source_and_snapshot_size_are_bounded() -> None:
    with pytest.raises(ts.TapirSourceError, match=r"^input-size:command_definitions\.js$"):
        build(b"x" * (16 * 1024 * 1024 + 1))
    with pytest.raises(ts.TapirSnapshotMetadataError, match=r"^snapshot-size$"):
        ts.load_packaged_snapshot(b" " * (ts.SNAPSHOT_MAX_BYTES + 1))


def encoded(document: dict[str, object]) -> bytes:
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()


def test_packaged_reader_rejects_noncanonical_and_inconsistent_documents() -> None:
    payload = build(commands(VERSION_COMMAND)).payload
    root = json.loads(payload)
    with pytest.raises(ts.TapirSnapshotMetadataError, match=r"^noncanonical_snapshot_bytes$"):
        ts.load_packaged_snapshot(json.dumps(root).encode())
    root["element_types"] = ["Slab"]
    with pytest.raises(ts.TapirSnapshotMetadataError, match=r"^inconsistent_element_types$"):
        ts.load_packaged_snapshot(encoded(root))
    root["element_types"] = ["Wall"]
    root["commands"]["GetAddOnVersion"]["api"] = "native"
    with pytest.raises(ts.TapirSnapshotMetadataError, match=r"^invalid_snapshot_commands$"):
        ts.load_packaged_snapshot(encoded(root))


def test_packaged_reader_enforces_fixed_provenance_without_historical_version_pins() -> None:
    root = json.loads(build(commands(VERSION_COMMAND)).payload)
    metadata = root["_metadata"]
    for field, value, reason in [
        (
            "upstream_repository",
            "https://github.com/other/tapir",
            "invalid_tapir_upstream_repository",
        ),
        ("upstream_tag", "3.1.1", "invalid_tapir_upstream_tag"),
        ("upstream_commit", "not-a-commit", "invalid_tapir_upstream_commit"),
        ("package_path", "../tapir.json", "invalid_tapir_package_path"),
        ("generator", "other-generator", "invalid_tapir_generator"),
        ("license", "Apache-2.0", "invalid_tapir_license"),
        ("inputs", {"command_definitions.js": "bad"}, "invalid_tapir_input_set"),
    ]:
        root["_metadata"] = {**metadata, field: value}
        with pytest.raises(ts.TapirSnapshotMetadataError, match=f"^{reason}"):
            ts.load_packaged_snapshot(encoded(root))


def test_cached_reader_rejects_impossible_asset_provenance() -> None:
    root = json.loads(build(commands(VERSION_COMMAND), cached=True).payload)
    for assets in (
        {"majors": [29, 29], "platforms": ["windows"]},
        {"majors": [True], "platforms": ["windows"]},
        {"majors": [29], "platforms": ["linux"]},
    ):
        root["_metadata"]["observed_assets"] = assets
        with pytest.raises(ts.TapirSnapshotMetadataError, match=r"^invalid_tapir_observed_assets$"):
            ts.validate_snapshot_document(encoded(root))
