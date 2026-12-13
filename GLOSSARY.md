# Wealthfolio Companion

Wealthfolio Companion is a self-hosted, read-only collector that fetches broker and bank data and synchronises it, deduplicated, into a self-hosted Wealthfolio.

## Language

**Look-through**:
Reading an ETF's holdings list from its issuer so the fund's contents become visible in the depot. A position counts as a fund for **Look-through** only once its list is there.
_Avoid_: holdings download, fund lookup

**Exposure**:
A **Look-through**-derived share — of a company, a country, or a sector — attributed through the funds that hold it. A weight inside one fund's list is not yet an **Exposure**.
_Avoid_: weight, allocation (for the depot-level share)

**X-Ray**:
The analysis over **Look-through** lists: every company once, with its share of the depot and through which funds, its overlaps, and its cluster risks.
_Avoid_: look-through page, matrix

**Fund snapshot**:
The facts held for one depot position: whether it is a fund, where its holdings list comes from, its TER and where that TER came from, and why a list is missing when there is none.
_Avoid_: fund status dict, status keys

**Unknown booking**:
A broker event the companion cannot yet classify. The user completes what it is, and a later run books it under the same stable identity.
_Avoid_: unknown event, unclassified transaction
