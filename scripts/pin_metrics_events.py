"""Offline expectations from docs/spec/metrics.md, Events, and the run golden."""

import json
from pathlib import Path

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures/run-minimal/metrics/metrics.jsonl"


def pin():
    """Expand the fixture fields and state the prose cases independently."""
    events = [
        dict(type=row["t"], key=row["k"], step=row["s"], wall_time=row["w"], value=row["v"])
        for row in map(json.loads, GOLDEN.read_text(encoding="utf-8").splitlines())
    ]
    return {
        "events": events,
        # For input steps 2, 1, 2 the third event takes the first slot.
        "retained_indices": [2, 1],
        "invalid_scalars": [None, True, [], {}, "1", "nan", "+Infinity", "-Inf"],
        "invalid_steps": [None, False, 1.0, "1"],
    }


if __name__ == "__main__":
    print(json.dumps(pin(), allow_nan=False))
