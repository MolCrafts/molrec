"""Dense record metrics against the independent fixture and prose pins."""

import math

import pytest
from scripts.pin_metrics_catalog import pin
from scripts.pin_metrics_events import GOLDEN

from molrec.core.bindings.zarr import ZarrRecordCodec, ZarrRecordStorage
from molrec.core.model import MetaModel, RecordModel
from molrec.metrics.wal import MetricWal


@pytest.fixture
def record(tmp_path):
    store = ZarrRecordStorage(tmp_path / "run.mrec")
    codec = ZarrRecordCodec()
    codec.write(
        RecordModel(status={"state": "succeeded"}, meta=MetaModel(modules={"histogram": {}})), store
    )
    path = store.path / "metrics/metrics.jsonl"
    path.parent.mkdir()
    return codec, store, path


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("raw", [b"", GOLDEN.read_bytes() + b"\xe2\x82"])
def test_copy_wal_without_group(record, packed, raw):
    from molrec.core.bindings.zarr import PackedRecordStorage, pack

    codec, store, path = record
    path.write_bytes(raw)
    source = store
    if packed:
        archive = store.path.with_suffix(".mrec.zip")
        pack(store.path, archive)
        source = PackedRecordStorage(archive)
    stored = codec.read(source)
    assert stored.metrics.wal_only and stored.metrics.wal == raw
    target = ZarrRecordStorage(store.path.with_name("copy.mrec"))
    codec.write(stored, target)
    assert (target.path / "metrics/metrics.jsonl").read_bytes() == raw
    assert not (target.path / "metrics/zarr.json").exists()
    copied, view = codec.read(target, reconciled=True)
    assert copied == stored
    assert len(view.series.get("train/loss", [])) == (2 if raw else 0)


def test_golden(record):
    codec, store, path = record
    path.write_bytes(GOLDEN.read_bytes())
    expected = pin()
    for _ in range(2):
        with codec.metrics_writer(store) as writer:
            writer.flush()
            writer.close()
        stored, view = codec.read(store, reconciled=True)
        assert path.read_bytes() == GOLDEN.read_bytes()
        assert stored.metrics.attributes == expected["catalog"]
        assert not view.truncated
        for name, columns in expected["columns"].items():
            for group, data in columns.items():
                array = stored.metrics.groups[group].arrays[name]
                assert (
                    array.dtype == {"series": "f64", "steps": "i64", "wall_time": "string"}[group]
                )
                assert array.values.tolist() == data


POINT = dict(type="scalar", key="loss", wall_time="2026-08-04T00:00:01Z", value=1)
CUSTOM = dict(POINT, type="histogram", key="hist", value={"bins": [1, 2]}, tags={"label": "一"})


def test_reserved_names_nonfinite_and_extensions(record):
    codec, store, path = record
    names = pin()["reserved"]
    with codec.metrics_writer(store) as writer:
        for key in names:
            for value in ("NaN", "Infinity", "-Infinity"):
                writer.append(dict(POINT, key=key, value=value))
        writer.append(CUSTOM)
        writer.flush()
        with pytest.raises(ValueError, match="collide"):
            writer.append(dict(POINT, key="Zarr.json"))
        with pytest.raises(ValueError, match="mixed step"):
            writer.append(dict(POINT, key=".", step=1))
        with pytest.raises(ValueError, match="inconsistent"):
            writer.append(dict(POINT, key="hist"))
        with pytest.raises(ValueError, match="undeclared"):
            writer.append(dict(CUSTOM, type="other"))
        with pytest.raises(ValueError, match="i64"):
            writer.append(dict(POINT, step=2**63))
    before = path.read_bytes()
    g = store.root()["metrics"]
    catalog = dict(g.attrs)
    assert catalog["wal"] == {"lines": 13, "bytes": len(before)}
    catalog["series"]["."]["future"] = 42
    catalog["wal"]["future"] = [1]
    g.attrs.update({**catalog, "future": {"k": 0}})
    with codec.metrics_writer(store):
        pass
    assert path.read_bytes() == before
    stored, view = codec.read(store, reconciled=True)
    assert view.series["hist"][0].value == CUSTOM["value"]
    assert view.series["hist"][0].tags == CUSTOM["tags"]
    node = stored.metrics
    assert node.attributes == {**catalog, "future": {"k": 0}}
    assert set(node.attributes["series"]) == set(names)
    assert "steps" not in node.groups
    for key, name in names.items():
        numbers = node.groups["series"].arrays[name].values
        assert math.isnan(numbers[0])
        assert numbers[1:].tolist() == [math.inf, -math.inf]
        assert math.isnan(view.series[key][0].value)
        assert [e.value for e in view.series[key][1:]] == [math.inf, -math.inf]
        entry = node.attributes["series"][key]
        assert entry["count"] == 3 and entry["latest_step"] is None


def test_authority_tags_replacements_and_newer_history(record):
    codec, store, path = record
    path.write_bytes(b" \r\n")
    events = [
        dict(POINT, step=2, tags={"old": 1}),
        dict(POINT, step=1, value=2, tags={"keep": 1}),
        dict(POINT, step=2, value=3, wall_time="2026-08-04T02:00:01+02:00"),
    ]
    with codec.metrics_writer(store) as writer:
        for event in events:
            writer.append(event)
        writer.append(CUSTOM)
        writer.flush()
        size = path.stat().st_size
        writer.append(dict(POINT, step=1, value=4, tags={"new": 2}))
        writer.append(dict(CUSTOM, value=None))
        stored, view = codec.read(store, reconciled=True)
        node = stored.metrics
        assert node.attributes["wal"] == {"lines": 5, "bytes": size}
        assert node.groups["series"].arrays["loss"].values.tolist() == [
            events[i]["value"] for i in pin()["retained"]
        ]
        assert node.attributes["series"]["loss"] == dict(
            type="scalar", count=2, latest_step=1, latest_timestamp=POINT["wall_time"]
        )
        assert [(e.step, e.value, e.tags) for e in view.series["loss"]] == [
            (2, 3, None),
            (1, 4, {"new": 2}),
        ]
        assert [e.value for e in view.series["hist"]] == [CUSTOM["value"], None]
    g = store.root()["metrics"]
    g["series/loss"][:] = [9.0, 8.0]
    g["wall_time/loss"][0] = "2026-08-05T04:00:00Z"
    path.write_bytes(path.read_bytes() + b'\n{"t":')
    for _ in range(2):
        stored, view = codec.read(store, reconciled=True)
        assert stored.metrics.attributes["wal"]["lines"] == 7
        a, b = view.series["loss"]
        assert (a.value, a.wall_time, a.tags) == (9, "2026-08-05T04:00:00Z", None)
        assert (b.value, b.tags) == (8, {"new": 2})
        assert len(view.series["hist"]) == 2
    with codec.metrics_writer(store):
        assert path.read_bytes().endswith(b"\n\n")
    assert codec.read(store).metrics.attributes["wal"] == {"lines": 8, "bytes": path.stat().st_size}


@pytest.mark.parametrize("missing", [False, True])
def test_truncated_repair_before_append(record, missing):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(CUSTOM)
        writer.append(dict(POINT, tags={"old": 1}))
        writer.append(dict(POINT, value=2))
    prefix = path.read_bytes().splitlines(keepends=True)[0]
    if missing:
        path.unlink()
    else:
        path.write_bytes(prefix + b"{")
    stored, view = codec.read(store, reconciled=True)
    assert view.truncated and list(view.series) == ["loss"]
    assert [p.tags for p in view.series["loss"]] == [None, None]
    assert stored.metrics.attributes["wal"]["lines"] == 3
    with codec.metrics_writer(store) as writer:
        assert writer.truncated
        repaired = codec.read(store).metrics.attributes
        if missing:
            assert "wal" not in repaired and not path.exists()
        else:
            assert repaired["wal"] == dict(lines=1, bytes=len(prefix))
            assert path.read_bytes() == prefix
        writer.append(dict(POINT, value=3, tags={"new": 1}))
        _, live = codec.read(store, reconciled=True)
        assert [(p.value, p.tags) for p in live.series["loss"]] == [
            (1, None),
            (2, None),
            (3, {"new": 1}),
        ]
        writer.flush()
    for _ in range(2):
        _, view = codec.read(store, reconciled=True)
        assert not view.truncated
        assert [(p.value, p.tags) for p in view.series["loss"]] == [
            (1, None),
            (2, None),
            (3, {"new": 1}),
        ]
        assert ("hist" in view.series) == (not missing)


@pytest.mark.parametrize("existing", [False, True], ids=["empty", "populated"])
def test_adopt_wal_preserves_tag_positions(record, existing):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, tags={"first": True}))
        writer.append(dict(POINT, key="x", step=1, tags={"step": True}))
        prefix = path.read_bytes() if existing else b""
        if existing:
            writer.append(POINT)
    attrs = store.root()["metrics"].attrs
    del attrs["wal"]
    attrs["future"] = {"keep": 1}
    path.write_bytes(prefix)
    value = 1 if existing else 2
    expected = [(1, {"first": True})] if existing else []
    expected.extend([(1, None), (value, {"new": True})])
    with codec.metrics_writer(store) as writer:
        assert not writer.truncated
        assert path.read_bytes() == prefix
        writer.append(dict(POINT, value=value, tags={"new": True}))
        appended = path.read_bytes()
        assert appended.startswith(prefix)
        _, live = codec.read(store, reconciled=True)
        assert [(p.value, p.tags) for p in live.series["loss"]] == expected
    for _ in range(2):
        stored, view = codec.read(store, reconciled=True)
        assert not view.truncated
        assert [(p.value, p.tags) for p in view.series["loss"]] == expected
        assert view.series["x"][0].tags == ({"step": True} if existing else None)
        assert stored.metrics.attributes["future"] == {"keep": 1}
        assert stored.metrics.attributes["wal"] == dict(
            lines=appended.count(b"\n"), bytes=len(appended)
        )
        with codec.metrics_writer(store) as writer:
            assert not writer.truncated
        assert path.read_bytes() == appended


@pytest.mark.parametrize("tags", [{"new": 1}, None], ids=["tagged", "untagged"])
def test_adoption_ignores_tags_beyond_dense_counts(record, tags):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, tags={"first": 1}))
    del store.root()["metrics"].attrs["wal"]
    with MetricWal.record(store.path, meta=codec.read(store).meta).writer() as log:
        for key in ("loss", "b"):
            log.append(dict(POINT, key=key, tags={"old": 1}))
    prefix = path.read_bytes()

    with codec.metrics_writer(store) as writer:
        for key in ("loss", "b"):
            point = dict(POINT, key=key, value=2)
            if tags is not None:
                point["tags"] = tags
            writer.append(point)
        appended = path.read_bytes()
        assert appended.startswith(prefix)
        _, live = codec.read(store, reconciled=True)
        writer.flush()
        _, flushed = codec.read(store, reconciled=True)
    _, closed = codec.read(store, reconciled=True)
    with codec.metrics_writer(store):
        _, reopened = codec.read(store, reconciled=True)
    _, reread = codec.read(store, reconciled=True)
    for view in (live, flushed, closed, reopened, reread):
        assert [(p.value, p.tags) for p in view.series["b"]] == [(2, tags)]
        assert [(p.value, p.tags) for p in view.series["loss"]] == [(1, {"first": 1}), (2, tags)]
    assert path.read_bytes() == appended


@pytest.mark.parametrize("inside", [False, True], ids=["boundary", "inside"])
def test_repair_keeps_adopted_tag_limits(record, inside):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, tags={"first": 1}))
    del store.root()["metrics"].attrs["wal"]
    with MetricWal.record(store.path, meta=codec.read(store).meta).writer() as log:
        log.append(dict(POINT, key="b", tags={"old": 1}))
        surviving = path.read_bytes()
        if inside:
            log.append(POINT)

    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, key="b", value=2, tags={"new": 1}))
    assert codec.read(store, reconciled=True)[1].series["b"][0].tags == {"new": 1}
    path.write_bytes(surviving)
    assert codec.read(store, reconciled=True)[1].truncated

    with codec.metrics_writer(store) as writer:
        assert writer.truncated
        assert path.read_bytes() == surviving
        writer.append(dict(POINT, key="b", value=3, tags={"third": 1}))
        appended = path.read_bytes()
        assert appended.startswith(surviving)
        _, live = codec.read(store, reconciled=True)
        writer.flush()
        _, flushed = codec.read(store, reconciled=True)
    _, closed = codec.read(store, reconciled=True)
    with codec.metrics_writer(store) as writer:
        assert not writer.truncated
        _, reopened = codec.read(store, reconciled=True)
    _, reread = codec.read(store, reconciled=True)
    for view in (live, flushed, closed, reopened, reread):
        assert not view.truncated
        assert view.series["loss"][0].tags == {"first": 1}
        assert [(p.value, p.tags) for p in view.series["b"]] == [(2, None), (3, {"third": 1})]
    assert path.read_bytes() == appended


def test_dense_without_watermark_ignores_existing_scalars_on_resume(record):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(POINT)
    del store.root()["metrics"].attrs["wal"]
    path.unlink()
    _, dense = codec.read(store, reconciled=True)
    assert not dense.truncated and len(dense.series["loss"]) == 1
    path.write_bytes(GOLDEN.read_bytes())
    _, view = codec.read(store, reconciled=True)
    assert list(view.series) == ["loss"]
    with codec.metrics_writer(store) as writer:
        assert codec.read(store).metrics.attributes["wal"] == pin()["catalog"]["wal"]
        with pytest.raises(ValueError, match="mixed step"):
            writer.append(dict(POINT, key="train/loss"))
        with pytest.raises(ValueError, match="collide"):
            writer.append(dict(POINT, key="Train/loss", step=3))
        writer.append(dict(POINT, value=2))
        _, live = codec.read(store, reconciled=True)
        assert list(live.series) == ["loss"]
        assert [e.value for e in live.series["loss"]] == [1, 2]
    _, closed = codec.read(store, reconciled=True)
    assert list(closed.series) == ["loss"]
    assert [e.value for e in closed.series["loss"]] == [1, 2]


@pytest.mark.parametrize(
    "mark",
    [
        dict(lines=True, bytes=78),
        dict(lines=2, bytes=78),
        dict(lines=0, bytes=1),
        dict(lines=-1, bytes=0),
    ],
)
def test_invalid_boundary_never_truncates(record, mark):
    codec, store, path = record
    raw = GOLDEN.read_bytes() + b"{"
    path.write_bytes(raw)
    store.root().require_group("metrics").attrs["wal"] = mark
    with pytest.raises(ValueError, match="watermark"):
        codec.read(store, reconciled=True)
    with pytest.raises(ValueError, match="watermark"), codec.metrics_writer(store):
        pytest.fail("opened invalid watermark")
    assert path.read_bytes() == raw


@pytest.mark.parametrize("raw", [b"{\n{", b'{"k":"\xe2\x82\n'])
def test_corrupt_complete_line(record, raw):
    codec, store, path = record
    path.write_bytes(raw)
    assert codec.read(store).metrics.wal == raw
    with pytest.raises(ValueError, match="line 1"):
        codec.read(store, reconciled=True)
    with pytest.raises(ValueError, match="line 1"), codec.metrics_writer(store):
        pytest.fail("opened corrupt WAL")
    assert path.read_bytes() == raw


def test_zero_coverage_and_empty_dense_series(record):
    codec, store, path = record
    group = store.root().require_group("metrics")
    group.attrs["wal"] = {"lines": 0, "bytes": 0}
    for name, dtype in (("series", "float64"), ("steps", "int64"), ("wall_time", "string")):
        group.create_group(name).create_array("empty", shape=(0,), dtype=dtype)
    path.write_bytes(GOLDEN.read_bytes())
    with codec.metrics_writer(store) as writer, pytest.raises(ValueError, match="mixed step"):
        writer.append(dict(POINT, key="empty"))
    stored, view = codec.read(store, reconciled=True)
    assert stored.metrics.attributes["series"]["empty"] == dict(
        type="scalar", count=0, latest_step=None, latest_timestamp=None
    )
    assert view.series["empty"] == ()
    assert len(view.series["train/loss"]) == 2


@pytest.mark.parametrize(
    "name,dtype,shape",
    [
        ("%41", "float64", (1,)),
        ("a", "int64", (1,)),
        ("a", "float64", (1, 1)),
        ("a", "float64", (2,)),
    ],
)
def test_bad_dense_columns(record, name, dtype, shape):
    codec, store, path = record
    group = store.root().require_group("metrics")
    group.create_group("series").create_array(name, shape=shape, dtype=dtype)
    group.create_group("wall_time").create_array(name, shape=(1,), dtype="string")
    path.write_bytes(b"{")
    with pytest.raises(ValueError, match="noncanonical|aligned"):
        codec.read(store, reconciled=True)
    with pytest.raises(ValueError, match="noncanonical|aligned"), codec.metrics_writer(store):
        pytest.fail("invalid dense column")
    assert path.read_bytes() == b"{"


def test_out_of_range_reopen_keeps_original_wal(record):
    codec, store, path = record
    raw = GOLDEN.read_bytes().replace(b'"s":1', b'"s":9223372036854775808') + b"{"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="i64"), codec.metrics_writer(store):
        pytest.fail("unrepresentable dense step")
    assert path.read_bytes() == raw
    assert "metrics" not in store.root(mode="r")
    metrics = codec.read(store).metrics
    assert metrics.wal_only and metrics.wal == raw


def test_tag_positions_after_loss_in_middle_of_unstepped_history(record):
    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, tags={"first": True}))
        writer.append(dict(POINT, value=2))
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    _, view = codec.read(store, reconciled=True)
    assert view.truncated and all(p.tags is None for p in view.series["loss"])
    with codec.metrics_writer(store) as writer:
        writer.append(dict(POINT, value=3, tags={"last": True}))
    _, closed = codec.read(store, reconciled=True)
    assert [p.tags for p in closed.series["loss"]] == [{"first": True}, None, {"last": True}]


def test_empty_group_replays_wal(record):
    codec, store, path = record
    store.root().require_group("metrics").create_group("series")
    path.write_bytes(GOLDEN.read_bytes())
    for closed in (False, True):
        stored, view = codec.read(store, reconciled=True)
        assert [p.value for p in view.series["train/loss"]] == [0.5, 0.25]
        assert [p.value for p in view.series["eval/MAE"]] == [0.1]
        if closed:
            assert stored.metrics.attributes == pin()["catalog"]
        else:
            with codec.metrics_writer(store):
                assert "wal" not in codec.read(store).metrics.attributes


@pytest.mark.parametrize("missing", [False, True])
def test_repair_identical_points_and_superseded_tags(record, missing):
    codec, store, path = record
    stepped = dict(POINT, key="x", step=1)
    with codec.metrics_writer(store) as writer:
        writer.append(dict(stepped, tags={"old": True}))
        writer.append(dict(POINT, tags={"first": True}))
        writer.append(dict(stepped, value=2))
        writer.append(POINT)
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"".join(path.read_bytes().splitlines(True)[:2]))
    with codec.metrics_writer(store) as writer:
        assert writer.truncated
        writer.append(dict(stepped, step=2, tags={"second": True}))
        writer.append(dict(POINT, tags={"new": True}))
        writer.flush()
    for _ in range(2):
        with codec.metrics_writer(store) as writer:
            assert not writer.truncated
            _, view = codec.read(store, reconciled=True)
            assert [(p.value, p.tags) for p in view.series["x"]] == [
                (2, None),
                (1, {"second": True}),
            ]
            assert [p.tags for p in view.series["loss"]] == [
                None if missing else {"first": True},
                None,
                {"new": True},
            ]


@pytest.mark.parametrize("rollback", [True, False])
def test_interrupted_first_rename(record, monkeypatch, rollback):
    import os

    from molrec.core.bindings.zarr import PackedRecordStorage, pack

    codec, store, path = record
    with codec.metrics_writer(store) as writer:
        writer.append(POINT)
    replace = os.replace

    def interrupt(src, dst):
        if dst == path.parent and not rollback:
            raise KeyboardInterrupt
        replace(src, dst)
        if src == path.parent:
            raise KeyboardInterrupt

    with (
        monkeypatch.context() as patch,
        pytest.raises(KeyboardInterrupt),
        codec.metrics_writer(store) as writer,
    ):
        writer.append(dict(POINT, value=2))
        raw = path.read_bytes()
        patch.setattr(os, "replace", interrupt)
    assert path.exists() == rollback
    fresh = ZarrRecordCodec()
    stored, view = fresh.read(store, reconciled=True)
    assert stored.status.state == "succeeded"
    assert stored.metrics.attributes["wal"]["lines"] == 1
    assert [p.value for p in view.series["loss"]] == [1, 2]
    archive = store.path.with_suffix(".mrec.zip")
    pack(store.path, archive)
    packed_record, packed = fresh.read(PackedRecordStorage(archive), reconciled=True)
    for source in (stored, packed_record):
        assert source.metrics.wal == raw
        target = ZarrRecordStorage(store.path.with_name("copy.mrec"))
        fresh.write(source, target)
        assert (target.path / "metrics/metrics.jsonl").read_bytes() == raw
        assert fresh.read(target) == stored
    assert [p.value for p in packed.series["loss"]] == [1, 2]
    with fresh.metrics_writer(store) as writer:
        assert path.read_bytes() == raw
        writer.append(dict(POINT, value=3))
    assert [p.value for p in fresh.read(store, reconciled=True)[1].series["loss"]] == [1, 2, 3]
