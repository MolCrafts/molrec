---
mol_project:
  name: molrec
  language: python
  stage: experimental
  build:
    install: "uv sync --extra dev"
    check: "uvx ruff@0.16.5 format --check . && uvx ruff@0.16.5 check ."
    test: "uv run pytest -q"
    test_single: "uv run pytest -q tests/<file>.py::<test>"
  arch:
    style: docs-first
    rules_section: "## Architecture"
  doc:
    style: plain
  science:
    required: false
  notes_path: .claude/notes/
  specs_path: .claude/specs/
---

# CLAUDE.md

MolRec is the **backend-neutral record contract** for the MolCrafts ecosystem.
This repository owns the **specification prose** (`docs/spec/*.md`,
normative), the **Python package** `molrec` that states the same contract as
code, and the **fixtures**:

- `src/molrec/core/model.py` — the pydantic models that *are* the contract
  (record, frame, block, column, cell, trajectory, collection, observables,
  documents). `schema/` is generated from them: `python -m
  molrec.schema_export schema` after any model change (a test fails on
  drift, and on any schema file no model produces).
- `src/molrec/core/bindings/` — the reference codecs: **Zarr V3** (`zarr.py`:
  bare frame, record, trajectory, force field; the arbiter the conformance
  suite reads and writes through) and **LMDB** (`lmdb.py`: the plain
  reference for a collection in one file). The collection store training
  jobs open is molhub's. `src/molrec/observables/` — the observables codec.
- `src/molrec/*suite*.py`, `core/suite.py` — the **conformance suite**:
  cases per module (`core`, `record`, `trajectory`, `collection`,
  `forcefield`, `observables`; drafts only when named). An implementation writes an
  adapter (two methods per module); `tests/molrs_adapter.py` is molrs's.
- `fixtures/` — the run-minimal text golden and `fixtures/schema/` (a valid
  and an invalid instance per published schema).

## Architecture

- **Record:** one root. Column / Block / Frame / Box are how it holds array
  data. A trajectory is a record section.
- **Conventions:** domain names (`atoms`, `atomi`/`atomj`, `system`,
  `status`, `metrics`, …) follow molpy's Frame/Block interchange scheme.
- **Reference binding:** one Zarr V3 root — live directory `*.mrec/` *is*
  that root; packed form is `*.mrec.zip`. Array groups + document sections
  as **group attributes**; live metrics = append-only JSONL text buffer
  (dense Zarr series + optional `metrics/metrics.jsonl` WAL). Trajectory
  encoding is the ragged CSR layout (`docs/spec/ragged.md`). Binding
  starts at `docs/spec/zarr.md`.
- **Collections:** many records under one trajectory declaration
  (`docs/spec/collection.md`), one LMDB file (`docs/spec/lmdb.md`).
  `lmdb.py` is the plain reference codec the suite judges. molhub owns the
  collection store.

Reference implementation of containers + Zarr I/O: `MolCrafts/molpy` (its Rust core, molrs).
Consumers: molpy, molnex, molexp, molvis, molhub — they adopt the contract.

## Commands

- Pure suite (no molrs, nothing compiles): `uv run --extra test
  pytest -q -m "not molrs"`.
- Lint: `uvx ruff@0.16.5 format --check . && uvx ruff@0.16.5 check .`.
- Layout chapter: `docs/layout.md`'s trees are generated from the codecs by
  `scripts/layout_examples.py`; after a codec or layout change run it with
  `--write` (`tests/test_layout_doc.py` fails on drift).
- Conformance of molrs, as `master` runs it: `molci check conformance`. It
  compiles the `../molpy` checkout: **only on a build machine, never a login
  node**.

## Hooks

Install the hooks once per clone, and `molci` once per machine:

```bash
uv tool install "molcrafts-ci @ git+https://github.com/MolCrafts/molcrafts-ci@v1"
uvx pre-commit install
```

- **commit** (staged files): file hygiene and ruff.
- **push**: the bare `import molrec` and the pure suite, when the push affects
  them. Nothing compiles, but `molci` wants the `../molpy` checkout to exist
  (`molci partners` clones it).

**Never `git commit --no-verify` / `git push --no-verify`**, and never merge
a red PR.

## Partners

`[partners]` in `.github/ci.toml` names the molpy version, always a tag, never
a branch: a release (`v0.20.0`) or, for unreleased work, a development tag
(`0.20.1-dev.1`, without the `v` that starts a release). CI checks it out into `../molpy`; locally `molci
partners` does so when there is no checkout yet, and an existing one is used as
it is. pyproject.toml takes molpy from there (`../molpy/molpy`, editable), so a
local `uv sync` builds whatever `../molpy` has checked out. To move molrec onto a
newer molpy, tag the MolCrafts/molpy `dev` commit it needs and name that tag, in a commit
of its own, and fix whatever the new molpy breaks here in the same push.
No `uv.lock` is tracked: a lock resolved against the sibling checkout records
that checkout's metadata, not the pin.

A change to the contract between molrec and molrs (molrs's adapter, the
conformance suite) lands as two pull requests into `dev` that name each
other's development tag, never by skipping a gate:

- molpy names a tag on the molrec commit that carries the adapter change;
- molrec names a tag on the molpy pull request's head, in a commit of its own.

Merge both once green (never a red one), with merge commits so the tagged
commits stay on `dev`. A release (a tag on `master`) is checked against the
molpy version that its release commit names.

## Spec hygiene

- No version key, no migration: before 1.0 a record carries no schema
  version and no reader converts or refuses an old layout. A `meta` key the
  spec does not name is preserved verbatim, like any unknown key; `meta`
  comes back as stored. Identity = `*.mrec` suffix + Zarr root; writers
  always create `meta/`.
- Scientific paths are `*.mrec/` / `*.mrec.zip`. Host metrics stay on the
  filename-gated `*.mlp.*` surface (live WAL `*.mlp.jsonl`).
- Cell contract name: `Box` / `box`.
- `observables/` is the kind-based layout in `docs/spec/observables.md`
  (matches molrs; `src/molrec/observables/`, models in `core/model.py`). The
  dims-based model in `src/molrec/draft/observables/` is a **draft**
  (`schema/draft/observables/`, conformance module `draft/observables`, never
  run unless named); adopting it is a normative change to `observables/`.
- `system` is strictly frame-shaped (flat blocks, no `parameters` child).
  Force-field parameters in the `forcefield` section
  (`docs/spec/forcefield.md`, frame-shaped: document attrs + one block per
  style; LMDB key `ff`); how a job ran in `method`.
- Keep section chapters aligned with `docs/spec/storage.md` and
  `docs/spec/zarr.md`: documents are Zarr group attributes; metrics JSONL
  is an append buffer.

## CI

A push runs the quick checks of `.github/ci.toml` (see Hooks). `master` runs every
check on Linux, then the suite and the conformance tests on macOS and Windows; a
pull request from a fork gets the push checks on Linux. The scheme is described in
[molcrafts-ci](https://github.com/MolCrafts/molcrafts-ci/blob/dev/docs/ci.md).
Cloudflare Pages deploys the site; molrec publishes nothing, so there is no
`release.yml`.

The `ci` ruleset (`dev` and the default branch) requires only `test / result`,
which is skipped, and so passes, on a pull request from this repository.
`protect-master` blocks deletion and force-pushes.
