"""Logical metric events and per-key series for records and host logs."""

import json
from collections.abc import Iterator, Mapping
from decimal import Decimal
from typing import Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from molrec import jsonvalue
from molrec.core.model import MetaModel, Timestamp, _ascii_folded
from molrec.safe_name import safe_name

__all__ = ["MetricEvent", "MetricSeries"]


class MetricEvent(BaseModel):
    """A logical event. Scalars decode to floats, including NaN and infinities.

    Use model_dump(exclude_unset=True) for the logical JSON fields.
    Custom type declarations are checked by the receiving series.
    """

    model_config = ConfigDict(strict=True, frozen=True, allow_inf_nan=False, extra="forbid")

    type: str = Field(min_length=1)
    key: str
    wall_time: Timestamp
    value: JsonValue
    step: int | None = None
    tags: dict[str, JsonValue] | None = None

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs) -> Self:
        """Read logical JSON, including nested values beyond Pydantic's parser limit."""
        try:
            data = json.loads(json_data, parse_int=lambda token: int(Decimal(token)))
        except (ValueError, RecursionError) as exc:
            error = {"type": "json_invalid", "input": json_data, "ctx": {"error": str(exc)}}
            raise ValidationError.from_exception_data(cls.__name__, [error]) from exc
        return cls.model_validate(data, **kwargs)

    def model_dump_json(self, **kwargs) -> str:
        """Write logical JSON even at the deepest nesting accepted by JsonValue."""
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
                parts = (encode(v, level + 1) for v in item)
            else:
                left, right = "{", "}"
                colon = ":" if indent is None else ": "
                parts = (encoder.encode(k) + colon + encode(v, level + 1) for k, v in item.items())
            if indent is None:
                return left + ",".join(parts) + right
            pad = "\n" + " " * (level * indent)
            child = pad + " " * indent
            return left + child + ("," + child).join(parts) + pad + right

        return encode(self.model_dump(**kwargs))

    @model_validator(mode="wrap")
    @classmethod
    def _finite_json(cls, data, handler, info: ValidationInfo):
        # Nested models bypass model_validate_json. In JSON mode JsonValue
        # accepts raw NaN and Infinity even with allow_inf_nan=False.
        if info.mode == "json":
            return cls.model_validate(data)
        return handler(data)

    @field_validator("key")
    @classmethod
    def _key(cls, key: str) -> str:
        safe_name(key)
        return key

    @field_validator("step", "tags")
    @classmethod
    def _optional(cls, value):
        if value is None:
            raise ValueError("omit an absent field instead of passing null")
        return value

    @field_validator("value")
    @classmethod
    def _value(cls, value: JsonValue, info: ValidationInfo) -> JsonValue:
        if info.data.get("type") != "scalar":
            return value
        try:
            return jsonvalue.decode("f64", value)
        except OverflowError as exc:
            raise ValueError("number outside f64 range") from exc

    @field_serializer("value")
    def _encode_value(self, value: JsonValue) -> JsonValue:
        return jsonvalue.encode("f64", value) if self.type == "scalar" else value


class MetricSeries(Mapping[str, tuple[MetricEvent, ...]]):
    """Accumulate events by original key. Index a key for a snapshot in log order.

    Pass meta=record.meta to enforce module declarations, or omit it for
    host logs. Set writer=True to refuse ASCII case collisions.
    """

    def __init__(self, *, meta: MetaModel | None = None, writer: bool = False):
        self._modules = None if meta is None else frozenset(meta.modules or {})
        self._spellings: dict[str, str] | None = {} if writer else None
        self._points: dict[str, list[MetricEvent] | dict[int, MetricEvent]] = {}

    def add(self, data: MetricEvent | dict[str, object]) -> None:
        """Validate and append one event, replacing a repeated step in place."""
        if isinstance(data, MetricEvent):
            # Revalidate mutable JSON fields and restore typed nonfinite strings.
            data = data.model_dump(exclude_unset=True)
        event = MetricEvent.model_validate(data)
        if self._modules is not None and event.type != "scalar" and event.type not in self._modules:
            raise ValueError(f"undeclared metric module {event.type!r}")

        key = event.key
        points = self._points.get(key)
        if points is None:
            if self._spellings is not None:
                previous = self._spellings.setdefault(_ascii_folded(key), key)
                if previous != key:
                    raise ValueError(f"metric keys {previous!r} and {key!r} collide")
            points = self._points[key] = [] if event.step is None else {}
        else:
            first = points[0] if isinstance(points, list) else next(iter(points.values()))
            if first.type != event.type:
                raise ValueError(f"inconsistent metric type for {key!r}")

        if isinstance(points, list) and event.step is None:
            points.append(event)
        elif isinstance(points, dict) and event.step is not None:
            # Reassignment preserves the step's first insertion position.
            points[event.step] = event
        else:
            raise ValueError(f"mixed step presence for {key!r}")

    def __getitem__(self, key: str) -> tuple[MetricEvent, ...]:
        points = self._points[key]
        events = points if isinstance(points, list) else points.values()
        return tuple(
            event.model_copy(deep=event.tags is not None or isinstance(event.value, (dict, list)))
            for event in events
        )

    def __contains__(self, key: object) -> bool:
        return key in self._points

    def __iter__(self) -> Iterator[str]:
        return iter(self._points)

    def __len__(self) -> int:
        return len(self._points)
