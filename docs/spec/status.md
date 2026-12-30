# Status group

Execution lifecycle for a record is stored in the `status` group. It is used
for monitoring, resume decisions, and UI summaries. Scientific result
arrays live on `frame`, `trajectory`, or `observables`; time series of
measurements live on `metrics`.

In the reference binding the contents are group attributes (one JSON
object). `status.state` is required whenever the group exists.

```text
status
 +-- state: string[]
 +-- (stage: string[])
 +-- (epoch)
 +-- (global_step)
 +-- (message: string[])
 +-- (started_at: string[])
 +-- (updated_at: string[])
 +-- (finished_at: string[])
 +-- (error)
 \-- ...
```

`state`

Lowercase lifecycle: `pending`, `running`, `succeeded`, `failed`,
`cancelled`, `skipped`. Writers may preserve custom states.

`state` is what the writer last recorded, not a liveness signal: a process
that is killed leaves `running` behind for ever. A reader that must tell a
live run from a dead one compares `updated_at` with the cadence the host
expects, or asks the host that started the run; it never takes `running` as
permission to treat the record as locked, nor its absence as permission to
append ([Chunking and packing](chunking.md#normative)).

`stage`

Current execution phase, independent of lifecycle state (e.g. `train`,
`eval`, `simulate`).

`epoch`, `global_step`

Reserved counters: non-negative JSON integers. Extra counters go under
`status.progress`, an object of named numbers. Progress values may be
negative or fractional. Booleans, strings and non-finite values are invalid
for both counters and progress. Write a counter as `2`, never `2.0`.
Omit unset `epoch`, `global_step` and `progress` keys. Explicit `null` is invalid.

The Python model checks these types when validating a document, including
one read from Zarr record attributes. For example,

```python
from molrec.core.model import StatusModel

status = StatusModel.model_validate_json(
    '{"state":"running","epoch":0,"global_step":2,"progress":{"delta":-0.25}}'
)
assert status.progress == {"delta": -0.25}
```

`message`

Free text for a human.

`started_at`, `updated_at`, `finished_at`

[RFC 3339](https://www.rfc-editor.org/rfc/rfc3339) timestamps **with an
explicit offset** (`Z` or `±hh:mm`); a timestamp without one names no
instant and is not valid here.

The Python models preserve the original spelling, including fractional
seconds and lowercase `t` or `z`. The same rule applies to `meta.created_at`.
Use `+02:00` for a two-hour offset. The models reject `+02`, `+0200` and
`+02:00:00`. Hours range from 00 to 23 and minutes from 00 to 59.

```python
from molrec.core.model import MetaModel, StatusModel

meta = MetaModel(created_at="2026-08-04T00:00:00Z")
status = StatusModel(state="running", started_at="2026-08-04t02:00:00.50+02:00")
assert status.started_at == "2026-08-04t02:00:00.50+02:00"
```

`error`

What went wrong: an object with at least `message` (string), and optionally
`type` (string) and `traceback` (string). A writer that records `failed`
**SHOULD** record `error` with it; a `failed` status without one is valid
(a run killed from outside has nothing to say), and so is an `error` kept
beside a later state (a retry that succeeded).

Every key a producer adds beyond these is preserved.

A run-shaped record is `meta` plus `status`, optionally with `metrics` and
`method`. `frame` is optional. See [Run surface](run.md).
