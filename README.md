# MolRec

[![CI](https://img.shields.io/github/actions/workflow/status/MolCrafts/molrec/test.yml?label=CI)](https://github.com/MolCrafts/molrec/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-BSD--3--Clause-blue)](LICENSE)

MolRec is a specification for a scientific record: one self-describing package
of molecular and operational data that independent tools exchange without
knowledge of each other. A record holds molecular systems, snapshots and
trajectories, force-field parameters, scientific observables and the status,
metrics and method of a run. This repository contains the normative prose of
the specification and a Python package, `molrec`, that states the same
contract as pydantic models, generates the JSON Schemas for other languages,
provides reference codecs for Zarr V3 and LMDB, and runs a conformance suite
against any implementation. A record on disk is a directory `*.mrec/`, which is
a Zarr V3 hierarchy, or its packed form `*.mrec.zip`.

Atomistic and machine-learning workflows produce coordinates, cells,
densities, energies, force-field tables, training curves and workflow state,
and each code invents its own format for them. A tool that reads another's
output has to guess a private layout and infer meaning from array shapes.
MolRec is built to be the one language-neutral contract between such tools. A
record written by one tool is read by another without guessing; metadata is
explicit and is never inferred from the shape of an array; the same root
serves molecular dynamics packages, electronic-structure results and training
runs; and a reader preserves the sections, blocks and columns it does not
interpret, so that new content passes through tools that do not know it. The
semantics are independent of the storage backend: the Zarr V3 layout is the
reference binding, not the definition.

MolRec is under active development and the specification may change between
releases.

## Building molrec

The specification is read in [`docs/spec`](docs/spec) or in the
[manual](https://docs.molcrafts.org/molrec/). The Python package `molrec` is
not published to a package index and is used from a checkout. It requires
Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/MolCrafts/molrec.git
cd molrec
uv sync --locked --extra test
uv run --locked pytest -q -m "not molrs"
```

These commands run every test that does not need the reference implementation
and compile nothing. The `dev` extra adds
[molpy](https://github.com/MolCrafts/molpy), built from a checkout at
`../molpy` of the revision recorded as `MOLPY_REF` in `.github/partners.env`,
which requires a Rust toolchain. The suite then judges molpy as well:

```bash
git clone https://github.com/MolCrafts/molpy.git ../molpy
git -C ../molpy checkout "$(sed -n 's/^MOLPY_REF=//p' .github/partners.env)"
uv sync --locked --extra dev
MOLREC_REQUIRE_MOLRS=1 uv run --locked pytest -q
```

## Example

A record is a tree of named sections. This record carries every section at
once; each root group is listed with its kind, its attribute keys and its
children:

```text
tour.mrec/          the root group; its attributes: {}
 \-- meta/          document         attributes: creator, created_at, units
 \-- system/        frame-shaped     attributes: smiles, total_charge, _meta_types
 |                                   children:   atoms/, bonds/, angles/, dihedrals/
 \-- frame/         frame-shaped     attributes: smiles, total_charge, units,
 |                                               _meta_types
 |                                   children:   atoms/, bonds/, density/, box/
 \-- trajectory/    sequence         attributes: sequence_schema, step_progression,
 |                                               time_progression, nstep
 |                                   children:   meta/, atoms/, box/
 \-- forcefield/    frame-shaped     attributes: name, units, special_bonds, styles
 |                                   children:   angle.harmonic/, atom.full/,
 |                                               bond.harmonic/, dihedral.periodic/,
 |                                               pair.lj%2Fcut/
 \-- observables/   array section    children:   meta/, dipole, msd
 \-- method/        document         attributes: type, description, engine
 \-- status/        document         attributes: state, stage, global_step, started_at,
 |                                               finished_at
 \-- metrics/       catalog + series attributes: wal, series
                                     children:   series/, steps/, wall_time/,
                                                 metrics.jsonl
```

Only `meta` is required, together with at least one of `frame`, `system`,
`trajectory`, `forcefield` and `status`. The tree is taken from
[Layout by example](docs/layout.md), whose listings are generated from what the
reference codecs write.

An implementation is held to the specification through an adapter with two
methods per module and no assertions. `write` serializes a model with the
implementation and `read` returns what the implementation reads back; the
suite runs each case in both directions against the reference codec. The
adapter that puts molpy's force-field section under the suite:

```python
from pathlib import Path

import molpy as mp
import molrec


class MolrsForceFieldAdapter(molrec.core.adapter.ForceFieldAdapter):
    backends = ("zarr",)
    refusal_types = (ValueError, mp.core.BlockDtypeError)

    def write(self, model, storage):
        mp.io.write_mrec(Path(storage.uri), forcefield=_to_section(model))

    def read(self, storage):
        return _from_section(mp.io.mrec.MrecFile(Path(storage.uri)).forcefield())


class Molrs(molrec.adapter.Implementation):
    name = "molrs"
    version = mp.__version__
    forcefield = MolrsForceFieldAdapter()


report = molrec.suite.ConformanceSuite(Molrs()).run()
report.report()
assert report.ok
```

This is an excerpt from [`tests/molrs_adapter.py`](tests/molrs_adapter.py),
where `_to_section` and `_from_section` convert between the model and molpy's
own objects. A module for which no adapter is declared is reported as skipped.

## Specification

- Record
  - Documents: `meta` (identity, required), `status` (lifecycle), `method`
    (how a job was run)
  - Frame-shaped sections: `frame` (one snapshot), `system` (topology),
    `forcefield` (parameter tables, one per style)
  - Sequence: `trajectory`, an ordered series of frames with `step` and
    optional `time`
  - Arrays: `observables`, named result arrays with their metadata
  - Run measurements: `metrics`
  - Unknown sections, blocks, columns and keys are preserved by readers
- Containers
  - Column, block and frame, with an optional box
  - Data types: `f64`; `i8` to `i64`; `u8` to `u64`; `bool`; `string`; `c64`
    and `c128`
  - Nullable columns, declared precision, row references between blocks
- Conventions
  - Standardized identifiers for atoms and relations such as bonds
  - Units, stated once per record
  - Typed JSON values in documents
- Collections
  - Many records under one trajectory declaration, with a shared force field
- Storage bindings
  - Zarr V3: one root per record, documents as group attributes, a fixed set
    of codecs that every reader decodes, the packed form `*.mrec.zip`
  - Ragged trajectory layout: append-first, blocks stored only where they
    change
  - Metrics: dense Zarr series and an append-only JSONL write-ahead log
  - LMDB: a collection in one file, suffix `.mrec.lmdb`
- JSON Schemas, generated from the models
  - `schema/core`: record, documents, frame, block, column, cell, trajectory,
    collection, force field
  - `schema/observables`: the observables section
  - `schema/binding`: the trajectory declaration `sequence_schema`
  - `schema/ref`: a pointer from one record into another
  - `schema/report`: a conformance violation
  - `schema/draft/observables`: a draft that is not part of the contract

The prose is normative; the schemas describe the same documents.

## Conformance

The conformance suite has one module per part of the contract: `core`,
`record`, `trajectory`, `collection`, `forcefield` and `observables`. Each
positive case is run in both directions, the implementation writing and the
reference codec reading, then the reverse, and comparison is made on the
model, never on bytes: chunk size, codec and attribute order are left to the
implementation. A negative case passes only when the implementation refuses
the input, with `molrec.refusal.Refusal` or an exception type the adapter
declares. `molrec.bench.BenchmarkSuite` times the same adapters.

[`fixtures`](fixtures) holds the records and documents used for alignment
across repositories:

- `fixtures/schema`: for every published schema, at least one instance it must
  accept and one it must refuse
- `fixtures/run-minimal`: a run-shaped record (`meta`, `status`, `metrics`) as
  text
- `fixtures/precision.mrec.zip`: a packed record whose coordinates declare a
  precision

The reference implementation is [molpy](https://github.com/MolCrafts/molpy):
its Rust core, molrs, provides the containers and the Zarr reader and writer
(`molpy.io.write_mrec`, `molpy.io.mrec`). The LMDB codec in this repository is
the plain reference for collections; the collection store used by training
jobs belongs to [molhub](https://github.com/MolCrafts/molhub).

## Documentation

- [The manual](https://docs.molcrafts.org/molrec/) is built from
  [`docs`](docs) with Zensical.
- [Objective](docs/spec/specification.md) states the scope, the notation and
  the general organization of a record.
- [Overview](docs/spec/overview.md) defines the sections, their kinds and how
  to add content.
- [Containers](docs/spec/frame.md), [Trajectory](docs/spec/trajectory.md),
  [Collection](docs/spec/collection.md), [System](docs/spec/system.md),
  [Force field](docs/spec/forcefield.md),
  [Observables](docs/spec/observables.md) and the
  [run surface](docs/spec/run.md) are the chapters of the specification.
- [Conventions](docs/spec/conventions.md) lists the standardized identifiers,
  dtypes and units.
- [Why Zarr V3](docs/spec/zarr.md), [Root layout](docs/spec/storage.md),
  [Chunking and packing](docs/spec/chunking.md),
  [Metrics WAL](docs/spec/metrics-wal.md),
  [Ragged trajectory](docs/spec/ragged.md) and the
  [LMDB binding](docs/spec/lmdb.md) describe the storage bindings.
- [Layout by example](docs/layout.md) shows small records as the trees the
  reference codecs write.
- [Issue tracker](https://github.com/MolCrafts/molrec/issues) for questions
  and proposed changes.

## Directory organization

- [`docs`](docs): The specification and the sources of the manual
- [`schema`](schema): JSON Schemas generated from the models
- [`src`](src): The Python package `molrec`: models, storage bindings,
  adapters, conformance and benchmark suites
- [`fixtures`](fixtures): Golden records and schema instances
- [`tests`](tests): Tests of the package, and the adapter for molpy
- [`regressions`](regressions): Standalone scripts that exercise one part of
  the contract with the public models
- [`scripts`](scripts): Generator of the layout chapter and the helpers used by
  the Git hooks

## Contributing

Changes are submitted as pull requests against the `dev` branch. The checks
that CI runs are installed as Git hooks with `pre-commit install`. A change to
the contract updates the prose in `docs/spec`, the models in
`src/molrec/core/model.py` and the schemas generated from them with
`python -m molrec.schema_export schema`.

## License

MolRec is distributed under the [BSD 3-Clause License](LICENSE).
