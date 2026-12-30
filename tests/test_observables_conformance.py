"""The ``observables`` section: the kind-based layout molrs writes.

The official codec passes its own suite; adapters broken in named ways --
one that drops unknown keys, one that rewrites an unknown kind -- fail
exactly the cases that pin them. A run that names no modules never judges
an implementation by the draft.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import zarr
from pydantic import ValidationError

import molrec
from molrec.observables.bindings.zarr import ZarrObservablesCodec, ZarrObservableStorage
from molrec.observables.model import ObservableMetaModel, ObservableModel, ObservablesModel


class CodecAdapter(molrec.observables.adapter.ObservableAdapter):
    backends = ("zarr",)
    refusal_types = (ValueError,)

    def write(
        self, model: molrec.observables.model.ObservablesModel, storage: ZarrObservableStorage
    ) -> None:
        ZarrObservablesCodec().write(model, storage)

    def read(self, storage: ZarrObservableStorage) -> Any:
        return ZarrObservablesCodec().read(storage)


class DropsUnknownKeys(CodecAdapter):
    def read(self, storage: ZarrObservableStorage) -> Any:
        model = super().read(storage)
        return molrec.observables.model.ObservablesModel(
            observables={
                name: observable.model_copy(
                    update={
                        "meta": molrec.observables.model.ObservableMetaModel(
                            **{
                                key: getattr(observable.meta, key)
                                for key in molrec.observables.model.ObservableMetaModel.model_fields
                            }
                        )
                    }
                )
                for name, observable in model.observables.items()
            }
        )


class RewritesUnknownKinds(CodecAdapter):
    def read(self, storage: ZarrObservableStorage) -> Any:
        model = super().read(storage)
        return molrec.observables.model.ObservablesModel(
            observables={
                name: observable.model_copy(
                    update={
                        "meta": observable.meta.model_copy(
                            update={
                                "kind": observable.meta.kind
                                if observable.meta.kind in molrec.observables.model.KNOWN_KINDS
                                else "vector"
                            }
                        )
                    }
                )
                for name, observable in model.observables.items()
            }
        )


def _run(adapter: molrec.observables.adapter.ObservableAdapter) -> molrec.report.Report:
    implementation = type(
        "Implementation", (molrec.adapter.Implementation,), {"name": "x", "observables": adapter}
    )()
    return molrec.suite.ConformanceSuite(implementation, modules=["observables"]).run()


def test_the_official_codec_passes_its_own_suite() -> None:
    report = _run(CodecAdapter())
    assert report.ok, report.table()
    passed = {r.case_id for r in report.results if r.direction == "read" and r.status == "pass"}
    assert passed >= {
        f"reject-time-dependent-{label}"
        for label in ("zero", "one", "string-false", "string-true", "null", "missing")
    }


def test_integer_time_flags_are_caught() -> None:
    class IntegerFlags(CodecAdapter):
        def read(self, storage: ZarrObservableStorage) -> Any:
            model = super().read(storage)
            for name, observable in model.observables.items():
                meta = observable.meta
                model.observables[name] = observable.model_copy(
                    update={
                        "meta": meta.model_copy(update={"time_dependent": int(meta.time_dependent)})
                    }
                )
            return model

    failures = _run(IntegerFlags()).failures
    assert any(
        v.kind == "wrong_type" and v.path.endswith("time_dependent")
        for result in failures
        if result.case_id == "scalar-and-vector"
        for v in result.violations
    )


def test_dropping_unknown_keys_is_caught() -> None:
    assert {r.case_id for r in _run(DropsUnknownKeys()).failures} == {
        "unknown-kind-and-keys-preserved"
    }


def test_rewriting_an_unknown_kind_is_caught() -> None:
    assert {r.case_id for r in _run(RewritesUnknownKinds()).failures} == {
        "unknown-kind-and-keys-preserved"
    }


def test_a_default_run_never_judges_by_the_draft() -> None:
    assert "draft/observables" not in molrec.registry.REGISTRY.modules()
    assert "draft/observables" in molrec.registry.REGISTRY.modules(drafts=True)
    implementation = type(
        "Implementation",
        (molrec.adapter.Implementation,),
        {"name": "x", "observables": CodecAdapter()},
    )()
    report = molrec.suite.ConformanceSuite(implementation).run()
    assert {r.module for r in report.results} >= {"observables"}
    assert not any(r.module.startswith("draft/") for r in report.results)


@pytest.fixture
def observable_meta() -> dict:
    path = Path(__file__).resolve().parents[1] / "fixtures/schema/observables/observable-meta"
    meta = json.loads((path / "valid-unknown-kind.json").read_text(encoding="utf-8"))
    assert meta.pop("time_dependent") is False
    return meta


@pytest.mark.parametrize("flag", [False, True])
def test_time_dependent_preserves_boolean_identity(observable_meta, flag, tmp_path) -> None:
    doc = observable_meta | {"time_dependent": flag}
    meta = ObservableMetaModel.model_validate(doc)
    assert meta.time_dependent is flag
    assert ObservableMetaModel.model_validate_json(json.dumps(doc)).time_dependent is flag

    storage = ZarrObservableStorage(tmp_path / "o.mrec")
    codec = ZarrObservablesCodec()
    data = molrec.core.model.ArrayModel(dtype="f64", shape=(2,), values=np.array([1.0, 2.0]))
    section = ObservablesModel(observables={"ir": ObservableModel(meta=meta, data=data)})
    codec.write(section, storage)
    assert storage.root(mode="r")["observables/meta/ir"].attrs["time_dependent"] is flag
    assert codec.read(storage).observables["ir"].meta.time_dependent is flag


@pytest.mark.parametrize(
    "patch",
    [{"time_dependent": x} for x in (0, 1, "false", "true", None)] + [{}],
    ids=["zero", "one", "string-false", "string-true", "null", "missing"],
)
@pytest.mark.parametrize("source", ["python", "json", "zarr"])
def test_time_dependent_requires_a_boolean(observable_meta, patch, source, tmp_path) -> None:
    doc = observable_meta | patch
    if source == "zarr":
        storage = ZarrObservableStorage(tmp_path / "o.mrec")
        codec = ZarrObservablesCodec()
        meta = ObservableMetaModel(**observable_meta, time_dependent=False)
        data = molrec.core.model.ArrayModel(dtype="f64", shape=(2,), values=np.array([1.0, 2.0]))
        codec.write(
            ObservablesModel(observables={"ir": ObservableModel(meta=meta, data=data)}), storage
        )
        attrs = storage.root(mode="r+")["observables/meta/ir"].attrs
        attrs.clear()
        attrs.update(doc)

    with pytest.raises(ValidationError) as exc:
        if source == "python":
            ObservableMetaModel.model_validate(doc)
        elif source == "json":
            ObservableMetaModel.model_validate_json(json.dumps(doc))
        else:
            codec.read(storage)
    assert [error["loc"] for error in exc.value.errors()] == [("time_dependent",)]


def test_time_dependent_requires_a_leading_axis() -> None:
    meta = ObservableMetaModel(kind="scalar", description="energy", time_dependent=True)
    data = molrec.core.model.ArrayModel(dtype="f64", shape=(), values=np.array(-1.5))
    with pytest.raises(ValidationError, match="leading axis"):
        ObservableModel(meta=meta, data=data)


def test_the_layout_is_meta_beside_data(tmp_path) -> None:
    storage = ZarrObservableStorage(tmp_path / "o.mrec")
    energy = molrec.observables.model.ObservableModel(
        meta=molrec.observables.model.ObservableMetaModel(
            kind="scalar", description="total energy", time_dependent=False, unit="eV"
        ),
        data=molrec.core.model.ArrayModel(dtype="f64", shape=(), values=np.array(-1.5)),
    )
    ZarrObservablesCodec().write(
        molrec.observables.model.ObservablesModel(observables={"energy": energy}), storage
    )
    root = zarr.open_group(store=storage.path, mode="r")
    assert dict(root["observables/meta/energy"].attrs) == {
        "kind": "scalar",
        "description": "total energy",
        "time_dependent": False,
        "unit": "eV",
    }
    assert root["observables/energy"].shape == ()
    assert dict(root["meta"].attrs) == {}


def test_an_observables_section_rides_in_a_record(tmp_path) -> None:
    from molrec.core.bindings.zarr import ZarrRecordCodec, ZarrRecordStorage

    storage = ZarrRecordStorage(tmp_path / "r.mrec")
    record = molrec.core.model.RecordModel(
        meta=molrec.core.model.MetaModel(),
        frame=molrec.core.model.FrameModel(),
        observables=molrec.observables.model.ObservablesModel(
            observables={
                "energy": molrec.observables.model.ObservableModel(
                    meta=molrec.observables.model.ObservableMetaModel(
                        kind="scalar", description="e", time_dependent=False
                    ),
                    data=molrec.core.model.ArrayModel(
                        dtype="f64", shape=(1,), values=np.array([1.0])
                    ),
                )
            }
        ),
    )
    ZarrRecordCodec().write(record, storage)
    assert ZarrRecordCodec().read(storage) == record
