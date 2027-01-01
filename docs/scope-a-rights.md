# M2.5.12 | Scope A rights review

Reviewed 1 January 2027 UTC for personal offline engineering on one
authorized PC. This is a public-source assessment. The operator must
check the agreement and amendments that actually applied at collection
and apply today. The public sample cannot establish those facts.

**Decision.** Private research on the two Upstox historical candle
archives is supported under the published API policy. There is a basis
for keeping private quality records and daily instrument observations.
Continued use after loss of access and applicable deletion duties remain
unresolved. Keep the Scope A decision unsigned. This review grants no
release, external access, historical acceptance, M3 or trading authority.

## What the sources establish

1. [API Usage Policy](https://upstox.com/developer/api-documentation/api-usage-policy/),
   sections on exchange licences and market data usage. An account is
   required. Private analysis, local storage, long-term retention of raw
   and normalized API market data with no retention limit, and private
   backtesting are expressly allowed. Private use through Upstox APIs
   requires no separate exchange licence. No redistribution or third-party
   access. Do not extend this finding to independent NSE files or Breeze.
2. [Analytics Token](https://upstox.com/developer/api-documentation/analytics-token/),
   supported APIs and restrictions. Historical Data is included. The
   read-only token expires after one year and can be revoked. Its validity
   period does not supply an archive deletion deadline.
3. [18 November reply](https://community.upstox.com/t/18014/3)
   covers private NSE cash-equity OHLCV storage and statistical research.
   [28 December reply](https://community.upstox.com/t/19658/2),
   points 1 and 3, confirms no extra entitlement for private retention and
   recommends saving the instrument file daily. Both replies predate the
   fixed pilot's reported captures. They corroborate general practice.
   Neither authenticates a specific account or promises post-closure use.
4. [Instruments](https://upstox.com/developer/api-documentation/instruments/)
   lists the NSE file and daily refresh. This is an Upstox asset download.
   The refresh schedule gives neither a retention limit nor a deletion
   rule. Saving daily snapshots is supported by source 3. Indefinite
   retention of this file and normalized extracts needs confirmation.
5. [Website terms and privacy policy](https://upstox.com/terms-of-use-and-privacy-policy/),
   website use, trademarks and copyright, changes and prohibited actions.
   The site reserves ownership, restricts reproduction and commercial or
   public use, and allows access termination for noncompliance. The privacy
   section concerns Upstox's handling of customer information. Its deletion
   rules cannot be entered as a client's market-data deletion schedule.
6. [Public forms](https://upstox.com/forms/),
   [individual sample](https://assets.upstox.com/website/forms/individual-account-opening-form.pdf)
   PDF pages 1 and 19, and
   [securities rules](https://assets.upstox.com/website/forms/rules-and-regulations-securities-page.pdf)
   PDF page 8, clauses 27–29. The sample acknowledges separate general
   trading terms, policies and client documents. Clause 28 preserves
   obligations and rights relating to earlier transactions. It does not
   specifically address the survival of API data rights or purging private
   copies. Check the actual account package and developer terms privately.

## Mapping the 14 outstanding worksheet requirements

Each cell describes the evidence needed for one input. The same general
source can support multiple rows. The two candle rows have two gaps each.
The report and snapshot have five each. A combined retention/deletion
code can require several facts. No field is closed by this document alone.

| Input | Entitlement | Processing | Storage | Terms | Retention and deletion |
| --- | --- | --- | --- | --- | --- |
| Minute history | Verify personal account and authorized Historical Data access at receipt | Already suggested | Already suggested | Retained API article | Keep documented open-ended basis. Determine deletion triggers |
| Native five-minute | Same check at its own receipt | Already suggested | Already suggested | Same article | Same unresolved deletion question |
| Baseline | Link the generating run to authorized source access | Private quality analysis supported by inference | Private local use only, check actual controls | API policy plus documented rationale for derived output | Confirm continuing use and deletion of derived reports |
| Instrument snapshot | Verify official file and permitted private use at acquisition | Daily research snapshots supported by the December reply | Confirm private local handling | Retain instrument evidence and applicable terms | Confirm scope, duration and deletion for the file and extracts |

The [baseline writer](../trading/data/connectivity/__main__.py) records a
local run, receipt, host, API version, response metadata and a
[quality report](../trading/data/quality_report.py). The schema-4
[validator](../trading/data/pilot_review/baseline.py) checks the report
against a restricted structure. This report contains identifiers, request
paths, fingerprints, times, counts and flags. It omits raw candle bodies.
Generating it is consistent with private analysis. Keep it under the same
private controls as its source. Its local origin gives no permission to
publish it or assume perpetual use.

## Evidence and next decision

* **Local check.** Reuse a dated account activation or developer console
  record and capture receipts for the relevant account and interval. Check
  current standing, restrictions, any revocation notices and the actual
  terms accepted at the time. Record only a non-secret reference and the
  verified scope in the private worksheet. Never submit keys, account
  documents or raw market data here. A successful download proves technical
  access only. The public evidence gives no reason to buy another plan.
* **Storage check.** Confirm operator-only access and exclude sync, shared
  folders and unapproved backups. A local path alone cannot demonstrate
  this. Where the evidence supports it, use PRIVATE_ENGINEERING and
  PRIVATE_LOCAL. Never infer independent reviewer access.
* **Provider check.** If the actual terms and existing correspondence are
  silent, ask once about survival or deletion after token expiry, revocation,
  account closure or a provider instruction, and whether coverage extends
  to the diagnostic and raw/normalized instrument snapshots. Request the
  applicable clauses and effective dates. Record any distinction between
  retaining copies and continuing to process them.
* **Recheck.** Keep the previous forms unchanged. Complete only supported
  fields under rows in the private provenance worksheet. Retain primary
  evidence locally, separately from this analysis. An unknown obligation
  stays blank. Never enter a guessed deadline or a placeholder to pass a
  required text field. For contrary or time-limited terms stop the assisted
  path and review the applicable restriction before any further use.
  Follow M2.5.11 check-provenance when evidence changes. A structural pass
  still requires external verification, authenticated trust, policy and
  plan receipts, reproduction, dispositions and owner sign-off.

The maximum Scope A outcome is SINGLE_SOURCE_REVIEWED. Independent minute
comparison and reviewer permissions remain separate Scope B questions.
