"""Logical metric events and per-key series for records and host logs."""

import json
import math
from collections.abc import Iterator, Mapping
from decimal import Decimal
from typing import Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_serializer,
    field_validator,
)

from molrec import jsonvalue
from molrec.core.model import MetaModel, Timestamp, _ascii_folded
from molrec.safe_name import safe_name

__all__ = ["MetricEvent", "MetricSeries"]


def _reject_constant(token: str):
    raise ValueError(f"invalid JSON number {token}")


def _copy_json(value, active=None):
    """Copy strict JSON without JsonValue's depth limit or implicit coercions."""
    kind = type(value)
    if value is None or kind in (str, int, bool):
        return value
    if kind is float and math.isfinite(value):
        return value
    if kind not in (dict, list):
        raise ValueError("expected finite JSON")
    if active is None:
        active = set()
    if id(value) in active:
        raise ValueError("circular JSON value")
    active.add(id(value))
    if kind is list:
        result = [_copy_json(item, active) for item in value]
    else:
        result = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("JSON object keys must be strings")
            result[key] = _copy_json(item, active)
    active.remove(id(value))
    return result


class MetricEvent(BaseModel):
    """A logical event. Scalars decode to floats, including NaN and infinities.

    Use model_dump(exclude_unset=True) for the logical JSON fields.
    Custom type declarations are checked by the receiving series.
    """

    model_config = ConfigDict(strict=True, frozen=True, allow_inf_nan=False, extra="forbid")

    type: str = Field(min_length=1)
    key: str
    step: int | None = None
    wall_time: Timestamp
    value: object
    tags: dict[str, object] | None = None

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs) -> Self:
        """Read logical JSON, including nested values beyond Pydantic's parser limit."""
        try:
            data = json.loads(
                json_data,
                parse_int=lambda token: int(Decimal(token)),
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError) as exc:
            error = {"type": "json_invalid", "input": json_data, "ctx": {"error": str(exc)}}
            raise ValidationError.from_exception_data(cls.__name__, [error]) from exc
        return cls.model_validate(data, **kwargs)

    def model_dump_json(self, **kwargs) -> str:
        """Write logical JSON including values beyond the Pydantic depth limit."""
        try:
            return super().model_dump_json(**kwargs)
        except ValueError as exc:
            if "Maximum serialization depth exceeded" not in str(exc):
                raise

        # Python-mode dumping still applies the typed scalar serializer.
        # json.dumps on the entire tree would impose Python's integer digit
        # limit, so format integer leaves exactly even in deeply nested data.
        indent = kwargs.pop("indent", None)
        encoder = json.JSONEncoder(ensure_ascii=kwargs.pop("ensure_ascii", False), allow_nan=False)

        def encode(item, level=0):
            if type(item) is int:
                return str(Decimal(item))
            if not isinstance(item, (list, dict)) or not item:
                return encoder.encode(item)
            if isinstance(item, list):
                left, right = "[", "]"
                parts = [encode(v, level + 1) for v in item]
            else:
                left, right = "{", "}"
                colon = ":" if indent is None else ": "
                parts = [encoder.encode(k) + colon + encode(v, level + 1) for k, v in item.items()]
            if indent is None:
                return left + ",".join(parts) + right
            pad = "\n" + " " * (level * indent)
            child = pad + " " * indent
            return left + child + ("," + child).join(parts) + pad + right

        return encode(self.model_dump(**kwargs))

    @field_validator("key")
    @classmethod
    def _key(cls, key: str) -> str:
        safe_name(key)
        return key

    @field_validator("step")
    @classmethod
    def _step(cls, value):
        if value is None:
            raise ValueError("omit an absent field instead of passing null")
        return value

    @field_validator("tags", mode="before")
    @classmethod
    def _tags(cls, tags):
        if type(tags) is not dict:
            raise ValueError("tags must be a JSON object")
        return _copy_json(tags)

    @field_validator("value")
    @classmethod
    def _value(cls, value: object, info: ValidationInfo) -> object:
        value = _copy_json(value)
        if info.data.get("type") != "scalar":
            return value
        try:
            return jsonvalue.decode("f64", value)
        except OverflowError as exc:
            raise ValueError("number outside f64 range") from exc

    @field_serializer("value", "tags")
    def _encode_payload(self, value, info):
        if info.field_name == "value" and self.type == "scalar":
            return jsonvalue.encode("f64", value)
        # Freezing the event does not freeze nested containers.
        return _copy_json(value)


class MetricSeries(Mapping[str, tuple[MetricEvent, ...]]):
    """Accumulate events by original key. Index a key for a snapshot in log order.

    Pass meta=record.meta to enforce module declarations, or omit it for
    host logs. Set writer=True to refuse ASCII case collisions.
    """

    def __init__(self, *, meta: MetaModel | None = None, writer: bool = False):
        self._modules = None if meta is None else frozenset(meta.modules or {})
        self._spellings: dict[str, str] | None = {} if writer else None
        self._declarations: dict[str, tuple[str, bool]] = {}
        self._points: dict[str, list[MetricEvent] | dict[int, MetricEvent]] = {}

    def add(self, data: MetricEvent | dict[str, object]) -> None:
        """Validate and append one event, replacing a repeated step in place."""
        if isinstance(data, MetricEvent):
            # Revalidate mutable JSON fields and restore typed nonfinite strings.
            data = data.model_dump(exclude_unset=True)
        event = MetricEvent.model_validate(data)
        self._declare(event.key, event.type, event.step is not None)
        points = self._points[event.key]
        if isinstance(points, list) and event.step is None:
            points.append(event)
        elif isinstance(points, dict) and event.step is not None:
            # Reassignment preserves the step's first insertion position.
            points[event.step] = event

    def _declare(self, key: str, kind: str, stepped: bool, *, reserve_only: bool = False) -> None:
        """Check a series even when its dense column is empty or its points are covered."""
        if self._modules is not None and kind != "scalar" and kind not in self._modules:
            raise ValueError(f"undeclared metric module {kind!r}")
        if key in self._declarations:
            previous_kind, previous_steps = self._declarations[key]
            if previous_kind != kind:
                raise ValueError(f"inconsistent metric type for {key!r}")
            if previous_steps != stepped:
                raise ValueError(f"mixed step presence for {key!r}")
        elif self._spellings is not None:
            previous = self._spellings.setdefault(_ascii_folded(key), key)
            if previous != key:
                raise ValueError(f"metric keys {previous!r} and {key!r} collide")
        self._declarations[key] = kind, stepped
        if not reserve_only and key not in self._points:
            self._points[key] = {} if stepped else []

    def __getitem__(self, key: str) -> tuple[MetricEvent, ...]:
        points = self._points[key]
        events = points if isinstance(points, list) else points.values()
        snapshots = []
        for event in events:
            updates = {}
            if event.tags is not None:
                updates["tags"] = _copy_json(event.tags)
            if isinstance(event.value, (dict, list)):
                updates["value"] = _copy_json(event.value)
            snapshots.append(event.model_copy(update=updates))
        return tuple(snapshots)

    def __contains__(self, key: object) -> bool:
        return key in self._points

    def __iter__(self) -> Iterator[str]:
        return iter(self._points)

    def __len__(self) -> int:
        return len(self._points)
