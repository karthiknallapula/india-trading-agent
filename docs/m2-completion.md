# M2.5.13 — Data feasibility review

**Decision on 1 January 2027 — keep M2 open.** The fixed pilot supports
offline engineering. The team still needs evidence to choose a historical
source and size a watchlist. Historical acceptance, M3 and trading remain
blocked. This review covers the implementation through `3feb58d` and
changes no runtime behavior.

## What would close M2?

Record a supported, limited or unsuitable verdict for each intended use.
For each verdict retain the provider, entitlement, effective dates, scope,
test conditions, measurements, unresolved risks and owner decision. A
negative feasibility result can rule out a source. It cannot release data
for research.

| Question | Evidence available | Missing before a decision |
| --- | --- | --- |
| Can we retrieve and keep the data? | [Read-only pilot](../trading/data/connectivity), [quota controls](../trading/data/pilot_quota.py) and [rights review](scope-a-rights.md) | Verify entitlement, permitted uses, storage and deletion for each artifact. Record historical coverage and actual limits for the chosen source. |
| Can we reconstruct the eligible universe on each date? | [Universe](../trading/data/universe.py) and [corporate action](../trading/data/corporate_actions.py) tests use synthetic data. The pilot checks a fixed roster. | Obtain dated membership including exits and delistings, symbol history, actions, session exceptions, ticks, bands and direction-specific eligibility. Preserve originals and publication times. |
| Can we reproduce what was knowable at each decision? | [Ingestion](../trading/data/ingestion.py), [revisions](../trading/data/revisions) and [completed bars](../trading/research/aggregation.py) exercise snapshot selection and timing. | Establish provider publication, adjustment and correction behavior. Prove the actual archive can be ingested and replayed without future revisions leaking into earlier decisions. A later receipt alone cannot establish earlier availability. |
| Are the candles comparable? | [Quality reports](../trading/data/quality_report.py), [native five-minute comparison](../trading/data/native_five) and [daily checks](../trading/data/pilot_daily) cover different comparisons. | Establish raw price basis, session and auction treatment, volume units and residuals. Obtain a permitted independently constructed minute series. Same-provider agreement and exchange daily totals cannot validate minute placement. |
| How many names can we follow reliably? | [Scanner](../trading/research/scanner.py), [full-day](../tests/test_scanner_full_day.py) and [scale](../tests/test_scanner_scale.py) tests exercise synthetic selection under capacity limits. | Measure the entitled feed at staged loads. Record source and receipt times, freshness, scan duration, gaps, reconnects, rate limits, volume resets and missed candidates against a reference. Choose a sustainable watchlist with headroom for held and pending positions. |
| Can the decision be independently checked? | [Decision rules](../trading/data/pilot_alignment/decision.py), [approvals](../trading/data/pilot_alignment/approvals.py) and [offline rehearsal](../tests/test_approval_rehearsal.py) exist. | Establish trusted identities, revocation checks and evidence custody. Bind signed policy, plan, inputs and rights before reproduction. Resolve or explicitly disposition findings as the policy permits. |

The target universe is all eligible NSE cash equities. The five pilot
symbols test a data path. Screen the eligible universe before market open,
then prioritize held positions, pending orders and protection in the
capacity-limited watchlist. Require warm-up after rotation and record
missed or stale coverage. A synthetic capacity setting cannot determine
a broker subscription limit.

## Decisions in order

1. **Single-source review (A).** Resolve the [rights worksheet](scope-a-rights.md)
   for the baseline, history, native bars and instrument snapshot. Keep
   unsupported entries blank. With verified inputs and owner sign-off the
   ceiling is `SINGLE_SOURCE_REVIEWED`. Historical acceptance stays blocked.
2. **Independent validation (B).** Freeze a separate plan under the
   [acceptance standard](historical-acceptance.md). Verify upstream
   independence and [source permissions](intraday-sources.md) separately.
   Require 1,875 native matches, 37,500 dated price checks over 25 instrument
   days, exact agreement on 9,375 equivalent independent minutes, daily and
   volume review, independent reproduction and owner countersignature.
   The ceiling is `ACCEPTED_WITH_LIMITATIONS` for this retrospective pilot.
   Never count the pilot as unseen holdout data.
3. **Source and capacity decision.** Compare measured history, feed timing,
   volume semantics, quota and terms against intended use. Document coverage
   exclusions and the watchlist limit. Defer external measurements until
   access and scope are authorized. A pilot verdict alone leaves this open.
4. **Separate M3 entry review.** Require representative permitted history
   across market regimes, dated costs and execution constraints, and a
   preregistered study with independently retained trial and holdout records
   and stop, revise or proceed criteria. Synthetic results establish no edge.

## Recommended next work — M2.5.14

Extend the offline Scope B rehearsal. Today the signed lifecycle reads
9,375 matching synthetic minutes and stops at `NATIVE_FIVE`. A separate
test checks the synthetic label using a constructed report. That leaves
the interaction between these checks untested through the file readers.

- Keep the missing-native case. Add a matching native archive and exercise
  the actual readers and decision function. Assert the reproduced counts
  and the next unmet evidence requirement.
- Introduce one changed bar and one missing reference separately. Assert
  that each blocks the decision for the expected reason. Keep synthetic
  inputs labelled throughout and issue no real approval.
- Record any reader that cannot represent the fixture without falsely
  asserting real provenance. Keep that boundary explicit.

This work needs no provider reply, credentials or market data. In parallel,
design the staged feed measurements and document how a licensed private
source could be represented without labelling it as a public reference.
