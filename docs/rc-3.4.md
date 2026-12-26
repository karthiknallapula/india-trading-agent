# RC-3.4 audit follow-up

Reviewed the independent M1/M2 audit against feature/implementation at
799d2b6. The audit used source inspection. The regression tests below
exercise its examples on the synthetic exchange.

| Finding | What the earlier release covered | RC-3.4 evidence |
|---|---|---|
| AUD-01 | f69b75f checked confirmation deadlines and time to the first possible match. A crossed stop still reduced projected losses, and time alone could establish coverage. | test_crossed_stop_uses_band_even_when_verified exercises both directions and equality. test_missing_working_report_never_grants_credit removes the venue report. |
| AUD-02 | 88d94e5 retires an unsent child after exit preflight. | Existing test_exit_with_unsent_child checks strategy, protection and deadline exits for both sides. No further change required. |
| AUD-03 | 799d2b6 rejected malformed candles. An unchecked stop could still produce COMPLETE. | test_exit_slot_quality_in_final compares a missing minute with zero volume. test_stop_evaluation_qualifies_only_uncertain_minutes covers the other invalid qualities and a halt. |
| AUD-04 | The monitor accepted revocations, but the driver never passed them. | test_intraday_revocation_cancels_only_forbidden_entry checks the cancellation timestamp and BETA fills. test_revocation_retried_after_write_limit covers a deferred cancellation. |

Running the same examples against an isolated checkout of 799d2b6
reproduced all three gaps. These figures are from the paired synthetic
session and the fee-free one-share test.

| Observation | RC-3.3 | RC-3.4 |
|---|---|---|
| Price stress at a long mark of 97 | 0 | 7 |
| Missing ALPHA stop minute followed by a normal exit | COMPLETE | QUALIFIED_EXIT_DATA |
| Trades after ALPHA loses short eligibility | 4 | 2, both BETA |

## Reading replay results

Use a fresh guarded replay directory for RC-3.4. The guard-v2 binding prevents
an old checkpoint without working receipts from being silently resumed.
The venue publishes a stop confirmation in working_reports. The engine
deduplicates delivered reports in working_receipts. A verified order can
still be ineffective for pricing risk. At or through its trigger, stress
uses the adverse band. In the audit example, one long share marked at 97
with a lower band of 90 has price stress of 7 before fees.

When a protective or reducing order is due and the minute cannot be
evaluated, FINAL and the report include missed_exits with instrument,
UTC start and quality. QUALIFIED_EXIT_DATA excludes these sessions from
clean results. INCOMPLETE_CRITICAL takes priority and retains the details.
Unresolved bands retain their existing incident. Zero volume and halts
alone do not qualify a session. No execution is inferred from a gap.

At each successful scan the driver checks the direction of each pending
entry. A withdrawal requests cancellation of the remaining entry shares.
The engine records ENTRY_ELIGIBILITY_REVOKED in control_log and retries
on later monitor passes if write capacity is exhausted. The normal venue
cancellation latency and full-minute eligibility rule still apply.

## Recommended order

1. **RC-3.5, AUD-05.** Separate loss and drawdown caps from reconciliation
   failures. Retain flat, reconciled capped days in performance statistics
   with explicit cap flags, subject to owner approval. Test both a flat
   capped day and a capped day with open exposure.
2. **Recovery.** Address AUD-10, AUD-11, AUD-12 and AUD-21. Decide how an
   unknown write on one instrument affects exits on other instruments.
3. **M2 pilot and evidence.** Address AUD-09 before a supervised read-only
   run. Confirm access, authorization and retention rights separately.
   Resolve AUD-07, AUD-08 and AUD-14 before archive acceptance, then
   validate the broader M2.5.6 sample, dated tick sizes and calendar.
4. **Research readiness.** Preregister M3 rules, including cap days and
   stop-touch sensitivity (AUD-06). Wait for M2 acceptance before M3
   implementation. Port isolation (AUD-13) remains open before M4.

The project master was unavailable for this review. The README corrections
address only the repository portion of AUD-24. No broker access, pilot,
paper trading or live trading is part of RC-3.4.
