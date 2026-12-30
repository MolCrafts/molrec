"""Offline expectations from metrics-wal.md, storage.md and the run-minimal golden."""

import json

from scripts.pin_metrics_events import GOLDEN
from scripts.pin_metrics_events import pin as event_pin


def pin():
    """Count LF boundaries independently of streaming and check the catalog."""
    raw = GOLDEN.read_bytes()
    prefix = raw[: raw.rfind(b"\n") + 1]
    summary = GOLDEN.parents[1] / "attrs/metrics.summary.json"
    counts = {"lines": prefix.count(b"\n"), "bytes": len(prefix)}
    assert counts == json.loads(summary.read_text(encoding="utf-8"))["wal"]
    logical = event_pin()
    return {
        "prefix_hex": prefix.hex(),
        "counts": counts,
        "boundaries": [i + 1 for i, byte in enumerate(prefix) if byte == 10],
        "events": logical["events"],
        "retained_indices": logical["retained_indices"],
        "tails_hex": [
            tail.hex() for tail in (b"", b"{", b"{}", b"\xe2\x82", prefix[:-1].split(b"\n")[-1])
        ],
        "corrupt_hex": [line.hex() for line in (b"\xff", b"{", b"[]", b"null", b"1", b"{}{}")],
        "paths": [
            "metrics/metrics.jsonl",
            "artifacts/metrics.mlp.jsonl",
            "artifacts/eval.mlp.jsonl",
        ],
        "append": (
            '{"t":"scalar","k":"é","s":3,"w":"2026-08-04T00:00:03Z",'
            '"v":0.125,"tags":{"run":"一"}}\n'
        ),
    }


if __name__ == "__main__":
    print(json.dumps(pin(), allow_nan=False))
