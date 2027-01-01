"""Independent dense columns and catalog from metrics.md and run-minimal."""

import json

from scripts.pin_metrics_events import GOLDEN
from scripts.pin_metrics_wal import pin as wal_pin


def pin():
    wal = wal_pin()
    summary = GOLDEN.parents[1] / "attrs/metrics.summary.json"
    catalog = json.loads(summary.read_text(encoding="utf-8"))
    columns = {}
    for key, entry in catalog["series"].items():
        points = [event for event in wal["events"] if event["key"] == key]
        assert entry == dict(
            type="scalar",
            count=len(points),
            latest_step=points[-1]["step"],
            latest_timestamp=points[-1]["wall_time"],
        )
        columns[key.replace("/", "%2F")] = {
            group: [point[field] for point in points]
            for group, field in (("series", "value"), ("steps", "step"), ("wall_time", "wall_time"))
        }
    assert wal["boundaries"] == [78, 157, 233]
    return dict(
        catalog=catalog,
        columns=columns,
        boundaries=wal["boundaries"],
        reserved={".": "%2E", "..": "%2E.", "zarr.json": "%7Aarr.json", "__x": "%5F_x"},
        retained=wal["retained_indices"],
    )


if __name__ == "__main__":
    print(json.dumps(pin(), allow_nan=False))
