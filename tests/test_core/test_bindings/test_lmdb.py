"""Storage-level pins for the LMDB binding.

Mirrors ``src/molrec/core/bindings/lmdb.py``.

The conformance suites judge the logical round trip; these look at what the
spec names on disk (``docs/spec/lmdb.md``): a frame row holds only the blocks
that changed there, every column buffer is 8-byte aligned, ``meta`` is the
commit marker, and a value with a foreign magic is refused.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from molrec.core.bindings import lmdb as binding
from molrec.core.bindings.lmdb import (
    FRAME_PREFIX,
    INDEX_BLOCK,
    INDEX_KEY,
    META_KEY,
    LmdbCollectionCodec,
    LmdbCollectionStorage,
    LmdbTrajectoryCodec,
    LmdbTrajectoryStorage,
    decode_frame,
    encode_frame,
    key,
)
from molrec.core.model import (
    BlockModel,
    CollectionMetaModel,
    CollectionModel,
    ColumnModel,
    FrameModel,
    MetaModel,
    MetaSeriesModel,
    RecordModel,
    TrajectoryModel,
    document,
)
from molrec.core.suite import CollectionSuite, _break_index, _column


def _collection() -> CollectionModel:
    bonds = BlockModel(
        count=1, columns={"atomi": _column("u64", [0]), "atomj": _column("u64", [1])}
    )
    frames = [
        FrameModel(
            blocks={
                "atoms": BlockModel(count=2, columns={"x": _column("f64", [x, x + 1])}),
                "bonds": bonds,
            },
            meta={"pe": -x},
        )
        for x in (0.0, 0.5, 1.0)
    ]
    trajectory = TrajectoryModel(
        frames=frames, step=[0, 1, 2], meta={"pe": MetaSeriesModel(dtype="f64")}
    )
    return CollectionModel(
        meta=CollectionMetaModel(units={"length": "angstrom", "energy": "kcal/mol"}),
        records=[RecordModel(meta=MetaModel(), trajectory=trajectory)],
    )


# Offline pin from docs/spec/lmdb.md §index, in record order for a three-frame
# trajectory, a system alone, and an empty trajectory. Run this file to emit it.
_INDEX_PIN = {
    "first_frame": ("u64", [0, 3, 3]),
    "n_frames": ("u64", [3, 0, 0]),
    "n_atoms": ("u64", [2, 4, 0]),
    "has_trajectory": ("bool", [True, False, True]),
}

if __name__ == "__main__":
    print(json.dumps(_INDEX_PIN))


@pytest.mark.parametrize("factory", [binding.LmdbCollectionBinding, binding.LmdbTrajectoryBinding])
class TestLmdbHost:
    """docs/spec/lmdb.md, The file: only 64-bit little-endian hosts."""

    @pytest.mark.parametrize("host", [(4, "little"), (8, "big"), (4, "big")])
    def test_refuses_before_open_or_clear(self, tmp_path, monkeypatch, factory, host):
        import lmdb

        backend = factory()
        target = tmp_path / "existing"
        storage = backend.new_storage(target)
        storage.path.write_bytes(b"original")
        lock = tmp_path / "existing.mrec.lmdb-lock"
        lock.write_bytes(b"lock")
        collection = _collection()
        model = collection if backend.module == "collection" else collection.records[0].trajectory

        monkeypatch.setattr(binding, "_HOST", host)
        monkeypatch.setattr(lmdb, "open", lambda *a, **kw: pytest.fail("native open reached"))
        with pytest.raises(RuntimeError, match="64-bit little-endian"):
            backend.codec().read(storage)
        with pytest.raises(RuntimeError, match="64-bit little-endian"):
            storage.open(write=True)
        with pytest.raises(RuntimeError, match="64-bit little-endian"):
            backend.codec().write(model, storage)
        with pytest.raises(RuntimeError, match="64-bit little-endian"):
            backend.new_storage(target)
        assert storage.path.read_bytes() == b"original"
        assert lock.read_bytes() == b"lock"

    def test_supported_host_round_trip(self, tmp_path, monkeypatch, factory):
        monkeypatch.setattr(binding, "_HOST", (8, "little"))
        backend = factory()
        storage = backend.new_storage(tmp_path / "supported")
        collection = _collection()
        model = collection if backend.module == "collection" else collection.records[0].trajectory
        backend.codec().write(model, storage)
        result = backend.codec().read(storage)
        trajectory = result.records[0].trajectory if backend.module == "collection" else result
        assert trajectory.step == [0, 1, 2]


class TestLmdbCollectionCodec:
    @pytest.mark.parametrize("size", [0, 3])
    def test_index_columns(self, tmp_path, size):
        source = _collection()
        records = [
            source.records[0],
            RecordModel(meta=MetaModel(), system=FrameModel(blocks={"atoms": BlockModel(count=4)})),
            RecordModel(
                meta=MetaModel(),
                trajectory=TrajectoryModel(
                    frames=[], step=[], meta=source.records[0].trajectory.meta
                ),
            ),
        ]
        codes = _column("u64", [7, 8, 9][:size])
        model = CollectionModel(
            meta=source.meta,
            records=records[:size],
            index=BlockModel(count=size, columns={"code": codes}),
        )
        storage = LmdbCollectionStorage(tmp_path / "index.mrec.lmdb")
        codec = LmdbCollectionCodec()
        codec.write(model, storage)
        with storage.open() as env, env.begin() as txn:
            index = decode_frame(txn.get(INDEX_KEY)).blocks[INDEX_BLOCK]
        for name, (dtype, values) in _INDEX_PIN.items():
            column = index.columns[name]
            assert column.dtype == dtype
            assert column.shape == (size,)
            assert column.values.tolist() == values[:size]

        back = codec.read(storage)
        assert set(back.index.columns) == {"code"}
        np.testing.assert_array_equal(back.index.columns["code"].values, codes.values, strict=True)
        lengths = [None if r.trajectory is None else len(r.trajectory.frames) for r in back.records]
        assert lengths == [3, None, 0][:size]

    def test_index_refusal_cases(self):
        ids = {
            case.id
            for case in CollectionSuite().cases()
            if case.backends == ("lmdb",) and case.rejects_on == "read" and case.expect_violation
        }
        assert "reject-lmdb-index-has_trajectory-false" in ids
        assert {
            f"reject-lmdb-index-{name}-{defect}"
            for name in _INDEX_PIN
            for defect in ("missing", "dtype", "vector", "null")
        } <= ids

    @pytest.mark.parametrize(
        "name, defect, bad, message",
        [
            ("n_atoms", "missing-dtype", None, "records/n_atoms.*dtype"),
            ("has_trajectory", "false", None, "has_trajectory"),
            *(("records", "count", bad, "records.*count") for bad in (1.5, True, "1", -1)),
            *(
                ("n_frames", "shape", bad, "records/n_frames.*shape")
                for bad in (1.5, True, "1", -1)
            ),
        ],
    )
    def test_malformed_index(self, tmp_path, name, defect, bad, message):
        storage = LmdbCollectionStorage(tmp_path / "bad.mrec.lmdb")
        codec = LmdbCollectionCodec()
        codec.write(_collection(), storage)
        _break_index(storage, name=name, defect=defect, bad=bad)
        with pytest.raises(ValueError, match=message):
            codec.read(storage)

    @pytest.mark.parametrize("name", _INDEX_PIN)
    @pytest.mark.parametrize("defect", ["null-declaration", "string-dtype"])
    def test_empty_index_declarations(self, tmp_path, name, defect):
        storage = LmdbCollectionStorage(tmp_path / "empty.mrec.lmdb")
        codec = LmdbCollectionCodec()
        codec.write(CollectionModel(meta=CollectionMetaModel(), records=[]), storage)
        _break_index(storage, name=name, defect=defect)
        with pytest.raises(ValueError, match=name):
            codec.read(storage)

    @pytest.mark.parametrize("field", ["n_records", "n_frames"])
    def test_index_counts_must_match_meta_exactly(self, tmp_path, field):
        storage = LmdbCollectionStorage(tmp_path / "counts.mrec.lmdb")
        codec = LmdbCollectionCodec()
        codec.write(_collection(), storage)
        with storage.open(write=True) as env, env.begin(write=True) as txn:
            meta = json.loads(txn.get(META_KEY))
            meta[field] += 0.5
            txn.put(META_KEY, json.dumps(meta).encode())
        with pytest.raises(ValueError, match=field):
            codec.read(storage)

    def test_total_frames_cannot_wrap_to_zero(self, tmp_path):
        source = _collection()
        record = RecordModel(
            meta=MetaModel(), system=FrameModel(blocks={"atoms": BlockModel(count=1)})
        )
        storage = LmdbCollectionStorage(tmp_path / "overflow.mrec.lmdb")
        codec = LmdbCollectionCodec()
        codec.write(CollectionModel(meta=source.meta, records=[record, record]), storage)
        with storage.open(write=True) as env, env.begin(write=True) as txn:
            index = decode_frame(txn.get(INDEX_KEY)).blocks[INDEX_BLOCK]
            index.columns["has_trajectory"] = _column("bool", [True, True])
            index.columns["first_frame"] = _column("u64", [0, 2**64 - 1])
            index.columns["n_frames"] = _column("u64", [2**64 - 1, 1])
            txn.put(INDEX_KEY, encode_frame({INDEX_BLOCK: index}, {}))
        with pytest.raises(ValueError, match=f"index has {2**64} frames"):
            codec.read(storage)

    def test_an_unchanged_block_is_written_once(self, tmp_path):
        storage = LmdbCollectionStorage(tmp_path / "c.mrec.lmdb")
        LmdbCollectionCodec().write(_collection(), storage)
        env = storage.open()
        with env.begin() as txn:
            rows = [decode_frame(txn.get(key(FRAME_PREFIX, j))) for j in range(3)]
        env.close()
        assert set(rows[0].blocks) == {"atoms", "bonds"}
        assert [set(row.blocks) for row in rows[1:]] == [{"atoms"}, {"atoms"}]

    def test_a_storage_without_meta_is_refused(self, tmp_path):
        storage = LmdbCollectionStorage(tmp_path / "c.mrec.lmdb")
        LmdbCollectionCodec().write(_collection(), storage)
        env = storage.open(write=True)
        with env.begin(write=True) as txn:
            txn.delete(META_KEY)
        env.close()
        with pytest.raises(ValueError, match="not a committed collection"):
            LmdbCollectionCodec().read(storage)

    def test_the_collection_document_is_written_as_given(self, tmp_path):
        collection = _collection()
        storage = LmdbCollectionStorage(tmp_path / "c.mrec.lmdb")
        LmdbCollectionCodec().write(collection, storage)
        env = storage.open()
        with env.begin() as txn:
            meta = json.loads(bytes(txn.get(META_KEY)))
        env.close()
        assert meta["layout"] == "mrec-lmdb"
        assert meta["collection"] == document(collection.meta)


class TestFrameBytes:
    def test_records_block_is_not_necessarily_an_index(self):
        block = BlockModel(count=1, columns={"n_atoms": _column("string", ["many"])})
        frame = decode_frame(encode_frame({"records": block}, {}))
        assert frame.blocks["records"].columns["n_atoms"].values.tolist() == ["many"]

    def test_structural_dimensions_are_integers(self):
        block = BlockModel(count=1).model_copy(update={"structural_shape": (True,)})
        with pytest.raises(ValueError, match="atoms.*structural_shape"):
            decode_frame(encode_frame({"atoms": block}, {}))

    def test_every_buffer_is_eight_byte_aligned(self):
        # An odd-length int8 column first puts the next buffer off 8 unless padded.
        block = BlockModel(
            count=3,
            columns={"flag": _column("i8", [1, 2, 3]), "x": _column("f64", [0.0, 1.0, 2.0])},
        )
        value = encode_frame({"atoms": block}, {})
        decoded = decode_frame(value)
        x = decoded.blocks["atoms"].columns["x"].values
        np.testing.assert_array_equal(x, [0.0, 1.0, 2.0])
        assert (
            x.__array_interface__["data"][0]
            - np.frombuffer(value, dtype="u1").__array_interface__["data"][0]
        ) % 8 == 0

    def test_a_foreign_magic_is_refused(self):
        value = bytearray(encode_frame({}, {}))
        value[:4] = b"XXXX"
        with pytest.raises(ValueError, match="magic"):
            decode_frame(bytes(value))


def test_n_atoms_is_the_system_count_even_when_zero(tmp_path):
    empty_atoms = FrameModel(blocks={"atoms": BlockModel(count=0)})
    collection = CollectionModel(
        meta=CollectionMetaModel(units={"length": "angstrom", "energy": "kcal/mol"}),
        records=[
            RecordModel(meta=MetaModel(), system=empty_atoms),
            _collection().records[0],
        ],
    )
    storage = LmdbCollectionStorage(tmp_path / "n.mrec.lmdb")
    LmdbCollectionCodec().write(collection, storage)
    env = storage.open()
    with env.begin() as txn:
        index = decode_frame(txn.get(INDEX_KEY)).blocks[INDEX_BLOCK]
    env.close()
    assert index.columns["n_atoms"].values.tolist() == [0, 2]
    assert index.columns["has_trajectory"].values.tolist() == [False, True]


def test_an_id_restated_beside_the_system_round_trips(tmp_path):
    """``id`` is the one column a system block and its trajectory block both
    carry (``docs/spec/trajectory.md``); each side comes back with its own."""
    ids = _column("u64", [7, 8])
    system = FrameModel(blocks={"atoms": BlockModel(count=2, columns={"id": ids})})
    frames = [
        FrameModel(
            blocks={"atoms": BlockModel(count=2, columns={"id": ids, "x": _column("f64", [x, x])})}
        )
        for x in (0.0, 1.0)
    ]
    record = RecordModel(
        meta=MetaModel(), system=system, trajectory=TrajectoryModel(frames=frames, step=[0, 1])
    )
    storage = LmdbCollectionStorage(tmp_path / "id.mrec.lmdb")
    LmdbCollectionCodec().write(
        CollectionModel(meta=CollectionMetaModel(units={"length": "angstrom"}), records=[record]),
        storage,
    )
    back = LmdbCollectionCodec().read(storage).records[0]
    assert back.system.blocks["atoms"].columns["id"].values.tolist() == [7, 8]
    for frame, x in zip(back.trajectory.frames, (0.0, 1.0), strict=True):
        atoms = frame.blocks["atoms"]
        assert atoms.columns["id"].values.tolist() == [7, 8]
        assert atoms.columns["x"].values.tolist() == [x, x]


class TestColumnUnit:
    def test_header_stores_unit_beside_precision(self) -> None:
        values = np.array([1.0])
        stated = ColumnModel(dtype="f64", shape=values.shape, values=values, unit="nm")
        bare = ColumnModel(dtype="f64", shape=values.shape, values=values)
        stated_frame = decode_frame(
            encode_frame({"atoms": BlockModel(count=1, columns={"x": stated})}, {})
        )
        bare_frame = decode_frame(
            encode_frame({"atoms": BlockModel(count=1, columns={"x": bare})}, {})
        )
        assert stated_frame.blocks["atoms"].columns["x"].unit == "nm"
        assert bare_frame.blocks["atoms"].columns["x"].unit is None

    def test_bare_trajectory_round_trips_without_units(self, tmp_path) -> None:
        values = np.array([1.0])
        model = TrajectoryModel(
            frames=[
                FrameModel(
                    blocks={
                        "atoms": BlockModel(
                            count=1,
                            columns={
                                "x": ColumnModel(dtype="f64", shape=values.shape, values=values)
                            },
                        )
                    }
                )
            ],
            step=[0],
        )
        storage = LmdbTrajectoryStorage(tmp_path / "bare.mrec.lmdb")
        LmdbTrajectoryCodec().write(model, storage)
        back = LmdbTrajectoryCodec().read(storage)
        assert back.frames[0].blocks["atoms"].columns["x"].values.tolist() == [1.0]
