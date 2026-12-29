# M1 technical exit review

24 December 2026 · Sprint 4.8 · Offline synthetic NSE cash research only

**Disposition.** Recommend owner acceptance of the synthetic foundation after
the regression suite and paired export checks pass on the reviewed tree.
The project master's Part 1 M1 gate and final verification register supersede
the older milestone table. That table mentions public archives, a broker cost
calculator and porting external strategies. This review uses locally generated
data, independently checked fictional costs and an RSI fixture. It establishes
no market edge, executable prices, broker compatibility or live readiness.

## Exit criteria and evidence

| Part 1 criterion | Implementation and reproducible checks |
|---|---|
| Reproducible inputs | Synthetic source specification, immutable Parquet partitions, manifest and readback. test_data, test_storage_paths, test_portability. Compare physical file digests within the same environment and logical keys across platforms. |
| Point-in-time observations | Select revisions at publication cutoff, retain invalidations and gaps, require completed bars and respect the session calendar. test_pipeline, test_aggregation, test_snapshot, test_lifecycle. |
| Signed decisions and controls | Scanner, rule registry, activation and risk gate precede local dispatch. test_strategy, test_protection, test_simulation, test_replay. A held instrument can be monitored without being eligible for entry. |
| Scenario costs | test_accounting includes a rational cost check, fee floors, order-level partial fills, FIFO, short collateral, loss halts and once-only rounding. Rates remain fictional. |
| Execution and faults | test_exchange, test_journal and test_protection cover limit orders, liquidity, missing evidence, delayed reports, crash checkpoints, fencing, stops, deadline exits and reversals. test_replay checks integrated restart and failure status. |
| Reproducible ledger | Run the two exports below. Independently sum signed fills and posting costs, check the closing marks, inspect both databases and compare the original and RC-3.16 reference digests. |
| Real-data needs | N-09 and FR-32 require documented rights, source identity, coverage, calendars, reference history, corporate actions and time-of-availability evidence. The next section defines the handoff. |
| No live route | Inspected project code, dependencies and entry points. ExecutionPort is a contract. SyntheticPort uses the local journal and venue. No broker transport, secret-backed dispatch, subscription or account connection is present. This is a source review, not OS-level isolation. |

## Finding corrected during exit

The integrated driver called the monitor before scanning but could stop on
a scanner exception, preventing future virtual deadlines. This was reproduced
at activation and while holding both positions. SCANNER_FAILURE now persists
for the run. The driver drops unsubmitted activations, blocks fresh risk,
keeps monitoring and permits protective and reducing orders. It retains a
critical result even when all positions close. Capacity overflow separately
suppresses activation while retaining the monitor set.

The tests inject failures before queued entries and after both entries fill,
restart from a completed pass and require 48 evaluations, respectively zero
and four fills, flat inventory, one incident and a critical final result.
A third test forces three monitors into capacity two. Failures in journal,
settlement or reconciliation are outside the catch around read-only research.
An interrupted driver pass still refuses automatic resume. No background
process advances the virtual clock when this program stops.

## Review finding register

The following maps the M1 portions of R01–R24 to the tests or remaining
milestone. A later phase still needs separate evidence wherever indicated.

| IDs | Evidence or remaining work |
|---|---|
| R01, R02, R03 | Logical identities independent of storage layout, exact-time decisions and activation checks, prefix and revision tests in test_identity, test_strategy and test_pipeline. |
| R04, R11 | Full-bar eligibility, revision cutoff, price bands and liquidity in test_exchange. Real exchange rules remain unverified. |
| R05, R06 | Half-even RSI boundary, fractional references and generated prefix checks in test_indicators. |
| R07, R08 | Provenance and single opportunity claims in test_simulation, test_identity and test_journal. Audit metadata stays separate from economic records. |
| R09, R19 | Capacity, scanner faults and independent control paths in test_protection and test_replay, including the exit fix above. |
| R10 | Explicit thresholds, configuration identity and tie groups in test_scanner. |
| R12, R13, R14 | test_lifecycle and test_pipeline cover synthetic reference changes and missing data. M2 must distinguish unknown gaps from no trades and reconcile real corrections. M3 must quantify selection bias. |
| R15 | The recorded two-instrument baseline satisfies M1 measurement only. Test larger universes and revision-aware incremental equivalence before M3. |
| R16, R17 | Process variations and native junction checks in test_portability and test_storage_paths. Trusted stable filesystem assumed. Archive extraction controls belong to M2. |
| R18, R20 | test_rule_boundary and test_strategy check trusted rule dependencies and feature matching. Reassess public interfaces before M4 reuse. No arbitrary-code sandbox. |
| R21, R22 | One strategy per execution scope, serial funding checks, ATR and tick sizing in test_simulation and test_protection. |
| R23, R24 | README records the toolchain and module map. indicators-v1 uses continuous-segment history. test_indicators and test_snapshot check resets and feasibility. Alternative histories require separate experiments. |

The approved Sprint 3 v0.3 matrix is grouped below by failure mode. These
references identify test families, not a claim that every design example
was rerun verbatim.

| Sprint 3 findings | Evidence |
|---|---|
| 01, 09, 14, 22, 24, 28 | Virtual clock ordering, working boundaries, expiry, breaks and ACK versus verified protection in test_simulation, test_exchange and test_protection. |
| 02, 03, 04, 06, 20, 25 | Reservation retention, process death, duplicates, economic identity, no blind resend and reconciliation in test_journal, test_simulation and test_replay. |
| 05, 08, 15, 19, 21, 26, 27 | Stop gaps, repricing, deadline budgets, monitor priority, exit preflight and through-stop fills in test_protection and test_replay. |
| 07, 13, 16, 17 | Band uncertainty, external intervention, price improvement and touch limits in test_exchange and test_replay. |
| 10, 11, 12, 18, 23 | Funding, loss controls, rounding, cost-inclusive risk and serial batch ordering in test_accounting, test_simulation and test_protection. |

## Reproduce the exit checks

Use a clean checkout with Python 3.12, locked dependencies and new output
directories. Both exports must use the same source. Example for PowerShell:

```powershell
uv lock --check
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q -rs --hypothesis-show-statistics
uv run --locked python -m trading.simulation.acceptance --root runs/exit-a
uv run --locked python -m trading.simulation.acceptance --root runs/exit-b
uv run --locked python tools/check_m1.py runs/exit-a runs/exit-b --commit (git rev-parse HEAD)
uv run --locked python tools/check_bars.py runs/exit-a runs/exit-b
```

The checker uses the standard library on trusted local exports and opens the
SQLite stores read-only. Verify the reviewed commit independently. The
checker compares recorded provenance and does not authenticate a source owner.

| Scenario | Final state | Fills | Fees | Closing equity | Residual |
|---|---|---:|---:|---:|---|
| Base | COMPLETE | 4 | 23.96 | 9,976.04 | Flat |
| Band outage | QUALIFIED_UNRESOLVED_BAND | 4 | 23.96 | 9,976.04 | Flat with unresolved evidence |
| Locked cover | INCOMPLETE_CRITICAL | 3 | 18.03 | 9,981.97 | ALPHA short four shares |

Of these three scripts, only the base session completes normally. The locked run has 40 of separate
stress, no invented cover and no hypothetical stress debit. A higher closing
equity in this case reflects fewer paid fills and does not indicate success.

## M2 handoff

M2 has not started. Obtain owner approval for a named read-only source and
scope before acquisition. Establish use and storage rights, costs and hosting,
then verify sample timestamps, trading calendars, coverage of delisted names,
eligibility history, raw versus adjusted prices, revisions, missing minutes
and corporate-action semantics. Preserve retrieval times, source versions,
hashes, terms and permitted use. Keep synthetic fixtures when rights are
unclear. M3 requires licensed or otherwise permitted history and preregistered
holdout rules. Broker contact, credentials, deployment, capital and live orders
remain outside this review. External independent review is still outstanding.


## RC-3.16 acceptance addendum

The original RC-3.16 run covered eight scripts. See the RC-3.23 section below for the current eleven. See the [additional outcomes](../README.md#rc-316-acceptance-evidence-aud-23).
Keep old three-script exports with their original checker. Both RC-3.16 exports
include the separate movement manifest and all five additional scripts.

The standard-library checker reconstructs ordinary execution evidence from
venue fields and compares it with the economic fill and engine receipt.
External RMS fills have no order intent. They must match finalized venue
interventions by trade, instrument, signed quantity, price and timing.
The checker also derives flat-book realized P&L from signed cash flows.
The movement case requires an ALPHA loss of 4 and a BETA gain of 8.

Run `uv run --locked pytest -q tests/test_acceptance.py tests/test_recovery.py`
to exercise the reference digests, altered receipts, changed delivery times,
reversed intervention quantities and interrupted recovery. The process-death
case stops immediately after the first committed venue fill and must seal as
INCOMPLETE_CRITICAL. It is separate from the completed-pass restart export.

### Export consistency checks after RC-3.16

The checker compares the sealed driver report byte for byte with report.json.
It matches each venue slot and evaluation to the economic stream by instrument
and minute, including usage, cutoff, revision and quality. Both stores must
have the correct roles, schema and experiment and share the same pair ID and
manifest binding. Two exports must have distinct pair IDs for each script.
These checks detect inconsistent local evidence. They do not authenticate
the producer of an export.

### RC-3.17 verification of execution records

Generate both roots again with the commands above. Earlier exports lack the
canonical session payload in `audit.json`. Retain them with their original
checker. The new checker requires the supplied commit and the digest of the
exported input in that payload. It pins the remaining parameters and the run
specification against `tests/golden/stores.json`, then derives the binding
through the guard, ledger, exchange and journal layers for each database.

For the eight synthetic scripts, the checker also

- compares the episode rows directly with the sealed report
- reconstructs RMS fill evidence and computes daily fees from per-order
  turnover under schedule A or B using rational arithmetic
- compares each store with its own logical row digest, including observations,
  outboxes, working reports and receipts, orders and evaluation qualifications.

The digest covers column names and sorted JSON rows in table-name order,
with binary values encoded as hex. It excludes SQLite internal tables,
`meta` (role, experiment, pair and binding checked separately) and `research`
(raw decisions contain revision-specific identifiers). It does not compare
database files byte for byte. The initial execution digests matched two
4d777da exports and a fresh fixture run. Review any differences in the
underlying rows before replacing references.

Run `uv run --locked pytest -q tests/test_acceptance.py tests/test_identity.py`
for the mutation and identity checks. The references detect changes to these
fixtures. They cannot establish that the original simulator was economically
correct or authenticate who ran it. Independent reproduction is still pending.

### RC-3.18 replacement fee projections

Use fresh exports for the account-v3 binding. The eight synthetic scripts
retain the same trades, realized P&L, charged fees, equity and recovery
streams. Entry reserves, episode budgets, fee-inclusive overruns and report
digests can change. The interrupted fixture also retains an allowance for
unfilled exits. The venue row digests and session parameters remain unchanged.

Run `uv run --locked pytest -q tests/test_protection.py tests/test_accounting.py`
for the thin-liquidity exits on both sides, partial entry and sizing checks.
The price-only gap overrun must remain visible when a conservative allowance
covers the total loss. Independent reproduction remains outstanding.

### RC-3.19 sealed run identity

Both fresh export roots should yield seven distinct run IDs across eight
scripts. Only base and its checkpoint restart coincide. The checker rebuilds the
identity and compares it with the sealed driver report and FINAL event.
It also verifies the event cause, source and ID. The checker verifies each script against
its expected venue actions even when the script label and directory agree.

Run `uv run --locked pytest -q tests/test_acceptance.py tests/test_recovery.py`
to exercise relabelled interventions, modified venue instructions, edits
to each sealed identity field and interrupted passes. Check that the earlier
economic records and recovery streams remain identical to RC-3.18 on the
same inputs. Only FINAL and the report should acquire new identity data.
The hashes support consistency checks. They do not authenticate a producer.

### RC-3.20 stress and external actions

Generate fresh paired exports with the current reader. In the eight fixed
scripts, the checker uses FIFO opening notionals, fresh marks, the closing
bands and the fixture's 10% short shock to reprice residual losses with exact
fractions. It compares the full qualifier list and external actions with venue
records. The RMS case now returns QUALIFIED_RMS. Its ₹9,972.04 equity excludes
the unknown additional intervention charge.

Run `uv run --locked pytest -q tests/test_acceptance.py tests/test_replay.py`
to cover the ₹60 mark-based versus ₹40 opening-based short loss, a simultaneous
outage and missed exit, a configured RMS fee after reconciliation and a
coordinated edit to the reported stress values. Preserve the unpriced result
for stale inputs. Independent review remains pending.

### RC-3.22 acceptance evidence

Use the same two-root command with `--references DIR` for an externally
retained reference set (see README). Check the digest before relying on it.
For the eight scripts the report now includes a digest of the session bars.
Only report bytes, FINAL and dependent engine references should change.
Compare the pre-FINAL streams, recovery, venue and session references with
the previous run. An interrupted report also binds the frozen session inputs.
Its digest does not imply that later bars were traded.

The negative control in `test_impossible_fill_even_with_refreshed_references`
injects a covering buy one tick above the high while still inside its limit.
Even after recalculating the output hashes and execution references, the
checker must reject it with `fill outside bar`. Keep this separate from
producer authentication and independent execution.

### RC-3.23 acceptance evidence

The two-root command above now runs eleven scripts with ten distinct run
IDs. Only base and restart share an economic identity. Supply the updated
three reference files together. The exports contain input, movement-input
and exit-input datasets. The three new scripts have the following outcomes.

| Script | Expected result | Evidence to inspect |
|---|---|---|
| exit-data | QUALIFIED_EXIT_DATA | ALPHA unresolved at 03:55 UTC, BETA missing at 04:00 UTC. Both qualifiers remain visible. |
| rms-charge | QUALIFIED_RMS | One synthetic 7.25 charge. Total fees 31.21 and closing equity 9964.79. |
| missing-band | INCOMPLETE_CRITICAL | ALPHA short four shares, stale valuation and absent closing band. Stress is null. Fees remain unrounded. |

A known but stale valuation can contribute to reported equity. It cannot
support a fresh mark for residual stress. Missing evidence must never become
zero loss. The checker validates inventory, fee finalization and freshness
against the event stream and stored blocks. It rejects an unpinned case
before opening its export files. An unknown RMS charge stays null and is
excluded from calculated fees.

Compare the eight earlier scripts with RC-3.22. Only the outage report,
its FINAL and the corresponding engine reference should have different
sealed bytes. Its underlying fills, balances and recovery must match.

### RC-3.26 acceptance evidence

Use both commands above. The standard-library checker verifies strategy
fills against accepted terms and the pinned market. The PyArrow check
independently compares 527 candles per root against the three input sets.
The locked-cover negative control must fail even after refreshing the
output hashes and both store references.

The lock case retains four short ALPHA shares with CURRENT_MARK and FINAL.
The band expires at 04:10:00 UTC. At the 04:10:03 seal, live-order stress
is unknown. Closing stress uses the last in-session band separately.
No approved case seals with fresh, bounded residual inventory. The checker
rejects that combination pending a verified live-risk calculation.
Missing-band reports LAST_VALID_CLOSE and PROVISIONAL. Its numeric equity
is unsuitable for aggregation as a finalized return.

A simultaneous missing ALPHA candle and band produces one UNRESOLVED_BAND
entry. BETA's separate missing exit remains visible. Measure candle
coverage from the input grid even when the band takes precedence.
Compare all eleven pre-FINAL streams, recovery, venue and session references
with RC-3.25. The two new labels change report and FINAL bytes and engine
references. Read earlier exports with their corresponding revision.

### RC-3.27 negative controls

Keep the RC-3.26 golden files unchanged. Run both export checks above.
In the paired session the 04:09:00 UTC close plus 2 seconds of allowance,
60 seconds of delivery time and 1 second for reconciliation gives 04:10:03.
Moving FINAL three seconds earlier would put the missing-band mark exactly
on the 120-second freshness boundary. Reject that edit before valuation.

Run the acceptance tests with the refreshed-reference controls. Bypassing
the stop gate must fail with `fill before trigger` even if another check
would also reject a later episode. A two-share intervention on the four-share
short must fail with `RMS quantity`. Check both trigger directions, delayed
reporting, terminal events, the venue cutoff and slot participation separately.

### RC-3.28 acceptance evidence

Keep all RC-3.27 references unchanged. With refreshed output and store
digests, the checker must reject a one-tick shift in the reserved and
accepted protective trigger, suppressed entries and a one-minute delay.
The delay preserves four trades and 9976.04 equity. Suppressing all
entries produces zero trades and 10000 equity. Check both cases even
when the producer labels them COMPLETE. Run the two-root checks above
with separately retained references for independent review.
