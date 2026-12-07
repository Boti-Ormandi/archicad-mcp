"""Registry checks for untrusted schemas and externally meaningful documentation."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from archicad_mcp.schemas.registry import (
    CapabilityView,
    ProviderSnapshot,
    SchemaRegistryError,
    ViewStatus,
    load_provider_snapshot,
)


def load_native(
    commands: dict[str, Any],
    definitions: dict[str, Any] | None = None,
    *,
    provenance: tuple[str, ...] = ("fixture:native",),
) -> ProviderSnapshot:
    return load_native_bytes(
        json.dumps({"commands": commands, "$defs": definitions or {}}).encode(),
        provenance=provenance,
    )


def load_native_bytes(
    payload: bytes, *, provenance: tuple[str, ...] = ("fixture:native",)
) -> ProviderSnapshot:
    return load_provider_snapshot(
        payload,
        provider="native",
        provider_version="1.0",
        distribution="fixture-native",
        provenance=provenance,
    )


def load_tapir(commands: dict[str, Any], definitions: dict[str, Any]) -> ProviderSnapshot:
    return load_provider_snapshot(
        json.dumps({"commands": commands, "common_schemas": definitions}).encode(),
        provider="tapir",
        provider_version="1.0",
        distribution="fixture-tapir",
        provenance=("fixture:tapir",),
    )


def view(
    native: ProviderSnapshot, tapir: ProviderSnapshot | None = None, *, target: str = "target-a"
) -> CapabilityView:
    return CapabilityView(
        native=native,
        tapir=tapir,
        target_identity=target,
        status=ViewStatus.TAPIR_AVAILABLE if tapir is not None else ViewStatus.TAPIR_UNAVAILABLE,
    )


def test_native_ingress_rejects_malformed_and_unsafe_json() -> None:
    for payload, code in (
        (b'{"commands":{"A":{"x":"\xff"}},"$defs":{}}', "malformed_utf8"),
        (b'{"commands":', "malformed_json"),
        (b'{"commands":{"A":{},"A":{}},"$defs":{}}', "duplicate_json_name"),
        (b'{"commands":{"A":{"x":1.00000000000000001}},"$defs":{}}', "fractional-precision-loss"),
        (b'{"commands":{"A":{"x":NaN}},"$defs":{}}', "nonfinite_not_allowed"),
        (b'{"commands":{"A":{"x":"\\ud800"}},"$defs":{}}', "surrogate_not_allowed"),
        (b'{"commands":{"A":[]},"$defs":{}}', "malformed_provider_shape"),
        (b'{"commands":{"A":{}},"$defs":[]}', "malformed_provider_shape"),
        (b'{"commands":{"":{}},"$defs":{}}', "empty_command_name"),
    ):
        with pytest.raises(SchemaRegistryError) as caught:
            load_native_bytes(payload)
        assert caught.value.code == code


def test_references_fail_closed_in_commands_and_transitive_definitions() -> None:
    for reference, code in (
        ("https://example.invalid/schema.json", "unsupported_reference"),
        ("#/$defs/A~2B", "unsupported_reference"),
        (1, "invalid_ref_type"),
        ("#/$defs/Missing", "dangling_local_reference"),
    ):
        with pytest.raises(SchemaRegistryError) as caught:
            load_native({"A": {"returns": {"$ref": reference}}})
        assert caught.value.code == code

    for reference, code in (
        ("#/$defs/Later", "dangling_local_reference"),
        ("other.json#/$defs/X", "unsupported_reference"),
    ):
        with pytest.raises(SchemaRegistryError) as caught:
            load_native(
                {"A": {"returns": {"$ref": "#/$defs/First"}}},
                {"First": {"properties": {"x": {"$ref": reference}}}},
            )
        assert caught.value.code == code


def test_resolution_changing_keywords_fail_closed() -> None:
    with pytest.raises(SchemaRegistryError, match="unsupported_schema_resolution_keyword"):
        load_native({"A": {"parameters": {"$id": "https://example.invalid/schema"}}})
    with pytest.raises(SchemaRegistryError, match="unsupported_schema_resolution_keyword"):
        load_native(
            {"A": {"returns": {"$ref": "#/$defs/Reachable"}}},
            {"Reachable": {"allOf": [{"$dynamicRef": "#node"}]}},
        )


def test_colliding_provider_names_pointer_escaping_and_ref_siblings_are_preserved() -> None:
    name = "A/B~C"
    encoded = "A~1B~0C"
    native = load_native(
        {"Use": {"returns": {"$ref": f"#/$defs/{encoded}", "description": "sibling stays"}}},
        {name: {"const": "native"}},
    )
    tapir = load_tapir(
        {"Use": {"returns": {"$ref": f"#/{encoded}", "description": "sibling stays"}}},
        {name: {"const": "tapir"}},
    )
    registry = view(native, tapir)
    assert [item["id"] for item in registry.browse(10)["capabilities"]] == [
        "native:Use",
        "tapir:Use",
    ]
    for provider in ("native", "tapir"):
        document = registry.get(f"{provider}:Use")
        assert document["command"]["returns"] == {
            "$ref": f"#/$defs/{encoded}",
            "description": "sibling stays",
        }
        assert document["$defs"] == {name: {"const": provider}}


def test_transitive_and_cyclic_closure_has_no_depth_cutoff() -> None:
    definitions = {f"D{index}": {"next": {"$ref": f"#/D{(index + 1) % 32}"}} for index in range(32)}
    snapshot = load_tapir({"Walk": {"returns": {"$ref": "#/D0"}}}, definitions)
    document = view(load_native({"Native": {}}), snapshot).get("tapir:Walk")
    assert set(document["$defs"]) == set(definitions)
    assert document["command"]["returns"] == {"$ref": "#/$defs/D0"}
    assert document["$defs"]["D31"]["next"] == {"$ref": "#/$defs/D0"}


def test_document_fields_and_batch_retrieval_are_immutable_to_callers() -> None:
    command = {
        "category": "Custom",
        "description": "Preserve every field",
        "parameters": {"$ref": "#/$defs/D"},
        "example": {"alpha": 1},
        "examples": [{"beta": 2}],
        "notes": "important note",
        "future_field": {"nested": [1, 2, 3]},
    }
    registry = view(
        load_native(
            {"Preserve": command, "Other": {}},
            {"D": {"type": "string"}, "Unused": {"type": "number"}},
        )
    )
    batch = registry.get_many(["native:Other", "missing:X", "native:Preserve"])
    assert [doc["id"] for doc in batch["documents"]] == ["native:Other", "native:Preserve"]
    assert batch["missing"] == ["missing:X"]
    document = batch["documents"][1]
    assert document["command"] == command
    assert document["$defs"] == {"D": {"type": "string"}}
    document["command"]["future_field"]["nested"].clear()
    document["$defs"]["D"]["type"] = "integer"
    exact = registry.get("native:Preserve")
    assert exact["command"] == command
    assert exact["$defs"] == {"D": {"type": "string"}}
    with pytest.raises(SchemaRegistryError, match="duplicate_capability_id"):
        registry.get_many(["native:Preserve", "native:Preserve"])


def test_browse_and_document_digests_are_bound_to_source_and_view() -> None:
    commands = {f"C{index}": {"description": f"command {index}"} for index in range(7)}
    payload = json.dumps({"commands": commands, "$defs": {}}).encode()
    snapshot = load_native_bytes(payload, provenance=("first", "second"))
    registry = view(snapshot)
    first = registry.browse(2)
    cursor = first["next_cursor"]
    rows = list(first["capabilities"])
    while cursor:
        page = registry.browse(2, cursor)
        rows.extend(page["capabilities"])
        cursor = page["next_cursor"]
    assert [item["id"] for item in rows] == [f"native:{name}" for name in sorted(commands)]
    assert registry.browse(100_000)["capabilities"] == rows
    document = registry.get("native:C0")
    encoded = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    assert rows[0]["document_sha256"] == hashlib.sha256(encoded).hexdigest()
    assert document["source_sha256"] == hashlib.sha256(payload).hexdigest()

    repeated = view(load_native_bytes(payload, provenance=("first", "second")))
    assert repeated.browse(7) == registry.browse(7)
    for changed in (
        view(load_native_bytes(payload + b" ", provenance=("first", "second"))),
        view(load_native_bytes(payload, provenance=("second", "first"))),
        view(snapshot, target="target-b"),
    ):
        with pytest.raises(SchemaRegistryError, match="cursor_view_mismatch"):
            changed.browse(2, first["next_cursor"])
    for changed in (
        view(load_native_bytes(payload + b" ", provenance=("first", "second"))),
        view(load_native_bytes(payload, provenance=("second", "first"))),
    ):
        row = changed.browse(1)["capabilities"][0]
        assert row["id"] == rows[0]["id"]
        assert row["document_sha256"] != rows[0]["document_sha256"]
    for raw_offset in ("0", "999", "9" * 5001, "\u0661"):
        with pytest.raises(SchemaRegistryError, match="malformed_cursor_offset"):
            registry.browse(2, f"{registry.revision}:{raw_offset}")


def test_intent_search_finds_typo_and_referenced_schema_terms_with_stable_ties() -> None:
    registry = view(
        load_native(
            {
                "CreateConcreteWall": {
                    "category": "Element Creation",
                    "description": "Create a concrete wall element",
                    "parameters": {
                        "properties": {
                            "profileName": {"description": "profile name", "type": "string"},
                            "material": {"$ref": "#/$defs/MaterialKind"},
                        }
                    },
                },
                "SharedA": {"description": "shared intent"},
                "SharedB": {"description": "shared intent"},
            },
            {"MaterialKind": {"enum": ["Concrete", "Brick", "ReinforcedConcrete"]}},
        )
    )
    for query in ("create concrete wall", "conrete wall", "profile name", "reinforced concrete"):
        assert registry.search(query)["results"][0]["id"] == "native:CreateConcreteWall"
    assert [row["id"] for row in registry.search("shared intent")["results"]] == [
        "native:SharedA",
        "native:SharedB",
    ]
    assert registry.search("!!! ___")["results"] == []
