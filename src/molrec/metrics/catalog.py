"""Record metrics snapshots and dense scalar columns (docs/spec/metrics.md)."""

from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from molrec import jsonvalue
from molrec.core.model import NUMPY_DTYPE, ArrayNodeModel, MetaModel, NodeModel
from molrec.metrics import MetricEvent, MetricSeries
from molrec.metrics.wal import WalRead
from molrec.safe_name import original_name, safe_name


@dataclass(frozen=True)
class MetricsView:
    """Merged points by original key. A truncated log contributes no events."""

    series: MetricSeries
    truncated: bool = False


def _coverage(node: NodeModel, wal: WalRead) -> int | None:
    """Return the covered physical line count, or None on loss of history."""
    if "wal" not in node.attributes:
        return wal.lines if "series" in node.groups else 0
    mark = node.attributes["wal"]
    if not isinstance(mark, dict) or any(
        type(mark.get(k)) is not int or mark[k] < 0 for k in ("lines", "bytes")
    ):
        raise ValueError("invalid metrics watermark")
    lines, size = mark["lines"], mark["bytes"]
    if not wal.exists or wal.bytes < size or wal.lines < lines:
        return None
    if (wal.line_ends[lines - 1] if lines else 0) != size:
        raise ValueError("metrics watermark does not match LF boundary")
    return lines


def _column(group: NodeModel, name: str, dtype: str, shape: tuple[int, ...]):
    array = group.arrays.get(name)
    if (
        array is None
        or array.dtype != dtype
        or array.shape != shape
        or len(shape) != 1
        or array.values is None
    ):
        raise ValueError(f"expected aligned {dtype} vector for {name!r}")
    return array.values.tolist()


def _unstepped_history(history, numbers, stamps):
    """Join by ordinal, allowing gaps after a repaired or restarted WAL.

    With incomplete history, match the surviving subsequence from the end so
    new appends take their own slots even when earlier points are identical.
    """
    if len(history) >= len(numbers):
        return history[len(history) - len(numbers) :]
    aligned = [None] * len(numbers)
    i = len(numbers) - 1
    for index in reversed(range(len(history))):
        event = history[index]
        while i > index and (
            stamps[i] != event.wall_time
            or jsonvalue.encode("f64", numbers[i]) != jsonvalue.encode("f64", event.value)
        ):
            i -= 1
        aligned[i] = event
        i -= 1
    return aligned


def reconcile(
    node: NodeModel | None, wal: WalRead, *, meta: MetaModel, writer: bool = False
) -> MetricsView:
    """Keep dense scalar authority and join WAL-only fields before applying newer events."""
    node = node or NodeModel()
    covered = _coverage(node, wal)

    values = node.groups.get("series", NodeModel())
    times = node.groups.get("wall_time", NodeModel())
    steps = node.groups.get("steps", NodeModel())
    if times.arrays.keys() != values.arrays.keys() or steps.arrays.keys() - values.arrays.keys():
        raise ValueError("unaligned metrics columns")

    if writer:
        for event in wal.events:
            check_step(event)
    if covered == 0 and "series" not in node.groups:
        return MetricsView(wal.series)

    result = MetricSeries(meta=meta, writer=writer)
    # Keep only the last covered event per step (including removal of tags).
    indexed = defaultdict(dict)
    sequential = defaultdict(list)
    if covered is not None:
        for line, event in zip(wal.event_lines, wal.events, strict=True):
            if line <= covered and event.type == "scalar":
                if event.step is None:
                    sequential[event.key].append(event)
                else:
                    indexed[event.key][event.step] = event

    for name, array in values.arrays.items():
        key = original_name(name)
        if safe_name(key) != name:
            raise ValueError(f"noncanonical metric name {name!r}")
        stepped = name in steps.arrays
        result._declare(key, "scalar", stepped)
        numbers = _column(values, name, "f64", array.shape)
        stamps = _column(times, name, "string", array.shape)
        indices = _column(steps, name, "i64", array.shape) if stepped else None
        if indices is not None and len(set(indices)) != len(indices):
            raise ValueError(f"duplicate dense step for {key!r}")
        if indices is None:
            history = _unstepped_history(sequential[key], numbers, stamps)
        for i, number in enumerate(numbers):
            fields = dict(
                type="scalar", key=key, wall_time=stamps[i], value=jsonvalue.encode("f64", number)
            )
            if indices is not None:
                fields["step"] = indices[i]
                prior = indexed[key].get(indices[i])
            else:
                prior = history[i]
            if prior is not None and prior.tags is not None:
                fields["tags"] = prior.tags
            result.add(fields)

    for line, event in zip(wal.event_lines, wal.events, strict=True):
        if covered is not None and (line > covered or event.type != "scalar"):
            result.add(event)
        elif writer or (covered is not None and event.key in result):
            # Even ignored history constrains what can be appended to this file.
            result._declare(event.key, event.type, event.step is not None, reserve_only=True)
    return MetricsView(result, truncated=covered is None)


def with_watermark(node: NodeModel, lines: int, size: int | None) -> NodeModel:
    """Record an exact complete prefix, omitting wal when the file is missing."""
    attrs = dict(node.attributes)
    if size is None:
        attrs.pop("wal", None)
    else:
        attrs["wal"] = {**attrs.get("wal", {}), "lines": lines, "bytes": size}
    return node.model_copy(update={"attributes": attrs})


def check_step(event: MetricEvent) -> None:
    if event.type == "scalar" and event.step is not None and not -(2**63) <= event.step < 2**63:
        raise ValueError("scalar step outside i64 range")


def densify(node: NodeModel, series: MetricSeries) -> NodeModel:
    """Replace only scalar columns and summaries. Preserve extension attributes."""
    groups = dict(node.groups)
    catalog = dict(node.attributes.get("series", {}))
    columns = {
        name: dict(groups[name].arrays) if name in groups else {}
        for name in ("series", "steps", "wall_time")
    }
    for key, points in series.items():
        if points and points[0].type != "scalar":
            continue
        name = safe_name(key)
        last = points[-1] if points else None
        catalog[key] = {
            **catalog.get(key, {}),
            "type": "scalar",
            "count": len(points),
            "latest_step": last.step if last else None,
            "latest_timestamp": last.wall_time if last else None,
        }
        data = {
            "series": ("f64", [p.value for p in points]),
            "wall_time": ("string", [p.wall_time for p in points]),
        }
        if (last and last.step is not None) or name in columns["steps"]:
            for point in points:
                check_step(point)
            data["steps"] = ("i64", [p.step for p in points])
        for group, (dtype, items) in data.items():
            previous = columns[group].get(name)
            array = np.asarray(items, dtype=NUMPY_DTYPE[dtype])
            columns[group][name] = ArrayNodeModel(
                dtype=dtype,
                shape=array.shape,
                values=array,
                attributes=previous.attributes if previous else {},
            )
    for name, arrays in columns.items():
        if arrays or name in groups:
            old = groups.get(name, NodeModel())
            groups[name] = NodeModel(attributes=old.attributes, arrays=arrays, groups=old.groups)
    return NodeModel(
        attributes={**node.attributes, "series": catalog}, groups=groups, arrays=node.arrays
    )
