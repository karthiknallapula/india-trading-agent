# M2.4.27 — Independent NSE intraday sources

Public documentation reviewed 30 December 2026. This is a source assessment.
No candidate has passed the rights, independence and exact-coverage checks.
No account, paid plan, acquisition or use of real reference data is approved.

## Decision

Ask ICICI Direct about Breeze first. In parallel, ask NSE Data & Analytics
whether an individual can obtain a small historical cash trade extract, its
terms and its price. Wait for written answers before paying or opening an
account. A broker can supply a second view of candles. Exchange trades could
also distinguish trading phases and allow independent construction of bars.

The comparator covers five NSE EQ symbols across 14–18 December 2026.
It expects 375 one-minute starts per instrument-day, 09:15 through 15:29 IST.
All 9,375 must be accounted for. Performance on those dates, outages,
corrections and actual completeness have not been measured for any candidate.
Published limits indicate feasibility only. Prices below cover API access.
Account costs and taxes may apply separately.

## Free access candidates

| Provider | Documented capability | Decision |
|---|---|---|
| [ICICI Direct Breeze][breeze] | Free for clients. [HistoricalChartsV2][bd] lists NSE, cash, one-minute intervals and volume. The three-year headline refers to second-level LTP. | First inquiry. Confirm equity minute depth, volume semantics, data-only access, independent upstream and private retention. |
| [FYERS Standard][fyfee] | Free for trading and demat clients. [Limits][fy] list one year of intraday history for active contracts. Prime extends NSE intraday history to 4 December 2017 at ₹499/month excluding GST. | Standard's date range fits. [API terms][ft] require written consent for database creation and copying. Obtain consent and verify minute semantics first. Prime adds no necessary depth for this week. |
| [Angel One SmartAPI][an] | Advertises free historical data for backtesting. | Reserve. Exact one-minute cash coverage, normalization, storage permission and independent origin were not established in the reviewed material. |

## Paid alternatives

| Provider | Documented capability | Decision |
|---|---|---|
| [Groww][gf] | ₹499/month plus taxes. [Backtesting][gr] documents cash OHLCV and 30 days per one-minute request. Marketing says up to three months of history while SDK documentation mentions 2020. | Both advertised ranges cover the week on paper. Ask which applies and obtain API-specific permission given the [general copying and database restrictions][gt]. |
| [DhanHQ][df] | Data API ₹499/month plus GST. [History][d5] describes five years of intraday OHLC and volume including one-minute bars. | Reserve if free routes fail. Resolve origin, rights, revision policy and auction treatment before purchase. |
| [Kite Connect][kite] | ₹500/month with [minute candles][kh]. | [Terms][kt] restrict databases and permanent copies unless permitted. Resolve retention, deletion on termination and data rights first. |
| [NSE Data & Analytics][nse] | Historical order and trade product. Individual eligibility and price for this extract require a quote. | Strongest primary-source lead. Confirm a suitable agreement, retention period, internal derivation and whether even aggregate results can be shared. |

## Why the exchange product matters

[NSE Order and Trade Specification v1.19][spec], §2.1.2, pages 14–15,
describes 82-byte cash trade records in the trim format. It distinguishes
pre-open (PO), regular (RM) and closing auction (CA). It includes symbol,
series, time in jiffies, price in paise and quantity. The layout does not
identify a separate post-close code. Ask whether those trades are present,
how they are flagged and which time convention applies. Check split files,
corrections and ordering for equal timestamps. Obtain dated ISIN mapping.
The [published undertaking][agreement] uses a company template and restricts
use and disclosure. Never assume individual eligibility or output rights.

The exchange product would require a separately validated conversion.
No provider's API response or exchange file can be passed directly to the
[offline comparator](../README.md#m2426-offline-one-minute-comparison).

## Evidence required before use

1. Record the provider, entitlement, terms version, scope, retention,
   deletion, backup, local transformation and disclosure permissions.
   Confirm a read-only retrieval route or licensed offline delivery.
2. Trace upstream trade sourcing, aggregation and corrections. Two brokers
   may share a candle vendor. A different domain alone proves nothing.
3. Verify dated ISIN and EQ series, raw INR prices, integer shares,
   start labels, opening print policy, auction boundaries, missing minutes,
   revisions and the treatment of zero-trade periods.
4. Preserve permitted originals and a transformation record with separate
   hashes. Keep the files private. If retention is prohibited, stop.
5. After authorization, compare all 25 instrument-days and investigate
   every difference. Missing minutes stay missing. Do not infer exchange
   phases by reallocating daily volume or accept a candidate automatically.

M2.4.26 checks a normalized file and a manifest. It does not authenticate
upstream lineage, prove legal rights, or verify conversion from the originals.
The independent count stays at zero pending review. A complete comparison
cannot by itself clear historical alignment or authorize strategy use.

[agreement]: https://nsearchives.nseindia.com/web/sites/default/files/inline-files/NDAL-v.2024-Historical%20Order%20and%20Trade%20Data%20Agreement.docx
[an]: https://www.angelone.in/knowledge-center/smartapi/detailed-introduction-to-smartapi
[bd]: https://api.icicidirect.com/breezeapi/documents/index.html
[breeze]: https://www.icicidirect.com/futures-and-options/api/breeze
[d5]: https://dhan.co/support/platforms/dhanhq-api/what-timeframe-data-is-available-through-dhan-s-historical-data-apis/
[df]: https://dhan.co/support/platforms/dhanhq-api/what-are-the-available-api-subscription-plans-and-how-can-i-subscribe-to-them/
[ft]: https://fyers.in/terms-and-conditions-api/
[fy]: https://support.fyers.in/portal/en/kb/articles/what-are-the-fyers-api-rate-limits-for-standard-and-prime-plans
[fyfee]: https://support.fyers.in/portal/en/kb/articles/does-fyers-charge-any-subscription-fees-for-trading-api
[gf]: https://groww.in/trade-api
[gr]: https://groww.in/trade-api/docs/python-sdk/backtesting
[gt]: https://groww.in/terms-and-conditions
[kh]: https://kite.trade/docs/connect/v3/historical/
[kite]: https://kite.trade/
[kt]: https://kite.trade/terms/
[nse]: https://www.nseindia.com/market-data/eod-historical-data-subscription
[spec]: https://nsearchives.nseindia.com//web/mediaattachment/2026-09/NSE_Hist_Order_Trade_Data_1.19_20260902144045.pdf
