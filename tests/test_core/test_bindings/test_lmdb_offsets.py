"""Independent MRF1 pins from docs/spec/lmdb.md, Frame bytes.

Run as a script to emit JSON Lines. Each expected result is a values and mask
pair, or null when the reader must reject the frame.
"""

import json
import struct


def _pins():
    numbers = struct.pack("<4h", 257, -2, 3, 4)
    mask = b"\x00\x01"
    numeric = {"dtype": "i16", "shape": [2, 2], "offset": 0}
    strings = {"dtype": "string", "shape": [2], "values": ["A", "B"]}
    values = [[257, -2], [3, 4]]
    mixed = [False, True]
    flags = {"dtype": "bool", "shape": [2, 2], "offset": 0}
    yield "bool", flags, mask * 2 + b"\xff" * 4, ([mixed, mixed], None)
    yield "bool-negative", dict(flags, shape=[-1]), mask, None
    yield "bool-empty", dict(flags, shape=[0, 2]), b"", ([], None)
    for bad in (2, 255):
        corrupt = bytes([0, bad])
        yield f"bool-{bad}", flags, mask + corrupt, None
        yield f"mask-byte-{bad}", dict(numeric, validity=8), numbers + corrupt, None
        yield f"string-mask-byte-{bad}", dict(strings, validity=0), corrupt, None

    yield "zero", numeric, numbers, (values, None)
    yield "aligned", dict(numeric, offset=8), bytes(8) + numbers, (values, None)
    yield (
        "mask-zero",
        dict(numeric, offset=8, validity=0),
        mask + bytes(6) + numbers,
        (values, mixed),
    )
    yield "mask-end", dict(numeric, validity=8), numbers + mask, (values, mixed)
    yield "string-mask", dict(strings, validity=8), bytes(8) + mask, (["A", "B"], mixed)
    yield "empty", dict(numeric, shape=[0, 2], validity=0), b"", ([], None)

    for name, column, field, payload in (
        ("numeric", numeric, "offset", bytes(8) + numbers),
        ("mask", numeric, "validity", numbers + mask),
        ("string-mask", strings, "validity", bytes(8) + mask),
    ):
        for bad in (-8, 0.5, 8.5, 8.0, 1, 24, False, "0", None):
            yield f"{name}-{bad!r}", {**column, field: bad}, payload, None
        yield f"{name}-short", {**column, field: 8}, payload[:-1], None


def _frame(column, payload):
    block = {"count": column["shape"][0], "columns": {"flag": column}}
    header = json.dumps({"blocks": {"atoms": block}, "meta": {}}).encode()
    return b"MRF1" + struct.pack("<I", len(header)) + header + bytes(-len(header) % 8) + payload


if __name__ == "__main__":
    for name, column, payload, expected in _pins():
        print(json.dumps({"id": name, "hex": _frame(column, payload).hex(), "expected": expected}))
else:
    import numpy as np
    import pytest

    from molrec.core.bindings.lmdb import decode_frame, encode_frame
    from molrec.core.model import BlockModel, ColumnModel

    def test_encode_canonical_bool_bytes():
        data = np.frombuffer(bytes([128, 0, 255]), dtype=bool)
        mask = np.frombuffer(bytes([0, 255, 128]), dtype=bool)
        flag = ColumnModel(dtype="bool", shape=(3,), values=data, validity=mask)
        block = BlockModel(count=3, columns={"flag": flag})
        frame = encode_frame({"atoms": block}, {})

        end = 8 + struct.unpack_from("<I", frame, 4)[0]
        entry = json.loads(frame[8:end])["blocks"]["atoms"]["columns"]["flag"]
        payload = frame[end + (-end) % 8 :]
        for field, expected in (("offset", [1, 0, 1]), ("validity", [0, 1, 1])):
            start = entry[field]
            assert start % 8 == 0
            assert payload[start : start + 3] == bytes(expected)

        result = decode_frame(frame).blocks["atoms"].columns["flag"]
        assert result.values.tolist() == [True, False, True]
        assert result.validity.tolist() == [False, True, True]
        assert data.tobytes() == bytes([128, 0, 255])
        assert mask.tobytes() == bytes([0, 255, 128])

    @pytest.mark.parametrize(
        "column,payload,expected",
        [pytest.param(column, data, want, id=name) for name, column, data, want in _pins()],
    )
    def test_frame_offsets(column, payload, expected):
        value = _frame(column, payload)
        if expected is None:
            with pytest.raises(ValueError):
                decode_frame(value)
            return
        result = decode_frame(value).blocks["atoms"].columns["flag"]
        values, mask = expected
        dtype = {"string": str, "i16": np.int16, "bool": bool}[column["dtype"]]
        wanted = np.asarray(values, dtype=dtype).reshape(column["shape"])
        np.testing.assert_array_equal(result.values, wanted, strict=True)
        if mask is None:
            assert result.validity is None
        else:
            np.testing.assert_array_equal(result.validity, np.asarray(mask), strict=True)

    def test_collection_refuses_bad_buffers():
        from molrec.core.suite import CollectionSuite

        ids = {
            case.id
            for case in CollectionSuite().cases()
            if case.backends == ("lmdb",) and case.rejects_on == "read" and case.expect_violation
        }
        assert {
            f"reject-lmdb-{field}-{reason}"
            for field in ("offset", "validity")
            for reason in ("negative", "fractional", "misaligned", "past-end")
        } <= ids

        assert {
            f"reject-lmdb-{dtype}-{field}-byte-{bad}"
            for dtype, field in (("bool", "offset"), ("i32", "validity"), ("string", "validity"))
            for bad in (2, 255)
        } <= ids

    def test_buffer_extent_does_not_wrap():
        column = {"dtype": "i16", "shape": [2**32, 2**32], "offset": 0}
        with pytest.raises(ValueError, match="buffer runs past"):
            decode_frame(_frame(column, b""))
