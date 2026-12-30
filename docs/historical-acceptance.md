# Historical data acceptance standard — M2.5.6A

**Version 1.1 proposal · 30 December 2026 · unsigned · current decision BLOCKED**

The owner returned v1.0 for revision. This proposal separates a private
engineering check from independent validation, defines how to compare
differently reported measures and consolidates approvals into one record.
No dataset is released by this document, a CI result or a passing test.

## Choose the purpose before comparing

| Scope | Evidence and sign-off | Best possible result |
|---|---|---|
| A · Single-source engineering | Authorized original archive, frozen roster, reproducible baseline, regular grid, internal aggregation, documented exceptions and owner confirmation | SINGLE_SOURCE_REVIEWED |
| B · Independent pilot validation | A checks plus dated references, verified raw basis, independent minute construction, daily evidence, independent reproduction and owner approval | ACCEPTED_WITH_LIMITATIONS |

**A** permits local parser, replay plumbing and aggregation checks on the
specified capture. No second vendor, native five-minute export or independent
signature is needed for that narrow result. The independent minute count
stays zero. All unresolved B requirements remain visible and dataset acceptance
stays BLOCKED. A cannot be promoted, even if all internal results match.

**B** permits only the signed retrospective comparisons. Verify the independent
source back to original records, upstream construction and transformations.
Licensed exchange trades can qualify. A second subscription is optional.
A second domain, Upstox native bars and synthetic fixtures cannot establish
independence. No automatic fallback from B to A after seeing a disagreement.

Both scopes exclude trading, strategy evaluation, performance conclusions,
decision-time claims and M3 release. The inspected pilot is permanently outside
the untouched holdout. M3 needs separate rights, a representative dated universe
including delistings, corporate actions, multiple regimes, point-in-time
controls and a preregistered study. Synthetic rehearsals can proceed separately.

## Measurement policy

Freeze the five NSE EQ symbol/ISIN pairs and dates 14–18 December 2026
before the run. Use the separately retained roster. Existing observations
remain exploratory. Freeze this policy before new comparisons and require
previously unseen independent evidence for confirmation in B.

| Measure | Proposed tolerance and action |
|---|---|
| Identity and time | Zero missing, shifted, duplicate or extra regular slots. Require 25 instrument-days × 375 start-labelled minutes, 09:15 through 15:29 IST. Convert documented time zones exactly. Never fit an offset from observed results. |
| Internal consistency | Require 9,375 regular minutes, valid OHLC, positive integer share volume and exact local reconstruction of 1,875 five-minute bars with conserved volume. A supplied same-provider comparison must agree exactly on equivalent fields. |
| Raw price grid in B | Verify all 37,500 OHLC values against the applicable dated tick. Zero off-grid values. Never snap a source observation to make it agree. |
| Independent regular minutes in B | Require 9,375 comparable records. Timestamp tolerance zero seconds. Exact INR and integer shares after documented unit conversions. Missing, adjusted or differently phased inputs cannot establish equivalence. |
| Published rounded summaries | For a documented rounded daily statistic only, compare the exact reconstructed value rounded once using the publisher's stated unit and tie rule. Require equality at that precision. Preserve the unrounded delta. No rounding allowance for raw trades, OHLC, tick sizes or shares. |
| Daily prices in B | Require 25 final EQ records. Check containment of regular ranges within inclusive daily ranges. Compare open, high, low, last trade and official close exactly only where scope and definitions coincide. A subset high below the inclusive high is allowed. A subset high above it is a conflict. |
| Volume by phase | Equivalent scopes must agree to the share. For wider daily totals report each residual and percentage by instrument-day. Unattributed positive residuals exclude daily-volume, auction and signal claims. Excess subset volume or contradictory verified phase sums block B. Never net signed errors or impute missing shares. |
| Excluded windows and warnings | No minimum count of post-close rows for regular-only checks. Prove exclusion and flag partial coverage. Group identical warnings by cause with affected rows retained. Assess sensitivity in B. A warning count alone cannot fail or clear a comparison. |

Classify each field before comparing as equivalent, documented rounded summary,
or different scope. Unknown definitions stay unresolved. Different scopes
may support containment only. Record them as excluded from equality counts.
For example, the last continuous close can differ from the official auction
close. One tick of unexplained error on an equivalent raw minute still blocks B.
A missing mandatory field cannot be reclassified away. Record individual
differences and investigate revisions before rerunning. No blanket percentage
allowance, hindsight threshold fitting or silent exclusions.

## Traceability register

The [readiness diagnostic](../trading/data/pilot_alignment/readiness.py#L43-L98)
remains unchanged. These are possible findings. Source labels identify the
underlying work. Scope and tolerance choices are proposals.

* **Required** needs verified evidence even when no code fires.
* **Correct** blocks while present. Preserve failed evidence, correct and rerun.
* **Limited** needs explicit exclusion, proof of isolation and listed prohibited
  uses. Otherwise block. An error affecting a retained result cannot be waived.
* **Deferred** stays open for B. A makes no claim about that result. If the
  evidence contradicts identity, integrity or any claimed A result, A also blocks.

| Code | Source | A | B | Evidence or treatment |
|---|---|---|---|---|
| DATA_RIGHTS_AND_RETENTION | M2 rights prerequisite, M2.4.27 | Required | Required | Record applicable provider, terms revision, entitlement, retrieval, permitted processing, storage, retention and deletion for every input before use. |
| SOURCE_AUTHENTICITY | M2.4.9, M2.4.26 | Required | Required | Check original acquisition, hashes and transformations. B requires independent verification of lineage and revisions. |
| INDEPENDENT_ACCEPTANCE | AUD-09 follow-up, M2.4.25 | Deferred | Required | Independent reviewer verifies evidence and reproduces checks, then owner countersigns the scoped decision. |
| INDEPENDENT_INTRADAY_COMPARISON | M2.4.26–27 | Deferred | Required | B requires complete comparable independent minutes and verified conversion. |
| INTRADAY_REFERENCE_INCOMPLETE | M2.4.26 | Deferred | Correct | Account for every expected minute against the frozen roster. |
| INTRADAY_REFERENCE_CONFLICT | M2.4.26 | Deferred | Correct | Identify each differing field and resolve against source records. |
| CORPORATE_ACTION_AND_ADJUSTMENT_REVIEW | POC-C, M2.4.21 | Deferred | Required | Prove event coverage, identity continuity and adjustment history through capture. Prevent double adjustments. |
| DATED_INSTRUMENT_AND_SESSION_COVERAGE | M2.4.18–20 | Deferred | Required | Verify dated identities, eligibility, ticks and session records with effective dates. |
| RAW_PRICE_BASIS | M2.4.18, M2.4.21 | Deferred | Required | Document raw basis for every retained day and revision independently of tick alignment. |
| TICK_CHECK_INCOMPLETE | M2.4.18, M2.4.28 | Deferred | Correct | Complete all four price checks per minute. Security file matches alone are insufficient. |
| OFF_TICK_PRICES | M2.4.18 | Deferred | Correct | Reconcile each price to its applicable exchange tick and source version. |
| ACTUAL_SESSION_INTERRUPTION_REVIEW | M2.4.19 | Deferred | Required | Check exceptional notices and interruptions for each day. A schedule alone is insufficient. |
| POINT_IN_TIME_AVAILABILITY | M2.5.4 | Limited | Limited | Restrict both scopes to retrospective checks. No as-known replay. |
| LATE_REFERENCES | M2.4.18 | Limited | Limited | Show effective dates and exclude use before verified availability. |
| DAILY_COMPARISON_MISSING | POC-C, M2.4.22 | Deferred | Required | Provide all final matching daily records and field definitions. |
| DAILY_COMPARISON_CONFLICT | M2.4.22–24 | Deferred | Correct | Investigate phase equivalence, price bounds and quantities under rules 4–5. |
| NATIVE_FIVE_MISSING | M2.4.16 | Deferred | Required | Supply retained five-minute evidence bound to the same pilot. |
| NATIVE_FIVE_CONFLICT | M2.4.16 | Correct | Correct | Document each missing or disagreeing regular window and rerun. |
| SESSION_VOLUME_ATTRIBUTION | M2.4.23–24 | Deferred | Limited | Without verified phase totals exclude daily volume reconciliation, volume signals and auction claims. Prove regular interval comparability separately. |
| VOLUME_WARNING_REVIEW | M2.4.14–15, M2.4.23 | Limited | Limited | Record every alert and its disposition. B requires sensitivity analysis. |
| VOLUME_REVIEW_MISSING | M2.4.23 | Deferred | Required | Supply residuals and sensitivity analysis, including for a limited claim. |
| SESSION_QUANTITY_CONFLICT | M2.4.24 | Deferred | Correct | Resolve inconsistent phase evidence and rerun. |
| AFTER_CLOSE_CONFLICT | M2.4.17 | Limited | Correct | A requires isolation from regular bars. B requires resolving contradictory later observations. |
| PARTIAL_AFTER_CLOSE_COVERAGE | M2.4.17 | Limited | Limited | Prove isolation from regular data and exclude completeness and affected phase claims. |

## One private decision record

Approve the exact policy version once before use. Reuse that dated approval
by digest. Never require separate signatures for every warning. Keep identity
and evidence private. One record per run contains the following.

1. **Before running**, freeze scope A or B, approved policy digest and time,
   dataset and roster pins, comparison definitions, exclusions, code revision,
   review cutoff and intended use. Verify applicable rights for every source
   before acquisition, retention and use. For B, name a reviewer independent
   of the implementation and evidence preparation with permitted access.
2. **Attach one evidence index** covering originals, terms, transformations,
   diagnostic and detail digests. Verify the binding to the selected data.
   Include all required checks and every emitted code exactly once. Group
   codes sharing the same cause and evidence. Record affected keys, action,
   rationale and evidence reference per group. Never edit the diagnostic.
3. **Record the outcome** and limitations. A needs only the owner's dated
   confirmation of the record. B needs the independent reviewer's dated
   attestation of a reproduced assessment and the owner's countersignature
   on that same record. Verify identity, time and content binding. A chat
   instruction to develop software is insufficient. An independent reviewer
   assesses evidence before the final outcome is computed.

A separate M2.5.6B procedure will derive the result. Treat invalid inputs,
unsigned policy or record, unknown codes, missing or duplicate dispositions,
unsupported exclusions, stale or revoked evidence and any unresolved
in-scope check as BLOCKED. A Deferred finding may stay open only in A.
A Required finding needs evidence of resolution. A Limited finding needs
resolution or an approved limitation. A Correct finding must clear on rerun.
Changed inputs, scope, code or policy require a new record. Preserve history
within applicable rights. Never infer acceptance from an empty list.

## Minimum M2.5.6B tests

| Case | Expected |
|---|---|
| No rights, altered digest, unknown code, unsigned record or missing mandatory evidence | BLOCKED in both scopes |
| Owner-confirmed internal checks with isolated after-close gaps and no second source | SINGLE_SOURCE_REVIEWED in A, dataset still BLOCKED |
| Same evidence requested for B or implicit downgrade from B | BLOCKED |
| Two vendors share upstream bars, or no authorized independent reviewer | BLOCKED in B |
| Rounded daily statistic agrees at documented precision, otherwise complete B record | Eligible for the specified statistic only |
| One shifted minute, unexplained raw price discrepancy or excess comparable volume | BLOCKED for the affected scope |
| All B requirements met, later gaps isolated, limitations and approvals verified | ACCEPTED_WITH_LIMITATIONS for B only |
| Reuse for other dates, research release or trading | BLOCKED |

The current pilot remains unapproved. The diagnostic cannot grant either result.
