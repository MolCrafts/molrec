"""Identity pins from docs/spec/method.md and the classical method golden."""

import json
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from pydantic import ValidationError

from molrec.compare import diff
from molrec.core.bindings.zarr import ZarrRecordCodec, ZarrRecordStorage
from molrec.core.model import MethodModel, RecordModel, document

BASE = json.loads(
    (
        Path(__file__).resolve().parents[2] / "fixtures/schema/core/method/valid-classical.json"
    ).read_text(encoding="utf-8")
)
PRODUCER_KEYS = [
    {},
    {"order": None},
    {"stages": None},
    {"order": None, "stages": None},
    {"order": 3, "stages": [True, None, 1.25]},
    {"order": {"x": [False, 0]}, "stages": {"raw": "opaque"}},
    {"order": "producer", "stages": False},
    {"order": ["a"], "stages": {"a": {"type": "workflow", "order": None}}},
]
WORKFLOW = BASE | {"type": "workflow"}
NESTED = WORKFLOW | {
    "order": ["z", "a"],
    "stages": {"a": BASE, "z": BASE | {"type": "ml", "order": None, "stages": 0.125}},
}
METHODS = [BASE | keys for keys in PRODUCER_KEYS] + [
    NESTED,
    BASE | {"type": "electronic_structure"},
]


@pytest.mark.parametrize("source", METHODS)
def test_method_round_trip(source: dict, tmp_path: Path) -> None:
    # Sorted JSON distinguishes booleans, integers and floats even when Python equates them.
    expected = json.dumps(source, sort_keys=True, allow_nan=False)
    method = MethodModel.model_validate(source)
    encoded = method.model_dump_json()
    restored = MethodModel.model_validate_json(encoded)
    record = RecordModel(meta={}, status={"state": "running"}, method=method)
    storage = ZarrRecordStorage(tmp_path / "record.mrec")
    codec = ZarrRecordCodec()
    codec.write(record, storage)
    for actual in (
        document(method),
        json.loads(encoded),
        document(restored),
        record.model_dump()["method"],
        dict(storage.root(mode="r")["method"].attrs),
        document(codec.read(storage).method),
        source,
    ):
        assert json.dumps(actual, sort_keys=True, allow_nan=False) == expected


@pytest.mark.parametrize("source", METHODS)
def test_method_native_attributes(source: dict) -> None:
    native = SimpleNamespace(**source)
    if native.type == "workflow":
        native.stages = {key: SimpleNamespace(**stage) for key, stage in native.stages.items()}
    assert diff(MethodModel.model_validate(source), native) == ()
    method = MethodModel.model_validate(native, from_attributes=True)
    assert document(method) == source
    if "order" not in source:
        assert method.order is None
    if "stages" not in source:
        assert method.stages is None


@pytest.mark.parametrize("key", ["order", "stages"])
def test_diff_distinguishes_null_from_absent(key: str) -> None:
    absent = MethodModel.model_validate(BASE)
    present = MethodModel.model_validate(BASE | {key: None})
    assert diff(present, SimpleNamespace(**BASE)) == diff(present, absent)
    assert diff(absent, SimpleNamespace(**BASE, **{key: None})) == diff(absent, present)
    assert [(v.kind, v.path) for v in diff(present, absent)] == [("missing_key", f"/{key}")]
    assert [(v.kind, v.path) for v in diff(absent, present)] == [("unexpected_key", f"/{key}")]


INVALID_SHAPES = [
    {"order": []},
    {"stages": {}},
    {"order": None, "stages": {}},
    {"order": [], "stages": None},
    {"order": "a", "stages": {"a": BASE}},
    {"order": [1], "stages": {"1": BASE}},
    {"order": [], "stages": []},
    {"order": ["a", "a"], "stages": {"a": BASE}},
    {"order": ["a"], "stages": {"a": {"type": "ml"}}},
]


def test_workflow_recurses_only_into_workflow_stages() -> None:
    outer = WORKFLOW | {"order": ["run"], "stages": {"run": NESTED}}
    method = MethodModel.model_validate(outer)
    assert method.stages["run"].stages["z"].type == "ml"
    assert document(method) == outer

    method_schema = jsonschema.Draft202012Validator(MethodModel.model_json_schema())
    record_schema = jsonschema.Draft202012Validator(RecordModel.model_json_schema())
    record = {"meta": {}, "status": {"state": "running"}, "method": outer}
    method_schema.validate(outer)
    record_schema.validate(record)
    for keys in INVALID_SHAPES:
        invalid = outer | {"stages": {"run": WORKFLOW | keys}}
        with pytest.raises(ValidationError):
            MethodModel.model_validate(invalid)
        assert not method_schema.is_valid(invalid), keys
        assert not record_schema.is_valid(record | {"method": invalid}), keys


@pytest.mark.parametrize("order", [[], ["a", "unknown"]])
def test_nested_workflow_order_must_match_stage_ids(order: list[str]) -> None:
    child = WORKFLOW | {"order": order, "stages": {"a": BASE}}
    with pytest.raises(ValidationError, match="disagree"):
        MethodModel.model_validate(WORKFLOW | {"order": ["run"], "stages": {"run": child}})


# docs/spec/method.md permits custom types only under their exact meta.modules key.
DOCKING = BASE | {
    "type": "docking",
    "order": None,
    "stages": {"opaque": BASE | {"type": "undeclared"}},
    "scores": [True, 0, 1.25],
}
SCREEN = WORKFLOW | {"order": ["dock"], "stages": {"dock": DOCKING}}
PIPELINE = WORKFLOW | {
    "order": ["prepare", "screen"],
    "stages": {"prepare": BASE, "screen": SCREEN},
}


@pytest.mark.parametrize("source", [DOCKING, PIPELINE], ids=["root", "nested"])
@pytest.mark.parametrize("meta", [{}, {"modules": {"Docking": {}}}], ids=["absent", "wrong-name"])
def test_custom_method_requires_its_module(source: dict, meta: dict, tmp_path: Path) -> None:
    method = MethodModel.model_validate(source)
    record = {"meta": meta, "method": method, "status": {"state": "running"}}
    with pytest.raises(ValidationError, match="docking"):
        RecordModel.model_validate(record)

    declared = {"modules": {"docking": {"score": "affinity"}}}
    valid = RecordModel.model_validate(record | {"meta": declared})
    storage = ZarrRecordStorage(tmp_path / "record.mrec")
    codec = ZarrRecordCodec()
    codec.write(valid, storage)
    restored = codec.read(storage)
    assert document(restored.meta) == declared
    assert json.dumps(document(restored.method), sort_keys=True) == json.dumps(
        source, sort_keys=True
    )

    storage.root(mode="r+")["meta"].attrs.put(meta)
    with pytest.raises(ValidationError, match="docking"):
        codec.read(storage)
