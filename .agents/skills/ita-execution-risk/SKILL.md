---
name: ita-execution-risk
description: Use when developing or reviewing India Trading Agent simulated execution, order lifecycles, cash-equity exposure limits, partial fills, cancellations, protective orders, reconciliation, or restart recovery.
---

# ITA Execution and Risk

Use the project master decision record identified in the [README](../../../README.md#safety-boundary) and the execution, journal and venue contracts. If the master is unavailable, cite the documented current behavior and mark later policy approval unverified. Build and verify execution changes in offline synthetic replay under the current scope. A paper or broker integration requires its own project authorization.

## Resolve policy at the right boundary

1. Identify the affected entry, protection or reduction path and the evidence available at its decision time. Keep signal selection, authorization, venue settlement and report receipt distinct.
2. Trace the current trigger and scope. Feed disconnect, direction-specific eligibility withdrawal and post-authorization market-data conflict are separate cases. The M2.5.23 counter-conflict rehearsal records current behavior and leaves the cancellation decision open. Use the project decision record to establish whether a later policy was approved.
3. When a rule is open, record the proposed trigger, affected orders and instruments, treatment of filled exposure and the conditions for resuming entries. Proceed with source analysis, deterministic reproduction and policy-neutral fixtures while the decision is pending. Change behavior under the approved policy.
4. Keep protections and controls observable. Trace entry limits, reservations and exposure through working orders, partial fills, cancellations, rejected or unknown requests, and close. Use scoped or global holds according to reconciliation evidence and the current contract. Preserve protective and scheduled reducing actions where that contract permits.

## Reconcile before releasing exposure

- Keep the same logical write identity across authorized retries. Use the existing journal, outbox and lookup contracts for reconciliation and fenced ownership. An unknown write continues to hold its reservation until the contract resolves it.
- Account for confirmed fills by execution identity. A trade already booked from a reconciliation snapshot contributes once when its identical report arrives. Conflicting evidence follows the existing error and reconciliation path. Compare venue occurrence, effective cancellation and receipt ordering separately, especially around restarts.
- Treat a cancellation request as pending and apply its acknowledgement and settlement under the venue rules. Release unfilled reservation only when the evidence required by the contract establishes the remaining exposure. Continue to account for filled quantity and fees.
- Use working protection confirmation and current execution evidence to compute coverage. Track pending protection separately and preserve the obligation for confirmed exposure. Keep incomplete or qualified exit evidence visible in the final outcome.
- Follow RC-3.6 recovery procedure. An idle unsealed driver can resume with the same verified input and scenario. An interrupted busy pass follows recovery. Ledger verification failure raises an error. Successful sealing of an interrupted pass retains `INCOMPLETE_CRITICAL`, including when the observed position is flat.

## Verification

Start with the related project tests and compare a deterministic synthetic trace with a control at the same evidence cutoff. Pin an ordinary case, the boundary case, duplicates, restart and incomplete evidence. Check logical write identity, filled and reserved quantities, protection, fees, holds and the report disposition.

For example, authorize a ten-share entry and confirm a four-share fill. Inject a cancellation explicitly in the fixture to exercise settlement while the market-data trigger is under review. Schedule two additional shares to execute before cancellation takes effect, delay their report until after a restart, and deliver the same report again. Under complete terminal reconciliation in this fixture, verify six shares filled once, four shares cancelled, and zero remaining entry reservation. Report the confirmed working protection and any pending or uncovered exposure at the cutoff. On busy recovery, retain any outstanding protection obligation. Include an incomplete reconciliation case that retains the applicable hold and reservation.

At project review, flag paper-trading and operations guidance when an authorized paper trial is being planned. That guidance should define forward-test evidence, reconciliation, alerts, incident recovery and the conditions for ending the trial.

- [Execution contracts](../../../trading/execution/contracts.py), [simulated journal](../../../trading/simulation/journal.py) and [risk](../../../trading/simulation/risk.py)
- [Feed-disconnect rehearsal](../../../README.md#m2519-synthetic-research-feed-interruption) and [volume-activation rehearsal and open policy](../../../README.md#m2523-volume-changes-between-signal-and-activation)
- [Eligibility and protection audit](../../../docs/rc-3.4.md) and [restart recovery](../../../docs/rc-3.6.md)
- [Cancellation boundary](../../../tests/test_cancel_boundary.py), [journal](../../../tests/test_journal.py), [protection](../../../tests/test_protection.py) and [recovery](../../../tests/test_recovery.py) tests
- [Feed recovery](../../../tests/test_feed_recovery.py) and [volume activation](../../../tests/test_volume_activation.py) tests
