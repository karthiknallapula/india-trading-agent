---
name: ita-nse-market-data
description: Use when developing or reviewing India Trading Agent NSE cash-equity ingestion, historical acceptance, point-in-time datasets, instrument or session references, candle and volume reconciliation, or scanner feed capacity.
---

# ITA NSE Market Data

Tie each dataset and result to an explicit permitted use, dated evidence and the information available at its cutoff. Use the project master decision record when available. Keep unsigned proposals and unresolved findings visible in the result.

## Pick the scope

- For synthetic work, use generated feeds and fixtures to check ingestion, scanning, replay and capacity assumptions. Report results as offline engineering evidence.
- For Scope A, verify account-specific entitlement, lineage and integrity, reproduce the checks against the frozen roster and plan, and use the recorded owner decision. The ceiling is `SINGLE_SOURCE_REVIEWED`. Historical acceptance and M3 stay blocked at this scope.
- For Scope B, verify independence back to original upstream records and documented transformations. Use the dated, owner-signed policy version for comparisons, require independent reproduction and owner countersignature, and report the signed use and exclusions. The ceiling is retrospective `ACCEPTED_WITH_LIMITATIONS`. Report same-provider native bars as internal comparisons. Record incomplete or failed B evidence as `BLOCKED` for B and retain its findings.
- Preserve the inspected pilot's exclusion from the untouched holdout. When preparing the M3 entry review, flag quantitative validation for the required preregistration. Use only data covered by a separate affirmative M3 authorization for actual backtests.

## Build and review the data path

1. **Freeze the inputs.** Record the provider, terms and effective date, entitlement, processing and storage permissions, retention and deletion obligations, and access for independent review where applicable. Bind the expected roster and dates before ingestion. Preserve original artifacts and separate acquisition and transformation evidence. Follow the project's private storage and read-only pilot procedures.
2. **Use dated exchange evidence.** Match ISIN, series and symbol history, universe entries and exits, sessions and interruptions, applicable tick sizes and price bands, and direction-specific eligibility. Record raw or adjusted price basis and corporate-action coverage with effective and publication times.
3. **Compare equivalent observations.** Record time zone, bar-label conventions, units and session phase. Reconcile the full regular grid, OHLC and share volume, and derive five-minute bars from the intended minutes. Classify daily comparisons by field definition and session scope. Preserve residuals and unknown volume, with explicit exclusions for affected claims. Distinguish zero, missing, stale, reset, duplicate and conflicting readings.
4. **Keep replay point in time.** Distinguish the market interval, source publication and receipt times. Bind the data snapshot, schema, cutoff and revisions to the result. Reuse the ingestion and storage entry points for verified manifests and reproducible Parquet readback. A late update becomes available at its recorded availability and leaves earlier decisions reproducible.
5. **Measure coverage separately.** For scanner capacity, report freshness, gaps, reconnects, rate limits and missed candidates against a reference. Account for capacity reserved for held positions, pending orders and protection. An actual feed capacity claim requires an authorized measurement with recorded scope and conditions.

## Verification

Use the relevant existing offline tests and a fresh fixture with a frozen expected result. For a delayed cumulative volume boundary, compare the scan just before receipt, at receipt and after rewinding to the earlier cutoff. Assert missing intervals and eligibility before receipt, correct availability and values after repair, and unchanged decisions for an unaffected symbol. Record the cutoff, scope, disposition, evidence references and blockers.

- [M2 completion and M3 entry criteria](../../../docs/m2-completion.md)
- [Historical acceptance and traceability](../../../docs/historical-acceptance.md)
- [Scope A rights](../../../docs/scope-a-rights.md) and [source assessment](../../../docs/intraday-sources.md)
- [Ingestion](../../../trading/data/ingestion.py), [storage](../../../trading/data/storage.py) and [scanner](../../../trading/research/scanner.py)
- [Volume recovery cases](../../../tests/test_volume_scan.py) and [acceptance rehearsal](../../../tests/test_approval_rehearsal.py)
