# India Trading Agent

Private personal-trading research project. Current milestone: M1, Sprint 1.

## Safety boundary

Research-only foundation. NSE cash equities only, both long and eligible intraday
short research. No F&O, Groww credentials, SDK, broker calls, live orders, model
API, dashboard, deployment or subscriptions. All intraday datasets used during
M1 are synthetic. Permitted public daily/reference datasets require documented
rights and provenance; no public data connector is implemented.

The project master document is the authoritative decision and review record.

## Reproducible local development

Python 3.12 and uv. The checked-in `uv.lock` is the resolved dependency graph
(including hashes and platform markers); use `--locked` so it is not modified
implicitly. The locked environment was installed and tested on Linux; run the
same checks on Windows before claiming platform compatibility.

```sh
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

Only regenerate the lock deliberately, then rerun checks and review the diff.
Never commit virtual environments, generated datasets, keys, account information
or research outputs. No broker or AI dependency is needed.

## Offline synthetic data workflow

The fixture generator uses two fictional instruments, a deliberately shortened
fictional regular session, a special session, a non-trading day and an unknown
calendar day. These are **not** actual NSE market hours or exchange data. The
seed fixes prices, volume and publication times. The fixture intentionally
includes missing, incomplete, delayed and revised bars, including a revision
that invalidates a previously valid candle.

```sh
uv run --locked python -m trading.data generate --root data --seed 42
uv run --locked python -m trading.data inspect data/synthetic-nse-v1/seed-42
uv run --locked python -m trading.data query data/synthetic-nse-v1/seed-42 --as-of 2026-01-05T03:52:00+00:00 --instrument syn:ALPHA
```

The first command publishes an immutable version. Reusing an existing seed
under the same root is refused; use another root for reproducibility checks.
Contents under the generated version directory:

```text
raw/generator.json
reference/reference.json
normalized/interval_sec=60/trade_date=YYYY-MM-DD/part-000.parquet
manifest.json
```

For seed 42 there are 26 expected instrument/interval slots, 25 observed slots,
27 stored candle revisions and 23 usable latest candles after all publications.
The manifest counts all artifacts (including source specification and reference
records), not only candles. Missing and incomplete observations are never made up.

The pipeline verifies reference identity and effective/known times, calendar
alignment, tick-size consistency, scope, provenance, unique traces, contiguous
revisions and chronological publication. The manifest records source and artifact
SHA-256 hashes, schema, row counts and coverage. Exact Decimal(18,4) prices and
UTC microsecond timestamps are stored in explicitly typed Parquet. Invalid
precision is rejected instead of rounded. A staged directory is verified before
publication by a same-filesystem rename; an existing version is never overwritten.
This is a local single-writer research store, not a crash-durable transactional
database or a tamper-proof externally authenticated archive.

DuckDB queries verified partitions by as-of timestamp, selecting the latest
revision known at that time **before** filtering incomplete/suspect rows. This
prevents resurrecting older invalidated data. Integration tests compare the SQL
result against an independent Python selector. The small fixture is fully
validated on each read; scaling, concurrency and permitted real data are
separate future work.

## Package boundaries

- `trading/domain/`: immutable versioned models and validation.
- `trading/data/`: seed-based fixtures, cross-record validation, manifest
  verification, partitioned Parquet and DuckDB queries.
- `trading/research/`: offline replay, virtual clock and simulator (pending).
- `tests/`: unit, property-based and integration checks.
- `config/replay/`, `fixtures/synthetic/`: future versioned synthetic research inputs.

Use validated constructors at data boundaries; Pydantic model_construct and
model_copy(update=...) are not validation boundaries. No strategy, risk
engine, live adapter, execution, API or web application has been implemented.
