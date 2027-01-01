# India Trading Agent

Private personal-trading research project. M1 offline research accepted. M2.4.3 adds an opt-in Windows history check. See the [Sprint 4.8 exit review](docs/m1-exit.md) for evidence, limitations and reproduction steps.

See the [RC-3.4 audit follow-up](docs/rc-3.4.md) for revised stop risk, exit data quality, eligibility cancellation and checkpoint compatibility.

See [RC-3.6 recovery](docs/rc-3.6.md) for schema 2, cancellation retries, interrupted passes and sealed reports.

## RC-3.7 protective monitoring (AUD-11)

In guarded offline replay, unresolved writes, coverage failures and sign
flips halt new entries across the portfolio. A complete snapshot can
identify which instruments have unresolved sends or cancellations.
Other instruments retain protective dispatch and deadline exits.
An incomplete snapshot, missing scope, conflicting duplicate or system
integrity failure keeps the hold global.

After two sends of a protective child, only a newer owner with complete
proof of absence can retire it as NOT_ACCEPTED. Recovery releases its
reservation, records COVERAGE_FAILURE and requests an exit together.
The next monitor pass checks the residual and exit limits before sending.
An unconfirmed child keeps its reservation. A child found at the venue
is reconciled as accepted.

A flipped position requires manual review. The simulator cannot prove
ownership after intervention, so it will not automatically trade that
instrument. The hold persists across restart.

## Safety boundary

Research-only foundation. NSE cash equities only, both long and eligible intraday
short research. Only the opt-in M2.4.3 helper accesses credentials and market data.
No F&O, trading SDK, live orders, model
API, dashboard, deployment or subscriptions. All intraday datasets used during
M1 are synthetic. Permitted public daily/reference datasets require documented
rights and provenance; no public data connector is implemented.

The project master document is the authoritative decision and review record.

## M2.4.3 Windows historical connectivity pilot

This is a one-off private research check for a trusted Windows 11 PC. It
requests only the five NSE cash instruments RELIANCE, INFY, HDFCBANK,
ICICIBANK and TCS. Each GET covers one-minute history for 14–18 December
2026 inclusive. Five assumed regular sessions of 375 minutes per instrument
give 9,375 expected slots. The trial does not verify dated tick sizes, special
session notices, exchange identity mappings or publication latency. Never
use these results as permission to trade.

1. In the verified feature branch checkout, run `uv sync --locked`.
2. Generate an [Analytics Token](https://upstox.com/developer/api-documentation/analytics-token/)
   in the Analytics tab. Only use that read-only token. The helper cannot
   infer permissions from the token string. Avoid clipboard history and
   synchronization. Never paste a token into a shell command, chat or file.
3. In a local interactive PowerShell terminal run the first command below.
   Enter the token only at the hidden prompt. This replaces the dedicated
   Windows generic credential `IndiaTradingAgent/UpstoxAnalytics/M243`.
   Clear the clipboard. Run the second command once. Remove the credential
   with the third command when finished, including after an error.

```powershell
uv run --locked python -m trading.data.connectivity store
uv run --locked python -m trading.data.connectivity run
uv run --locked python -m trading.data.connectivity forget
```

Forgetting a credential only removes the local copy. Manage revocation at
Upstox. Windows Credential Manager is accessible to other processes under
the same user. Use a trusted machine and checkout. The isolated Python
helper loads the credential without passing it to the analysis process.
Python and TLS memory copies cannot be guaranteed erased.

The helper uses the standard TLS trust store and hostname checks. It
rejects custom CA and key log environment overrides, follows no redirects,
and limits connection and total request time to 2 and 5 seconds. The batch
has a 35-second subprocess deadline. It stops on HTTP errors and never
retries. The local SQLite reservation under
`%LOCALAPPDATA%\IndiaTradingAgent` blocks another batch for 31 minutes
even after interruption. Use one PC with an accurate clock and no other
API clients. If quota state is unknown, wait 31 minutes before starting.
Never delete quota state to force a retry.

### RC-3.8 pilot results (AUD-09)

Read the first line and capture PowerShell's `$LASTEXITCODE` immediately
after `run`, before `forget` changes it.

| Exit | Meaning |
| --- | --- |
| 0 | CLEAN, reserved for a report without warnings or errors. |
| 1 | REVIEW, the best possible result with unverified dated ticks. Inspect additional warnings individually. |
| 2 | BLOCKED, or the pilot could not complete or save the report. |

Each complete five-response batch writes a private
`%LOCALAPPDATA%\IndiaTradingAgent\pilot-<run_id>.json` file, including
BLOCKED results. It contains the quality report, UTC batch receipt time,
source host, API and schema versions, five request paths, parse outcomes
and a SHA-256 digest of each response body. A malformed response blocks
all five sessions for that stock with INVALID_RESPONSE. The other stocks
still receive their own assessments. A transport failure or incomplete
helper output produces no report. Never retry automatically.

Keep all output private. By default raw candles stay in memory. Digests alone cannot
reconstruct the data. The fixed grid checks connectivity and coverage only.
Rights, provenance, dated instrument and calendar checks remain prerequisites
for real-data ingestion. No account, portfolio, order, streaming or subscription
operation is implemented here.

Offline checks: `uv run --locked pytest -q tests/test_connectivity.py`.
Windows CI exercises a unique disposable test credential with dummy bytes.
See [API usage](https://upstox.com/developer/api-documentation/api-usage-policy/)
and [historical candles](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/).

### M2.4.4 historical response diagnostics

M2.4.4 introduced Windows pilot evidence schema version 2. The nested
quality report and exit codes are unchanged. Each response retains its
`parse` result and adds `reason` and `row_number`. Both are null on success.
On failure, the terminal prints one line per rejected instrument, for example
`Parse failure INFY DUPLICATE_TIMESTAMP row 2`. The optional one-based index
refers to the original array order, before sorting. A response-level error
such as EMPTY_CANDLES has no row number.

The reason identifies the first failed validation. One rejected row still
blocks all five sessions for that instrument. Zero accepted minutes cannot
establish how many candles the provider returned. No provider message, raw
row, or exception text is included in these diagnostics. Earlier reports
contain only hashes and parse outcomes for the bodies. They cannot be
reparsed. Keep them private and do not automatically repeat a batch.

### M2.4.5 zero-volume diagnostics

Only the read-only Windows history pilot passes integer zero volume through
to the minute audit. A zero inside the assumed 09:15–15:30 IST session
(close excluded) fails with `UNVERIFIED_VOLUME`. In M2.4.5 any row outside the grid
failed with `OUTSIDE_GRID`. Either blocks the session and batch. Other valid
minutes still count toward coverage. No prices or volumes are imputed.
Malformed rows and duplicate timestamps still reject the instrument response.
Default decoding and confirmation checks remain strict.

Schema 3 adds `zero_volume_in_session` and `zero_volume_outside_session`
per instrument. Both are null for rejected responses. Nonzero totals print
as `Zero volume INFY in_session=1 outside_session=0`. A parse result of
`OK` only means decoding finished. Check the quality status separately.
Earlier evidence cannot determine the time or frequency of zero volume.

### M2.4.6 pilot session classification

For this fixed Upstox sample only, schema 4 separates fully decoded rows
starting from 15:30 through 15:39 IST from the 375 regular minutes. Each
creates an `AFTER_CLOSE_EXCLUDED` warning with its UTC start and a
`ZERO_VOLUME` or `POSITIVE_VOLUME` label. These optional observations
cannot fill gaps, affect anomaly comparisons or enter a published snapshot.
Their presence requires at least REVIEW. This interval describes observed
provider timestamps. Its exchange phase and economic meaning remain
unverified. Do not extend it to other dates, instruments or archives.

Other off-grid starts still block the batch, including 09:14 and 15:40.
Malformed rows and duplicate timestamps still reject the whole response.
Regular-minute checks, dated tick warnings and archive rules are unchanged.
Schema 3 reports remain unchanged and cannot recover per-row volume labels.

### M2.4.7 offline reference review

Run this separately from the Windows reader. It needs no credentials or
network access. Supply a private directory containing `references.json`
and a nonempty file for each underlying source, named by its lowercase
SHA-256 digest without an extension. Keep the directory outside Git.
Use the exact bundle digest retained separately by the reviewer.

```powershell
uv run --locked python -m trading.data.pilot_references $directory --sha256 $reviewerPin
```

The input is UTF-8 JSON with four required fields. The fixture in
`tests/test_pilot_references.py` shows the structure with invented values.

- `as_of` is the timezone-aware review cutoff, from the final close to now.
- `sources` lists permitted PUBLIC_REFERENCE SourceRecord objects, with a
  distinct ID per source artifact, HTTPS origin, terms reference, retrieval
  time and byte digest. Each normalized record's provenance uses that ID
  for both source_id and artifact_id and the same kind and digest.
- `sessions` contains MarketSession records with unique IDs. Each of the
  five pilot dates must have one REGULAR continuous segment from 09:15
  to 15:30 IST. A different calendar requires separate review.
- `instruments` contains Instrument records for the pilot symbol/ISIN pairs.
  Use the symbol as instrument_id, NSE CASH EQ, lot size 1, and a positive
  decimal string for the rupee tick, exactly representable to four places.
  Each session requires one ACTIVE record covering the entire session.
  Effective intervals are half-open. Overlapping revisions block review.

Use independently documented publication times for available_at. A reference
must be available by the open and by retrieval. Retrieval must be no later
than as_of. The report flags later collection with retrieved_by_open=false.
This is retrospective reference coverage only. A later download cannot
demonstrate historical possession. Check the source, rights, publication
dates and transcription independently before relying on the records.

Exit 2 means BLOCKED. Exit 1 means all 25 slots have reference coverage
and still require REVIEW. Neither result changes prior pilot evidence,
verifies OHLC alignment, publishes a snapshot or authorizes trading.
The synthetic archive checks remain separate.

### M2.4.9 opt-in private history captures

Plain `run` remains diagnostic only. Earlier digest-only reports cannot
recreate provider bodies. For a separately authorized acquisition, use
`run --retain-private` in place of `run` in the Windows procedure above.
This makes the same five requests with the same reservation and deadlines.
Use `forget` in a PowerShell `finally` block even if acquisition fails.
Never retry automatically. No token or network is needed to verify a file.

Only complete non-BLOCKED responses with the expected status/data/candles
envelope can be retained. A diagnostic report can exist even when retention
fails. Check for the printed private archive SHA-256 and retain that pin
separately. An exit of 1 still means REVIEW. On the same trusted PC run

```powershell
uv run --locked python -m trading.data.connectivity verify --sha256 $pin
```

Verification exits 0 on a matching capture, 2 on failure. It checks the
pinned bytes, replays decoding and the audit, and compares every derived
field without printing candles. Use the original assessment code version
when reproducing an old capture. A matching hash establishes integrity
relative to the pin, not provider authenticity or historical availability.

Each v1 file in `%LOCALAPPDATA%\IndiaTradingAgent\private-history` contains
the exact five response bodies (base64), symbol and ISIN mappings, paths,
body digests, UTC batch receipt bound, usage metadata, quality report and
ordered regular one-minute OHLCV with decimal strings and UTC bar starts.
After-close observations stay in raw bodies and audit findings only.
Provider adjustments are preserved as received. Publication time is unknown.
No capture is published to a research feed, replay or trading process.

The SHA-256 filename identifies one immutable application version. A new
receipt time or changed bytes produce a new version. A flushed temporary
file is linked into place on local NTFS without replacing existing files.
An interruption may leave a private `.ita-part` file. Verification ignores
these. Filesystem owners can still edit or delete files. Keep the folder
on a private encrypted volume with restricted user permissions and no sync.
Base64 is reversible and the application adds no encryption. The path guard
rejects UNC paths, links, junctions, common OneDrive paths and Git checkouts.
It cannot detect every redirection, backup or synchronization service.
Keep files and pins private, outside the repository and third-party tools.

Offline tests use fabricated candles only.

```powershell
uv run --locked pytest -q tests/test_private_history.py tests/test_connectivity.py tests/test_pilot_quota.py -rs
```

### M2.4.10 daily NSE instrument observations

Import one authorized [Upstox NSE beginning-of-day JSON gzip](https://upstox.com/developer/api-documentation/instruments)
per day locally. This offline tool has no downloader, scheduled task or token.
Keep the original `NSE.json.gz` in a private, unsynced folder outside Git.
Use the original compressed file without editing or recompressing. On
Windows, replace the source location below with your private copy.

```powershell
$file = Join-Path $env:LOCALAPPDATA 'IndiaTradingAgent\incoming\NSE.json.gz'
$sourceHash = (Get-FileHash -LiteralPath $file -Algorithm SHA256 -ErrorAction Stop).Hash
$result = uv run --locked python -m trading.data.instrument_snapshots capture $file --sha256 $sourceHash
if ($LASTEXITCODE -ne 0) { throw 'Capture blocked' }
$current = $result | ConvertFrom-Json
$current
uv run --locked python -m trading.data.instrument_snapshots verify $current.pin
```

Keep the returned snapshot pin separately. The source hash detects a file
change between hashing and import. Neither digest proves authenticity.
The tool records the time of local observation, including the IST date.
A stale file can be observed today. Publication, freshness, effective dates
and completeness remain unverified. Never backfill a past universe from
a current file or treat observation as authority to trade.

To compare two independently retained pins, set `$previousPin` to the
earlier pin and run locally. Keep the comparison private.

```powershell
uv run --locked python -m trading.data.instrument_snapshots compare $previousPin $current.pin
```

Capture and verify return summary JSON. Compare reports appearances,
disappearances, changed fields and symbol reassignments by instrument key.
Identical source bytes are flagged even across dates. An exchange token
is not an identity. An absence alone cannot establish a delisting, and a
reassigned symbol does not prove continuity between ISINs. Exit 0 means
the operation succeeded with REVIEW status. Exit 2 means blocked.

The application preserves the full compressed input and a normalized
index restricted to NSE_EQ / EQ, including ISIN, symbol, lot size, exact
provider tick value and CAS eligibility. Missing or null CAS is unknown.
The instrument schema does not establish rupee conversion here. Do not
use provider ticks as dated price checks. Other series remain raw only.
Duplicate identifiers or symbols, invalid rows and oversized files block
capture. Limits are 32 MiB compressed, 192 MiB expanded, 64 MiB archived.

Files under `%LOCALAPPDATA%\IndiaTradingAgent\private-instruments` use
the M2.4.9 private storage controls and require the same private encrypted
volume. Verification rebuilds the index and checks every byte against the
pin. No integration with execution, backtesting or reference acceptance.

### M2.4.11 offline corporate actions and candle revisions

Use only local, private files for the fixed five-stock pilot. The tool has
no network or credential operations. A pair of M2.4.9 archive pins is needed
to compare history. Earlier diagnostic JSON reports have no candle bodies.

To record an authorized [Corporate Actions API response](https://upstox.com/developer/api-documentation/get-corporate-actions),
keep the original UTF-8 response body only, under a private name ending in
`.ita-actions.json`. Never supply a request, headers or credentials.
The response does not establish the ISIN. Check it independently against
the original request before assigning it. In PowerShell set `$file` to the
private path and `$isin` to the corresponding pilot ISIN.

```powershell
$hash = (Get-FileHash -LiteralPath $file -Algorithm SHA256 -ErrorAction Stop).Hash
$output = uv run --locked python -m trading.data.revisions capture $file --isin $isin --sha256 $hash
if ($LASTEXITCODE -ne 0) { throw 'Action capture blocked' }
$actionPin = ($output | ConvertFrom-Json).pin
uv run --locked python -m trading.data.revisions verify $actionPin
```

Each observation retains the original response and normalized events under
`%LOCALAPPDATA%\IndiaTradingAgent\private-actions` with M2.4.9 storage
controls. Keep the pins separately. The input limit is 2 MB. Supply a
success envelope with a data array of name, expiry_date (English day,
abbreviated month and year), amount, ratio and event_details. Ratios are
positive numeric pairs separated by a colon or null. Dates are ex-dates,
never publication timestamps. Unknown kinds stay unresolved.

With earlier and later pins of the corresponding type, run locally

```powershell
uv run --locked python -m trading.data.revisions events $oldActionPin $actionPin
uv run --locked python -m trading.data.revisions history $oldHistoryPin $newHistoryPin --action $actionPin
```

Events compares observations for the same ISIN. An edited event appears
as a removal and addition. History works without action evidence or with
one `--action` per pilot ISIN. It rechecks both history pins and compares
exact OHLCV values by minute. Raw byte changes alone can reflect ordering
or formatting. Excluded minutes are counted separately. A share factor is
reported only when all prices and volumes over the same timestamps scale
inversely by one exact factor. It does not prove a split or bonus.

The report lists events after each trading date through the later receipt
date in IST. It flags events predating the first receipt day and whether
the supplied evidence was available by the second capture. These are
retrospective leads only. No price is adjusted or published. Missing event
evidence cannot establish absence of corporate actions.

Exit 2 means invalid inputs or BLOCKED. Changed regular bars and relevant
demergers, rights or unknown events block reconciliation. Exit 0 means a
completed REVIEW only, including comparisons with excluded-only changes.
Keep outputs private. No outcome approves replay or trading.

### M2.4.12 fixed pilot roster and private history review

On a trusted Windows PC with permission to retain the public instrument file,
run the first command once. It makes one unauthenticated HTTPS GET to
[Upstox's NSE file](https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz)
in a separate Python process, with a 45 second deadline, no redirects and
no retries. It stores a private M2.4.10 observation under LOCALAPPDATA and
prints a snapshot pin. Keep the pin and file private. The digest protects
local integrity. It is computed on receipt and has no independent signature.

```powershell
uv run --locked python -m trading.data.pilot_review fetch
uv run --locked python -m trading.data.pilot_review check $snapshotPin
uv run --locked python -m trading.data.pilot_review check $snapshotPin --history $historyPin --baseline $old.quality.source_sha256
```

For a shareable result use `fetch --summary-only` **instead of** plain
`fetch`. Both modes read back and verify the saved file before reporting.
The summary omits the pin, which remains available as the private filename
without its extension. Failures identify the stage without exposing file
contents or local paths. The NSE bundle includes NCD_FO rows. These remain
in the original compressed file and are excluded from the equity index.

Both check commands work offline. Use the snapshot pin from fetch, and
optionally an existing private M2.4.9 history pin and the combined response
digest from an earlier fixed pilot report. The tool verifies stored files,
checks the five NSE keys, symbols and unit lots, and counts current closing
auction flags. A later observation cannot establish December tick sizes,
auction eligibility or effective dates. Historical price alignment is unchecked.

History review recomputes coverage and counts excluded minutes by volume.
In sessions_by_positive_excluded_minutes each key is the number of positive
excluded minutes in one instrument day and its value is the number of such
days. A baseline mismatch blocks review even if only serialization changed.
Two retained captures are needed to identify candle changes with M2.4.11.
Exit 0 means REVIEW only. Exit 2 means BLOCKED. Neither publishes a dataset,
calls authenticated history, or enables trading.

### M2.4.13 compare a private capture with a prior pilot report

Use the original, unedited schema-4 report filename under
`%LOCALAPPDATA%\IndiaTradingAgent`. Both commands run offline. If there
is exactly one private instrument snapshot, its filename supplies the pin.
Otherwise specify `--snapshot $snapshotPin` from a trusted local record.

```powershell
uv run --locked python -m trading.data.pilot_review reconcile $reportName
uv run --locked python -m trading.data.pilot_review reconcile $reportName --history $historyPin
```

The first command checks the instrument roster and reconstructs a complete
diagnostic report for the original five stocks and dates, including request
identities, combined response digest, 25 sessions, 9,375 minutes and warning
totals. It counts positive excluded minutes per session and by IST time.
It cannot authenticate a locally rewritten report or recheck prior candles.
Expect `history_checked=false` until a private capture is supplied.

For one authorized Windows acquisition follow M2.4.9 with
`run --retain-private`, preserving its printed pin privately and removing the
credential in a finally block. Pass the pin to the second command. It verifies
the entire later archive, compares body digests per stock and checks each
excluded timestamp and volume category. Changed bytes block comparison even
if coverage matches. A difference can reflect serialization alone. Use two
retained captures for candle-level comparison. A matching digest with an
inconsistent audit also blocks. Exit 0 means REVIEW and exit 2 means BLOCKED.
Neither command retrieves data, exposes pins in its output or approves replay.

### M2.4.14 offline five-minute checks and volume warnings

Use the same report filename as M2.4.13. This command requires a matching
retained history capture. If there is more than one local history file or
instrument observation, explicitly select the intended versions with
`--history $historyPin` and `--snapshot $snapshotPin`. It never selects by
file age or fetches missing data.

```powershell
uv run --locked python -m trading.data.pilot_review reconcile $reportName --five-minute
```

After reconciliation, the tool builds bars in memory for each stock and
session from 09:15 inclusive to 15:30 exclusive IST. It verifies all 375
ordered minutes, checks every derived OHLCV against timestamped inputs
and requires exact volume conservation for each session. No partial bars,
overnight joins or after-close trades enter the 75 bars per session.
The last window starts at 15:25. Excluded timestamps and volume categories
must agree with the quality report. No candles or new archives are written.

A complete batch yields 1,875 derived bars. The independent comparison count
remains zero until separate five-minute data is supplied. The command returns
REVIEW at best. Internal consistency cannot establish historical tick sizes,
session eligibility, publication time or suitability for backtesting.

Volume warnings compare adjacent regular minutes within the same instrument
day. The larger volume must be at least ten times the smaller. Counts use
the later minute's IST date and hour. Ratio bands start at 10, 25 and 100
times. An immediate reversal counts the second of two consecutive warnings
in opposite directions. These diagnostics must match the original warning
timestamps. They neither identify a cause nor remove any minutes.

### M2.4.15 offline review of extreme volume changes

```powershell
uv run --locked --offline python -m trading.data.pilot_review reconcile $reportName --extremes
```

This includes the M2.4.14 checks and accepts the same optional pins.
Inspect `aggregation.extremes`. The report groups consecutive 10× warnings
that share a minute within one stock and session. It keeps groups containing
at least one 100× pair and checks the pair timestamps against the minutes.
A single spike can produce two extreme pairs. Each pair reports the later
IST minute, volume direction, the whole-number part of the larger/smaller
volume ratio and signed close-to-close changes for both minutes in basis
points (null at the open).

For context the reference is the median volume of the five regular minutes
immediately before the group's first endpoint. HIGH means at least 10× the
reference and LOW means at most one tenth. BETWEEN covers the rest.
ISOLATED, TWO_MINUTE and SUSTAINED describe contiguous runs at that level
lasting one, two or at least three minutes. BOUNDARY marks short runs cut
off by a session edge. UNKNOWN means insufficient context. The next three
minutes after the group are summarized against the same reference. MIXED
means their levels differ. These are retrospective descriptions. They use
later observations and must never enter strategy inputs.

Each affected five-minute window appears once per instrument day. The report
shows volume as a percentage of the preceding three complete bars' mean
(null during warmup), and the fraction of window volume contributed by
distinct extreme pair endpoints in basis points (10,000 means all volume).
These are rounded to the nearest integer with ties to even. Three bars is
an illustrative lookback. No trading signal is evaluated. The windows are
candidates for independent comparison. No market data is fetched, altered,
removed or exported. Output contains derived diagnostics and timestamps
without raw volumes, prices, credentials or archive pins.

### M2.4.16 compare native and derived Upstox five-minute candles

Run the offline check against the original M2.4.6 report filename first.
It verifies the local instrument observation, retained one-minute archive,
response digests, regular grid and aggregation. Priority windows come from
the M2.4.15 extreme groups. The expected count is 1,875 regular bars.
All commands accept explicit `--history` and `--snapshot` pins if several
local versions exist. Keep pins and filenames private.

```powershell
uv run --locked --offline python -m trading.data.native_five check $reportName
```

Only for an authorized private comparison, follow the Windows M2.4.3
credential and quota procedure with the read-only Analytics Token. Replace
the one-minute run with this single command. The uv offline flag applies
to dependency resolution. **Capture contacts Upstox.** Remove the local
credential with `trading.data.connectivity forget` in a PowerShell finally
block even when the command fails. Never retry automatically.

```powershell
uv run --locked --offline python -m trading.data.native_five capture $reportName --retain-private
```

The isolated reader shares the 31-minute reservation with one-minute
requests. Only the five fixed NSE keys and 14–18 December 2026 are used.
The native request uses V3 minutes/5. A structurally valid batch is saved
under `%LOCALAPPDATA%\IndiaTradingAgent\private-five` as a private
`.ita-five` file bound to the one-minute archive pin. As with M2.4.9, use
private encrypted unsynced storage. The file itself is not encrypted by
the application. Capture verifies the file and prints a redacted comparison.
For offline replay use the following command, adding `--native $nativePin`
if needed. The pin is the filename without its extension.

```powershell
uv run --locked --offline python -m trading.data.native_five compare $reportName
```

Compare by instrument and exact interval start. Decimal OHLC and integer
volume must agree exactly. Only aligned 15:30 and 15:35 IST rows are
excluded and counted separately. Missing bars or differing fields block
comparison with exit 2. The summary includes the first ten differences
and every priority window. Invalid batches also exit 2. A match returns
REVIEW (exit 0). Differences may reflect revisions between retrievals.
Both intervals share one provider. No independent-source validation,
historical tick verification, publication or trading approval is implied.

### M2.4.17 offline after-close volume reconciliation

Use the original report filename and both retained archives. The new flag
is available only on the offline compare command. The M2.4.16 pin selection
rules still apply. No credential, download or new archive is needed.

```powershell
uv run --locked --offline python -m trading.data.native_five compare $reportName --after-close
```

The regular OHLCV comparison runs unchanged. Its result is in
`regular_status`. The separate `after_close` result checks the observed
15:30–15:35 and 15:35–15:40 IST windows (end excluded) for each of 25
instrument days. These 250 candidate minute slots and 50 five-minute slots
are a diagnostic grid. They do not establish exchange eligibility or imply
that a provider must emit a candle at each minute.

For each window, compare the integer sum of observed minute volumes to the
native five-minute volume. Also compare each instrument day's two-window
total. Opposite differences cannot cancel out the window checks. A reported
zero counts as an observation. Missing minutes remain absent.

| Outcome | Meaning |
|---|---|
| match | Complete coverage with equal volume |
| partial_equal | Observed volume equals native volume despite incomplete minute coverage |
| partial_below / partial_above | Incomplete minute sum below / above native volume |
| mismatch | Complete coverage with unequal volume |
| no_minutes | No minute observations for a present native interval |
| missing_native | Native comparison unavailable, including an incomplete native day |

Only match and partial_equal allow REVIEW. Other outcomes block comparison
(exit 2) until investigated. A partial sum below native volume is inconclusive.
The report lists all incomplete or differing windows without raw volume,
and counts gaps directly following a positive minute within the same stock
and session. This timing alone does not explain a gap. No missing values
are filled. No excluded rows enter regular bars or trading decisions.

### M2.4.18 offline historical tick alignment

Use the original diagnostic report filename and retained one-minute capture.
No token, broker request or native five-minute capture is needed.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment $reportName
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --directory $privateDir --sha256 $referencePin --basis-sha256 $basisPin
```

The first command inventories missing evidence. It returns JSON and exit 2
when historical alignment is blocked. If the store contains multiple captures,
select the archive and instrument observation with --history and --snapshot
using their SHA-256 pins. The observation checks roster identity only.
The original report and retained history must reconcile before any tick check.

Keep evidence outside the checkout and cloud sync. Supply the M2.4.7
references.json and its pin to inspect dated calendar and instrument coverage.
For price checks, also supply the separate SHA-256 of price_basis.json in
that directory. Its schema is BasisBundle in trading/data/pilot_alignment.
Use these fields:

- as_of is an aware review timestamp at or after both history receipt and
  the reference cutoff. history_sha256 pins the entire .ita-history file.
  references_sha256 pins references.json. Set tick_unit to INR only after
  verifying the tick amounts in references.json are normalized to rupees.
- sources uses the M2.4.7 permitted public source records and digest-named
  evidence files. Each records entry contains symbol, isin, day (YYYY-MM-DD),
  source_id and price_basis (RAW, ADJUSTED or UNKNOWN). Use RAW only with
  evidence supporting unadjusted prices for that specific capture and date.
  Same-provider agreement alone cannot establish this. Reviewers must check
  source authenticity, units and interpretation themselves.

Gap counts overlap by instrument day. Only covered RAW days enter exact
OHLC divisibility checks. Excluded minutes never enter them. The report counts
late reference retrievals separately. Missing evidence or off-tick fields
block alignment even when other days can be checked. Invalid inputs exit 2
without a report. Full alignment returns REVIEW (exit 0), remains retrospective
and grants no publication, backtesting or trading approval.

### M2.4.19 retrospective NSE equity calendar

The five dates from Monday 14 through Friday 18 December 2026 were
scheduled for regular NSE capital market trading. The reviewed sources are

- [CMTR/71775](https://nsearchives.nseindia.in/content/circulars/CMTR71775.pdf)
  and the [CM trading holiday list](https://www.nseindia.in/api/holiday-master?type=trading).
  Both list December 25 as the only December holiday.
- [Equity hours](https://www.nseindia.in/static/market-data/market-timings),
  [CMTR/77355](https://nsearchives.nseindia.in/content/circulars/CMTR77355.zip)
  and [CMTR/77754](https://nsearchives.nseindia.in/content/circulars/CMTR77754.pdf).
  Continuous trading runs from 09:15 until 15:30 IST. From December 7,
  eligible securities have a separate closing auction from 15:30 to 15:40
  with randomized order entry closure between 15:38 and 15:40.
- [December 1–18 circular index](https://www.nseindia.in/api/circulars?fromDate=01-12-2026&toDate=18-12-2026).
  No CM trading subject identified a schedule override for these dates.
  Weekend mock sessions on December 12 and 19 fall outside the sample.
  Subject review cannot rule out interruptions or establish auction eligibility.

```powershell
uv run --locked --offline python -m trading.data.pilot_calendar
uv run --locked --offline python -m trading.data.pilot_alignment $reportName
```

The first prints the manually reviewed schedule and source hashes. Optional
--evidence checks exact local copies named by the sources keys. Dynamic pages
can change. A missing or changed copy exits 2. No source files are bundled.
The second checks all 375 minute starts on each stock and date, separately
reporting accepted M2.4.7 session records in calendar.dates. Earlier cutoffs
cannot use the retrospective review. A matching schedule alone leaves
SESSION_UNVERIFIED in place. Keep later rows excluded and never impute a
missing 15:39 candle or infer its cause from timing alone.

### M2.4.20 dated NSE security review

The offline checker uses the exact five December 14–18 NSE-listed CM MII
security files, the November 30 final CM bhavcopy and two circular archives.
Keep these in a private directory outside Git. The PINS mapping lists exact
filenames and SHA-256 digests. The [NSE reports](https://www.nseindia.in/all-reports)
archives are under https://nsearchives.nseindia.in/content/cm/.
The two circulars are checked by digest. Their interpretation is manual.

- [CMTR/73927](https://nsearchives.nseindia.in/content/circulars/CMTR73927.zip)
  Part D, Annexure 10 identifies BidIntrvl as tick size and TickSz as filler.
  Section 3.3 sets the next month's EQ price bands. The checker requires the
  bid interval in paise to agree with the band derived from the November
  closing price. It also matches symbol, ISIN, EQ series, exchange identifier,
  lot, deletion flag and normal market status. Code 6 denotes pre-open price
  discovery in Annexure 1. It cannot establish uninterrupted trading.
- [CMTR/73845](https://nsearchives.nseindia.in/content/circulars/CMTR73845.zip)
  Annexure A assigns field 24 to closing auction eligibility. This flag
  cannot identify individual auction trades or explain missing candles.

```powershell
uv run --locked --offline python -m trading.data.pilot_securities $privateDir
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --nse-summary $summaryPath
```

The first command emits a retrospective JSON review without closing prices.
The second accepts the exact reviewed JSON bytes (UTF-8, LF) and checks
any covered reference ticks against the observations. A changed summary,
a cutoff before the review, or a conflicting tick blocks the command.
The dated observations do not assert exact revision times, original
publication times or unadjusted Upstox prices. Existing evidence gaps remain
until the separate reference and basis checks succeed.

### M2.4.21 corporate actions and historical adjustment policy

```powershell
uv run --locked --offline python -m trading.data.pilot_actions
uv run --locked --offline python -m trading.data.pilot_actions --evidence $privateDir
```

The first command prints the stored review. The second checks exact private
snapshots against PINS and reconstructs the findings. Keep all files outside
the checkout. Source names and query parameters for the December 30 review:

- [NSE actions](https://www.nseindia.in/api/corporates-corporateActions?index=equities&from_date=14-12-2026&to_date=30-12-2026)
  with index=equities and to_date=30-12-2026. actions01.json and actions14.json
  start on December 1 and 14. Each SYMBOL.json uses symbol=SYMBOL and
  from_date=01-01-2026. Both market queries agree on all 15 overlapping
  rows after accounting for order and duplicates. No pilot ex-date appeared
  from December 14 through the snapshot on December 30.
- Two earlier bank dividend rows carry different ISINs from their matching
  ex-date NSE-listed CM security files (June 19 and August 3). The checker
  searches both symbols and all observed ISINs. It never links the older
  identifiers automatically or treats those earlier rows as December events.
- [November 18 reply](https://community.upstox.com/t/18014/3) and
  [December 28 reply](https://community.upstox.com/t/19658/2), saved as
  18014.json and 19658.json from the corresponding community topic JSON.
  Both describe adjustments for splits and bonuses and no dividend adjustment.
  They disagree about demergers. This interpretation was reviewed manually.

The alignment report includes retrospective context only for eligible
receipts through December 29 IST and reviews on or after the evidence cutoff.
December 30 was still in progress at retrieval. Missing events cannot certify
the provider's history or the absence of revisions. The exact snapshots
and summary cannot be used as RAW attestations. No candles are rewritten,
no tick checks are unlocked and no publication or trading approval follows.

### M2.4.22 independent NSE daily comparison

Use the private five-day reference with the reconciled minute capture.
The optional first command rebuilds it from the five exact final CM archives
listed in trading/data/pilot_daily, available from [NSE reports](https://www.nseindia.in/all-reports)
under https://nsearchives.nseindia.in/content/cm/. Choose a new output file.
Keep all source and reference files outside Git and cloud sync.

```powershell
uv run --locked --offline python -m trading.data.pilot_daily $privateDir $dailyPath
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --daily-reference $dailyPath
```

Only the exact reviewed reference bytes are accepted. Reproduction checks
the ZIP member, trade and business dates, exchange, segment, session, EQ
identity, lot, numeric precision, price range and volume. The comparison
uses original prices without rounding or adjustments. No network or token
is needed. Only aggregate counts and conflicting dates, symbols and field
names are reported.

Read daily_comparison separately from the overall alignment status.

- Each outcome compares the provider value to the NSE value. For example,
  regular_volume below means the regular candles sum to less than NSE.
- Regular prices and volume use 09:15 through 15:29 IST. Opening auction
  inclusion is unknown. Compare 09:15 open with OpnPric without imputing
  a pre-open print. Compare the regular close and the last positive-volume
  later candle separately with ClsPric and LastPric.
- Observed highs, lows and volumes also include positive-volume rows
  from 15:30 through 15:39. Zero-volume placeholders cannot set extremes.
  A partial window with an equal sum remains partial_equal. Preserve all
  exclusions from the regular grid. Extra sessions and provider conventions
  may affect daily totals.
- Observed prices outside the NSE range or volume above the NSE total
  block reconciliation for investigation. Other differences remain REVIEW.
  Calendar, adjustment and tick evidence gates still apply. Overall exit 2
  with JSON can therefore accompany daily REVIEW. An input failure exits 2
  without JSON. Daily evidence cannot certify intraday prices or raw basis.

### M2.4.23 retrospective volume reconciliation

Use the original five final reports and five [NSE press archives](https://www.nseindia.in/all-reports)
from https://nsearchives.nseindia.in/archives/equities/bhavcopy/pr/ in one
private directory. The first command checks the pinned files, verifies the
M2.4.22 digest, and compares normal-market EQ quantities and rupee values
with the pd CSV in each PR archive. Both formats come from the same exchange.
Use an unused private output path. The second command accepts the resulting
reference in place of --daily-reference. No broker connection is involved.

```powershell
uv run --locked --offline python -m trading.data.pilot_daily $privateDir $volumePath --volume
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --volume-reference $volumePath
```

Keep daily_comparison.volume_review private. Each row reports NSE minus regular
shares, the later contribution and the remaining signed difference. Positive
means a shortfall. Percentages use NSE quantity, rounded half up to six decimal
places. Totals use sums across instrument days. Partial windows stay partial.

[NSE CMTR/73927](https://nsearchives.nseindia.in/content/circulars/CMTR73927.zip)
sections 1.1 and 1.8 describe opening price discovery in the 09:00–09:15
pre-open and normal-market trades at the closing price after the close.
[CMTR/77355](https://nsearchives.nseindia.in/content/circulars/CMTR77355.zip)
places post-close trading at 15:50–16:00 from December 7. The pilot stops
before 15:40. Agreement on opening price does not establish opening volume.

The turnover test bounds observed value by summing each minute's low and
high times its volume. It checks whether assigning the entire residual to
the official open or close separately could fit the daily traded value.
An endpoint that fits is only a possibility. Other allocations can also fit.
Excess shares or impossibility even across the full NSE price range block
review. These checks assume comparable price units and volume definitions.

Sensitivity counts use 75 regular five-minute bars, with 72 windows per day.
For each window independently, could allocating up to the positive residual
to the current bar or prior three bars change whether current volume exceeds
their mean? This is a stress test at ratio 1, without a strategy threshold.
The same residual cannot be allocated repeatedly in a single session.
If the gap is entirely outside regular trading, regular ratios do not change.
No bars, VWAP, signals or fills are modified. Overall alignment may still
return exit 2 with a completed daily review. Raw basis remains unverified.

## M2.4.24 session volume evidence

The volume review now includes `daily_comparison.volume_review.session_review`.
An offline run with just the existing volume reference ranks the three largest
positive residuals by shares (ties by symbol then day). It checks the two
RELIANCE totals in the [Upstox developer example](https://community.upstox.com/t/19649/2)
once available at the review cutoff. Agreement corroborates the arithmetic only.
A different provider revision may give different totals.

If reviewed quantities become available, use a separate private directory
outside the checkout and a previously recorded SHA-256 of the exact JSON bytes.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --volume-reference $volumePath --session-evidence $file --session-sha256 $pin
```

The JSON object requires `scope` = `NSE-CM-EQ-F1`, `unit` = `SHARES`, UTC
`as_of`, `volume_sha256` for the pinned M2.4.23 bundle, `sources` and `records`.
Each permitted PUBLIC_REFERENCE SourceRecord requires source_id, source_sha256,
source_url (HTTPS), retrieved_at, kind, rights_status and terms_reference.
Store each original beside the JSON under its lowercase digest. A reviewer
must verify the source, rights, phase definitions and transcription manually.
Use one record per covered symbol and ISO day with symbol, isin, day, source_id
and nonnegative integer pre_open, continuous, closing_auction and post_close.
Require disjoint quantities for the same EQ series summing to the NSE daily
total. Omit unknown days. Never fill unknown quantities with zero.

The test models regular volume as continuous alone or continuous plus pre-open,
and later volume as the closing auction. A conflict blocks this model. Incomplete
later coverage stays PARTIAL when compatible. ZERO_PRE_OPEN means both regular
models coincide. Even an exact fit stays REVIEW with attribution unverified.
Missing evidence is counted separately. No candle is changed and the full
alignment output still contains private quantities.

## M2.4.25 historical pilot readiness

Use the existing alignment command with `--readiness` for an aggregate-only
report. Supply the diagnostic report filename and optionally the existing
local evidence arguments. The second example requires exactly one retained
native five-minute archive and a pinned volume reference.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --readiness
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --readiness --native auto --volume-reference $volumePath
```

Replace `auto` with an explicit native pin for multiple archives. The same
history pin, snapshot pin and review cutoff apply across comparisons. No
download, token, data publication or order action occurs. Omitting an optional
input leaves that comparison unchecked. Invalid selected evidence stops the
command with exit 2 and no JSON. A valid readiness report also returns exit 2
with JSON because historical acceptance remains BLOCKED. Check stdout before
parsing. Existing alignment output without this flag is unchanged.

| Evidence | Interpretation and remaining work |
|---|---|
| Coverage | Reconcile the prior capture, 25 regular grids and 1,875 local bars. Review flagged volume changes and keep later prints excluded. |
| Same provider | Compare optional native OHLCV and later volume separately. Resolve conflicts and incomplete windows. Obtain independent intraday data for corroboration. |
| Alignment | Verify dated instruments, sessions, interruptions, raw price basis and all 37,500 prices. Investigate off-tick values and prove availability at decision time. |
| Daily | Compare pinned daily totals. Review phase quantities, residuals and volume sensitivity. A numerical fit cannot establish auction attribution. |
| External review | Verify source authenticity, rights and retention, adjustments and corporate actions. Record independent acceptance separately. |

The report lists outstanding checks under `blockers`. This retrospective tool
cannot clear external reviews or authorize backtesting, paper or live trading.
Only aggregate counts and review labels are returned alongside dates and scope.
Keep all original evidence and detailed alignment output private.

## M2.4.26 offline one-minute comparison

Optional readiness inputs compare a separately supplied series against the
same verified regular minutes used for aggregation. Keep both files outside
the checkout. Use an independently retained digest of the manifest bytes.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment $reportName --readiness --intraday $manifestPath --intraday-sha256 $manifestPin
```

The private UTF-8 JSON manifest uses schema version 1 and these fields.

| Field | Required content |
|---|---|
| history_sha256 | Exact retained one-minute archive pin |
| as_of | Aware timestamp at or after both receipts and no later than review |
| scope, interval | NSE-CM-EQ, ONE_MINUTE_START_IST |
| session, price_basis, volume_unit | CONTINUOUS_ONLY, RAW_INR, SHARES |
| source | One SourceRecord for the supplied series, retrieved after the final regular session, with PERMITTED rights |

The source declares source_id, source_sha256, kind, retrieved_at, rights_status
and terms_reference. SYNTHETIC requires generator_id, generator_version and seed.
PUBLIC_REFERENCE requires an HTTPS source_url. Known Upstox origins are rejected.
A URL and digest cannot prove independence. Verify redistribution and use rights,
original bytes, transformations, upstream provider, time convention, auction
treatment and adjustment policy separately before relying on a real comparison.

Beside the manifest, store the exact series bytes as
`<source_sha256>.ita-minutes`. Each file is limited to 3,000,000 bytes.
Example of the series format with one invented row for a partial comparison

```json
{"rows":[{"symbol":"TCS","isin":"INE467B01029","start":"2026-12-14T09:15:00+05:30","prices":["100","101","99","100"],"volume":400}]}
```

Use unique regular minute starts, exact symbol and ISIN, decimal strings in
open/high/low/close order and positive integer shares. Order is immaterial.
Duplicate keys, duplicate or out-of-grid rows, bad OHLC, wrong scope and
failed integrity checks stop the run without JSON. No rounding, timestamp
shifts, filling or after-close rows are allowed.

Read `intraday_reference` for candidate coverage, exact matches, missing
minutes, mismatched minutes and per-field counts. A minute can differ in
multiple fields. Missing minutes and disagreements raise separate blockers.
A complete match returns REVIEW for this comparison only. Synthetic and
unverified sources contribute zero to `independent_minutes_compared`.
Readiness remains BLOCKED with exit 2. Omitting both options leaves the
comparison NOT_CHECKED. The command never downloads reference data.

## M2.4.27 independent source assessment

The [source assessment](docs/intraday-sources.md) compares free and paid
routes, exchange trade records and the evidence required before acquisition.
No independent dataset has been approved or imported.

## M2.4.28 historical NSE equity tick rules

The offline security review now selects a rule by session date and checks
the expected tick in paise against the dated exchange file. See
[CMTR/62174](https://nsearchives.nseindia.com/content/circulars/CMTR62174.pdf)
and [CMTR/67133](https://nsearchives.nseindia.com/content/circulars/CMTR67133.pdf).

| First session | Initial reference close | Tick in paise for an ordinary existing EQ stock |
|---|---|---|
| 10 June 2024 | 31 May 2024 | 1 below ₹250, otherwise 5 |
| 15 April 2025 | 28 March 2025 | 1 below ₹250, then 5 through ₹1,000, 10 through ₹5,000, 50 through ₹10,000, 100 through ₹20,000 and 500 above |

Use the previous trading month's final close throughout the month. The April
change takes effect mid-month. Intraday price movements never select a new
band. The resolver checks the previous month and both transition close dates.
Callers must establish the trading calendar and the actual final trading day
for other months. This code does not cover new listings, ETFs or special
adjustments. The pilot command remains restricted to its pinned evidence.

Dates outside 10 June 2024 through 18 December 2026 fail closed. The upper
limit is the last pilot session cross-checked with dated exchange files.
Review intervening notices and update tests before extending it. This rule
window does not imply historical data coverage, availability before open,
verified raw candle prices or trading approval.

## M2.5.6A historical data acceptance standard

The [approved v1.1 standard](docs/historical-acceptance.md) maps all fixed-pilot
readiness codes to separate single-source engineering and independent
validation requirements. No data approval or change to the diagnostic is implied.

The owner accepted the policy on 30 December 2026. The proposal header in
the frozen file reflects its state at submission. Keep those bytes unchanged
for digest verification. The approval applies only to that exact policy.

## M2.5.6B offline pilot decision

[Decision procedure](trading/data/pilot_alignment/decision.py) provides a
Python API for the fixed December pilot. The existing readiness command
continues to return BLOCKED. Keep private records outside the checkout.

1. Before comparison, prepare a `Plan` with the pinned policy and roster,
   authorized inputs, history, definitions, exclusions, code revision, purpose
   and UTC cutoff. Retain a timestamped freeze receipt for `pin_of(plan)`.
   Choose A / ENGINEERING without an intraday candidate or B / RETROSPECTIVE
   with a named, authorized independent reviewer.
2. Reproduce `pilot_alignment.review(..., readiness=True)` using those inputs
   and cutoff. Hash the complete return value with `decision.digest(report)`.
   Group findings by cause, include each code once, and keep the affected
   keys and proof for each group. EXCLUDE requires isolation and prohibited
   uses. Preserve the exact numerator and denominator in publisher units
   for any rounded daily summary. HALF_UP and HALF_EVEN are supported.
   Other tie rules require separate review.
3. Assemble one `Evidence` index with the plan and report digests, original
   records, transformations, rights, details, ordered group and rounded row
   digests, and proof digests for each verified check. Identify the upstream
   bar construction independently of vendor names. Bind `pin_of(index)` in
   the `Record`. Use `pin_of(record)` for reviewer and owner receipts.
4. Call `decision.decide(record, report, now, verifier)`. Supply an aware UTC
   evaluation time. The trusted verifier must independently check current
   input and code pins, access, retention, revocation, supporting files,
   definitions, exclusions and the truth of every indexed claim. Its receipt
   method authenticates the policy owner, prior freeze, reviewer reproduction
   for B and owner confirmation using the indicated role, digest and time.
   Never use a record's own assertions as the verifier. This package supplies
   no production identity provider or signing keys. Missing verification,
   stale evidence or any exception leaves the result BLOCKED.

A can return SINGLE_SOURCE_REVIEWED with the dataset still BLOCKED. B can
return ACCEPTED_WITH_LIMITATIONS only for the specified comparisons. Retain
the exact signed record with its limitations alongside the assessment digest.
Neither outcome releases a dataset to M3, strategy evaluation or trading.
Exercise synthetic examples with
`uv run --locked pytest -q tests/test_pilot_decision.py tests/test_acceptance_standard.py`.

## M2.5.6C private evidence and approval verification

The [offline adapter](trading/data/pilot_alignment/approvals.py) verifies
Ed25519 receipts, rechecks private proof files and reproduces readiness
from the original local archive. No keys, identities or trusted assessments
are enrolled by default. The adapter never generates or stores private keys.

**Trust boundary.** A trusted operator supplies the current authenticated
Trust digest, evaluation time and actual clean build revision separately.
Never take these from the assessment submitter. The operator must verify
rights and retention for every input before processing, validate the owner
and reviewer keys, independence, upstream construction, evidence contents,
freeze timing and actual signing times outside the program. Record only
verified check names and proof digests in Trust. A matching file hash alone
cannot establish these facts. Refresh the pin on every revocation or change.
Offline verification cannot detect a withheld update to a still-valid snapshot.
Without a current authenticated pin, leave the decision blocked.

1. Use authorized private storage outside Git and synchronized directories.
   `approvals.retain(bytes)` stores content by SHA-256 under
   `%LOCALAPPDATA%/IndiaTradingAgent/private-approvals` with suffix
   `.ita-proof`. Files are local plaintext. Restrict OS access and follow
   applicable deletion deadlines. For every structured object use
   `canonical_json(model.model_dump(mode="json"))` including defaults.
2. Before the run, retain `inventory(report_name, **references)` as Plan.inputs.
   Supply explicit snapshot and applicable native and reference pins to
   the same API used by the alignment review. Automatic selection is disabled.
   Plan.history points to the existing private history capture. Retain the
   definitions, exclusions, evidence details, original source inventory,
   rights documents, transformation records, upstream evidence, check proofs,
   affected keys, group evidence, isolation proofs and rounded definitions
   under their respective digests. Retain the Evidence index and Record.
3. External signers sign the exact bytes of `Statement.message()`. Use raw
   Ed25519 public keys and signatures in lowercase hex. The owner signs
   policy, freeze and owner roles over the policy, plan and record digests
   respectively. For B a separate reviewer first signs the record under the
   reviewer role. The owner's final statement countersigns the digest of
   that complete Signed reviewer object. All other countersigns are null.
   Retain each Signed object and bind its digest to the role in Trust.
4. The authenticated Trust snapshot names one assessment digest, public
   identities and key validity intervals, verified check mapping, receipt
   digests, issuance and expiry times, and revoked digests or raw public keys.
   Retain it privately and authenticate its pin independently. Run
   `approvals.assess(record_pin, report_name, trust_pin=current_pin,
   revision=clean_commit, now=utc_now, **references)`. The result is limited
   to the scope described above. No private paths or signatures are returned.

Run `uv run --locked pytest -q tests/test_pilot_approvals.py` for examples
with disposable test keys and synthetic data only.

## M2.5.6D synthetic approval rehearsal

CI runs the rehearsal assertions as part of the full test suite. To also
print the aggregate JSON locally, use a checkout with locked development
dependencies already installed.

```shell
uv run --locked --offline pytest -q -s tests/test_approval_rehearsal.py
```

The rehearsal uses a fresh temporary store, fixed test dates, a synthetic
revision and disposable in-memory Ed25519 keys. It blocks network sockets
and subprocesses during the exercise. No credentials or private files are
required. The test signs the policy and frozen plan before running each
comparison. It then creates evidence, signs the assessment and verifies
it against a test trust snapshot. Only aggregate results are printed.

* Scope A must return SINGLE_SOURCE_REVIEWED. An expired trust snapshot,
  altered proof or revoked owner receipt must block. Restoring the proof
  must reproduce the original assessment before testing revocation.
* Scope B exercises separate reviewer and owner signatures on a negative
  test case. Reproducing all 9,375 synthetic matches must still yield zero
  independent minutes and BLOCKED. A separate control isolates the synthetic
  source label with otherwise complete simulated evidence.

Both scopes must keep dataset acceptance, M3 release and trading blocked.
A passing rehearsal validates the software path only. It grants no rights,
enrolls no identities and creates no reusable approval.

## M2.5.6E assessment checks and failure reasons

Use a fresh plan and evidence index. Prior plans lack mandatory fields.
The approved v1.1 file and readiness report format remain unchanged.
For Scope A, treat DAILY_COMPARISON_CONFLICT and SESSION_QUANTITY_CONFLICT
as contradictions affecting integrity. Correct and rerun. Missing optional
evidence can still be deferred. Isolated later windows retain their existing
exclusion rules. This conservative implementation does not grant new uses.

* At freeze, set Plan.code_digest to `decision.source_digest()`. The digest
  covers relative paths and SHA-256 hashes of Python sources under the
  installed trading package, using LF line endings. It is checked before
  archive replay and again at decision time. Retain the clean Git revision,
  dependency lock and runtime evidence separately. This does not authenticate
  the host, loaded bytecode or external dependencies.
* Before acquiring or retaining inputs, verify permissions externally.
  Keep one canonical `approvals.RightsRecord` with one InputRights row per
  distinct digest from `approvals.input_pins(inputs, history)`. Include
  provider, a retained terms document digest, entitlement, retrieval time,
  permitted processing, PRIVATE_LOCAL storage, retention end and deletion
  deadline. PRIVATE_ENGINEERING covers A only. PRIVATE_AND_INDEPENDENT is
  required for B. Both deadlines must still be in the future. Retrieval must
  be by the cutoff and retention must end by the deletion deadline.
  Use this same record digest for Evidence.rights and the verified
  DATA_RIGHTS_AND_RETENTION check. The verifier checks coverage and dates.
  The operator verifies the truth of the claims and performs timely deletion.
* Run `pilot_alignment.review(..., readiness=True, include_details=True)`
  to obtain the summary and detailed alignment report from the same pass.
  Retain canonical bytes for the latter under Evidence.details. The adapter
  checks both digests on reproduction. Keep details private.
* Verification is current as of the trusted evaluation time. On key rotation
  obtain a fresh policy receipt for the approved digest and freeze a fresh
  plan with the current key. Never backdate validity or rewrite old evidence.
* A BLOCKED decision returns the first failed stage in `reason`. Examples
  include REVISION, RIGHTS, REVOKED, RECEIPT_OWNER, DETAILS, NATIVE_FIVE
  and DISPOSITIONS. INTERNAL indicates an unexpected failure. No exception
  text, identifier, path or proof digest is included. Successful decisions
  have a null reason. A block says nothing about later stages. The synthetic
  B rehearsal first blocks at NATIVE_FIVE. Its separate control exercises
  synthetic source rejection.

This patch does not establish independent reviewer custody or unseen data
release. Real B validation remains pending. No real assessment, M3 release
or trading follows from the tests.

## M2.5.7 Scope A offline preflight

On the authorized Windows PC, use the existing pilot report filename in
place of the example. Leave the token removed. Use the existing locked
environment so uv does not need to install anything.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment.preflight pilot-00000000000000000000000000000000.json
```

This first pass checks file metadata only. It counts plausible local files
under the existing private store and never selects an archive automatically.
A proof count includes all proof types. It cannot establish rights coverage.
Expect BLOCKED (exit 2) with missing files and required pins listed in
`gaps`. Native five-minute data is optional for this inventory. Only share
the aggregate JSON. Keep filenames, digests, source files and proofs private.

For a byte check, first confirm current rights and provenance externally.
Supply independently checked digests through standard input with `--pinned`.
Use a private canonical JSON line with the following keys in sorted order.
Replace the placeholders with lowercase SHA-256 digests.

```json
{"history":"<archive>","inputs":"<Inputs proof>","rights":"<RightsRecord proof>","schema_version":1}
```

```powershell
Get-Content -Raw -LiteralPath $privatePinsFile | uv run --locked --offline python -m trading.data.pilot_alignment.preflight $reportName --pinned
```

Use the M2.5.6C proof store and M2.5.6E rights format. This preflight
covers the prior report, minute archive, explicit instrument snapshot and
optional native archive only. Additional references require separate
review and are rejected here. Exact rights coverage, current dates and
retained terms are checked before hashing the selected files. See M2.5.8 for documented open-ended
rights in Scope A. Never invent dates.

REVIEW (exit 0) confirms byte identity only. File contents still require
reproduction under a fresh frozen plan. `unchecked_prerequisites` lists
items this tool cannot certify, including current trust and signed receipts.
It writes no evidence, performs no comparison and grants no approval.
Historical acceptance, M3 and trading stay blocked.

## M2.5.8 Private Scope A evidence preparation

Use only the authorized local PC. These commands need no broker token.
Set the following variables in each new PowerShell session, using your
actual report filename. Use the environment from your locked installation.

```powershell
$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\IndiaTradingAgent\venv"
$work = "$env:LOCALAPPDATA\IndiaTradingAgent\private-preparation"
$reportName = 'pilot-00000000000000000000000000000000.json'
uv run --locked --offline python -m trading.data.pilot_alignment.prepare draft $reportName
```

1. **DRAFT** reads metadata only. Open `$work\scope-a-selection.json`
   privately. Check provenance against retained records. In `select`, enter
   the independently checked history and snapshot digests and the native
   digest or explicit `"OMIT"`. Leave candidates unchanged. Filename hashes
   are unverified candidates. Check applicable rights before reading files.
2. **SELECTED** hashes the baseline report and creates
   `$work\scope-a-rights.json` with one row per selected input. Run
   `uv run --locked --offline python -m trading.data.pilot_alignment.prepare select $reportName`.
   Complete each row locally using the M2.5.6E requirements. Use ISO 8601
   timestamps with offsets, PRIVATE_LOCAL storage and the documented
   processing permission. Retain the applicable original terms privately
   with M2.5.6C's `approvals.retain` and enter its digest in `terms_digest`.
   Keep credentials out of all forms and proofs.
3. **PREPARED** requires current rights coverage, retained terms and matching
   file hashes. Run
   `uv run --locked --offline python -m trading.data.pilot_alignment.prepare prepare $reportName`.
   It stores canonical unsigned Inputs and RightsRecord proofs and creates
   `$work\scope-a-pins.json`. Check pins independently before using that
   file with M2.5.7. No comparison, trust enrollment or approval occurs.

**Documented open-ended retention** is supported for Scope A private
engineering only. Keep the existing two deadlines for dated rights. Only
when the retained terms explicitly permit open-ended retention, remove
both deadline fields and add `"retention": "DOCUMENTED_OPEN_ENDED"`,
`retention_clause` identifying the exact permission and `deletion_conditions`
describing revocation and deletion obligations. Set `permitted_processing`
to `PRIVATE_ENGINEERING`. Unknown or silent terms remain unresolved.
The operator must verify the meaning, continued validity and compliance
before each use. Software checks structure and hashes only.

Only share the console JSON. Worksheets and pins are private plaintext.
Outputs are exclusive. If OUTPUT_EXISTS appears, review existing files and
move prior worksheets and pins together to authorized private storage
before starting another draft, subject to retention and deletion rules.
Exit 0 indicates completion of the requested stage only. Historical data
acceptance, M3 and trading remain blocked.

## M2.5.9 Assisted Scope A selection

Use this instead of editing the M2.5.8 draft and running `select`. Start
with an unchanged draft and no existing rights worksheet or pin output.
In a private, interactive PowerShell window use the variables above.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment.prepare assist $reportName
```

* The terminal shows private filename digests. Keep them local. Compare
  them with the capture records and enter the number for each intended
  file. History and instrument snapshot are required. For native five-minute
  data enter its number or explicitly type `OMIT`. There are no defaults.
* Check that you have permission to process the baseline. Type `SELECT`
  at the final prompt to hash it and create `scope-a-rights.json`.
  Enter cancels. An invalid choice or a changed inventory blocks selection.
  Review any discrepancies before creating a new draft.
* SELECTED with RIGHTS_REQUIRED leaves the original draft unchanged.
  Fill only the rights fields under `rows` using M2.5.8. Preserve the input
  digests, `selected` and `draft` fields. The same `prepare` command handles
  both worksheet formats. The draft digest binds the worksheet to its
  original candidate list and form. It provides no signature.
* The menu uses terminal stderr. Only share the final JSON on stdout.
  Selection checks names and file metadata, including changes during the
  prompts. Archive bytes are checked later during rights-gated preparation.
  No selection establishes provenance, grants rights or approves a dataset.

## M2.5.10 Assisted Scope A rights worksheet

Start from the untouched M2.5.9 SELECTED worksheet. Keep the original
selection, baseline and rights worksheet in place. Review the public
[Upstox API Usage Policy](https://upstox.com/developer/api-documentation/api-usage-policy/)
and current account terms. The policy reviewed on 1 January 2027 permits
private local storage, long-term raw and normalized retention without a
time limit, and private research. It prohibits third-party access and
redistribution. [Reply 19658](https://community.upstox.com/t/19658/2)
and [reply 18014](https://community.upstox.com/t/18014/3) corroborate private
retention. The public policy does not establish this account's entitlement
at capture, deletion triggers or the applicability of the terms at an earlier
date. The [instrument listing](https://upstox.com/developer/api-documentation/instruments/)
identifies a separate download. Review its permissions and the derived
diagnostic separately. No permissions are inferred for independent sources.

Use the PowerShell variables in M2.5.8. Only the public HTML download
needs internet. It sends no archive, report name, credential or token.

```powershell
$policy = Join-Path $work 'scope-a-policy.html'
if (-not (Test-Path -LiteralPath $policy)) {
    Invoke-WebRequest -UseBasicParsing -Uri 'https://upstox.com/developer/api-documentation/api-usage-policy/' -OutFile $policy -ErrorAction Stop
}
uv run --locked --offline python -m trading.data.pilot_alignment.prepare rights $reportName
```

The command checks the exact reviewed article bytes and retains them as a
local proof. A markup or policy change can cause POLICY_MISSING_OR_CHANGED.
Review the source again before updating the pin. Do not bypass the check.
The draft rechecks the baseline hash and reads no market archive contents.

* RIGHTS_DRAFT creates a separate `scope-a-assisted-rights.json` without
  overwriting any worksheet. Candle rows suggest Upstox, private engineering,
  local storage, the retained article digest and the open-ended clause.
  Confirm applicability before use. If dated or stricter terms apply, use
  the manual M2.5.8 path instead. No permission is signed or granted.
* Fill only missing fields in `rows` using verified records. For each input
  establish entitlement, actual retrieval timestamp and deletion obligations.
  Use the M2.5.8 format for baseline and snapshot. Leave unresolved entries
  blank. Never use file modification times, invented deadlines or credentials.
* Run `uv run --locked --offline python -m trading.data.pilot_alignment.prepare check-rights $reportName`
  for a redacted per-input gap report. REVIEW covers structure, dates, proof
  availability and selection binding. The operator verifies actual rights.
* Only after confirming current rights externally, run
  `uv run --locked --offline python -m trading.data.pilot_alignment.prepare prepare-assisted $reportName`.
  This repeats the checks and uses the existing archive hash and proof
  preparation path. PREPARED remains unsigned. Historical acceptance, M3
  and trading remain blocked. Only share the final aggregate JSON.

## M2.5.11 Local provenance and remaining rights

Use the existing M2.5.10 assisted draft, policy and variables. Run only
on the authorized private PC. This stage reads and hashes the full
selected archive files and parses their JSON containers for provenance.
It does not decode the original market payloads, compare candles, request
new data, sign evidence or decide whether the operator has permission.

```powershell
uv run --locked --offline python -m trading.data.pilot_alignment.prepare provenance $reportName
```

* Type `INSPECT` only when authorized for this local inspection. Enter
  cancels. For a snapshot obtained directly through `pilot_review fetch`,
  type `FETCH` to use its local observation just after download as the
  recorded receipt. For imports or uncertainty type `OBSERVED`. This
  leaves retrieval for separate evidence. No filesystem times are used.
* The local diagnostic uses its source batch receipt. History and optional
  native use their own batch receipts. The tool checks report structure,
  host, roster, endpoints, declared response hashes against the baseline,
  interval, chronology and the native archive's history link. It checks the
  snapshot's expected source and roster. These records cannot prove source
  authenticity, exchange publication times or legal entitlement.
* PROVENANCE_DRAFT writes a separate `scope-a-provenance.json` without
  modifying earlier forms. Only share the aggregate JSON. The summary
  separates missing receipt evidence from rights gaps. The private path
  check cannot establish OS access controls, backup practices or permission
  to store the data.
* The [Upstox instrument documentation](https://upstox.com/developer/api-documentation/instruments/)
  reviewed on 1 January 2027 describes downloads and daily refresh.
  It gives no specific retention or deletion rule for this snapshot.
  No candle permissions are copied to it or to the local diagnostic.
  Establish the terms for each use separately.
* Fill unresolved fields under `rows` in the new file using M2.5.8 formats.
  Keep populated values and earlier worksheets unchanged. Use
  `uv run --locked --offline python -m trading.data.pilot_alignment.prepare check-provenance $reportName`
  to recheck the source records, derived fields, dates and remaining gaps.
  REVIEW still requires external confirmation of actual rights.
  Only after that confirmation use
  `uv run --locked --offline python -m trading.data.pilot_alignment.prepare prepare-provenance $reportName`.
  Both commands require authorized local inspection again. PREPARED
  remains unsigned. Historical acceptance, M3 and trading stay blocked.

## M2.5.12 Scope A rights review

The [evidence and decision table](docs/scope-a-rights.md) maps the 14
remaining worksheet requirements to public sources, local account checks
and questions for Upstox. Private storage of API candles is documented.
Post-access rights and deletion conditions remain unresolved. Preserve
the existing worksheets and leave unsupported fields blank. This review
changes no approval rules or runtime behavior.

## M2.5.13 data feasibility review

The [M2 completion review](docs/m2-completion.md) maps current checks to
the remaining source, coverage and watchlist decisions. M2 remains open.

## M2.5.14 offline Scope B rehearsal

Run `uv run --locked --offline pytest -q tests/test_approval_rehearsal.py`
with the locked dependencies installed. The [rehearsal results and
limits](docs/m2-completion.md#scope-b-rehearsal-results) describe how
the signed workflow handles missing native data, matching synthetic
archives, one changed bar and one missing reference minute.

## M2.5.15 synthetic feed capacity benchmark

Run `uv run --locked --offline python -m tools.scan_capacity` from the
repository root after installing locked dependencies. Allow several minutes.
The command publishes fictional data in temporary directories and writes a
single JSON report to stdout. It makes no broker requests.

- Each stage uses the SYN-6 lifecycle fixture with 50, 500 or 2,048 visible
  names, four short sessions of eight minutes each and a three-minute SMA.
  The prior screen ranks all but four names. A **simulated** limit of 25
  reserves the first two slots for one held and one pending name, leaving
  23 for entry evaluation. A one-slot probe must fail closed.
- The fourth completed bar in session two arrives after two seconds except
  for the held name and the highest-ranked candidate, which arrive after
  twelve. Inspect the same window at +2, +11 and +12 seconds. The held
  subscription stays reserved even when behind. Bar age measures seconds
  since the latest visible bar ended. A delayed last bar is an input gap.
  The scanner's separate stale-snapshot counter measures timestamp mismatch.
- Each bounded scan is compared with a full-capacity scan at +12 seconds.
  The reference is retrospective and never informs selection. Counts are
  per instrument, regardless of direction. Reconcile reference candidates
  into ready, omitted by capacity and watched but delayed. Count a delayed
  unwatched name only under capacity. These are feature-ready names, with
  no strategy signals, orders or profit estimates.
- `bounded_scan_ms` records 34 cycles of the three checkpoints in order.
  `latency_ms` gives nearest-rank p50, p95 and p99 across all 102 calls,
  including the first. Only the scanner call is timed. Fixture publication,
  freshness auditing and reconciliation are outside the timer. Repeated
  reports at each checkpoint must agree. The full reference has a single
  separate timing. CI uses small runs and checks behavior without imposing
  a host-dependent timing threshold.

### Measuring a future authorized feed

Record the dated eligible roster, machine and software versions, provider
limits and permitted scope before measuring. Repeat at 50, 500 and actual
eligible size where authorized. Separate source-to-receipt delay, local scan,
policy and downstream timings. Measure sustained concurrent subscriptions,
reserved protection capacity, gaps, retries, throttling, reconnect warm-up,
volume resets, rotation and missed coverage against a permitted reference.
Keep unresolved results explicit if full coverage cannot be measured.

The offline cap and roster sizes are workload choices. They establish no
broker limit, market coverage, policy latency guarantee or historical
acceptance. The benchmark changes no scanner behavior or trading authority.

## M2.5.16 scanner profiling and indexed replay

Profiling the 2,048-name full scan located repeated whole-feed walks in
snapshot gap detection, candle selection and instrument lookup. After
manifest verification, each `FrozenFeed` builds read-only per-instrument
tuples referencing the original records. The index retains all revisions,
including invalidations and future publications. Each decision still
applies visibility, latest revision, quality and effective-date checks.
Only snapshots with missing minutes inspect raw records for gap reasons.
No feature or eligibility decision is cached between cutoffs.

Index construction adds one pass and extra references at load time.
The M2.5.15 timer excludes loading. The prior-session screen still spans
the universe. Disk-backed DuckDB queries remain a separate comparison
path. Use `python -m tools.scan_capacity` in the locked environment to
repeat the workload. For profiling, use `python -m cProfile -s tottime
-m tools.scan_capacity` separately from timing runs.

Regression tests compare serialized scanner reports with DuckDB around
late publication, revision, invalidation and rewind. The scale test also
checks how many rows reach the per-name selector, avoiding timing
thresholds on shared CI machines.

## M2.5.17 prior-session reuse and tail latency

The replay driver and capacity benchmark each own a single-entry
`PriorSessionCache`. With a verified `FrozenFeed`, repeated scans reuse
the prior rows visible at the current session open, their logical candle
identities and their volume, turnover and range metrics. A different feed
object or session replaces the entry. Restarts rebuild it. Disk-backed
scans and calls without a cache always recompute the history.

The cache retains one feed and adds storage proportional to the prior
session. It never stores the selected watchlist or a completed report.
Each decision rechecks instrument state and eligibility, applies the
current configuration and reservations, ranks the screen and reads
current snapshots. A correction first published after the open cannot
change that session's opening screen.

Run `uv run --locked --offline python -m tools.scan_capacity`. The
102-call distribution still includes the first scan. `first_scan_ms`
isolates its initialization cost and `warm_latency_ms` covers the
remaining 101 calls. The separate full reference runs without the cache.
Use repeated runs to interpret tail timings. With 102 observations the
nearest-rank p99 is the second slowest call.

## M2.5.18 scanner memory and garbage collection

The scanner now encodes the final sequence of screen rows one at a time
into the existing logical identity. The header, ordering, escaping and
canonical numeric and timestamp encodings are unchanged. This removes
the second whole-universe representation previously built for hashing.
The scanner still holds the actual report and prior-session cache.
The implementation leaves Python's garbage collector settings alone.

Run `uv run --locked --offline python -m tools.scan_memory` in a fresh
process to measure the 500-name, 25-slot fixture. After one warm-up, each
checkpoint at +2, +11 and +12 seconds starts a new allocation trace. The
report shows current and peak traced Python bytes and collection counts
by generation during the scan and its coverage checks. Feed loading and
the warmed cache predate tracing. These numbers exclude pre-existing
allocations and do not measure total process memory. Use the separate
`tools.scan_capacity` command for timing without tracing overhead.

Regression tests compare streamed identities against the complete
canonical payload, including empty sequences, escaped text, Unicode,
typed values, malformed rows and a real scanner report. Memory and
latency measurements are diagnostic and depend on the host.

## M2.5.19 synthetic research feed interruption

Use `paired(feed, commit).with_interruption(FeedInterruption(...))` with
`FeedInterruption` from `trading.simulation.feed_recovery`. The optional
plan binds a single disconnect, optional reconnect and optional explicit
resume request to the replay identity. Use UTC timestamps within one
continuous session and the default decision clock.

At `disconnected_at` the replay vetoes queued activations, including ones
due at that instant. The monitor requests cancellation of working entries.
The simulated venue still has its own market observations. Settlement,
protection and scheduled exits continue under normal venue constraints.
A cancellation request cannot undo a fill.

At `reconnected_at` entries remain disabled. At `resume_at`, a decision
tick, the replay reconciles orders and positions and requires a flat book,
no reservations or other blocks, and an open entry window. The paired
RSI(2) fixture requires three full minutes starting at or after reconnect.
Every symbol must have a ready snapshot with no gaps since the open.
Backfill is eligible only if available by that tick. A denied request
cannot retry automatically. The report records `feed_events` and an
unresolved hold leaves the session `INCOMPLETE_CRITICAL` even when flat.

Run `uv run --locked --offline pytest -q tests/test_feed_recovery.py`.
This models a research disconnect with retained synthetic history. Broker
outages, live transport behavior and historical data acceptance remain
outside this rehearsal.

## M2.5.20 partial feed loss during scanner rotation

Run `uv run --locked --offline python -m trading.simulation.scan_rotation`
to compare two synthetic 16-symbol feeds at eight cutoffs. Both use a
five-slot watchlist with one held position and one pending order. A
second pending order temporarily takes the last research slot. The
rehearsal scripts these reservations and uses the existing scanner.

The delayed feed withholds minute four for both original monitors and
two research names. The report separates monitor gaps, research gaps
and capacity omissions. A reserved slot still requires a separate
freshness check. One healthy candidate stays eligible throughout.
When the displaced name returns, three newer bars can restore its
three-minute SMA while RSI(2) still requires the missing observation.
The final check compares the instant before backfill with its exact
publication time. Recovered feature values must match the uninterrupted
control while delayed inputs retain their original publication history.

These are scanner candidates only. No orders are submitted. This
exercise leaves ranking, capacity policy and the session-wide recovery
hold unchanged. It does not measure a provider's subscription behavior.

## M2.5.21 synthetic cumulative volume recovery

Run `uv run --locked --offline python -m trading.simulation.volume_recovery`.
The rehearsal converts 64 fictional minute volumes across two symbols
and two sessions into cumulative counters. It checks reconstruction
against the original candles. Each stream has an explicit opening
baseline, exact minute boundaries, receipt timestamps and a counter
epoch that increases on a declared reset. Reconnect alone preserves
the epoch. These assumptions apply only to the synthetic fixture.

Only readings received by the cutoff count. Identical retransmissions
count once. A missing or conflicting boundary leaves both adjacent
increments unknown. A missing opening baseline leaves the first minute
unknown. Equal totals at successive boundaries imply zero shares.
A new epoch establishes a baseline without assigning volume across
the reset. An unexpected decrease or epoch rollback blocks further
increments until a higher epoch begins. The report withholds the total
if any boundary remains unresolved. Issue indices start at zero for
the opening baseline. Each volume array starts with the first minute.

Backfill can repair the affected minutes only as of receipt. This
offline check neither infers broker counter semantics nor writes candles
into the historical pilot or trading engine.

## M2.5.22 volume recovery and scanner eligibility

Run `uv run --locked --offline python -m trading.simulation.volume_scan`.
The rehearsal uses M2.5.21 cumulative counters and synthetic prices to
rebuild ALPHA candles in a temporary dataset. It compares seven scans
against an uninterrupted feed. BETA stays unchanged. Both the session
VWAP proxy and the current volume divided by the prior three minutes'
mean are required for this two-symbol screen.

Delaying the fifth boundary hides minute five and minute six. The ratio
recovers at minute ten plus two seconds, when minutes seven through ten
are available. The VWAP proxy still needs the full session. ALPHA only
regains eligibility at minute ten plus twelve seconds, when backfill
publishes both missing candles. Earlier scans cannot use that backfill.

Tests also cover a permanent gap, a declared reset, duplicate receipts,
late conflicts and real zero increments in the fixture. Conflicts mark
previously usable candles incomplete as of receipt. A zero numerator
with a positive baseline gives a valid zero ratio. An all-zero baseline
blocks the ratio. The exercise changes no live adapter, trading rule or
historical acceptance decision.

## M2.5.23 volume changes between signal and activation

Run `uv run --locked --offline python -m trading.simulation.volume_activation $(git rev-parse HEAD)`
from the checkout. The command uses the supplied commit as a label and
temporary synthetic datasets. The rehearsal adds the M2.5.22 required
volume ratio and session VWAP proxy to the paired RSI and ATR screen.
It leaves the default strategy and order policy unchanged.

Both symbols queue at four minutes plus two seconds. The simulator
checks authorization one second later. The control and identical repeat
authorize both entries. A conflicting ALPHA counter received one
microsecond before or exactly at activation blocks only ALPHA. All five
cases must retain the same original decision keys. Additional tests
cover restart with queued decisions, a conflict at signal creation and
a complete volume correction that changes evidence without a gap.

**Open risk after authorization.** A conflict one microsecond later
cannot change the previous verdict. In this fixture the working entry
also fills. The replay does not cancel an existing entry solely because
of a subsequent counter conflict. This observation documents current
behavior and leaves the cancellation policy open for review. A flat
session at completion does not establish that the fill was desirable.

## M2.5.5 historical quality reports

Run `uv run --locked pytest -q tests/test_quality_report.py tests/test_ingestion.py`.

### RC-3.11 independent roster checks (AUD-14)

Save the full planned instrument days **before ingestion** as a UTF-8 JSON
array of ingestion requests. Keep the original plan separate from the
archive. Reconstructing it from the manifest would hide omissions.

```python
import json
from pathlib import Path

Path("expected.json").write_text(
    json.dumps([request.model_dump(mode="json") for request in requests]), encoding="utf-8"
)
```

Use the store directory and pinned snapshot version for ROOT and VERSION.

```sh
uv run --locked python -m trading.data.quality_report ROOT VERSION --expected expected.json
uv run --locked python -m trading.data.quality_report ROOT VERSION --expected expected.json --json
```

| Exit | Result |
| --- | --- |
| 0 | CLEAN with every expected instrument day present |
| 1 | REVIEW or COVERAGE_UNVERIFIED |
| 2 | BLOCKED, invalid inputs, conflicting requests or archive verification failure |

Without `--expected`, the CLI verifies the stored partitions and reports
COVERAGE_UNVERIFIED. Errors still take precedence and produce BLOCKED.
JSON exposes roster coverage in `summary.coverage` and marks each session
with `in_snapshot`. COMPLETE refers to roster membership only. A missing
partition counts as INCOMPLETE even with documented minute gaps.
An invalid roster stops the command without emitting a partial report.

The Python API accepts the original request tuple directly.

```python
from trading.data.quality_report import candidate_report, snapshot_report

# Before ingestion, group raw audit inputs by (trade_date, instrument_id).
candidate = candidate_report(requests, rows_by_key, as_of=cutoff)
print(candidate.markdown())

# After ingestion, use the original plan to detect entirely missing sessions.
checked = snapshot_report(root, version, expected=requests)
print(checked.json_bytes().decode())
```

Each expected instrument day contributes its closed continuous minutes.
Missing days count in full. Duplicate observations never fill gaps. The
status with an independent plan is BLOCKED for any error, REVIEW for
warnings alone and CLEAN otherwise. For independently supplied aggregate bars, pass e.g.
`compare=(5,)` to the candidate report. A mismatch blocks the report even
with all underlying minutes valid. Error counts describe findings, so
several can apply to one minute. JSON preserves UTC timestamps, affected
fields, request hashes, editions and source identity.

Unexpected requests, conflicting editions and damaged stores raise an
exception. A clean result cannot establish that the requested roster was
complete or that historical prices were available before retrieval.

## M2.5.4 incremental history ingestion

Run `uv run --locked pytest -q tests/test_ingestion.py` for scripted examples,
including a 375-minute session and recovery after an interrupted write.

Use `trading.data.ingestion.Request(source=..., instrument=..., session=...)`
for each closed synthetic instrument day. Pass the **entire desired set** to
`ingest(root, requests, client, as_of=cutoff, now_ms=tick)` with a dedicated
directory under `data/`. The offline MockClient needs one scripted history
reply per missing day, sorted by date then stable instrument ID. Every read
uses the same simulated tick for that call. On deferral, advance the clock
and resubmit the plan with the same client and budget. Never reset a stopped
client to force a retry. The caller owns restart quarantine and quota state.

### RC-3.9 archive quality (AUD-07)

CLEAN and REVIEW sessions become immutable Parquet checkpoints after exact
read-back. Unexplained missing minutes, other audit errors and failed
requests stop publication. No instrument day is silently dropped. A retry
verifies existing checkpoints and fetches only missing ones. A changed
source or reference creates a separate checkpoint. Use the correction procedure
below to revise an existing edition. An unchanged
request deliberately reuses its first verified response.

For a documented missing minute, include a `GapEvidence` in the request's
`gaps` tuple. Supply the minute start, a reason (`NO_TRADE`, `CLOSURE` or
`SUSPENSION`), the supporting record's SHA-256 and its `known_at` time.
Use confirmation available from the minute close through the archive cutoff.
The caller retains and verifies the supporting record. The synthetic archive
checks the digest format, timing and slot match. An explained gap counts
toward expected minutes, contributes no fabricated bar and requires REVIEW.

Keep the returned SHA-256 version to pin the complete manifest, including
its cutoff. Use `query(root, version, as_of=when)` to verify all parts and
filter the verified Arrow tables in DuckDB by retrieval time. This cannot
establish earlier market availability. Older versions remain readable.

Use `recorded_parts(root, version)` to inspect each checkpoint's original
`quality`, including audit version, status, expected minutes and warnings.
Parts predating RC-3.9 return `quality=None`. The quality CLI and `snapshot_report`
apply current rules without changing those records. Archive inspection
through `query` does not run current quality rules.

For future backtest input use
`query_for_backtest(root, version, expected=requests, as_of=when)`.
It requires an exact independently supplied roster, a visible snapshot and
both recorded and current CLEAN assessments. REVIEW and legacy parts remain
available for inspection only. This gate does not establish market publication
time or authorize real data ingestion.

Use a trusted local filesystem and one writer. Directory renames isolate
interrupted writes. Power-loss durability, malicious replacement, remote
downloads and large-scale streaming queries are outside this rehearsal.
Queries materialize the selected snapshot in memory.

### RC-3.10 correction history (AUD-08)

For synthetic requests, declare `price_basis="RAW"` (the default) or
`"ADJUSTED"`. The caller supplies this label. The archive does no price
conversion and rejects mixed bases for one instrument. Each returned minute
carries the source ID and digest, the instrument reference digest as its
mapping version, the original response SHA-256, receipt time, basis, edition,
publication time and predecessor snapshot ID.

For a correction, pass the previous version as `supersedes`, keep the full
roster and increment each changed request's edition by one. The source and
basis must stay the same. Changed responses must arrive strictly later than
their predecessors. Publication defaults to the archive cutoff and must
follow the previous publication. Use the actual simulated publication time
when it differs from the cutoff. Keep that time fixed on retries.

```python
from trading.data.ingestion import ingest, query_known_at

revised = request.model_copy(update={"edition": request.edition + 1})
latest = ingest(
    root,
    (revised,),
    client,
    now_ms=tick,
    as_of=cutoff,
    published_at=publication,
    supersedes=previous_version,
)
rows = query_known_at(root, latest, as_of=decision_time)
```

`query_known_at` follows only the pinned chain and returns the last published
snapshot at the requested instant, or no rows before the first publication.
Keep all predecessor directories. Publication here means availability in
the local archive. It cannot establish earlier exchange availability.
`query` inspects a specific version by receipt time and withholds corrected
snapshots until publication. The backtest gate always requires the selected
snapshot to have been published. Pre-RC-3.10 archives remain inspectable
with unknown basis and publication time. Use a fresh root to reingest them
with recorded provenance before point-in-time or backtest use.

## M2.5.3 historical membership and survivorship checks

Run `uv run --locked pytest -q tests/test_universe.py`. The reference-only
audit takes one synthetic continuous-session decision time. It never requires
a price row or a current instrument list.

```python
from trading.data.synthetic import generate_lifecycle
from trading.data.universe import audit_selection, compare_rosters, reconstruct
from trading.domain import Direction

data = generate_lifecycle()
first, last = data.sessions[0], data.sessions[-1]
early = reconstruct(data, first.session_id, first.open_at)
late = reconstruct(data, last.session_id, last.open_at)
diff = compare_rosters(early, late)
assert diff.reused == (("SYNBETA", "syn:BETA", "syn:GAMMA"),)
test = audit_selection(early, Direction.LONG, late.eligible(Direction.LONG))
assert test.missing == ("syn:BETA",) and test.unexpected == ("syn:GAMMA",)
```

- Supply dated instruments, permissions and any TradingChange notices from a
  trusted complete fixture. A first effective reference can predate the sample.
  It represents the earliest supplied listing evidence, not a verified IPO date.
  Both availability and effectiveness must hold at each decision. For a given
  effective boundary the latest known publication wins. Newer expired facts
  cannot revive older permissions.
- Membership retains suspended stocks. Delisted instruments remain in the
  historical record. Only the lifecycle fixture defines INACTIVE as delisted.
  Other inactive or expired references are unresolved. Supply explicit notices
  for suspensions, resumptions and terminal delistings.
- Check the opening and current states before allowing research in each
  direction. Respect the existing EQ, split-boundary and short-screen rules.
  A stock suspended at open must wait for a subsequent eligible open.
- audit_selection checks the full directional research set before ranking,
  watchlist capacity and price-quality filters. Missing evidence and unknown
  permissions prevent a clean match. compare_rosters is retrospective only.
  Never feed its later roster into an earlier decision.
- This standalone audit does not change the scanner or authorize trading.
  A company absent from all supplied references cannot be recovered. Verify
  coverage against independent dated records before real-data research.

## M2.5.2 corporate actions

Run `uv run --locked pytest -q tests/test_corporate_actions.py`. This example
uses the existing four-session synthetic lifecycle and its dated references.

```python
from trading.data.corporate_actions import Action, Rename, Shares, adjust_session
from trading.data.synthetic import generate_lifecycle

data = generate_lifecycle()
initial, _, renamed, split, *_ = data.instruments
day = data.sessions[0]
raw = tuple(
    c
    for c in data.candles
    if c.instrument_id == initial.instrument_id and c.context.session_id == day.session_id
)
events = tuple(
    Action(
        event_id=terms.kind,
        instrument_id=ref.instrument_id,
        effective_at=ref.effective_from,
        available_at=ref.available_at,
        provenance=ref.provenance,
        terms=terms,
    )
    for ref, terms in (
        (renamed, Rename(kind="rename", old=initial.symbol, new=renamed.symbol)),
        (split, Shares(kind="split", new=split.split_factor, old=1)),
    )
)
view = adjust_session(
    raw,
    source=data.source,
    instrument=initial,
    sessions=data.sessions,
    session_id=day.session_id,
    actions=events,
    as_of=split.effective_from,
)
assert view.bars[0].raw.close == 200 and view.bars[0].prices[-1] == 100
assert view.symbol_as_of == "SYNGROW"
```

- Supply the complete synthetic calendar, dated instrument for the raw session,
  and all candle and action revisions for that stable ID. Caller-supplied event
  completeness and official reference-close values are not independently proven.
  The archive cutoff uses recording time. Actions require both availability
  and an effective session open by the cutoff. Only earlier sessions adjust.
  A corrected effective date or cancellation supersedes the old version.
- Split and reverse ratios count total new shares per old share. Bonus ratios
  count additional shares per old share. Multiply volume by the resulting
  share factor and divide prices by it. A cash dividend multiplies prices by
  (prior close − cash per share) / prior close without changing volume.
  This research convention does not model cash payments, taxes or fills.
- Factors, adjusted OHLC and share volumes remain exact fractions. Keep
  the original candles for storage, execution and the M1 scanner. The action
  list is authoritative. Never apply the instrument split marker a second time.
  The view retains audit warnings. A blocked session, conflicting revisions,
  missing dividend reference time or simultaneous economic actions raise.
  A rename can coexist with one economic action. No symbol-only joins.

## M2.5.1 historical quality audit

Run `uv run --locked pytest -q tests/test_history_quality.py`. The audit uses
one synthetic instrument and session per call. For example, inspect an
eight-minute session with one gap and a later correction.

```python
from datetime import timedelta
from trading.data.history_quality import audit_history
from trading.data.synthetic import generate_synthetic

data = generate_synthetic()
day, instrument = data.sessions[0], data.instruments[0]
rows = tuple(
    c
    for c in data.candles
    if c.context.session_id == day.session_id and c.instrument_id == instrument.instrument_id
)
report = audit_history(
    rows,
    source=data.source,
    instrument=instrument,
    session=day,
    as_of=day.close_at + timedelta(minutes=1),
)
print(report.status, report.valid_minutes, report.expected_minutes, report.errors)
```

- Supply the complete revision history from one trusted fixture. MockClient
  history rows are accepted directly as revision zero. Pass M1 candles directly
  to preserve completeness, provenance and quality flags. Late arrivals trigger
  review. Suspect or incomplete latest observations block the audit. Retrieval is an archive
  cutoff only. This tool cannot prove what a live strategy knew at market time.
  The caller binds input rows to the source and resolves dated instruments.
- Requests for `compare=(5, 15, 30)` require separate ArchiveBar rows for
  each complete interval. Boundaries restart after each continuous-session
  break. The checker recomputes open, high, low, close and summed share volume
  from valid minutes and identifies individual mismatching fields.
- BLOCKED covers unknown gaps, duplicates, invalid revisions, timestamp or
  storage errors, price-grid violations and missing or inconsistent aggregates.
  No closed window also blocks. Invalid references and malformed identifiers
  raise ValueError. No repair, interpolation or fallback to old revisions occurs.
- REVIEW flags any minute price at least 10% from the preceding close,
  adjacent volume changes by a factor of at least ten in either direction,
  three consecutive identical OHLCV bars, or a corrected invalid record.
  These are provisional diagnostic thresholds. No comparisons cross missing
  minutes or segment breaks. Corporate actions are outside this audit.
- CLEAN applies only to the requested intervals and evidence at that cutoff.
  No result authorizes trading, fills gaps or establishes provider suitability.

## M2.4.2 offline HTTPS and credential lifecycle

Run `uv run --locked pytest -q tests/test_upstox_tls.py`. The TLS tests
require the OpenSSL CLI to generate disposable local certificates. The tests
also look for the Git for Windows bundled executable. No user certificate,
account, token or network connectivity is required. Test keys are removed
as soon as the server contexts load them.

- Pass an OfflineTLS fixture to MockClient to exercise a real TLS handshake
  over paired memory buffers. The default M2.4.1 script still works separately.
  The request policy accepts only the three canonical Upstox REST target shapes
  with synthetic keys. The TLS peer and HTTP Host use market-data.invalid.
  No broker hostname is resolved. All fixture traffic stays in memory.
- Each attempt uses a fresh client context trusting only supplied test material,
  certificate and SAN verification, a TLS 1.2 floor and connection close.
  A failed handshake prevents any HTTP request. Redirects are never followed.
  Only after verification is a random synthetic bearer added. The session
  rejects serialization, suppresses credential echoes and clears its mutable
  token buffer on close, expiry and authentication failure. This does not
  guarantee erasure of all temporary Python or TLS copies.
- Test deadlines use simulated elapsed times with a 2-second connection budget
  and 5-second total budget. An explicit retry after cooldown consumes quota.
  These limits are engineering choices for the pilot. The HTTP frames and
  responses are constructed locally, so no general HTTP parser is exercised.

This rehearsal cannot accept a real broker token. Actual secret-store access,
process isolation, live certificate trust, network timeouts, signed WebSocket
hosts and persistent quota recovery are outside that rehearsal. See M2.4.3 for the historical pilot.
See the [Python SSL reference](https://docs.python.org/3.12/library/ssl.html).

## RC-3.15 simulated quota scope (AUD-22)

For a simulation spanning clients or processes, pass the same dedicated
local file to every budget for one simulated user and profile. For example,
use `ReadBudget(state_path=Path("data/upstox-demo.sqlite"))` with each
`MockClient`. Use a separate file for `SnapshotBudget`. The parent directory
must exist. Without a path, each instance models an independent user in
memory. Two independent read budgets can admit 100 attempts in one second.

SQLite serializes reservations and stores the rolling attempt times and last
observed simulation tick, including deferred ticks. Resume on the same
nondecreasing millisecond timeline. A new path starts an empty simulation.
Stop on storage errors or lost state. Never switch files to retry. Script
progress, retry delays and restart quarantine remain the caller's responsibility.

The Windows historical reader uses its own local `pilot.sqlite` and reserves
one five-request batch for 31 minutes before connecting. It cannot coordinate
other devices or API clients. Keep the simulation files separate. Run
`uv run --locked pytest -q tests/test_pilot_quota.py tests/test_connectivity.py`
to check both mechanisms offline.

## M2.4.1 offline client

Run `uv run --locked pytest -q tests/test_upstox_mock.py` without credentials.
The end-to-end example in `test_mock_through_reconciliation_and_pilot` shows
how the mock intraday response passes through M2.3 and M2.2 to a synthetic candle.

- Supply a fixed tuple of Reply fixtures and one shared ReadBudget. Each
  attempt builds its own GET target and matches the next fixture exactly.
  Only synthetic symbols are accepted. The NSE_EQ|SYN_ identifiers are fictional.
  There is no network fallback, transport injection or token input.
- Quotes require exact key coverage. They carry receipt time only and cannot
  prove freshness. Intraday rows must be closed by receipt on the same IST day.
  Pass them through reconcile and assess before use. History is limited to
  28 inclusive days per request as a local precaution and returns separate
  HistoricalMinute records. Retrieval time does not establish past availability.
- The mock requires numeric prices, positive integer volume, a zero final
  open-interest field, minute-aligned IST timestamps and unique rows. It rejects
  a whole batch on ambiguity, including an unfinished current minute. These
  assumptions require verification before processing real provider data.
- Redirects are never followed. 401, 403 and 429 stop the script. A simulated
  timeout over 5 seconds or a server error requires an explicit retry after
  a one-second pause following the response. Every retry counts. Call restart
  to model 30 minutes of quarantine. Script and quarantine state stay in memory.
  Only the optional shared request budget persists across clients.
- MockFeed accepts only single-use fixture codes on feed.invalid and checks
  subscription capacity. It does not request, resolve or connect to a socket.
  A new process needs a separate restart policy and fresh authorization.

Before connection, verify actual endpoint and feed-host policies, TLS,
local secret isolation, durable restart behavior and data rights. Never put
a token, signed URL or real response in fixtures. See the provider's
[quote](https://upstox.com/developer/api-documentation/get-full-market-quote/),
[history](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/)
and [feed authorization](https://upstox.com/developer/api-documentation/get-market-data-feed-authorize-v3/)
documentation for the shapes used here.

## M2.3 offline Upstox readiness

Run `uv run --locked pytest -q tests/test_upstox_pilot.py`. No account needed.
The module `trading.data.upstox_pilot` has no HTTP client, WebSocket,
credentials or live execution path. All examples use fictional securities.

- Share one ReadBudget across a simulated user's REST attempts and retries.
  It accepts only GET full_quote (1–500 keys), minute_history and
  minute_intraday (one each). A false result means defer. Invalid inputs raise.
  Sliding caps are 50/s, 500/min and 2,000/30 min. Reserve operational headroom
  before a real trial. The default in-memory counters reset on restart.
- Subscriptions validates the proposed total state, including pending keys.
  At most two sockets share 5,000 LTPC or 2,000 Full keys. Mixed use reduces
  those caps to 2,000 and 1,500 respectively. Count old subscriptions until
  removal is acknowledged. Duplicate synthetic keys are rejected across modes.
- Minute represents a provisional Full I1 projection. Synthetic timestamps use
  millisecond start labels and interval volume uses positive decimal digits.
  Supply exact prices. No daily cumulative volume substitution or float coercion.
  Confirmation represents an independent closed intraday observation. Reconcile
  the latest update against it and pass every revision to M2.2 assess. Withhold
  conflicting or missing evidence. Do not reuse a prior successful result.
- Matching is a conservative synthetic test, not proof of provider finality.
  Historical backfills cannot establish live availability. Measure initial
  receipt and confirmation separately. Confirm only a bounded sample under
  the rolling REST budget. A 30-minute run with one confirmation per minute
  for 100 names would consume 3,000 requests before retries and exceed the cap.

The symbolic operation allowlist only tests policy. M2.4 requires separate
authorization, approved account access, a local read-only token boundary,
verified endpoint and redirect controls, and a separate real-data contract.
Never pass secrets to these fixtures or commit them to the repository.

References checked 24 December 2026 include the [rate limits](https://upstox.com/developer/api-documentation/rate-limiting/),
[feed modes](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/),
[intraday candles](https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data/)
and [Analytics Token](https://upstox.com/developer/api-documentation/analytics-token/).

## M2.2 synthetic pilot

Run `uv run --locked pytest -q tests/test_pilot.py` for executable examples.

- Use `trading.data.pilot.Observation` to pair a synthetic Candle with an
  explicit epoch unit, start or end label, receipt time, clock uncertainty
  and interval share volume. Preserve all revisions observed by the cutoff.
- Supply a `Window` with the authorized synthetic source, effective instrument,
  session and a half-open range of closed minutes in one continuous segment.
  The caller resolves the dated reference and supplies the complete as-of
  evidence set. A missing observation cannot establish a no-trade interval.
- `assess(window)` revalidates the contract. Reject malformed evidence on
  ValueError. Missing or late slots withhold the entire window. The latest
  revision must satisfy the provisional five-second budget including clock
  uncertainty. This conservative decision rule can exclude a later correction
  even if the first observation arrived on time. It does not measure the
  provider's first-publication latency. Historical replay remains unchanged.
- One `trading.data.pilot_quota.SnapshotBudget` per simulated user counts
  quote, LTP and OHLC attempts together over rolling second and minute
  windows (8 and 240). Supply monotonic milliseconds and reserve again on
  every retry. A false result means defer. Unsupported operations raise.
  The default counters are per instance. Neither mode authorizes network access.

The pilot is opt-in and synthetic only. No broker adapter, history quota,
credential isolation, verified provider coverage or account access is implied.

## Reproducible local development

Use CPython 3.12.16 and uv 0.14.0 for acceptance. The project supports
Python 3.12 for development. The exact acceptance interpreter is recorded
in `.python-version`. Record both versions and the checkout SHA before
comparing runs. The dependency graph in `uv.lock` must remain unchanged.
Historical results retain the versions used for those measurements.

```sh
git rev-parse HEAD
git status --porcelain
uv --version
uv python install 3.12.16
uv lock --check
uv sync --locked
uv run --locked python -VV
uv run --locked pytest -q -rs --hypothesis-show-statistics
uv run --locked ruff check .
uv run --locked ruff format --check .
```

Only regenerate the lock deliberately, then rerun checks and review the diff.
Never commit virtual environments, generated datasets, keys, account information
or research outputs. No broker or AI dependency is needed.

## Offline synthetic data workflow

The fixture generator uses two fictional instruments, a deliberately shortened
fictional regular session, a special session, a non-trading day and an unknown
calendar day. These are **not** actual NSE market hours or exchange data. The
seed fixes prices, volume and publication times. The fixture intentionally
includes missing, incomplete, delayed and revised bars, including a revision
that invalidates a previously valid candle.

```sh
uv run --locked python -m trading.data generate --root data --seed 42
uv run --locked python -m trading.data inspect data/synthetic-nse-v1/seed-42
uv run --locked python -m trading.data query data/synthetic-nse-v1/seed-42 --as-of 2026-01-05T03:52:00+00:00 --instrument syn:ALPHA
```

The first command publishes an immutable version. Reusing an existing seed
under the same root is refused; use another root for reproducibility checks.
Contents under the generated version directory:

```text
raw/generator.json
reference/reference.json
normalized/interval_sec=60/trade_date=YYYY-MM-DD/part-000.parquet
manifest.json
```

For seed 42 there are 26 expected instrument/interval slots, 25 observed slots,
27 stored candle revisions and 23 usable latest candles after all publications.
The manifest counts all artifacts (including source specification and reference
records), not only candles. Missing and incomplete observations are never made up.

The pipeline verifies reference identity and effective/known times, calendar
alignment, tick-size consistency, scope, provenance, unique traces, contiguous
revisions and chronological publication. The manifest records source and artifact
SHA-256 hashes, schema, row counts and coverage. Exact Decimal(18,4) prices and
UTC microsecond timestamps are stored in explicitly typed Parquet. Invalid
precision is rejected instead of rounded. A staged directory is verified before
publication by a same-filesystem rename; an existing version is never overwritten.
This is a local single-writer research store, not a crash-durable transactional
database or a tamper-proof externally authenticated archive.

DuckDB queries verified partitions by as-of timestamp, selecting the latest
revision known at that time **before** filtering incomplete/suspect rows. This
prevents resurrecting older invalidated data. Integration tests compare the SQL
result against an independent Python selector. The small fixture is fully
validated on each read; scaling, concurrency and permitted real data are
separate future work.

## Package boundaries

- `trading/domain/`: immutable versioned models and validation.
- `trading/data/`: seed-based fixtures, cross-record validation, manifest
  verification, partitioned Parquet and DuckDB queries.
- `trading/research/`: indicators, point-in-time scans and strategy decisions.
- `trading/simulation/`: virtual clock, synthetic exchange, risk, journal and accounting.
- `tests/`: unit, property-based and integration checks.
- `config/replay/`, `fixtures/synthetic/`: future versioned synthetic research inputs.

Use validated constructors at data boundaries; Pydantic model_construct and
model_copy(update=...) are not validation boundaries. The implemented strategy and risk
engine run offline against a synthetic venue.

### Extended indicator fixtures

Run from the repository root. Use a fresh root if this immutable version already exists.

```powershell
uv run --locked python -m trading.data generate --extended --seed 42 --root data
uv run --locked python -m trading.data inspect data/synthetic-nse-v1/extended-v1-seed-42
```

Omit `--extended` for the original short seed-42 regression fixture.
Both versions coexist. Extended-v1 uses fictional January 2026 sessions starting
at 09:15 IST, two fictional instruments and one-minute bars released two seconds
after close unless specified. Offsets below count minutes from 09:15 starting at zero.

- Jan 5 has 375 clean minutes per instrument.
- Jan 6 has 47 minutes, a 13-minute break and 38 minutes. BETA is flat with
  zero volume throughout the first segment. Discard partial aggregation tails.
- Jan 7 has 90 scheduled minutes. ALPHA offset 14 arrives 90 seconds after
  close and offset 34 is absent. BETA offset 19 receives a corrected close
  and volume, and offset 49 becomes suspect, each three minutes after close.

Expect 1,100 slots, 1,099 observed slots, 1,101 stored rows including revisions
and 1,098 usable candles after all releases. These fixtures test software behavior only.

### Multi-timeframe replay

After generating the extended fixture, run this Python example with the locked environment.

```python
from datetime import datetime
from pathlib import Path
from trading.research.aggregation import aggregate_as_of

windows = aggregate_as_of(
    Path("data/synthetic-nse-v1/extended-v1-seed-42"),
    "syn:ALPHA",
    "extended-5",
    datetime.fromisoformat("2026-01-05T15:30:02+05:30"),
)
print({minutes: len(series) for minutes, series in windows.items()})
# {1: 375, 5: 75, 15: 25, 30: 12}
```

Counts include any closed windows with INPUT_GAP. Such windows expose missing
minute timestamps and no bar. READY bars retain the selected source candles.
Group by segment_open before computing indicators. No partial tail is emitted.
This reference implementation checks the full local dataset on each request.

### Decimal indicator series

Use the complete series from the multi-timeframe example above. The example
period is a software test parameter. Run separately for each desired period.

```python
from trading.research.indicators import indicators

series = indicators(windows[5], period=3)
if series:
    for name in ("sma", "ema", "rsi", "atr", "vwap_proxy", "volume_ratio"):
        reading = getattr(series[-1], name)
        print(name, reading.value if reading.value is not None else reading.reason)
```

Each result retains its source window. Use one verified interval from a single
replay decision including every gap. Recompute when the decision time changes.
Check the active segment before consuming a historical result. Each continuous
segment starts fresh. Decimal precision is 34 with half-even rounding.

SMA and EMA seed from n closes. ATR seeds from n true ranges, starting with
high minus low. RSI seeds from n changes, with flat RSI defined as 50.
ATR and RSI use Wilder smoothing. Volume ratio compares the current volume
with the preceding n bars. Segment VWAP is a proxy using volume-weighted
one-minute typical prices (high + low + close)/3. It is independent of n.

Unavailable readings carry WARMUP, INPUT_GAP, ZERO_VOLUME or ZERO_BASELINE.
After a gap SMA and volume ratio recover as their windows refill. EMA, RSI,
ATR and VWAP require repair by replay or a new segment.

### Feature snapshots

Use an active replay timestamp and the extended fixture. This example requests
a required SMA and an optional RSI. Periods are test inputs.

```python
from datetime import datetime
from pathlib import Path
from trading.research.snapshot import FeatureSpec, build_snapshot

decision = datetime.fromisoformat("2026-01-05T09:30:02+05:30")
snapshot = build_snapshot(
    Path("data/synthetic-nse-v1/extended-v1-seed-42"),
    "syn:ALPHA",
    "extended-5",
    decision,
    (
        FeatureSpec(minutes=5, name="sma", period=3),
        FeatureSpec(minutes=15, name="rsi", period=2, required=False),
    ),
)
print(snapshot.quality, snapshot.ready_at(decision), snapshot.snapshot_id)
```

Call spec.feasible(segment_minutes) before replay to check minimum history.
Omit the period for vwap_proxy. Snapshot features are sorted by interval,
name and period. Input count is the number of usable closed bars processed in
the active segment for that interval. The watermark covers the union of source
minutes from processed bars. Rebuild for every decision. The next minute or
segment close bounds expiry, but only the exact decision timestamp can pass
ready_at. READY describes data availability only. Eligibility and risk checks
remain separate. The snapshot digest detects changes and provides no authentication.

### Offline watchlist scan

Use the extended fixture. January 6 has a complete prior session. The first
fixture day has no previous calendar record and produces no ranked instruments.

```python
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec

report = scan(
    Path("data/synthetic-nse-v1/extended-v1-seed-42"),
    "extended-6",
    datetime.fromisoformat("2026-01-06T09:30:02+05:30"),
    ScanConfig(
        version="screen-v1",
        capacity=2,
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
        specs=(FeatureSpec(minutes=5, name="sma", period=3),),
    ),
)
print(report.config_hash, report.tie_groups, report.watchlist, report.coverage)
for row in report.rows:
    print(row.instrument_id, row.candidates, row.reasons)
```

The screen uses complete prior-session minutes known by session open.
Ranking uses descending sum of minute close times volume, a turnover proxy,
then ascending instrument ID. The range proxy is prior high minus low divided
by final close. Each scenario must set its version and all three inclusive
minimums. The synthetic examples use one share and zero for both turnover
and range fraction. These values have no financial calibration. Eligibility is checked
by direction at open and decision time for synthetic EQ stocks.

Pass held and pending IDs as tuples. They reserve unique slots first and
cannot become new entry candidates. Capacity overflow raises an error.
Position management is outside this scanner. Each candidate is a direction
available for strategy evaluation. No strategy signal or order is generated.
Reports include all known instruments and reserved IDs. Coverage counts
instruments, including those with only one eligible direction. Repeated
verified snapshot reads are intended for small offline fixtures.

### Synthetic strategy evaluation

Run this example from a clean checkout with the extended fixture and locked
environment. The source commit is supplied by the caller. Record the actual
plugin revision when running experiments. The example assumes a flat position.

```python
import subprocess
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec
from trading.research.strategy import StrategyRegistry, StrategyState, StrategyVersion, rsi_fixture

at = datetime.fromisoformat("2026-01-07T09:25:02+05:30")
specs = (FeatureSpec(minutes=1, name="rsi", period=2),)
report = scan(
    Path("data/synthetic-nse-v1/extended-v1-seed-42"),
    "extended-7",
    at,
    ScanConfig(
        version="screen-v1",
        capacity=2,
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
        specs=specs,
    ),
)
registry = StrategyRegistry()
registry.register(
    StrategyVersion(
        name="rsi-fixture",
        version="v1",
        source_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        features=specs,
        ttl_seconds=10,
    ),
    rsi_fixture,
)
state = StrategyState(instrument_id="syn:ALPHA", position=None, state_version="1")
for result in registry.evaluate(report, state, at):
    print(result.model_dump_json())
```

The fixture exercises branches using RSI above or below 50 on every requested
interval. Ties and disagreement abstain. Entries require scanner eligibility.
For a held stock, supply a fresh held_snapshot built with the report's feature
specs and config version. An opposing direction can only suggest an exit.
Pending instruments abstain. Protective exits and risk controls are outside
this research framework. Candidate expiry is capped by snapshot expiry and
the exact replay decision must still match. Computed candidate_id and strategy
digest properties can be regenerated after JSON round trips.

Register trusted deterministic Python functions only. Plugins run in-process
without sandboxing. Each version produces a separate research result. Conflicts
are preserved for comparison. No orders, fills, sizing or price levels are
generated. The fixture has no validated performance or financial assumptions.

### Sprint 2 integration checks

Run `uv run --locked pytest -q tests/test_pipeline.py` for the offline pipeline
or `uv run --locked pytest -q -rs` for the full suite. Tests publish their own
temporary datasets. No pre-existing data directory or credentials are needed.

The replay checks compare independent publications and alter a future candle
to verify earlier feature values, rankings and actions stay unchanged. Manifest
and snapshot identities can change when source files change. The altered candle
must change the fixture decision at release. Separate cases exercise late and
missing inputs, invalidation, calendar gaps, held and pending positions, short
eligibility and corrupt storage. These checks cover synthetic decisions only.

### RC-1 replay identities

Rebuild prior snapshot and candidate JSON with this version. The audit fields
`snapshot_id` and `candidate_id` still identify full artifacts, including
provenance. Their values change with the expanded record format. Stored
Parquet fixtures remain compatible.

- `snapshot.snapshot_key` covers logical minute content, versions, segment,
  decision time, readings and quality. `report.screen_key` covers the screen
  configuration, visible references, prior-session inputs, ranking and watchlist.
- `decision_key` includes decision time, state, configuration, screen,
  available snapshot key and outcome. NoSignal also carries a decision key.
- `signal_key` identifies one strategy, synthetic scope, instrument, action,
  session and set of required window ends. Reevaluation and same-window
  revisions do not rearm an entry for the same action.
- The replay-v1 encoder uses fixed-point Decimal strings with insignificant
  fractional zeros removed, a single zero form, and UTC microsecond instants.
  Logical keys exclude storage manifests, filenames, run IDs and trace IDs.

Create one EntryAttempts instance per single-writer replay. Call
`attempts.claim(scope, candidate)` after independent validity and risk checks
at the entry-attempt boundary. A false result suppresses a duplicate even
after the first attempt expired. Keep the same scope for the entire experiment.
Exits bypass the entry guard. EntryAttempts stores claims in memory. The integrated
simulator persists claims and reservations in its SQLite journal.

### RC-2 scheduled synthetic replay

Freeze a single ReplayClock (trading.research.timing) per run and retain its JSON
with the run configuration. Supply latency_us explicitly. For each continuous
segment use clock.decisions(open_at, close_at). The first tick is open plus one
cadence plus lag, repeating until exclusive close. Defaults are 60 seconds and
2,000,000 microseconds of schedule offset for synthetic data. Availability is
still determined by each record's timestamp. Record every NoSignal and blocked
Activation by decision_key and reason, including gaps and missed opportunities.

At equal timestamps apply all known publications, corrections, eligibility and
portfolio changes first, then scan and evaluate due decisions, then check
activation. Candidate.current checks the original snapshot at the decision
instant only. For an attempt, refresh the scan (including held and pending sets)
and authoritative state at the actual check instant. Call clock.authorize with
the original candidate and snapshot, at, state_as_of, state, current strategy,
fresh report and a fresh held_snapshot for exits. Trusted callers supply these
inputs and must process intervening invalidations. Discard changed candidates.
Never reuse authorization after an intervening change.

Activation starts at decision plus latency, inclusive. clock.deadline is the
exclusive minimum of strategy TTL, next scheduled tick, next segment-relative
minute boundary and segment close. A 03:48:02 UTC decision with 90 s TTL,
one-second latency and default cadence can activate from 03:48:03 until
strictly before 03:49:00. Its earliest possible full bar starts at 03:49:00.
Expiry limits activation only. The bar bound uses actual check time, requires a
whole minute before or ending at close, and implies neither a fill nor an order
lifetime. No execution, entry claim or durable event loop runs in this module.

### RC-3 numerical and point-in-time contracts

Regenerate serialized snapshots, scans, decisions and cached keys together.
Existing synthetic Parquet fixtures remain readable. Snapshot keys include gap
evidence, screen keys include both eligibility selections, and strategy identity
includes the RSI comparison policy. Keep old and new replay runs separate.

- One synthetic eligibility publication per instrument and UTC instant is allowed.
  The publication time versions the fact. Select the latest known fact covering
  the instant in its half-open effective interval, independently at session open
  and decision time. An entry needs directional permission at both. A restoration
  can reinstate an opening permission. Unknown or missing facts block entries.
  Observed candles and independent held-position exit evaluation remain available.
- FeatureSnapshot.gaps lists unique affected minute starts in closed windows.
  NO_KNOWN_ROW covers missing and still-unpublished minutes without revealing
  future arrivals. INCOMPLETE and SUSPECT include the latest known revision.
- rsi-18-half-even-v1 compares each RSI to 50 after half-even rounding to 18
  decimal places. Values within 5e-19 of 50 inclusive abstain. Stored indicators
  retain their 34-digit computation. No price or money uses this comparison.
- Fraction tests compare final readings to exact rational formulas on bounded
  generated series with absolute error at most 1e-30 times max(1, abs(expected)).
  Aggregates, directions, gap times and identity keys require exact equality.
  Run uv run --locked pytest -q -rs --hypothesis-show-statistics for generated
  example counts. Prefix checks sample two instants per cut in the extended
  fixture. They do not establish invariance for arbitrary data providers.


### RC-4 acceptance baseline

The Sprint 2 executable baseline is commit `8f3f5f8`. The single project master
records the technical review and outstanding decisions. This table locates
the implementation and the main regression tests.

| Responsibility | Module under trading/ | Entry points | Tests under tests/ |
|---|---|---|---|
| Fixture and store | data/synthetic.py, validation.py, storage.py | generate_synthetic, validate_dataset, publish_dataset, query_as_of | test_extended.py, test_data.py |
| Windows and readings | research/aggregation.py, indicators.py | aggregate_as_of, indicators | test_aggregation.py, test_indicators.py |
| Evidence and screen | research/snapshot.py, scanner.py | build_snapshot, scan | test_snapshot.py, test_scanner.py |
| Decisions and identity | research/strategy.py, identity.py | StrategyRegistry.evaluate, logical_key, EntryAttempts.claim | test_strategy.py, test_identity.py |
| Activation and replay | research/timing.py | ReplayClock.decisions, ReplayClock.authorize | test_strategy.py, test_pipeline.py |

The reference rule exercises long, short and exit paths on fictional data.
The Sprint 3 simulator connects activation and duplicate checks to durable
order state, simulated fills, costs and accounting.

## Sprint 3.1 execution contracts and virtual clock

Run the offline contract suite with Python 3.12. The schema command writes JSON
to stdout. Each branch in oneOf fixes the envelope kind and payload type.

```sh
uv run --locked pytest -q tests/test_simulation.py
uv run --locked python -m trading.simulation.events
```

| Component | Responsibility |
|---|---|
| trading/execution/contracts.py | Shared async port protocol, typed intents, responses and owner-epoch lookup evidence |
| trading/simulation/run.py | One-strategy RunSpec, projected research identity and typed logical keys |
| trading/simulation/provenance.py | Local Git head, index, work fingerprint and lock evidence. A staged-tree mapping requires independently verified commit and tree IDs. |
| trading/simulation/clock.py | Decision schedule, lifecycle instants, breaks, deadlines, full-bar fence and monotone virtual queue |
| trading/simulation/batch.py | Frozen screen and strategy state. Live halt and reserve callbacks run serially in rank order. |
| trading/simulation/events.py | Version 2 canonical JSONL, strict reader, 14 record kinds and scoped incidents |

Work order is UTC time, pass, phase, substep, priority, source rank, stable
source key, instrument, cause and occurrence. Same-time responses enter phase 2
of the next pass. A bounded pass guard aborts a non-progressing schedule.
Use the published fact identity for external data. Recovery-only events use
their own counter. Never derive IDs from file row order or local timestamps.

The case vectors in tests/golden/clock.jsonl and policy.jsonl are expected
contract results. contracts.jsonl is a small independently encoded wire
fixture with synthetic links. Keep LF endings. Review expected bytes before
changing them. Test both platforms with the same committed fixture files.
For golden updates, distinguish observed economic changes from audit-only
changes. An interrupted entry cannot be sent again on recovery.

There is no venue adapter, SQLite dispatcher, risk implementation or order
submission in this step. A validated message is not evidence that a venue
registered a fence. Step 3.2 must enforce this in durable transactions.
Profile digests stand for frozen external configuration. Later steps must
validate the actual profile contents before any financial simulation.

## Sprint 3.2 — Journal and restart

Generate a synthetic example in a fresh directory from the repository root.

```powershell
uv run --locked pytest tests/test_journal.py -q
uv run --locked python -m trading.simulation.demo --root runs/restart-01
```

Choose a new directory for each run. Open the two SQLite files separately
in DBeaver after the example finishes. Each database uses its own transactions
and a single writer. Keep the pair together. Reopening checks the experiment,
manifest, clock, schema, role and pair ID. Neither file is recreated on restart.

| Database | Inspect | Expected end state |
|---|---|---|
| engine.sqlite | positions, receipts, children, outbox | Six ALPHA shares, two receipts, pending children of four and two, zero remaining entry reserve |
| venue.sqlite | orders, slots, deliveries, cancels | One entry, six filled, four cancelled, both reports acknowledged |

The journal and recovery views correspond to economic.jsonl and recovery.jsonl.
The first contains business events. The second traces owner epochs, attempts,
lookups and duplicate reports. All timestamps are UTC. The fixture starts at
09:25 IST. A restart at 09:29:10 discovers a trade before the delayed report
at 09:29:32. Only a complete terminal snapshot releases the unused four.

The tests stop a subprocess before claim commit, after SEND_STARTED, after
venue acceptance and after acknowledgement. The respective venue entry
counts must be 1, 0, 1 and 1. Two further stops exercise delivery replay.
A fenced absent entry consumes the claim. Uncertain writes retain the
reservation and block new exposure. A missing child can be retried once
after revalidation. Compare recovery with a control at the same information
cutoff, including a scripted nonacceptance for the second checkpoint.

This driver consumes scripted synthetic entries, cancellations and fill
allocations. The caller supplies eligible calendar boundaries and advances
virtual time. Pending protective intents do not establish working protection.
The example has no matching algorithm, fees, risk authorization service,
broker connection or performance estimate.

## Sprint 3.3 — Synthetic exchange

Run the deterministic venue scenarios with
`uv run --locked pytest tests/test_exchange.py -q`. The JSONL quote
fixtures in tests/golden/matching.jsonl are independent expected values.
The Step 3.2 command remains a separate scripted restart demonstration.

Use trading.simulation.exchange.Replay with a fresh database pair and
a frozen Market containing one synthetic session, effective-dated bands,
participation, entry TTL in microseconds and adverse offset in whole ticks.
Optional first_starts are per-intent lower bounds. Admission consumes an
already authorized synthetic fixture. No real broker credentials are used.

1. Advance virtual time and dispatch authorized intents. The venue checks
   session, tick, lot, price bounds, validity and working latency.
2. Call settle once per instrument and continuous minute at bar end plus
   publication allowance. Pass all candidate revisions, or an empty sequence
   for missing evidence. Settle every due slot before advancing past it.
3. Call deliver at scheduled observation times. Call reconcile to recover
   authoritative quantities and release terminal reservations. Protective
   children are reserved on receipt and still require explicit dispatch.
4. For a scripted broker intervention, intervene cancels the affected
   orders and waits for eligible bars. The explicit survivor parameter
   exercises a race only. SIGN_FLIP blocks additional dispatch in basic replay.
   Guarded replay applies the RC-3.7 rules above.

The matcher uses strict trade-through, shared volume rounded down to lots,
then protective, reducing and entry priority. Ties use working time and order
ID. A valid trigger cannot fill in its trigger bar. Unknown bands suppress
inference, cancel entry remainders and preserve protective commitments.
A lost exit slot leaves QUALIFIED_UNRESOLVED_BAND in the observed table.
For each completed minute, the simulator selects the highest revision
published by the cutoff and validates all observations at that revision.
A malformed observation records INVALID_CANDLE with zero volume available
for matching. It cannot trigger a stop, refresh a valuation or authorize
an entry. The simulator preserves outstanding orders and advances to the
next minute. Unresolved bands and halts keep their existing precedence.
A later valid correction can inform a valuation without reopening a settled
slot. An invalid revision number prevents ordering and is journaled as null.

Review evaluations, allocations, active and interventions in venue.sqlite
alongside journal, observed, positions and receipts in engine.sqlite.

This is a one-session offline driver. The caller supplies scheduled evidence
and authorized orders. Fill postings are gross. FIFO accounting, charges,
risk sizing, autonomous exit management and final scoring remain later steps.

## Sprint 3.4 — Synthetic financial accounting

Run `uv run --locked pytest tests/test_accounting.py -q` to exercise the funded
replay. The earlier restart demo intentionally retains its gross-only fixtures.
Use trading.simulation.ledger.FundedReplay with a fresh database pair and an
explicit accounting.Policy for one synthetic scope and one IST trade date.
The manifest binds the initial cash, caps, gap assumptions and dated fee
schedule. A schedule must already be known at replay start and cover the
session date. A and B are illustrative research scenarios. OFF isolates
zero-cost calculations. These are not current broker tariffs.

- balance() reports cash, net equity, gross realized and unrealized P&L,
  pending funds, short restrictions, available buying power, fees, fixed
  costs, high-water equity, losses and projected stress.
- Fills and broker interventions consume FIFO inventory in the receipt
  transaction. A partial execution pays the change in cumulative order
  charges. Potential exit costs are reservations, separate from paid costs.
- settle() values a valid close using its visible revision. mark() can
  incorporate a later published revision without changing a settled trade.
  Missing marks leave equity unknown. Marks over 120 seconds old prevent
  increases in exposure.
- finalize_fees() requires session close, released orders and drained
  deliveries. It posts one half-up adjustment to paise across the session.
  Reopening the same pair preserves that adjustment.

Inspect account, fifo, turnover, valuations, holds, charges and journal in
engine.sqlite. Monetary columns are exact decimal text. Use Python Decimal
for reconciliation. The tests compare independent numerical fixtures in
tests/golden/accounting.jsonl with the ledger and check cumulative charges
against an independent rational calculation.

Open-position stress conservatively uses the adverse band until coverage
verification is integrated. Automated position sizing, protection monitoring
and liquidation actions belong to Step 3.5. News and filings remain optional
timestamped research inputs. The synthetic RSI fixture does not consume them.

### RC-3.15 screen changes at activation (AUD-19)

Keep the whole-screen check for the current strategy. Its decision key binds
the shared ranking, watchlist, eligibility and reservations. A change in
another instrument can affect which entries get scarce slots. If the screen
key changes, discard the old candidate even when its own rank is unchanged.
An otherwise eligible candidate receives `SCREEN_CHANGED` and consumes no
signal claim. Re-evaluate on the next scheduled tick. This may miss a short
opportunity. Independent protection and mandatory exits remain active.

### RC-3.14 replay activation (AUD-18 and AUD-20)

The session driver selects anchor bars from the active session at the original
decision time. Session IDs are opaque. The risk check still requires the exact
completed minute and its matching snapshot evidence.

Before opening a journal, the driver rejects activation latency at or beyond
the strategy TTL or decision cadence. A schedule with decisions must leave at
least one activation strictly before both snapshot expiry and segment close.
Individual decisions can still expire. The entry order lifetime starts at
working time and is independent of the strategy TTL.

A scanner failure blocks all queued candidates. Capacity overflow blocks only
those already due. For each discarded candidate the journal records the
projected decision key and a blocked verdict with reason `SCANNER_FAILURE`
or `SCAN_SKIPPED_CAPACITY` in the same transaction as queue removal.

### Entry funding and fee projections (AUD-15, AUD-16 and AUD-25)

The synthetic gate reserves the entry commitment, its unbooked fees and
projected protective exit fees before sizing or admitting a trade. It uses
the buy limit for a long and the upper band for short collateral. As fills
arrive, the unfilled quantity keeps its own reserve. Filled shares retain an allowance for
protective orders and subsequent reductions. A short cover can use only the corresponding
FIFO proceeds and collateral. Reservations do not change P&L.

The matcher allows at most one fill per order per complete minute inside
the entry lifetime plus cancellation delay. Subtract confirmed fills from
that bound, retain at least one fee allowance while shares remain pending
and cap the result at the remaining lot count. The concurrent stop limit
cannot bound lifetime fills during cancellation. A three-minute entry with
one second of cancellation delay can generate at most three fills, even for
ten shares. Apply brokerage floors and caps to projected orders and turnover
charges to the entire quantity. This bound is specific to the minute matcher.

Each episode reports `price_budget`, FIFO `gross_realized` and
`price_overrun` alongside its fee-inclusive `budget`, `net` and `overrun`.
A ₹24.70 gross loss against ₹13 of price risk therefore shows ₹11.70 of
price overrun even if fewer exit orders execute than projected.
These figures measure realized outcomes against the filled entry quantity.
Final session rounding remains separate.

#### RC-3.18 replacement exit fees

Guarded replay allows three normal REDUCE attempts and three deadline
attempts. For entry sizing, cash and stress, add these six possible orders
to the protective child count, then cap the total at the number of lots.
A new order may incur another brokerage minimum. Multiple fills on one
order still share its minimum. The upper band bounds fee turnover for both
sides because a replacement can execute away from the protective limit.
The price loss component continues to use the stop distance and gap.

An episode uses its actual entry fills and shares one replacement allowance
across them. Open stress uses the current band. The entry hold and episode
retain the admission band. These projections assume the same lot size and
price bounds. A later band expansion can exceed the admission estimate.
For a partially filled entry, reserve only the incremental open allowance
above the pending projection. Keep larger working commitments. The estimate
can exceed actual costs because it includes both attempt groups even if
some attempts go unused. It neither charges fees nor limits exit dispatch.

In the ten-share schedule A regression, one protective child and six possible
reductions give seven exit fee allowances after entry. Three sell orders at
₹98.85, filled two shares per minute, cost ₹17.985267261 in total exit fees.
The episode closes without a fee overrun. The price-only overrun remains
independently observable in the separate gap regression.

Start a fresh funded replay directory for RC-3.18. The account-v3 binding
protects the added exit price in the entry hold. Reopen older journals with
their original release. The fee schedules and matching rules are unchanged.

## Sprint 3.5 — Risk sizing and independent protection

Run `uv run --locked pytest tests/test_protection.py -q` for the synthetic
risk scenarios. The golden file tests/golden/protection.jsonl uses seconds
from the fixture start or seconds before the final session close. All limits
and amounts are illustrative. No broker integration is involved.

GuardedReplay extends FundedReplay for one synthetic session. Supply an
explicit risk.Limits profile and a fresh journal pair. The frozen binding
includes position, share, gross exposure, per-trade loss, child, scanner
and write caps. The independent monitor and settlement driver use virtual
time. No background process runs when the caller stops advancing the clock.

1. Preserve the RSI rule. Include a one-minute ATR feature in the scanner
   with required=False. Provide the matching original minute candle and
   the post-latency scan to activate_batch. Orders require valid current
   evidence. No signal, an unavailable ATR or an expired candidate cannot
   create an entry. Fixture tests also use explicit pre-sized synthetic
   entries to isolate individual failure cases.
2. Process due bars with settle. It delivers reports and runs the monitor.
   Between bars, advance to each relevant timer and call monitor for
   delayed reports, working confirmations, cancels, eligibility changes
   and deadlines. Pass revoked instruments explicitly. Use scan to run
   the monitor before a scanner callback. A scanner exception propagates
   after that pass so the replay driver can handle the failure.
3. Each confirmed entry trade reserves a separate stop at the frozen prices.
   Acknowledgement alone gives no verified coverage. Replacement waits for
   cancellation reconciliation and uses only the remaining position. The
   optional emergency_band profile allows an adverse endpoint only for
   protective or deadline actions. It cannot invent a fill.
4. Inspect decisions, cover, safety, episodes, writes and control_log in
   engine.sqlite alongside journal and recovery. Normal replacement attempts
   share a three-send budget per position episode. Deadline attempts have
   a separate three-send budget per instrument and session. A working order
   can remain unfilled after exhaustion. Step 3.6 scores such exposure
   explicitly at the end of the reporting window.

The protection monitor measures the gap from the entry fill bar close
through the end of the first possible stop match bar. It counts only
continuous trading minutes. For example, a fill at 09:17 and a stop
working at 09:17:03 allow a trigger at 09:18–09:19 and a first match
at 09:19–09:20. This uses all three minutes of the default horizon.
If the horizon is exceeded or no match bar remains, the monitor records
a coverage failure, blocks new entries and retains adverse-band stress.

A working confirmation delivered exactly at the maximum delay is valid.
A later delivery leaves coverage unknown even if the monitor first runs
after delivery. The replay driver checks for overdue confirmation one
microsecond past the deadline. The cover table records the simulated
on-time delivery in verified_at, independently of monitor polling time.

The one-share gap fixture loses 3 against modeled risk of 1.30. The recorded
1.70 overrun demonstrates why a stop cannot guarantee the modeled loss.

## Sprint 3.6 — synthetic integration and acceptance

From a clean Git checkout, choose a new output directory for each run.

```powershell
uv run --locked python -m trading.simulation.acceptance --root runs/acceptance-01
uv run --locked pytest -q tests/test_replay.py
```

The paired RSI fixture uses a shortened fictional session, two instruments,
four shares per entry and 10,000 opening cash. The driver freezes the verified
input, selects visible revisions, settles each minute, monitors positions,
evaluates the scanner and rechecks candidates at activation. It advances to
the reporting deadline and reconciles the exchange, receipts, economic fills,
FIFO lots, postings and equity before writing FINAL.

| Case | Result | Fills | Closing equity | Uncovered quantity |
| --- | --- | ---: | ---: | --- |
| base | COMPLETE | 4 | 9,976.04 | none |
| outage | QUALIFIED_UNRESOLVED_BAND | 4 | 9,976.04 | none, band gap retained |
| lock | INCOMPLETE_CRITICAL | 3 | 9,981.97 | ALPHA short 4 |

RC-3.5 keeps session integrity in `result`. If a loss or drawdown cap
halts entries, the report and FINAL retain the corresponding `controls`
(`LOSS_CAP`, `DRAWDOWN_CAP`, or both) even after equity recovers.
An absent field means no cap fired in an RC-3.5 run. A flat, reconciled
session can finish COMPLETE with these flags. Include its actual net
result in performance summaries. Unchecked exits, unresolved exposure
and integrity failures retain their existing classifications.

Gross realized P&L is zero in the three original fixtures. The locked short still owes four
shares. The separate report stress of 40 uses the last in-session upper band
and a 10% adverse move. The current band has expired at drain, so the live
balance stress field is null. Stress is never booked as a trade or fee.

### RC-3.16 acceptance evidence (AUD-23)

The same export command also runs five scripts using the base market policy.
The script name is in audit.json. The movement script has its own input
manifest under `movement-input`. The other seven scripts share `input`.

| Script | Change | Gross realized | Fees | Closing equity |
| --- | --- | ---: | ---: | ---: |
| movement | Four ALPHA shares short from 100 to 101 and four BETA shares long from 150 to 152 | +4 | 23.96 | 9,980.04 |
| restart | Reopen with two queued decisions | 0 | 23.96 | 9,976.04 |
| delay | Delay protective working reports by five seconds | 0 | 23.96 | 9,976.04 |
| rms | External risk manager covers four ALPHA shares at 101 | −4 | 23.96 | 9,972.04 |
| fee-b | Use fictional fee schedule B | 0 | 23.95 | 9,976.05 |

All five end flat. The RMS script now ends QUALIFIED_RMS and reports
equity before any unknown additional square-off charge. The movement
script still records a triggered, unfilled stop and the RMS script retains
the external intervention. Neither event should be counted as a normal
protective fill.

### RC-3.19 sealed run identity (AUD-26)

Use `run_id` to group executions of the same economic inputs. The experiment
identifies a configuration shared by several datasets. At sealing, the report
and FINAL payload both record the frozen dataset manifest digest, the market
digest (including session and bands), the action digest and the run ID. The
run ID combines those three digests with the experiment. FINAL also binds
the exact report digest, so incomplete and completed outcomes can be told
apart. All records before FINAL keep their original IDs.

The action digest covers venue interventions in recorded order, including
instrument, notice time, price and any surviving child. A restart is not an
economic intervention. Base and restart therefore reproduce the same run ID
and FINAL ID. Movement changes the manifest. RMS changes the action digest.
The checker independently derives the scripted intervention from the session
open and checks the venue rows as well as the sealed fields.

The manifest identifies exact input artifacts. Repacking a dataset can change
its run ID. Use the earlier logical event keys for portable prefix comparisons.
Source revision, store pair and execution instance remain separate provenance
checks. Use the matching reader for older FINAL records and generate fresh
exports for this release.

### RC-3.20 residual stress and qualifications (AUD-27 and AUD-28)

The report and FINAL record use `MARK_TO_ADVERSE_PRICE` for all residuals.
A long moves from its fresh mark to the lower band. A short moves to the
higher of its upper band and its mark increased by the configured shock
(10% for the acceptance fixtures). Each entry in `stress_components` shows
the signed quantity, opening notional, mark, adverse price and both losses.
For four shares short at ₹100, marked at ₹95 with a ₹110 upper band,
`from_opening` is ₹40 and `from_mark` is ₹60. Only ₹60 enters the total.

The last in-session band applies at close. An interrupted run uses the band
effective at interruption. A missing band, a stale or missing mark, or a mark
outside the band or tick grid makes the affected loss and total unknown.
Flat sessions report zero. The separate `balance.stress` field measures live
order risk with fees. It can be null when bands expire before final drain.
Open exposure always gives INCOMPLETE_CRITICAL.

Use the full `qualifiers` list for analysis. The primary result gives priority
to critical issues, then missed exit data, unresolved bands and RMS actions.
For example, a missing deadline bar during an outage can leave both
QUALIFIED_EXIT_DATA and QUALIFIED_UNRESOLVED_BAND in the list. Cap controls
remain separate. A flat RMS session is qualified even if the charge is known.

The report and FINAL list RMS instructions in `external_actions`. Ordinary
schedule fees apply to fills. The additional per-intervention charge defaults
to unknown (`null`), so the reported equity excludes that unknown cost.
For a synthetic sensitivity run, use `paired(feed, commit, rms_charge=Decimal("7.25"))`
to book ₹7.25 once per nonzero RMS fill. This all-inclusive assumption changes
the fee profile and run identity. Zero explicitly models a free intervention.
No broker tariff is inferred. Use the original reader for earlier FINAL records.

Each case exports bars.json, report.json, economic.jsonl, recovery.jsonl and audit.json
alongside two local SQLite stores. The original three scripts use economic
and report digests in `tests/golden/replay.sha256`. The eight additional
scripts use economic, report and recovery digests in that order in
`tests/golden/acceptance.sha256`. The same three digests for process death
after a venue fill commit are in `tests/golden/interrupted.sha256`.
See [M1 exit checks](docs/m1-exit.md#reproduce-the-exit-checks) to compare
two fresh exports. Use the original checker for older three-case exports. The restart test kills a subprocess
after a completed decision pass and compares continuation with reconciliation
at the same instant. An interrupted pass can be reconciled and sealed with Session.recover. Lower-level
journal crash points are exercised separately. This bounded simulator provides
no live execution, news feed, return forecast or evidence of profitability.

## Sprint 4.1 — R06 numerical verification

Karthik accepted Sprint 3 on 23 December 2026 after the schedule reconciliation
fix at c69b4b1. The simulator remains offline.

Run `uv run --locked pytest -q tests/test_indicators.py --hypothesis-show-statistics`.
The generated tests check all six readings at each of eight completed bars for
1, 5, 15 and 30 minute intervals. They derive expectations from synthetic source
minutes using exact fractions, closed-form smoothing weights and the ratio of
signed to absolute movement for RSI. Asymmetric ranges distinguish typical price
from close. The tests run the indicator engine under a caller precision of five.

The error bound is 1e-30 absolute for magnitudes below one and 1e-30 relative
otherwise. This leaves four digits of margin for intermediate rounding at
34-digit precision on these bounded examples. It provides no general error bound
for arbitrary series. Aggregate fields and missing-value reasons must match
exactly. Separate gap tests check SMA recovery after n good bars and volume
ratio after n+1, while EMA, ATR, RSI and VWAP remain unavailable in the segment.

## Sprint 4.2 — Scanner ranking evidence (R10)

Every ScanConfig now requires version, capacity, feature specifications and
three minimums. Update older callers explicitly as in the examples above.
Regenerate older reports from their input fixtures before loading them with
this schema. The synthetic scenarios retain their previous threshold values.

The report's config_hash identifies only the configuration. It uses the
scan-config-v1 domain, canonical decimal values and feature specifications
sorted by key. The separate screen_key also binds the visible research inputs
and reservations. The existing ranking and decision rules are unchanged.

Each tie_groups entry lists all equal-turnover ranked members in ascending
instrument ID order, the turnover, first rank and three subsets. Selected
instruments receive a research slot, reserved instruments are monitor-only
and omitted instruments have no slot. A group is split_by_capacity only
when at least one non-reserved member receives a slot and another misses
out. Selection says nothing about snapshot readiness. ID ordering can favour
lower IDs when slots are scarce. The report exposes this effect.

Deserialization checks the configuration hash, rank ordering, watchlist and
tie groups against the supplied data. Replaying the source remains necessary
to verify the reported metrics.

## Sprint 4.3 — Synthetic instrument lifecycle (R12, FR-32)

Run `uv run --locked pytest -q tests/test_lifecycle.py`. The generator
`trading.data.synthetic.generate_lifecycle()` produces a versioned
`lifecycle-v1` research dataset. Publish with `publish_dataset` and load with
`FrozenFeed` as for the earlier fixtures. These four eight-minute sessions use
fictional dates and instruments. Each minute becomes available two seconds
after its close.

| Session | Reference event | Expected entry screen after four minutes and two seconds |
|---|---|---|
| life-5 | ALPHA and BETA listed | No prior session |
| life-6 | ALPHA changes symbol from SYNALPHA to SYNGROW | ALPHA keeps its history. BETA remains eligible. |
| life-7 | ALPHA splits 2 for 1. BETA delists. GAMMA lists using SYNBETA. | ALPHA blocked for split, BETA inactive, GAMMA lacks prior data |
| life-8 | First full prior session on the new price basis | ALPHA and GAMMA can rank using life-7 data |

Resolve names by stable instrument ID using
`instruments_as_of(records, at, known_at)` on validated records. A state must
be both published by the knowledge cutoff and effective at the requested
instant. The latest effective state wins. Changes in this fixture are published
one hour before the open. Inactive instruments retain historical observations.
Simultaneous active symbol collisions and reuse of a retired ID are rejected.

Prices and volume remain raw. The forward split marker blocks new entries for
its effective session (SPLIT_BOUNDARY). Intraday features restart each session.
No price backfill, share conversion, cash adjustment or cross-split return is
inferred. Held IDs still reserve monitoring slots. The paired execution demo
rejects lifecycle input. Late corporate-action corrections, adjusted return
series, real exchange reference history and position conversion are outside
this synthetic check. FR-32 also requires separate research and cost evidence.

## Sprint 4.4 — Reproducibility (R16)

Run `uv run --locked pytest -q tests/test_portability.py tests/test_replay.py`.
Six fresh Python processes each publish the extended and paired fixtures.
The baseline uses hash seed 0, UTC and precision 28. Separate runs change the
seed to 12345, the zone to Asia/Kolkata, precision to 5 with ROUND_DOWN,
or the mocked wall clock. The final run combines the changes.

Each process checks exact Decimal prices and compares a real DuckDB query
with the frozen feed. The connection starts in the requested time zone
before storage pins UTC. Both platforms use explicit timezone-aware inputs.
Where time.tzset is available the probe also verifies the process UTC offset.
Windows runs leave the machine time zone unchanged.

The shared tests/golden/portability.json records logical keys and partition
paths for both fixtures in that order. Manifest digests and artifact-dependent
snapshot and candidate IDs are compared within a platform. A new Parquet
layout can change those IDs while preserving the logical evidence.

Final reconciliation uses the same isolated 80-digit arithmetic context as
the ledger and rejects inexact operations. All three replay cases must match
the existing economic log and report fingerprints under both normal and low
precision. The independent equity check uses fractions. The clock check
covers direct reads in project code and does not audit third-party libraries.

## Sprint 4.5 — Dataset paths (R17)

Use ordinary directories for the publication root, dataset ID and version.
The reader rejects symbolic links and Windows directory junctions at the
supplied dataset root and along each artifact path, including redirects to
another directory inside the dataset. Artifact and manifest reads require
an existing regular file resolved strictly beneath the dataset root.
The manifest digest uses the same checks. FrozenFeed retains its previously
verified in-memory copy.

Run `uv run --locked pytest -q -rs tests/test_storage_paths.py tests/test_data.py`.
The six directory cases create native junctions on Windows and directory
symlinks on POSIX. Failure to create a Windows junction fails the test.
Windows file symlinks separately depend on privileges.

The offline store assumes trusted ancestors above the supplied root and
a stable local filesystem during verification and use. Concurrent path
replacement is outside this guarantee. The M2.5.4 archive uses a separate store.

## Sprint 4.6 — Trusted strategy rules (R20)

Place checked-in rule code in `trading/research/rules/`. The registry still
exports `rsi_fixture` for existing callers. A rule receives a tuple of frozen
Feature values in declaration order. It may return LONG, SHORT or None.
The fixture accepts RSI values from 0 through 100. The registry checks
eligibility, positions and timing and decides whether a direction can become
an entry or exit candidate. The simulator owns sizing and order handling.

Use a new version for a changed strategy. A registry rejects duplicate
(name, version) pairs even when the commit or TTL changes. A different period,
interval, name or mandatory flag cannot substitute for a required feature.
Missing inputs produce MISSING_FEATURE before calling the rule. Snapshots
and candidates both require indicators-v1. Other configuration, source,
readiness and freshness checks can also block evaluation.

Run `uv run --locked pytest -q tests/test_strategy.py tests/test_rule_boundary.py`.
The AST tests review direct imports and selected file, clock and dynamic
calls in the registry and checked-in rule package. A fresh interpreter also
checks the RSI module's runtime imports. The registry imports scanner and
snapshot models, whose modules load data dependencies. The standalone RSI
rule only needs the feature type for static analysis.

Only register reviewed deterministic callables. These tests do not enforce
purity of arbitrary Python callbacks, isolate process state or authenticate
the source commit supplied by the caller. No sandbox is provided.

## Sprint 4.7 — Offline performance baseline (R15)

From a locked checkout run the following with a fresh output filename.

```sh
uv run --locked python -m benchmarks.offline --warmups 1 --repeats 7 --output runs/r15.json
```

[Raw Linux baseline](benchmarks/baseline-linux.json), 24 December 2026.
The baseline revision identifies the commit that first published the timing
sample. The exact measured source is described by its source, harness and
lock fingerprints. RC-3.24 restores the original workload hashes and records
the later RC-3.13 hash refresh separately under `replay_hash_refresh`.
No timing samples were regenerated. The workload test reads current hashes from
`tests/golden/replay.sha256` and checks all other workload fields against
the archived sample.
The host exposed an AMD EPYC 9V74 CPU, Linux x86-64, Python 3.12.16 and
uv 0.13.15. One process used seed 42, a fresh temporary directory per pass
and a monotonic timer. The first pass was excluded. OS caches were left in
place. The JSON records samples in nanoseconds, environment details, source
and lock fingerprints and the fixed strategy revision. The stages overlap
in work and must not be summed.

| Workload | Median ms | Min–max ms |
|---|---:|---:|
| Generate 1,101 extended candle rows | 27.01 | 20.45–34.95 |
| Validate in memory | 43.73 | 28.60–94.42 |
| Publish with validation and readback | 216.13 | 151.86–318.85 |
| Verify and load FrozenFeed once | 113.31 | 99.49–272.12 |
| Query 470 known ALPHA rows from disk | 174.88 | 137.03–188.08 |
| Same query on FrozenFeed | 0.92 | 0.72–1.23 |
| Scan two instruments from disk | 1,010.39 | 839.44–1,241.70 |
| Same scan on FrozenFeed | 11.23 | 9.94–22.54 |
| Evaluate RSI strategy on both scan rows | 1.93 | 1.44–3.87 |
| Recompute all 375 indicator prefixes | 913.28 | 852.71–1,284.54 |
| Separate 24-minute paired replay | 709.62 | 624.77–1,002.43 |

The query and scan run 602 seconds after the extended-7 open. Each pass
checks equal rows and scan reports for the two access paths. The disk path
revalidates inputs during reads. Its timing includes storage and query work.
The frozen measurements exclude the one-time load. The paired simulator
already uses FrozenFeed.

| Clean ALPHA history | Four-interval aggregation, median ms | Six indicators, median ms |
|---|---:|---:|
| 30 minutes | 0.81 | 0.27 |
| 120 minutes | 1.59 | 1.18 |
| 375 minutes | 4.78 | 4.56 |

Aggregation uses 1, 5, 15 and 30 minutes. Indicators use period 14 on
one-minute bars. Recomputing from the start after each close processes
70,500 bar steps versus 375 for one pass. Every terminal reading must match
the corresponding one-pass reading. This clean session does not test an
incremental algorithm against late revisions.

Replay timing includes setup from a verified feed, SQLite writes, settlement,
reconciliation, journal collection and close. It excludes input publication
and fingerprint comparison. The 48 instrument-minutes, 200 economic events
and four fills matched the base golden evidence. Median rates were 67.64
instrument-minutes/s and 281.84 events/s. Process peak RSS was 205.82 MiB
including imports, native libraries and warm-up. RSS is null on platforms
without a supported resource measurement.

These numbers describe two synthetic instruments. No latency threshold or
full-market capacity follows from them. Before M3, measure larger universes
and check revision-aware incremental results against reference recomputation.
CI verifies the workload and calculations with one pass and no speed threshold.

### RC-3.22 economic verification (AUD-29)

Each synthetic acceptance case exports a UTF-8 `bars.json` array of session
candles. The audit hashes and the sealed report's `bars_digest` cover the exact
bytes. FINAL binds the report. Use fresh exports with this checker and retain
older exports with their matching reader.

The standard-library checker reconstructs the paired session grid, compares
fresh marks with closes, and checks each strategy fill against its minute,
range, band and tick. RMS uses the scripted price. It rebuilds FIFO postings,
open lots, realized P&L, episode price risk and fee allowances. These rules
assume the paired synthetic scripts, including their opening ATR window,
one-share lots and one episode per symbol. They do not validate arbitrary
market feeds or establish whether a broker would have filled an order.

For a review, retain the approved `replay.sha256`, `acceptance.sha256` and
`stores.json` together in a reviewer-controlled directory. Pass its absolute
path as `--references DIR` to `tools/check_m1.py` alongside both export roots
and `--commit SHA`. Record the printed reference digest against the reviewer's
own copy. The default checkout references trigger a warning. Copying fresh
producer references elsewhere does not establish independence. After checking both exports, run
`uv run --locked python tools/check_bars.py runs/exit-a runs/exit-b` with
the same two roots. This separate PyArrow step compares all eleven exported
candle sets with the corresponding manifest-bound Parquet rows. Linux CI
requires both checks.

### RC-3.23 slot evidence and checker coverage (AUD-30 and AUD-31)

The sealed report and FINAL include `unresolved_bands` whenever an active
protective or reducing order encounters an unresolved band. Each row gives
the instrument, UTC slot start and quality. The qualifier must agree with
the evidence even when another condition determines the primary result.
The checker reconciles both lists against the venue evaluations.

Use fresh exports and the corresponding reference files. Older outage
records need their original reader. The eleven pinned cases include a
combined outage and missing exit minute, an explicit synthetic RMS charge
and a locked short with no closing band. See [the expected results](docs/m1-exit.md#rc-323-acceptance-evidence).

The checker selects the synthetic rate card from the session policy, checks
the exported stress fraction against the venue profile and builds slot keys
from the session segments. The reference set specifies planned interventions,
market variants and deliberately missing bars. Only the paired acceptance
model is covered. A new script needs reviewed inputs and references.

### RC-3.26 paired acceptance checks

For each strategy fill the checker requires a preceding accepted order for
the same instrument and intent. It checks the trading flag, directional
circuit lock, lot, side, running quantity and limit. An exact touch alone
cannot fill. The checker recalculates the price from the open, adverse tick
offset, bar range and limit. External RMS actions retain their separate
price and charge checks.

Use fresh exports and matching references. Both report.json and FINAL now
carry `valuation_basis` (CURRENT_MARK, LAST_VALID_CLOSE or NONE) and
`fee_status` (FINAL or PROVISIONAL). Keep stale and provisional outcomes
separate from finalized performance. For a slot with both a missing band
and a missing candle, UNRESOLVED_BAND takes precedence. Count M2 data gaps
against the expected candle grid independently of exit qualifiers.

### RC-3.27 order timing and finalization

The paired checker compares accepted terms with the reserved intent. A fill
minute must start at or after acceptance plus the order delay (`clock.order_us`).
A stop needs an earlier eligible valid candle that reached its trigger.
A cancellation, expiry or rejection before evaluation invalidates the fill,
even when reports arrive out of order. The venue window must contain the
whole minute. Strategy fills must match each slot's used quantity within
the lot-rounded participation budget.

The final timestamp is derived from the pinned session close, clock allowance,
maximum delivery delay and reconciliation timeout. Each scripted RMS action
must close the instrument's full net position. These rules apply to the
paired synthetic fixtures. Real broker behavior requires separate validation.

### RC-3.28 protective orders and required fills

For every paired entry fill, the checker derives the protective child ID
from the parent intent and trade. It uses the entry limit, opening ATR,
tick size and cushion to reconstruct the opposite-side stop and verifies
both the reservation and acceptance. The venue must carry the matching
STOP_LIMIT protection.

For each accepted order the checker finds the first eligible minute with
a strict limit crossing on an unlocked side. A stop must have triggered
in an earlier eligible minute. The full minute must fit inside the venue
working and cancellation times. The expected instrument entries, fill
times and quantities must agree with the export. The recorded cancellation
fence remains an input. The paired checker rejects per-intent start overrides
and demand above slot capacity. Priority allocation and partial executions
under scarce liquidity require separate validation before widening scope.

## SYN-1 offline multi-session rehearsal (M1)

Use a clean checkout with locked dependencies already installed. Choose a fresh
local output directory for each run.

```sh
uv run --locked --offline python -m trading.simulation.multisession --root runs/syn1 --commit "$(git rev-parse HEAD)" --sessions 3 --seed 42 --fees A
```

The caller supplies a full lowercase commit ID as a label. The runner never
invokes Git or verifies the checkout. It accepts no dataset or broker inputs.
The plan fixes the seed, fee scenario A or B, recipe and 2–20 replay dates.
The cap bounds repeated publication of growing histories.

Recipe `syn-1-v1` starts with the paired M1 fixture and its eight-minute warm-up.
Each additional fictional weekday repeats the 24-minute session with shifted
timestamps and a temporary alternating +1 or −1 ALPHA price change during
minutes 11 through 19 (zero-based). The seed controls the template volumes.
SYN-8 fixes SYN-F01 by recording Saturday and Sunday as non-trading dates
in each growing history. Monday can therefore use Friday's screen inputs.
Weekends do not count toward the replay limit. This fictional calendar makes
no exchange holiday claims. SYN-2 uses the same calendar. Reconciliation
rejects zero fills for this paired fixture before publishing a complete
summary. This requirement does not apply to general trading strategies.
Discard conclusions from earlier SYN-1 runs spanning a weekend and repeat
them in a fresh directory with the corrected code.

Each replay sees history through that day only. M1 controls availability within
the session. Each day starts with 10,000 and a new ledger. Totals sum daily
results without compounding. These short, repeated fixtures exercise software
and provide no estimate of strategy performance.

Keep the run directory together. `plan.json` describes the transformation of
the base fixture. Each dated directory holds the frozen input, isolated ledger,
run specification, bars, report and event exports. `summary.json` binds the plan,
manifests and export hashes and appears only after every day closes flat and
reconciles. An incomplete directory is diagnostic only. Compare canonical exports
across reruns. SQLite files contain instance-specific identifiers.
Historical acceptance, holdout evaluation and trading remain outside this run.

## SYN-2 paired synthetic controls (M1)

Run all three worlds together from a clean checkout using the same setup as SYN-1.

```sh
uv run --locked --offline python -m trading.simulation.worlds --root runs/syn2 --commit "$(git rev-parse HEAD)" --sessions 3 --seed 42 --fees A
```

These are deterministic controls for the paired RSI fixture. Each world uses
the same seeded volume template, small common price gaps and volume noise.
Both positions hold four units. During minutes 11–19 the generator subtracts
the indicated edge from ALPHA (short) and adds it to BETA (long). Each tick
is 0.05. The common price change cancels across the two legs.

| World | Edge per leg | Daily gross | Required daily outcome |
| --- | ---: | ---: | --- |
| W0 | 0 ticks | 0 | Loss after fees |
| W1 | 80 ticks | 32 | Gain after fees |
| W2 | 20 ticks | 8 | Loss after fees |

SYN-2 declares fictional weekends closed. It perturbs minute 8 volume by
approximately ±12 basis points of each instrument's daily volume, rounded
to whole shares. After the scheduled exits, minute 21 touches the upper
band and minute 22 has zero volume. An after-close observation is recorded
separately for each instrument and excluded from the regular feed.
These observations do not demonstrate execution under scarce liquidity.
SYN-11 separately exercises orders while they are due.

Before replay, W0.json, W1.json and W2.json freeze the recipe, plan, source
references, daily candle hashes and fixture observations. Each world reuses
SYN-1 daily accounting and records its world digest in its summary. Only
`controls.json` indicates that all three controls passed. A completed replay
alone does not certify the expected outcome. The price changes are planted
to test cost accounting. No strategy selection, holdout or trading decision
is made.

## SYN-3 synthetic walk-forward rehearsal (M1)

[The fixed registration](studies/syn3.json) declares a new seed and three
paired controls. The fictional January 6–7 sessions are development, January
8–9 are validation and January 12 is reserved. Each evaluation advances one
session with expanding history. There is no fitting or strategy selection.
The initial warm-up supplies history only. Daily cash resets and the paired
strategy remain fixed. Fee schedules carry dates, so each replay date has a
separately frozen RunSpec and experiment ID.

Use a clean checkout with locked dependencies installed. Git runs locally
during preflight to check the committed registration, its pinned SHA-256
and the checkout. The replay itself needs no network, Git or broker access.

```sh
uv run --locked --offline python -m trading.simulation.walkforward prepare
uv run --locked --offline python -m trading.simulation.walkforward open
uv run --locked --offline python -m trading.simulation.walkforward verify
```

- **prepare** freezes the five specifications, then generates and replays
  only the first four sessions in each world. The validation receipt binds
  the results, world definitions and canonical exports.
- **open** checks the same revision and earlier evidence, then exclusively
  creates the opening record before generating any reserved observation.
  It checks the earlier inputs remain unchanged and replays only the final
  session. A failed or interrupted opening consumes the attempt.
- **verify** checks the four linked records and both sets of canonical exports
  without replaying. Keep the same revision and retain the complete directory
  under `runs/syn3/<registration SHA-256>/`.

SYN-9 checks the registered mode, recipe, strategy, capital reset, selection,
trading prohibition and daily control expectations against the implementation.
The initial and holdout checks reload each retained input dataset, validate its
artifacts and compare its manifest digest with the session receipt. An initial
input failure blocks opening before the claim. When the validation receipt
binds a frozen record from another revision, the error identifies the preparing
commit. Use that revision for walk-forward verification. Never repeat an
opening to resolve a checkout mismatch.

The opening limit applies to this local registry. An operator who can erase or
replace the registry or run another checkout can reproduce the public synthetic
inputs. These controls rehearse study procedures only. A real holdout still
requires independent custody. No historical acceptance or trading is authorized.

## SYN-4 read-only synthetic evaluation (M1)

Run in the checkout retaining the completed SYN-3 registry from `23f36bb`.

```sh
uv run --locked --offline python -m trading.simulation.evaluation
```

The command emits canonical JSON on stdout. It reads the original registration,
the pinned completion receipt, its linked evidence, both result sets and all
five daily exports per world and date. It also checks the retained input
datasets against the original manifests. It never calls Git, generates inputs,
opens the holdout or writes to the registry. A fresh clone lacks the ignored
evidence. Missing or altered evidence returns `BLOCKED` and exit code 2.
Keep the original registry intact. Do not repeat the study for this report.

The trial log accounts for all three fixed controls, including failures.
A control failure suppresses the family summary. Repeating this analysis
of the same runs does not create new trials. The report separates development,
validation and holdout results. The all-days view is descriptive only.

- A trade is a closed episode. Net per trade uses total realized gross less
  finalized variable fees divided by total closed episodes. Daily fee rounding
  is retained. Net per session also deducts fixed costs, including on idle days.
- Each bootstrap draw takes an entire day with all its trades. The evaluator
  enumerates all ordered resamples with replacement, up to 5^5 for this study.
  The 95% bounds use the inverse empirical CDF at 2.5% and 97.5%. Means are
  rounded half up to six decimal places. A single day has no interval. Equal
  bounds are flagged as degenerate. A zero-trade resample prevents a per-trade
  interval. These diagnostics cannot establish market uncertainty.
- A Bonferroni adjustment helper counts every registered control, including
  failures. SYN-3 registered no hypothesis test, so adjusted values remain
  null. No strategy ranking, statistical significance or trading decision
  follows from the planted outcomes.

## SYN-5 synthetic robustness checks (M1)

Run the property suite and posting regressions with locked dependencies installed.

```sh
uv run --locked --offline pytest -q tests/test_synthetic_properties.py tests/test_multisession.py --hypothesis-show-statistics
```

The tests generate fresh seeds from 10,000 through 2³²−1. They need no
registered study or private data. Hypothesis uses deterministic generation.

- 40 cases check repeatability, unchanged history when adding a session,
  and availability around minute publication.
- Three pairs of full M1 replays change every unavailable candle after entry.
  The economic streams must agree through the cutoff, including decisions,
  orders and fills. Later gross results must change by the injected amount.
- 100 cost cases compare partial fills under schedules A and B with an
  independent rational calculation. Variable charges are multiplied by
  0, 1, 1.5 and 2 before rounding once per session. Fixed charges stay
  unchanged. This calculation holds fills fixed and cannot estimate how
  different costs might change risk checks or execution.
- 100 inventory cases exercise signed fills, reversals and final liquidation.
  They check inventory, collateral, cash and realized profit at each step.

The multi-session runner now checks each fill's order, instrument, fee
components and cash posting against the selected schedule. It also checks
fixed and rounding postings separately. Equal and opposite fee errors,
missing postings and duplicates block reconciliation even if totals agree.
These checks cover the paired synthetic fixture. The original SYN-3
registration and its consumed holdout remain unchanged.

To repeat the separate fixed-fill sensitivity report, run the following
from the repository root. It uses seed 32791, fee schedule B and two days
per world. It compares two fresh runs in temporary directories and emits
canonical JSON. The commit argument labels the checkout as in SYN-1.

```sh
uv run --locked --offline python -m tools.check_syn5 --commit "$(git rev-parse HEAD)"
```

### SYN-6 synthetic scanner scale checks

Run `uv run --locked --offline pytest -q tests/test_scanner_scale.py` on Linux
for both the 64 and 2,048 active listing cases. Other platforms run the small
case and the future-data check. The tests extend the fictional lifecycle
fixture in temporary storage. Four eight-minute sessions give 65,536 candles
in the larger case. This measures breadth only. It does not establish full-day
throughput, exchange coverage or suitability for trading.

The tests check every passing rank across two different prior-session turnover
orders. A held name and a pending name retain monitoring slots even when
liquidity filters fail. Five other names receive feature snapshots, with a
stable ID tie-break at the capacity boundary. The audit retains an inactive
listing when its symbol is reused. A separate check removes later sessions
and reference changes and alters unpublished volume, then compares the earlier
screen key, coverage, ties and watchlist.

Each size reports elapsed seconds and peak Python allocations traced during
two scans on an already loaded feed. The timing includes tracing overhead.
It excludes generation, publication and loading. The memory figure excludes
the existing feed and is not total process memory. These measurements are
diagnostics without a machine-specific pass threshold.

### SYN-7 full-day synthetic scanner checks

Run `uv run --locked --offline pytest -q tests/test_scanner_full_day.py`.
The fixture expands the session generator into two fictional 09:15–15:30
IST sessions with a two-second publication delay. Both CI platforms exercise
eight instruments. Linux also exercises 256 instruments and 192,000 minutes
of data. SYN-6 separately checks breadth at 2,048 names over short sessions.

The scanner runs 15 times on the second day, after minutes 2 and 3, every
30 minutes through minute 360, and after minute 374. Each check verifies all
ranks against the prior day despite a reversal of volume order, then checks
the four watched names for warmup, available inputs and exact three-minute
moving averages. At the close, scanning stops and the last five-minute bar
of the leading instrument lacks its final input. Two seconds later the
historical check requires all 75 bars and conservation of that day's volume.

Reported total and slowest scan times exclude fixture creation, verification
of the stored feed and test assertions. This samples decisions across a day.
It does not measure every-minute throughput or simulate orders.

### SYN-10 synthetic audit regressions

The evaluation test runs prepare, open and verify in a new temporary registry
with real SYN-3 replays. The production SYN-4 anchor rejects this registry.
The test then scopes the temporary completion digest to one evaluation. It
checks 15 sessions, 30 closed trades and five-day net totals of −119.80,
+40.20 and −79.80 for W0, W1 and W2 respectively. These constructed controls
test accounting and sequencing only. The original registration, production
anchor and consumed registry remain unchanged.

The inventory property compares each posting and remaining lot against a
queue of individual shares. Explicit long and short examples exercise
oldest-lot selection, partial consumption and reversal.

Both CI platforms run the SYN-5 report in separate Python processes with
hash seeds 17 and 991. Each process compares 30 daily exports across two
fresh runs. The test requires identical report bytes across processes on
the same platform, including the summary digests that bind those exports.
It prints a SHA-256 with line endings normalized for comparing CI logs.

Run the focused checks from the repository root with locked dependencies.

```sh
uv run --locked --offline pytest -q tests/test_evaluation.py::test_fresh_walkforward_to_evaluation tests/test_synthetic_properties.py::test_fifo_conservation_across_reversals tests/test_syn5_stress.py
```

### SYN-11 partial entries and delayed exits

Run `uv run --locked --offline pytest -q tests/test_execution_stress.py`.
Two temporary paired replays use identical prices. Minute numbers start at
zero. In both replays, minute 4 has volume 20 per instrument. At 10%
participation, each four-share entry fills two shares in minute 4 and
the remaining two on the same order in minute 5.

Both deadline reductions are due for minute 15. The control fills them in
that bar. The second replay changes only that bar's volume to zero for both
instruments. The venue records zero use, both positions remain open, and
the reductions fill in minute 17. The test checks the working orders before
settlement, positions at the publication cutoffs, signed fills, cumulative
quantities, slot use and final accounting. Each replay closes two episodes
with six fills, zero gross, 23.96 in charges and 9,976.04 in closing cash.
The flat prices isolate timing and fee attribution. They establish no
estimate of real execution costs. The registered worlds remain unchanged.

### SYN-12 calibration on noisy synthetic days

The registration in `studies/syn12.json` was committed at `123501a` before
generation. Run from the project root with the locked Python 3.12 environment.

```sh
uv run --locked --offline python -m trading.simulation.calibration
```

The command checks the registration digest, prints JSON with every trial's win
count in seed order and returns 0 for CALIBRATED or 1 for REVIEW. Trial i uses
first_seed + i within that world, starting at zero. The study is independent
of the SYN-3 registry. There is no strategy search or holdout opening.

The primary question is whether the probability of a positive net day exceeds
one half. The one-sided exact binomial test at 5% rejects on 59 or more wins
in 100 independent days. Days with zero net count as losses. A day fixes four
fills at the registered sizes. ALPHA and BETA have independent favorable price
moves in ticks. The planted world adds seven ticks to each move. Schedule A
charges and daily rounding apply before the sign test. Two regression cases
check net against full paired replays at 119 and 120 combined ticks.

Enumerating the 6,480 possible tick pairs in each world gives the reference
daily win probabilities. Exact binomial tails give the expected rejection
rates. The registered checks compare simulated rates with those references
and require adequate planted power. Wilson intervals quantify Monte Carlo
uncertainty across independent trials only.

| World | Daily win probability | Exact rejection rate | Rejections / 2,000 | Observed rate | Wilson 95% |
| --- | ---: | ---: | ---: | ---: | ---: |
| Null | 1/2 | 4.4313% | 87 | 4.35% | 3.54–5.33% |
| Planted | 1423/2160 | 93.8609% | 1,898 | 94.90% | 93.85–95.78% |

CALIBRATED refers only to this statistical procedure under the specified
distributions. Most days use a fixed-fill calculation. The simulation omits
execution uncertainty, serial dependence and changing costs. A positive-day
probability does not determine expected profit. No real trading inference or
authorization follows from these controls.

### SYN-13 private experiment history

Use the history runner for recorded synthetic work from a clean checkout.
A recorded attempt is a calibration batch, an execution study (SYN-14 through SYN-18) or a
read-only audit of the retained SYN-3 study. The calibration evidence contains all 4,000
per-trial win counts in registered seed order. A failed or interrupted
batch records its disposition, without guessing missing results. The
standalone calculation commands and test runs remain outside this log.

The first command below is for an **unused history only**. Keep each returned
head in a separate trusted location before the next attempt. For subsequent
commands supply the latest saved digest as HEAD_DIGEST. Use a non-sensitive
operator label. The audit requires the original local evidence.

```sh
uv run --locked --offline python -m tools.syn13 run SYN12 --first --actor researcher
uv run --locked --offline python -m tools.syn13 verify --head HEAD_DIGEST
uv run --locked --offline python -m tools.syn13 run SYN3_AUDIT --head HEAD_DIGEST --actor researcher
uv run --locked --offline python -m tools.syn13 status
```

Each attempt starts with an exclusive, flushed STARTED file in ignored
`runs/syn13/`. Its next file records COMPLETED, REVIEW, FAILED or ABANDONED.
Each file binds its predecessor, sequence, study pin, actor label, UTC time
and Git revision. The runner never edits an earlier event. Use one writer.
An exception exits with code 2. Check status after a failure. It reports
local structure only. Compare `before_last_attempt` with the previously
saved checkpoint and investigate any unexpected change before accepting
a new head. A pending start or REVIEW returns code 1. A successful verify
confirms history integrity against the supplied head, regardless of past
failed attempts.

If a process died after recording STARTED, confirm it has stopped before
using `python -m tools.syn13 abandon --head PENDING_DIGEST --actor reviewer`.
This appends a recovery disposition. A partial or malformed file blocks
further work. Preserve the evidence for investigation. Never reset a
registry to bypass a failure.

For a separate read-only check, supply previously retained SHA-256 digests
of the opening and completion receipts. This checks their link, the pinned
completion, the earlier receipts, inputs and exports through SYN-4. It never
opens a holdout or creates a claim.

```sh
uv run --locked --offline python -m tools.syn13 verify-holdout --opening OPENING_DIGEST --completion COMPLETION_DIGEST
```

The audit command derives the opening digest from the pinned completion.
An anchor saved after the fact cannot prove custody at opening. Local actor
labels and times are unauthenticated. A party controlling the checkout can
replace the history and local checkpoints or run elsewhere. An independently
retained head is necessary to detect rollback or consistent replacement.
No publication, external custody, strategy selection or trading is enabled.

### SYN-14 execution cost sensitivity

Registration `studies/syn14.json` at `8a89926` fixes nine fictional cases.
Use the SYN-13 runner with the last independently saved history head. On a
new checkout with no history, use `--first` in place of `--head HEAD_DIGEST`.

```sh
uv run --locked --offline python -m tools.syn13 run SYN14 --actor researcher --head HEAD_DIGEST
```

The runner publishes one temporary synthetic feed and replays the full
paired strategy, risk controls, matching and ledger in nine separate sessions.
Quantity limits of 2, 4 and 7 shares cross adverse venue offsets of 0, 1 and
4 ticks. Exit limits allow two ticks of offset throughout. Order limits and
bar ranges can clamp the actual prices. Slippage is reflected in fills and
is never subtracted a second time. Each comparison uses its own size's
zero-offset baseline. Entry totals count all entries including re-entry.

The final history event stores the cases in its JSON evidence field, with
fill details, signal times, charges, reconciliation results and changes from
baseline. A REVIEW outcome returns 1. Preserve that head for the next run.
The registered two-episode check fails for the smaller caps because the
strategy exits and re-enters. The seven-share entries fill across two bars.
Comparisons across sizes therefore include changes in timing and turnover.
This is a synthetic execution diagnostic with no parameter selection,
real-market cost estimate or historical holdout access.

### SYN-15 entry close control

Registration `studies/syn15.json` at `cd79504` pins the SYN-14 design.
Use the saved history head as above.

```sh
uv run --locked --offline python -m tools.syn13 run SYN15 --actor researcher --head HEAD_DIGEST
```

At minutes 4 and 5 the control restores the original session closes and
widens the high or low only where needed to include the close. It keeps
the shifted opens, liquidity, RSI rule and order limits. The range can
also influence fills, so this comparison cannot attribute changes solely
to the close.

The nine cases must pass the original checks, share a nonempty signal
sequence and preserve fill timing, direction and quantity across offsets
at each size. Each symbol must have one filled entry order for the full
cap, possibly split across bars, and no exit fill before minute 11.
History retains entry order counts, first exit minute and any findings.
A signal alone does not imply a fill. SYN-14 retains its REVIEW outcome.
Neither study selects a size or estimates real trading performance.

### SYN-16 matched candle ranges

Registration `studies/syn16.json` at `95de5bc` fixes nine matched pairs.
Use the last saved SYN-13 checkpoint or use `--first` for an empty history.

```sh
uv run --locked --offline python -m tools.syn13 run SYN16 --actor researcher --head HEAD_DIGEST
```

Each case replays both feeds from scratch. The restored feed uses SYN-15.
The shifted feed replaces only the closes of ALPHA and BETA at minutes
4 and 5 with the SYN-14 values. Both feeds share the same open, high,
low, volume and publication times. A mismatch in the input contract
blocks replay.

The study compares signals before the first changed close becomes
available, initial fills including partial fills, early close signals,
first exit fills and distinct filled entry orders. The registered
prediction is an exit before minute 11 only on shifted closes, with
filled re-entry only at caps 2 and 4 in that arm. The history retains
both sets of executions. Disagreements return REVIEW. This tests the
four closes together in a single fictional session. It cannot establish
the effect of an individual close or predict market performance.

### SYN-17 seven-share re-entry timing

Registration `studies/syn17.json` at `5bd547e` fixes three volumes and
three adverse price offsets on the SYN-16 shifted feed. Use the saved
SYN-13 checkpoint or `--first` for an empty history.

```sh
uv run --locked --offline python -m tools.syn13 run SYN17 --actor researcher --head HEAD_DIGEST
```

Only minute 4 volume changes on the two fictional symbols. At 10%
participation, volumes of 40, 69 and 70 allow 4, 6 and 7 shares. Each
replay links the initial and first post-exit opening signals to risk
decisions and venue orders. The trace distinguishes rejection, a fill
and cancellation before a full bar fits. The cancellation fence is
the latest time available for matching, including on orders that fill
earlier. The venue requires the entire minute to fit by this fence.

In this fixture, completing the initial order in minute 5 delays the
first exit and next entry by one minute. The next order becomes working
before the minute 9 entry cutoff, but its first candidate bar ends at
minute 10. Cancellation takes effect one second after the cutoff.
Completing the initial order in minute 4 allows re-entry in minute 8.
These checks leave strategy, timing and risk rules unchanged. They
apply only to the synthetic session.

### SYN-18 partial fill at the cancellation boundary

Registration `studies/syn18.json` at `92b9dbe` fixes three entry lifetimes
and three adverse price offsets. Use the saved SYN-13 checkpoint or
`--first` for a new history.

```sh
uv run --locked --offline python -m tools.syn13 run SYN18 --actor researcher --head HEAD_DIGEST
```

The SYN-17 volume-40 fixture fills four of seven shares in minute 4.
The next bar ends at minute 6. The synthetic venue permits a match when
the entire bar ends at or before effective cancellation. The study
moves that deadline by a microsecond in either direction and includes
exact equality. A negative `cancel_minus_bar_end_us` means cancellation
precedes the bar end. The remaining three shares should cancel only
in that case.

Each trace checks both symbols against the actual venue deadline,
acknowledged deliveries, final order status and released reservations.
Bar evaluation occurs two seconds after the bar ends. This later
evaluation must preserve eligible fills without creating duplicates.
Only synthetic study lifetimes change. This exercise establishes no
broker-specific cancellation guarantee.

### SYN maintenance after independent review

These are retrospective checks added after SYN-18. Keep the seven original
attempts and the consumed SYN-3 holdout intact. SYN-14 remains REVIEW.
The release adds regression coverage without changing trading rules,
simulation settings or registered predictions.

* The partial-exit regression limits fills to one share per minute after
  the deadline. Each side submits reductions of 4, 3 and 2 shares. The
  last order continues working after the replacement budget runs out.
  Both positions flatten. The expected incidents are EXIT_BUDGET_EXHAUSTED
  and EXIT_PREFLIGHT_FAILED on each instrument. COMPLETE describes the
  final accounts and can coexist with execution incidents.
* New SYN-14 through SYN-18 execution results retain incident names and
  require an empty list for these fixtures. Missing or unexpected incident
  evidence triggers review. SYN-16 and SYN-18 also check total entry shares
  across orders. SYN-17 requires authorization and a cutoff preventing
  a complete bar for the split-entry cases.
* If the local clock goes backwards at finalization, the history records
  the observed time in `observed_at` and uses the start time for ordering.
  The summary reports `clock_corrections`. A backward start still blocks.
  Never abandon an active writer. If abandonment wins a race, the writer
  fails and saves its conflicting outcome under
  `runs/syn13-conflicts/<start-digest>.json` for manual inspection.
  This file is outside the verified history. Keep it private.
* Each Windows job checks finished pytest IDs, including skips, against
  its assigned collection. Only successful runs emit the digest of the
  complete test-to-group mapping. The aggregate requires three matching
  nonempty digests and a successful matrix. Missing, skipped or mismatched
  jobs cannot satisfy the gate.
