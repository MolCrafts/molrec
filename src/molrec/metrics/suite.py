"""Plain-file WAL cases independent of the dense record adapter."""

from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class WalCase:
    """Read initial, then reopen and append event. None means refuse both operations."""

    path: str
    initial: bytes
    event: dict[str, object]
    expected_events: tuple[dict[str, object], ...] | None
    expected_bytes: bytes | None


def wal_cases() -> Iterator[WalCase]:
    """Record and host recovery, compact output and complete-line corruption."""
    event = dict(type="scalar", key="loss", wall_time="2026-08-04T12:00:00Z", value=0.42)
    line = b'{"t":"scalar","k":"loss","w":"2026-08-04T12:00:00Z","v":0.42}\n'
    for path in (
        "metrics/metrics.jsonl",
        "artifacts/metrics.mlp.jsonl",
        "artifacts/eval.mlp.jsonl",
    ):
        prefix = b" \r\n" + line
        yield WalCase(path, prefix + b'{"k":"\xc3', event, (event,), prefix + line)
        yield WalCase(path, line[:-1], event, (), line)
        yield WalCase(path, b"\x1e\ntorn", event, None, None)
        for corrupt in (b"\xff\n", b"{\n", b"[]\n"):
            yield WalCase(path, prefix + corrupt + line, event, None, None)
