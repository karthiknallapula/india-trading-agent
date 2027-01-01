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

## Scope B rehearsal results

M2.5.14 extends the [signed offline rehearsal](../tests/test_approval_rehearsal.py).
Each case uses a fresh temporary store, test identities and synthetic
inputs. The tests change the inputs before freezing the plan, then check
the report reproduced from the files at the decision boundary.

| Case | Native five-minute matches | Synthetic minute matches | Decision reason and distinguishing evidence |
| --- | ---: | ---: | --- |
| Native archive omitted | Unchecked | 9,375 | `NATIVE_FIVE` with missing native evidence |
| Matching archives | 1,875 | 9,375 | `DIAGNOSTIC` with dated alignment still blocked |
| One extra share in one regular native bar | 1,874 | 9,375 | `DIAGNOSTIC` with `NATIVE_FIVE_CONFLICT` |
| One reference minute omitted | 1,875 | 9,374 | `DIAGNOSTIC` with `INTRADAY_REFERENCE_INCOMPLETE` |

All three native cases keep the same separate after-close comparison
with 45 complete matches and five partial equalities. The decision reason
is broad. The tests also inspect the exact counts and findings so that
a prior failure cannot masquerade as reproduction. In the missing-minute
case alignment is already blocked before the decision function checks the
minute counts. Separate [decision tests](../tests/test_pilot_decision.py)
isolate that rule.

The [dated reference reader](../trading/data/pilot_references/__init__.py)
requires public evidence and rejects a synthetic calendar. The rehearsal
leaves dated sessions, instruments and raw basis unresolved on all 25
instrument days. Zero prices were tick-checked. Synthetic matches count
as zero independent minutes. Every Scope B case blocks the dataset, M3
and trading. The positive real-data path remains unverified.

Further offline work can specify staged feed measurements and how to
represent a licensed private source while preserving its provenance.
