# India Trading Agent

Private personal-trading research project. Current milestone: M1, Sprint 1.

## Safety boundary

Research-only starter. NSE cash equities only, both long and eligible intraday short research. No F&O, Groww credentials, SDK, broker calls, live orders, model API, dashboard, deployment or subscriptions. All intraday datasets used during M1 are synthetic. Permitted public daily/reference datasets require documented rights and source provenance; if uncertain, use synthetic data.

Sprint 1 includes the project scaffold and versioned, validated domain models, not an implemented trading system. The living project master document is the authoritative decision and review record.

## Local setup (proposed; lock/install validation pending)

Python 3.12 and uv; use the commands below after verifying package access and resolving the dependency lock.

```sh
uv lock
uv sync --locked
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

With Pydantic v2 and tzdata available, the synthetic domain and bootstrap tests also run through the standard library test runner:

```sh
python -m unittest discover -s tests -v
```

Commit the reviewed uv.lock once dependency resolution and test runs succeed. Do not commit virtual environments, actual market data, secret files or local research outputs.

## Package boundaries

- `trading/domain/`: pure versioned models for instruments, eligibility, sessions, candles, market events and dataset provenance; no broker or data I/O. Future ports remain pending.
- `trading/data/`: validated synthetic/reference datasets, calendar, provenance, Parquet/DuckDB adapters.
- `trading/research/`: offline replay orchestration, virtual clock and simulator (later M1).
- `fixtures/synthetic/`: small, generated, reproducible inputs only.
- `config/replay/`: synthetic replay configuration only.
- `tests/`: unit and integration tests.

Later engine, guardian, API and Vercel frontend directories will be added when their milestones are authorized. No stub adapter may send broker orders.

Initial domain contracts enforce exact prices, UTC timestamps, synthetic scope, cash-only instruments, publication-time visibility and provenance declarations. Cross-record calendar/identity validation, dataset rights evidence/checksum verification, revision selection, Parquet/DuckDB integration, dependency lock and full lint/test suites remain Sprint 1 work. Use validated constructors; do not use model_construct or model_copy(update=...) as a validation boundary.
