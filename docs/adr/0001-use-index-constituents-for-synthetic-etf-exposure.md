# ADR 0001: Synthetic ETF exposure comes from the index constituents

Status: Accepted (Invesco index endpoint and iShares swap-line marking implemented in the
Companion's `acquisition` module)
Date: 2026-12-12

## Context

X-Ray look-through must show the economic exposure a fund delivers, not the
securities it happens to hold. For a physical ETF both coincide. For a
synthetic (swap) ETF they do not: the fund's own holdings list is the basket
of collateral held against the swap, with weights unrelated to the index.

Invesco exposes both lists per share class
(`dng-api.invesco.com/.../holdings/{index,fund}`), and the pre-library
fetcher took the index list first, then the fund's (#121). The
migration to the pinned `ucits-etf-issuer-holdings` library silently
reversed this for Invesco: its adapter reads `holdings/fund` only.

Evidence from Invesco S&P 500 UCITS ETF Acc (`IE00B3YCGJ38`, unfunded swap,
checked 2026-12-12):

- `index`: effective 2026-10-28, 503 constituents, weights rounded to 0.1
  (sum 102.99%); NVDA 7.8%, AAPL 7.5%, MSFT 5.9%, AMZN 3.7%.
- `fund`: effective 2026-12-09, 565 rows (156 at weight 0), sum 99.88%;
  NVDA 1.95%, AMZN 8.53%, AMD 5.22%. Only 238 ISINs are common to both.
- TrackInsight's look-through for the same fund (`stamp` 2026-10-31, 503
  real holdings) matches the index list (mean absolute difference over the
  top 15: 0.14 pp) and not the fund list (2.25 pp); justETF shows the
  same October snapshot.

The index files' age is a licensing constraint, not a defect: Invesco's
product pages carry "Index components data is delayed and/or limited due
to licensing restrictions applied by the index provider" for S&P DJI
products. All checked S&P DJI share classes share the same index date
(2026-10-28, e.g. Materials Select Sector `IE00B3XM3R14`), while products
on other providers are daily (FTSE All-World `IE000716YHJ7`: index and
fund both 2026-12-10, identical constituents, fund sum 98.96% with the
remainder outside the equity list). The `fund` list is not covered by the
index licence, which is why it can be daily while still being the wrong
list for exposure.

iShares is the mirror case: it has no separate index endpoint. Checked
2026-12-12, its holdings file for iShares S&P 500 Swap UCITS ETF
(`IE00BMTX1Y45`, unfunded swap, as of 2026-12-10) returns the fund's booked
positions, 694 rows summing to ~100%: one swap line (`SPTR`, "S&P 500 TOTAL
RETURN INDEX 500", +99.94418%), the 690 basket equities twice each - the
long holding and the offsetting swap leg (345 ISINs duplicated, e.g. AAPL
+4.378%/-4.378%, net ~0) - and three cash lines (~0.056%). BlackRock's own
page warns the fund seeks to track the benchmark rather than the physical
holdings shown. No index constituent appears at its index weight; naming
the swap line discloses no licensed constituent data, which is why this
file can be daily. Vendors (justETF/TrackInsight: 503 constituents, as of
2026-10-29) substitute the licensed index dataset for this file. In the
Companion today nothing recognises the `SPTR` line and no swap note is set
for iShares: the list passes `_usable`, `xray.weights()` nets the +/- pairs
by key, and what remains is a single pseudo-constituent at 99.94% (sector
Other, country US) presented without a basket warning.

## Decision

For synthetic/swap ETFs, take the **index constituents as the exposure**,
and the fund's own list only as a fallback when no usable index list
exists. This applies to Invesco's `holdings/index` endpoint first; the
same principle already marks Amundi lists as baskets (`note: fund_holdings`)
instead of presenting them as exposure. Where an issuer publishes no index list
(iShares), the booked swap file must at least be marked as a basket and
never presented, row by row, as if it were the index.

## Consequences

- An index list may be weeks old and weights may be rounded (sums above
  100%); `_usable` (0.5 to 1.1 of stated weight) already accommodates
  this. Staleness imposed by the index licence is accepted, never treated
  as a fetch failure.
- For physical ETFs the choice barely matters (index and fund lists are
  near-identical), so index-first is safe there too.
- **Implementation gap:** at the pinned library version Invesco is read
  through `holdings/fund` only, so the Companion overrides that one
  fetcher (in acquisition's `Pass.fetch`): `holdings/index` first, and
  `holdings/fund` only when no usable index list answers (the pre-library
  order). A fund-list result keeps the `note: fund_holdings` basket
  warning; an index list carries none. The same change belongs upstream
  in the library eventually - a pinned-library bump must not silently
  revert this override. (Checked 2026-12-12 on the IT/UK/DE product
  pages: the holdings export is no separate source - with template
  download off, the browser builds the file from these same `dng-api`
  answers, the `holdings/index` table ("Top 10 Exposure") and the
  `holdings/fund` table ("View Basket Constituents"). More decimals in
  such a file are the fund list's formatting, not new precision in the
  index list, whose 1-dp weights are the licence's rounding.) For
  iShares there is no
  index endpoint to prefer: closing that part meant recognising the `SPTR`
  swap line and marking the list `note: swap` (the +/- basket pairs already
  net out in `xray.weights()`), until a licensed constituent source exists.
  Implemented in acquisition: a list whose swap-index line (ticker `SPTR`, or
  a total-return-index name) carries more than half the weight is marked
  `note: swap`; the rows are kept unchanged.
- Country/sector attribution of index lists is coarse (the Invesco file
  carries name, ISIN and weight only); that is unchanged from the fund
  list and needs no new source.

## Alternatives considered

- **Fund list only** (current library behaviour): fresh daily, but it is
  the collateral basket; country, sector and overlap results would be
  wrong for every Invesco swap fund. Rejected.
- **Third-party look-through data** (e.g. TrackInsight): correct exposure
  and unrounded weights, but month-end stamps, a WAF-gated web API, its
  own sector taxonomy, and licensing that does not permit embedding.
  Rejected as a runtime source; useful as an external cross-check.
- **Reconstruct from a physical ETF on the same index** (another issuer's
  S&P 500 fund): daily data, but a proxy for a different fund and a
  cross-issuer dependency for one share class. Rejected.
