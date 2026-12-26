# RC-3.6 recovery for synthetic sessions

Use a new or empty run directory with SQLite schema 2. The engine and
venue are initialized in a sibling staging directory and published by a
directory rename after both connections close. Keep both files together.
Existing schema 1 runs remain readable using their original release. There
is no in-place upgrade. Do not resume a staging directory.

## Choosing a recovery path

Use the same verified FrozenFeed and Scenario as the original run. Stop the
previous writer first. Check the single driver row in engine.sqlite.

| busy | final | Action |
| --- | --- | --- |
| 0 | 0 | Open Session(root, feed, scenario, resume=True) and continue with play(). |
| 1 | 0 | Call Session.recover(root, feed, scenario) once to reconcile and seal a partial report. |
| 0 | 1 | The run is sealed. Read the canonical report bytes from driver.report. |

The driver checks the checkpoint on a read-write connection so SQLite can
roll back a hot journal. It claims a pass before any settlement. Starting a
second pass on a busy or sealed driver fails. Recovery takes a new ownership
epoch, reconciles orders and trades, drains due reports and verifies the
ledger. It does not run the scanner, finish missing minutes, place new
entries or liquidate positions. A previously requested cancellation can be
completed after a fenced lookup. If reconciliation cannot verify the ledger,
recovery raises an error instead of certifying it.

A recovered partial report always has result INCOMPLETE_CRITICAL and issue
interrupted_pass. Inspect interrupted_at, completed_through, reserved, open
and issues. Times are UTC. Fees remain provisional. The driver saves the
report and the FINAL event in one engine transaction. Its evidence digest
covers the report bytes. Exclude partial runs from clean results and rerun
the scenario in a fresh directory for a full session.

## Audit evidence

- AUD-10. The engine records the logical request in cancel_outbox with
  CANCEL_REQUESTED and its write budget reservation. A complete venue
  lookup confirms an existing cancellation. A newer fenced owner can retry
  a proven absent request for a still-active target under the original ID.
  Attempts and owner epochs are recovery evidence. The logical request
  consumes one write slot. Incomplete evidence blocks further exposure.
- Economic source keys use cause, kind, instrument, order and trade links
  plus the relevant transition. An identical event is ignored before
  sequence allocation. Conflicting evidence under one key raises an error.
  Occurrences count within a cause and kind. A phase decrease at the same
  instant starts another journal pass. A reconciliation hold that clears
  immediately without intervening work stays in the recovery stream.
- AUD-12. The process-death tests interrupt admission, dispatch, acceptance,
  local acknowledgement, venue settlement and fill acknowledgement. They
  compare the recovered economic bytes with a control interrupted by an
  exception at the same boundary. These are partial runs even when flat.
- AUD-21. The tests also force a hot SQLite journal, fail initialization
  between the two stores and exercise re-entry on an interrupted driver.

Run `uv run --locked pytest tests/test_recovery.py tests/test_journal.py -q`.
The three replay fixtures retain their report fingerprints. The economic
fingerprints and the benchmark workload fingerprint changed with journal
identity. Re-encoding only the old source key, occurrence and pass fields
and recomputing the event IDs reproduced all three prior economic hashes.
The benchmark timings are the original measurements.
