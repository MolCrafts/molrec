"""Live log conformance, recovery and exact wire representation."""

import json
import math
from unittest.mock import patch

import pytest
from scripts.pin_metrics_wal import pin

from molrec.core.model import MetaModel
from molrec.metrics import MetricEvent
from molrec.metrics.suite import wal_cases
from molrec.metrics.wal import MetricWal

PIN = pin()
GOLDEN = bytes.fromhex(PIN["prefix_hex"])
ONE, TWO, _ = PIN["events"]
APPEND = dict(
    type="scalar",
    key="é",
    step=3,
    wall_time="2026-08-04T00:00:03Z",
    value=0.125,
    tags={"run": "一"},
)


@pytest.mark.parametrize("case", list(wal_cases()))
def test_wal_cases(tmp_path, case):
    record, host, custom = PIN["paths"]
    wal = {
        record: MetricWal.record(tmp_path, meta=MetaModel()),
        host: MetricWal.host(tmp_path),
        custom: MetricWal.host(tmp_path, stem="eval"),
    }[case.path]
    assert wal.path == tmp_path / case.path
    wal.path.parent.mkdir()
    wal.path.write_bytes(case.initial)
    if case.expected_events is None:
        with pytest.raises(ValueError):
            wal.read()
        with pytest.raises(ValueError), wal.writer():
            pytest.fail("opened corrupt history")
        assert wal.path.read_bytes() == case.initial
    else:
        assert (
            tuple(e.model_dump(exclude_unset=True) for e in wal.read().events)
            == case.expected_events
        )
        with wal.writer() as writer:
            writer.append(case.event)
        assert wal.path.read_bytes() == case.expected_bytes
    assert set(tmp_path.rglob("*")) == {wal.path.parent, wal.path}


def test_golden(tmp_path):
    wal = MetricWal.record(tmp_path, meta=MetaModel())
    assert not wal.read().exists and not wal.path.parent.exists()
    with wal.writer() as writer:
        empty = wal.read()
        assert empty.exists and empty.lines == empty.bytes == 0
        for event in PIN["events"]:
            writer.append(event)
            assert wal.read().events[-1].model_dump(exclude_unset=True) == event
    assert wal.path.read_bytes() == GOLDEN
    log = wal.read()
    assert log.lines == PIN["counts"]["lines"] == 3
    assert log.bytes == PIN["counts"]["bytes"] == 233
    assert list(log.line_ends) == PIN["boundaries"] == [78, 157, 233]
    assert log.event_lines == (1, 2, 3)
    assert [e.model_dump(exclude_unset=True) for e in log.events] == PIN["events"]
    assert log.series["train/loss"] == log.events[:2]
    assert log.series["eval/MAE"] == log.events[2:]
    with pytest.raises(ValueError, match="closed"):
        writer.append(ONE)


@pytest.mark.parametrize("tail", list(map(bytes.fromhex, PIN["tails_hex"])))
@pytest.mark.parametrize("prefix", [b"", b"\n \t\r\n" + GOLDEN + b"  \n"])
def test_recovery(tmp_path, prefix, tail):
    wal = MetricWal.host(tmp_path)
    wal.path.parent.mkdir()
    wal.path.write_bytes(prefix + tail)
    log = wal.read()
    assert log.exists and log.bytes == len(prefix)
    assert log.lines == (6 if prefix else 0)
    assert log.event_lines == ((3, 4, 5) if prefix else ())
    assert wal.path.read_bytes() == prefix + tail
    for _ in range(2):
        with wal.writer() as writer:
            assert wal.path.read_bytes() == prefix
            writer.append(APPEND)
        prefix += PIN["append"].encode()
        assert wal.path.read_bytes() == prefix


@pytest.mark.parametrize(
    "bad",
    [
        *map(bytes.fromhex, PIN["corrupt_hex"]),
        b"\x1e",
        b'"scalar"',
        b"false",
        b"{}",
        b"\xff\xfe{\0}\0",
        json.dumps(ONE).encode(),
        GOLDEN[:77] + b" {}",
        GOLDEN[:77].replace(b'"s":1', b'"s":null'),
        *(b'{"v":' + token + b"," + GOLDEN[1:77] for token in (b"NaN", b"Infinity", b"-Infinity")),
    ],
)
def test_corruption(tmp_path, bad):
    wal = MetricWal.host(tmp_path)
    wal.path.parent.mkdir()
    raw = GOLDEN + b"\n" + bad + b"\n" + GOLDEN + b"torn"
    wal.path.write_bytes(raw)
    with pytest.raises(ValueError, match="metrics.mlp.jsonl: line 5"):
        wal.read()
    with pytest.raises(ValueError, match="line 5"), wal.writer():
        pytest.fail("opened corrupt history")
    assert wal.path.read_bytes() == raw


def test_merge_and_replay(tmp_path):
    wal = MetricWal.host(tmp_path)
    replacement = TWO | dict(value="NaN", wall_time=ONE["wall_time"], tags={"x": [1]})
    events = [TWO | dict(tags={"old": True}), ONE, replacement]
    for event in events:
        with wal.writer() as writer:
            writer.append(event)
    log = wal.read()
    assert [e.model_dump(exclude_unset=True) for e in log.events] == events
    points = log.series[ONE["key"]]
    assert [e.model_dump(exclude_unset=True) for e in points] == [
        events[i] for i in PIN["retained_indices"]
    ]
    assert math.isnan(points[0].value)
    log.events[-1].tags["x"].clear()
    assert log.series[ONE["key"]][0].tags == {"x": [1]}
    before = wal.path.read_bytes()
    unstepped = {k: v for k, v in ONE.items() if k != "step"}
    with wal.writer() as writer:
        for invalid in (unstepped, ONE | {"type": "custom"}, ONE | {"key": "Train/loss"}):
            with pytest.raises(ValueError):
                writer.append(invalid)
            assert wal.path.read_bytes() == before
        for _ in range(2):
            writer.append(unstepped | {"key": "time"})
    assert len(wal.read().series["time"]) == 2


@pytest.mark.parametrize("change", [b'"t":"custom"', b'"t":"scalar"'])
def test_inconsistent_history(tmp_path, change):
    wal = MetricWal.host(tmp_path)
    wal.path.parent.mkdir()
    line = GOLDEN[:78].replace(b'"t":"scalar"', change)
    if change == b'"t":"scalar"':
        line = line.replace(b'"s":1,', b"")
    wal.path.write_bytes(GOLDEN + line)
    with pytest.raises(ValueError, match="line 4"):
        wal.read()
    with pytest.raises(ValueError, match="line 4"), wal.writer():
        pytest.fail("opened inconsistent history")


def test_record_requires_metadata(tmp_path):
    with pytest.raises(TypeError):
        MetricWal.record(tmp_path)
    for meta in (None, {}):
        with pytest.raises(TypeError, match="MetaModel"):
            MetricWal.record(tmp_path, meta=meta)
    assert not tmp_path.joinpath("metrics").exists()


def test_custom_module(tmp_path):
    wal = MetricWal.record(tmp_path, meta=MetaModel())
    declared = MetricWal.record(tmp_path, meta=MetaModel(modules={"histogram": {}}))
    event = ONE | dict(type="histogram", value=[1, 2])
    with wal.writer() as writer, pytest.raises(ValueError, match="undeclared"):
        writer.append(event)
    with declared.writer() as writer:
        writer.append(event)
    assert declared.read().events[0].value == [1, 2]
    with pytest.raises(ValueError, match="undeclared"):
        wal.read()
    with pytest.raises(ValueError, match="undeclared"), wal.writer():
        pytest.fail("opened undeclared history")


@pytest.mark.parametrize("depth", [0, 600])
def test_exact_custom_bytes(tmp_path, depth):
    wal = MetricWal.host(tmp_path)
    value = 10**4300
    for _ in range(depth):
        value = [value]
    event = MetricEvent(**(APPEND | dict(type="custom", value=value, tags={"一": value})))
    with wal.writer() as writer:
        writer.append(event)
        event.tags["bad"] = math.inf
        with pytest.raises(ValueError):
            writer.append(event)
    leaf = "[" * depth + "1" + "0" * 4300 + "]" * depth
    expected = (
        '{"t":"custom","k":"é","s":3,"w":"2026-08-04T00:00:03Z","v":'
        + leaf
        + ',"tags":{"一":'
        + leaf
        + "}}\n"
    )
    assert wal.path.read_bytes() == expected.encode()
    (restored,) = wal.read().events
    assert restored.value == restored.tags["一"] == value


@pytest.fixture(params=["record", "host"])
def nested_wal(tmp_path, request):
    if request.param == "record":
        return MetricWal.record(tmp_path, meta=MetaModel(modules={"custom": {}}))
    return MetricWal.host(tmp_path)


@pytest.mark.parametrize("field", ["value", "tags"])
@pytest.mark.parametrize("depth", [769, 900, 994, 1500])
def test_nested_append(nested_wal, field, depth):
    wal = nested_wal
    payload = 0
    for _ in range(depth):
        payload = {"x": payload}
    event = APPEND | {"type": "custom", "value": 0, field: payload}
    with wal.writer() as writer:
        writer.append(ONE)
        try:
            writer.append(event)
        except ValueError:
            # Near the runtime recursion limit, rejection must leave the key free.
            if depth <= 900:
                raise
            assert wal.path.read_bytes() == GOLDEN[:78]
            writer.append(APPEND)
            assert wal.path.read_bytes() == GOLDEN[:78] + PIN["append"].encode()
            return
    with wal.writer() as writer:
        writer.append(TWO)
    log = wal.read()
    assert log.lines == 3
    for point in (log.events[1], log.series["é"][0]):
        restored = getattr(point, field)
        for _ in range(depth):
            restored = restored["x"]
        assert restored == 0


def test_decoder_failure_before_append(nested_wal):
    wal = nested_wal
    with wal.writer() as writer:
        writer.append(ONE)
        with patch("json.loads", side_effect=RecursionError), pytest.raises(ValueError):
            writer.append(APPEND | {"type": "custom"})
        assert wal.path.read_bytes() == GOLDEN[:78]
        writer.append(APPEND)
    assert wal.path.read_bytes() == GOLDEN[:78] + PIN["append"].encode()


def test_excessive_nesting_in_history(nested_wal):
    wal = nested_wal
    wal.path.parent.mkdir()
    line = GOLDEN[:78].replace(b'"scalar"', b'"custom"').replace(b"train/loss", b"other")
    raw = GOLDEN + line.replace(b"0.5", b"[" * 1500 + b"0" + b"]" * 1500) + b"torn"
    wal.path.write_bytes(raw)
    with pytest.raises(ValueError, match="line 4"):
        wal.read()
    with pytest.raises(ValueError, match="line 4"), wal.writer():
        pytest.fail("opened excessively nested history")
    assert wal.path.read_bytes() == raw


@pytest.mark.parametrize("stem", ["", ".", "..", "../x", "/x", "a/b", "a\\b", "C:x", "x\0"])
def test_stem(tmp_path, stem):
    with pytest.raises(ValueError):
        MetricWal.host(tmp_path, stem=stem)


def test_short_write_requires_reopen(tmp_path, monkeypatch):
    wal = MetricWal.host(tmp_path)
    with wal.writer() as writer:
        writer.append(ONE)
        handle = writer._handle
        write = handle.write
        monkeypatch.setattr(handle, "write", lambda raw: write(raw[:-1]))
        with pytest.raises(OSError, match="short"):
            writer.append(TWO)
        with pytest.raises(ValueError, match="closed"):
            writer.append(TWO)
    assert wal.read().lines == 1
    with wal.writer() as writer:
        writer.append(TWO)
    assert wal.path.read_bytes() == GOLDEN[:157]


def test_case_collision_on_reopen(tmp_path):
    wal = MetricWal.host(tmp_path)
    wal.path.parent.mkdir()
    raw = GOLDEN + GOLDEN[:78].replace(b"train", b"Train") + b"torn"
    wal.path.write_bytes(raw)
    assert "Train/loss" in wal.read().series
    with pytest.raises(ValueError, match="collide"), wal.writer():
        pytest.fail("opened colliding history")
    assert wal.path.read_bytes() == raw
