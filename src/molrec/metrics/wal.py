"""Live metrics JSONL for records and hosts (docs/spec/metrics-wal.md)."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Self

from pydantic import ConfigDict

from molrec.core.model import MetaModel
from molrec.metrics import MetricEvent, MetricSeries

_KEYS = {"type": "t", "key": "k", "step": "s", "wall_time": "w", "value": "v", "tags": "tags"}


class _CompactEvent(MetricEvent):
    model_config = ConfigDict(alias_generator=_KEYS.__getitem__)


def _scan(
    lines: Iterable[bytes], series: MetricSeries, source: Path | str
) -> Iterator[tuple[int, int, dict[str, object] | None]]:
    end = 0
    for number, raw in enumerate(lines, 1):
        if not raw.endswith(b"\n"):
            break
        end += len(raw)
        fields = None
        try:
            line = raw.decode("utf-8")
            if line.strip(" \t\r\n"):
                compact = _CompactEvent.model_validate_json(line)
                fields = compact.model_dump(exclude_unset=True)
                series.add(fields)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{source}: line {number}: {exc}") from exc
        yield number, end, fields


@dataclass(frozen=True)
class WalRead:
    """Complete history and merged points. Positions count from one, including blanks.

    line_ends holds cumulative byte counts for every complete line. event_lines
    gives the physical line number of each nonblank event in events.
    """

    exists: bool
    line_ends: tuple[int, ...]
    event_lines: tuple[int, ...]
    events: tuple[MetricEvent, ...]
    series: MetricSeries

    @classmethod
    def collect(
        cls, lines: Iterable[bytes] | None, series: MetricSeries, source: Path | str
    ) -> Self:
        """Scan a file or store buffer into a fresh series, retaining physical positions."""
        if lines is None:
            return cls(False, (), (), (), series)
        ends, numbers, events = [], [], []
        for number, end, fields in _scan(lines, series, source):
            ends.append(end)
            if fields is not None:
                numbers.append(number)
                events.append(MetricEvent.model_validate(fields))
        return cls(True, tuple(ends), tuple(numbers), tuple(events), series)

    @property
    def lines(self) -> int:
        return len(self.line_ends)

    @property
    def bytes(self) -> int:
        return self.line_ends[-1] if self.line_ends else 0


class WalWriter:
    """A single appender, valid only inside MetricWal.writer()."""

    def __init__(self, handle: BinaryIO, series: MetricSeries):
        self._handle = handle
        self._series = series

    def _prepare(self, data: MetricEvent | dict[str, object]) -> bytes:
        fields = MetricEvent.model_validate(data).model_dump(exclude_unset=True)
        compact = _CompactEvent.model_validate({_KEYS[k]: v for k, v in fields.items()})
        raw = (compact.model_dump_json(by_alias=True, exclude_unset=True) + "\n").encode()
        # Replay only the candidate. Encoding can succeed even when decoding
        # runs out of stack. The scanner updates the series after validation.
        next(_scan((raw,), self._series, "metrics append"))
        return raw

    def append(self, data: MetricEvent | dict[str, object]) -> None:
        """Validate a logical event and flush one compact UTF-8 line for live readers."""
        if self._handle.closed:
            raise ValueError("closed metrics writer")
        try:
            raw = self._prepare(data)
        except RecursionError as exc:
            raise ValueError("excessive metrics WAL nesting") from exc
        try:
            if self._handle.write(raw) != len(raw):
                raise OSError("short metrics WAL write")
            self._handle.flush()
        except BaseException:
            # Series state may now be ahead of disk. Reopen to recover.
            self._handle.close()
            raise


@dataclass(frozen=True)
class MetricWal:
    """A live log. Record densification and catalog reconciliation are separate."""

    path: Path
    meta: MetaModel | None

    @classmethod
    def record(cls, root: str | Path, *, meta: MetaModel) -> Self:
        """Use a live record root and its metadata for module declarations."""
        if not isinstance(meta, MetaModel):
            raise TypeError("record metrics require a MetaModel")
        return cls(Path(root) / "metrics/metrics.jsonl", meta)

    @classmethod
    def host(cls, root: str | Path, *, stem: str = "metrics") -> Self:
        """Use the host directory containing artifacts and a single filename stem."""
        if not stem or stem in (".", "..") or PureWindowsPath(stem).name != stem or "\0" in stem:
            raise ValueError("expected a single host filename stem")
        return cls(Path(root) / "artifacts" / f"{stem}.mlp.jsonl", None)

    def read(self, *, writer: bool = False) -> WalRead:
        """Ignore a torn suffix. A missing file yields an empty result with exists=False.

        Set writer=True when reopening to check ASCII collisions during replay.
        """
        series = MetricSeries(meta=self.meta, writer=writer)
        try:
            handle = self.path.open("rb")
        except FileNotFoundError:
            return WalRead.collect(None, series, self.path)
        with handle:
            return WalRead.collect(handle, series, self.path)

    @contextmanager
    def writer(self) -> Iterator[WalWriter]:
        """Replay once and discard only a torn suffix. Caller ensures exclusive writing."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as handle:
            handle.seek(0)
            series = MetricSeries(meta=self.meta, writer=True)
            end = 0
            for _, boundary, _ in _scan(handle, series, self.path):
                end = boundary
            if handle.seek(0, 2) != end:
                handle.truncate(end)
                handle.seek(end)
            yield WalWriter(handle, series)
