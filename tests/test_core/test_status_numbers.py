"""Numeric domains from docs/spec/status.md and the running status golden."""

import json
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from molrec.core.bindings.zarr import ZarrRecordCodec, ZarrRecordStorage
from molrec.core.model import RecordModel, StatusModel, document

GOLDEN = Path(__file__).resolve().parents[2] / "fixtures/schema/core/status/valid-running.json"
RUNNING = json.loads(GOLDEN.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "source",
    [
        {"state": "running", "x_note": None},
        *[
            RUNNING
            | {
                "epoch": epoch,
                "global_step": step,
                "progress": {"samples": 2**53 + 1, "delta": -3, "loss": -0.125, "scale": 2.0},
                "x_vendor": [True, "3", None],
            }
            for epoch, step in ((0, 3), (3, 0))
        ],
    ],
)
def test_status_numbers_round_trip(source: dict[str, object], tmp_path: Path) -> None:
    # JSON distinguishes 2 from 2.0 and true from 1 even when Python equates them.
    expected = json.dumps(source, sort_keys=True)
    record = RecordModel.model_validate({"meta": {}, "status": source})
    storage = ZarrRecordStorage(tmp_path / "record.mrec")
    codec = ZarrRecordCodec()
    codec.write(record, storage)
    for status in (
        StatusModel.model_validate(source),
        StatusModel.model_validate_json(expected),
        record.status,
        RecordModel.model_validate_json(record.model_dump_json()).status,
        codec.read(storage).status,
    ):
        assert status is not None
        assert json.dumps(document(status), sort_keys=True) == expected


@pytest.mark.parametrize(
    "field, bad",
    [(key, value) for key in ("epoch", "global_step") for value in (-1, 2.0, 1.5, True, False, "2")]
    + [(key, None) for key in ("epoch", "global_step", "progress")]
    + [
        ("progress", {"samples": 1, "delta": value})
        for value in (True, False, "2", "-0.5", None, float("nan"), float("inf"), -float("inf"))
    ],
)
def test_status_refuses_invalid_numbers(field: str, bad: object) -> None:
    source = RUNNING | {field: bad}
    with pytest.raises(ValidationError, match=field):
        StatusModel.model_validate(source)
    with pytest.raises(ValidationError, match=field):
        StatusModel.model_validate_json(json.dumps(source))
    with pytest.raises(ValidationError, match=field):
        RecordModel.model_validate({"meta": {}, "status": source})


def test_progress_refuses_numpy_boolean() -> None:
    with pytest.raises(ValidationError, match="progress"):
        StatusModel.model_validate(RUNNING | {"progress": {"done": np.bool_(True)}})
