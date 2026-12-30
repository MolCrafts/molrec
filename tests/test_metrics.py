"""Logical events from docs/spec/metrics.md and the run-minimal golden."""

import json
import math
import sys

import pytest
from pydantic import TypeAdapter, ValidationError
from scripts.pin_metrics_events import pin

from molrec.core.model import MetaModel
from molrec.metrics import MetricEvent, MetricSeries

PIN = pin()
ONE, TWO, EVAL = PIN["events"]


def test_golden():
    series = MetricSeries(meta=MetaModel(), writer=True)
    assert not series
    for event in PIN["events"]:
        series.add(event)
    assert list(series) == ["train/loss", "eval/MAE"]
    points = [point for group in series.values() for point in group]
    assert [p.model_dump(exclude_unset=True) for p in points] == PIN["events"]
    assert [(p.step, p.value) for p in points] == [(1, 0.5), (2, 0.25), (2, 0.1)]


@pytest.mark.parametrize("field", ["type", "key", "wall_time", "value"])
def test_required(field):
    event = ONE | {"type": "histogram", "value": None}
    del event[field]
    with pytest.raises(ValueError):
        MetricEvent(**event)


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("type", [None, 1, ""]),
        ("key", ["", "\ud800", None, 42]),
        ("step", PIN["invalid_steps"]),
        ("tags", [None, [], "label", {1: "x"}]),
        (
            "wall_time",
            [
                "2026-08-04T12:00:00",
                "2026-08-04T12:00:00+02",
                "2026-08-04T12:00:00-01:60",
                "2026-02-30T12:00:00Z",
                0,
            ],
        ),
        ("value", PIN["invalid_scalars"] + [math.nan, math.inf, -math.inf, 10**400]),
    ],
)
def test_invalid_field_is_atomic(field, invalid):
    series = MetricSeries(writer=True)
    for value in invalid:
        with pytest.raises(ValueError):
            series.add(ONE | {field: value})
        assert not series
    series.add(ONE | {"key": "TRAIN/loss"})


@pytest.mark.parametrize("value", [-0.0, sys.float_info.max, 5e-324, 2**53 + 2])
def test_f64(value):
    point = MetricEvent(**(ONE | {"value": value}))
    assert isinstance(point.value, float)
    assert point.value == value
    assert math.copysign(1, point.value) == math.copysign(1, value)


@pytest.mark.parametrize("kind", ["scalar", "histogram"])
def test_replace_whole_event_at_first_position(kind):
    series = MetricSeries()
    events = [
        TWO | {"type": kind, "tags": {"old": True}},
        ONE | {"type": kind},
        TWO
        | {
            "type": kind,
            "tags": {"new": [1]},
            "wall_time": "2026-08-04T02:01:00+02:00",
            "value": 0.125 if kind == "scalar" else {"bins": [1, 2]},
        },
    ]
    for event in events:
        series.add(event)
        series.add(EVAL)
    points = series["train/loss"]
    assert [p.step for p in points] == [2, 1]
    assert [p.model_dump(exclude_unset=True) for p in points] == [
        events[i] for i in PIN["retained_indices"]
    ]
    series.add(TWO | {"type": kind})
    assert "tags" not in series["train/loss"][0].model_dump(exclude_unset=True)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_replacement_and_reuse(token):
    series = MetricSeries()
    series.add(ONE)
    event = ONE | {"value": token}
    series.add(event)
    (point,) = series["train/loss"]
    assert math.isnan(point.value) if token == "NaN" else point.value == float(token)
    series.add(point)
    assert json.loads(series["train/loss"][0].model_dump_json(exclude_unset=True)) == event
    series.add(ONE)
    assert series["train/loss"] == (MetricEvent(**ONE),)


@pytest.mark.parametrize("writer", [True, False])
@pytest.mark.parametrize("stepped", [True, False])
def test_series_consistency(writer, stepped):
    series = MetricSeries(writer=writer)
    plain = {k: v for k, v in ONE.items() if k != "step"}
    event, other = (ONE, plain) if stepped else (plain, ONE)
    series.add(event)
    series.add(event)
    with pytest.raises(ValueError, match="step"):
        series.add(other)
    with pytest.raises(ValueError, match="type"):
        series.add(event | {"type": "histogram"})
    assert series["train/loss"] == (MetricEvent(**event),) * (1 if stepped else 2)


@pytest.mark.parametrize("bad", [math.inf, math.nan, (1,), {1: "x"}, object()])
def test_nested_json_only(bad):
    for field in ("value", "tags"):
        with pytest.raises(ValueError):
            MetricEvent(**(ONE | {"type": "histogram", field: {"nested": [bad]}}))


def test_custom_context_and_isolated_snapshots():
    event = ONE | {
        "type": "histogram",
        "value": {"bins": [None, "NaN", True, 2**60 + 1]},
        "tags": {"labels": ["Infinity"]},
    }
    point = MetricEvent(**event)
    for meta in (MetaModel(), MetaModel(modules={"other": {}})):
        series = MetricSeries(meta=meta, writer=True)
        with pytest.raises(ValueError, match="module"):
            series.add(point)
        series.add(ONE | {"key": "TRAIN/loss"})
    host = MetricSeries()
    record = MetricSeries(meta=MetaModel(modules={"histogram": {}}))
    host.add(event)
    record.add(point)
    expected = json.loads(json.dumps(event))
    event["value"]["bins"].clear()
    event["tags"]["labels"].clear()
    point.value.clear()
    point.tags.clear()
    for series in (host, record):
        (snapshot,) = series["train/loss"]
        snapshot.value["bins"].clear()
        snapshot.tags["labels"].clear()
        assert series["train/loss"][0].model_dump(exclude_unset=True) == expected
        series.add(event | {"value": None})
        assert series["train/loss"][0].value is None


@pytest.mark.parametrize("key,other", [("train/Loss", "train/loss"), ("zarr.json", "ZARR.JSON")])
def test_original_key_collision(key, other):
    writer = MetricSeries(writer=True)
    reader = MetricSeries()
    for name in (key, "é", "É", key):
        writer.add(ONE | {"key": name})
        reader.add(ONE | {"key": name})
    with pytest.raises(ValueError, match="collide"):
        writer.add(ONE | {"key": other})
    reader.add(ONE | {"key": other})
    assert list(writer) == [key, "é", "É"]
    assert list(reader) == [key, "é", "É", other]


@pytest.mark.parametrize(
    "fields",
    [
        {"value": math.nan},
        {"type": "histogram", "value": [math.inf]},
        {"tags": {"bad": -math.inf}},
    ],
)
def test_json_input_requires_finite_numbers(fields):
    with pytest.raises(ValueError):
        MetricEvent.model_validate_json(json.dumps(ONE | fields))
    with pytest.raises(ValueError):
        TypeAdapter(list[MetricEvent]).validate_json(json.dumps([ONE | fields]))
    point = MetricEvent.model_validate_json(json.dumps(ONE | {"value": "NaN"}))
    assert math.isnan(point.value)


def test_deep_custom_json_round_trip():
    value = 1
    for _ in range(200):
        value = [value]
    fields = ONE | {"type": "custom", "value": value}
    raw = MetricEvent(**fields).model_dump_json(exclude_unset=True)
    assert MetricEvent.model_validate_json(raw).model_dump(exclude_unset=True) == fields


@pytest.mark.parametrize(
    "depth,large", [(254, False), (0, True), (254, True), (255, False), (600, True)]
)
def test_custom_json_snapshot_round_trip(depth, large):
    integer = 10**4300 if large else 1
    value = integer
    for _ in range(depth):
        value = [value]
    fields = ONE | {"type": "custom", "value": value, "tags": {"copy": value}}
    series = MetricSeries()
    series.add(MetricEvent(**fields))
    point = series[ONE["key"]][0]
    assert point.model_dump(exclude_unset=True) == fields
    restored = MetricEvent.model_validate_json(point.model_dump_json(exclude_unset=True))
    assert restored.model_dump(exclude_unset=True) == fields
    for leaf in (restored.value, restored.tags["copy"]):
        for _ in range(depth):
            (leaf,) = leaf
        assert type(leaf) is int and leaf == integer


def test_malformed_json():
    with pytest.raises(ValidationError, match="Invalid JSON"):
        MetricEvent.model_validate_json(json.dumps(ONE) + " trailing")


def test_leap_second_ingestion():
    series = MetricSeries()
    stamp = "2016-12-31T23:59:60Z"
    series.add(ONE | {"wall_time": stamp})
    assert series["train/loss"][0].wall_time == stamp


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_overwritten_nonfinite_token(token):
    raw = '{"value":' + token + "," + json.dumps(ONE)[1:]
    with pytest.raises(ValidationError, match="Invalid JSON"):
        MetricEvent.model_validate_json(raw)


@pytest.mark.parametrize("field", ["tags", "value"])
@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan])
def test_mutated_json_rejected(field, bad):
    event = MetricEvent(**(ONE | {"type": "custom", field: {"nested": [1]}}))
    getattr(event, field)["nested"].append(bad)
    with pytest.raises(ValueError):
        event.model_dump_json(exclude_unset=True)
    with pytest.raises(ValueError):
        MetricSeries().add(event)


def test_mutated_tags_rejected_during_deep_serialization():
    value = 1
    for _ in range(300):
        value = {"child": value}
    event = MetricEvent(**(ONE | {"type": "custom", "value": value, "tags": {}}))
    event.tags["loss"] = math.inf
    with pytest.raises(ValueError):
        event.model_dump_json(exclude_unset=True)


def test_mutated_scalar_tags_rejected():
    event = MetricEvent(**(ONE | {"tags": {}}))
    event.tags["loss"] = math.inf
    with pytest.raises(ValueError):
        event.model_dump_json(exclude_unset=True)


def test_cyclic_payload_rejected():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError):
        MetricEvent(**(ONE | {"type": "custom", "value": cycle}))
