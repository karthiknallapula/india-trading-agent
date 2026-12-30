# Historical data acceptance standard — M2.5.6A

**Version 1.0 candidate · 30 December 2026 · unsigned · default BLOCKED**

This is a proposal for owner review. Publishing the proposal, running CI or
selecting an option in a report does not approve the standard or any dataset.
M2.5.6B will implement a separate decision procedure. Keep the
[readiness diagnostic](../trading/data/pilot_alignment/readiness.py) unchanged.

## Scope and decision

This version covers a retrospective audit of the fixed NSE EQ pilot only.
Freeze the five symbol/ISIN pairs, 14–18 December 2026, regular session
09:15 inclusive to 15:30 exclusive IST, start-labelled minutes, raw INR
prices and share quantities. Retain the independent expected roster before
ingestion. The pilot was already inspected. Exclude it from any untouched
holdout. Existing comparisons are exploratory and cannot prove compliance
with a tolerance selected afterwards. Freeze this standard before new
comparisons. Require fresh, previously unseen evidence for confirmation.

Two possible results apply to one immutable evidence set.

* **BLOCKED** applies by default, including invalid input, an unsigned policy,
  unavailable evidence, unresolved conflicts and incomplete decisions.
* **ACCEPTED_WITH_LIMITATIONS** permits only the named retrospective checks
  on the specified dates, identities, fields and data revisions. State all
  prohibited uses. Never infer authority for strategy selection, profitability
  claims, as-known replay, M3 approval, paper trading or live orders.

The full research dataset needs its own approved scope, independently planned
universe including delistings, dated membership and liquidity evidence, market
regime coverage, correction and survivorship controls, and a preregistered
evaluation plan before opening a holdout. M1 independent execution remains
a separate review. Synthetic rehearsals can proceed without real data.

## Proposed rules for measuring agreement

1. **Identity and completeness.** Require 25 instrument-days × 375 unique
   minutes = 9,375. Zero duplicate, missing, unexpected or shifted regular
   minutes. Match the exchange, segment, EQ series, symbol and ISIN. No
   forward filling, interpolation, timestamp guessing or shifting. A documented
   exceptional session requires a new scope and roster, never a silent edit.
2. **Price.** Verify raw basis and dated ticks for all 37,500 OHLC values.
   Allow zero off-grid prices. Compare like-for-like OHLC with exact decimal
   equality, zero ticks of error per field and minute. Never round observations
   to make them agree. A tick-size check cannot establish intrabar order.
3. **Intervals.** Require exact OHLC and share-volume agreement for all 1,875
   comparable native five-minute windows and conservation under aggregation.
   Upstox versus Upstox is an internal check. Require a separately constructed
   series with verified lineage for all 9,375 independent minute comparisons.
   Exchange trades with a verified conversion qualify. A paid second broker
   is optional. Two endpoints, domains or intervals alone do not qualify.
   A single-source exception would need a new owner-approved standard.
4. **Daily comparison.** Require 25 final, matching NSE EQ daily records.
   Compare like-for-like extrema, open, last trade and official close only
   when definitions and phase coverage agree. Require zero price difference
   on equivalent measures. A regular close cannot stand in for an auction
   close. A subset cannot exceed the inclusive high or fall below the inclusive
   low. Flag an out-of-bounds subset or excess volume as a conflict.
5. **Quantity.** Require zero shares of difference per equivalent minute,
   window and instrument-day. Test signed differences individually, never
   net across stocks or dates. For inclusive daily totals require disjoint,
   documented phase totals and zero unexplained shares for a volume claim.
   If phase coverage is unknown, record the residual as unresolved. Never
   assign it to an auction or a regular minute by inference. A price-only
   daily comparison may exclude daily quantity claims under the register
   below. This cannot excuse mismatched comparable minute or window volumes.
6. **Warnings.** Review every flagged observation. Record counts, exclusions,
   evidence and sensitivity to alternative volume allocations. No automatic
   percentage allowance or post-hoc threshold fitting. Incomplete excluded
   windows cannot count as full matches. A difference affecting a retained
   field blocks the decision. No tolerance changes within a run.

## Traceability register

The [24 diagnostic codes](../trading/data/pilot_alignment/readiness.py#L43-L98)
are possible findings. They need not all occur in one report. The source
column identifies the control that produces or motivates each check.
The original research plan requires permitted data and daily reconciliation
within a defined tolerance. The exact thresholds above and classifications
below are proposed controls. They are not historical approvals.

* **Required** means mandatory even if the diagnostic does not report it.
  Supply evidence or block. No waiver.
* **Correct** means fix the underlying conflict and rerun. Keep the failed
  evidence and the replacement linked. A signature cannot override a failure.
* **Limited** permits a documented exclusion of the affected claim only.
  Require proof that no retained result depends on it. Otherwise block.

| Code | Source | Class | Evidence or required treatment |
|---|---|---|---|
| DATA_RIGHTS_AND_RETENTION | M2 rights prerequisite, M2.4.27 | Required | Record applicable provider, terms revision, entitlement, retrieval, permitted processing, storage, retention and deletion for every input before use. |
| SOURCE_AUTHENTICITY | M2.4.9, M2.4.26 | Required | Independently verify origin, originals, acquisition records, hashes, transformations and revision history. A digest alone proves no origin. |
| INDEPENDENT_ACCEPTANCE | AUD-09 follow-up, M2.4.25 | Required | Independent reviewer verifies evidence and reproduces checks, then owner countersigns the scoped decision. |
| INDEPENDENT_INTRADAY_COMPARISON | M2.4.26–27 | Required | Verify separate upstream construction, original records, conversion and complete equality under rule 3. |
| INTRADAY_REFERENCE_INCOMPLETE | M2.4.26 | Correct | Account for every expected minute against the frozen roster. |
| INTRADAY_REFERENCE_CONFLICT | M2.4.26 | Correct | Identify each differing field and resolve against source records. |
| CORPORATE_ACTION_AND_ADJUSTMENT_REVIEW | POC-C, M2.4.21 | Required | Prove event coverage, identity continuity and adjustment history through capture. Prevent double adjustments. |
| DATED_INSTRUMENT_AND_SESSION_COVERAGE | M2.4.18–20 | Required | Verify dated identities, eligibility, ticks and session records with effective dates. |
| RAW_PRICE_BASIS | M2.4.18, M2.4.21 | Required | Document raw basis for every retained day and revision independently of tick alignment. |
| TICK_CHECK_INCOMPLETE | M2.4.18, M2.4.28 | Correct | Complete all four price checks per minute. Security file matches alone are insufficient. |
| OFF_TICK_PRICES | M2.4.18 | Correct | Reconcile each price to its applicable exchange tick and source version. |
| ACTUAL_SESSION_INTERRUPTION_REVIEW | M2.4.19 | Required | Check exceptional notices and interruptions for each day. A schedule alone is insufficient. |
| POINT_IN_TIME_AVAILABILITY | M2.5.4 | Limited | If publication times are unknown, restrict to retrospective consistency checks. No decision-time claims. |
| LATE_REFERENCES | M2.4.18 | Limited | Show effective dates and exclude use before verified availability. |
| DAILY_COMPARISON_MISSING | POC-C, M2.4.22 | Required | Provide all final matching daily records and field definitions. |
| DAILY_COMPARISON_CONFLICT | M2.4.22–24 | Correct | Investigate phase equivalence, price bounds and quantities under rules 4–5. |
| NATIVE_FIVE_MISSING | M2.4.16 | Required | Supply retained five-minute evidence bound to the same pilot. |
| NATIVE_FIVE_CONFLICT | M2.4.16 | Correct | Document each missing or disagreeing regular window and rerun. |
| SESSION_VOLUME_ATTRIBUTION | M2.4.23–24 | Limited | Without verified phase totals exclude daily volume reconciliation, volume signals and auction claims. Prove regular interval comparability separately. |
| VOLUME_WARNING_REVIEW | M2.4.14–15, M2.4.23 | Limited | Review every alert and sensitivity result. Exclude affected analyses. A confirmed regular data error must be corrected. |
| VOLUME_REVIEW_MISSING | M2.4.23 | Required | Supply residuals and sensitivity analysis, including for a limited claim. |
| SESSION_QUANTITY_CONFLICT | M2.4.24 | Correct | Resolve inconsistent phase evidence and rerun. |
| AFTER_CLOSE_CONFLICT | M2.4.17 | Correct | Resolve contradictory later observations and check contamination of regular bars. |
| PARTIAL_AFTER_CLOSE_COVERAGE | M2.4.17 | Limited | Prove isolation from regular data and exclude completeness and affected phase claims. |

## Decision record and approval sequence

1. Before comparison, the owner approves the policy version and exact digest,
   scope, thresholds, independent reviewer and exclusions in a dated, verifiable
   record. Keep signatures and evidence outside the public repository. A new
   policy version requires a new approval. The reviewer must be independent of
   the implementation and evidence preparation.
2. Bind the record to the approved policy, comparison time, review cutoff,
   code revision, roster, input manifests, original evidence, conversion,
   diagnostic and detailed comparison digests. Record source rights separately
   per dataset. Preserve originals only as permitted. Reject expired rights,
   future evidence, missing inputs and inconsistent or untrusted signatures.
3. Reproduce diagnostics and check mandatory evidence independently. Record
   the exact emitted codes and one disposition per code. Reject unknown,
   duplicate, missing or extra entries. Never mark an omitted optional
   comparison as passed. A missing mandatory check blocks even with no code.
4. For each entry record code, scope, affected dates and fields, status,
   rationale, evidence digests, reviewer identity and UTC review time.
   OPEN blocks. RESOLVED requires verifiable evidence. A Correct code must
   disappear on a fresh run before approval. ACCEPTED_LIMITATION additionally
   requires a Limited classification, excluded uses, isolation evidence,
   approver and approval time. Reject contradictions with the detailed results.
5. The independent reviewer signs the evidence assessment and records whether
   the proposed scope is supported. The owner signs that exact assessment,
   limitations and scope. The separate decision procedure verifies both before
   release. This avoids requiring an acceptance result to approve itself.
   Store a new immutable record on every change. A superseded, revoked or
   changed input, policy, diagnostic, scope or approval invalidates reuse.

## Minimum decision tests for M2.5.6B

| Scenario | Expected outcome |
|---|---|
| Perfect synthetic matches, shared upstream or absent rights | BLOCKED |
| Omitted required check, unknown code, duplicate entry or unsigned decision | BLOCKED |
| Unauthorized waiver, predated signature, changed input or threshold chosen after the comparison | BLOCKED |
| One comparable field differs, or opposite daily errors cancel in total | BLOCKED |
| Partial excluded window without proof of isolation | BLOCKED |
| All requirements verified, no correctable conflicts, isolated excluded window, both approvals bound to retrospective scope | ACCEPTED_WITH_LIMITATIONS for that scope only |
| Same record applied to different dates or M3 | BLOCKED |

**Current decision remains BLOCKED.** No signatures are included. No provider
access, expenditure, additional storage or operational authority follows.
