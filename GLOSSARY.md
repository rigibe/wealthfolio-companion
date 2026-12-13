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

**List origin**:
Where a fund's list in the **Fund snapshot** came from: fetched from its issuer, a page the user saved, or a file the user uploaded.
_Avoid_: source string, status source

**Missing-list reason**:
Why a fund position has no list yet: the recorded failure, or why no automatic fetch exists for its issuer/ISIN.
_Avoid_: error key, unknown-issuer text

**Issuer breakdown**:
The whole-fund country split an issuer publishes beside the holdings list, for lists that name no per-line country.
_Avoid_: regions key

**Fallback breakdown**:
A whole-fund country or sector split from a fallback provider, used only where the issuer's own list names too little.
_Avoid_: ff fields, fallback fields

**Unknown booking**:
A broker event the companion cannot yet classify. The user completes what it is, and a later run books it under the same stable identity.
_Avoid_: unknown event, unclassified transaction

**Completion**:
What the user says an unknown booking is (its kind and the fields that kind needs), stored until the next run books it under the booking's own id.
_Avoid_: completed dict, form data

**Exchange proposal**:
A paired old-out/new-in suggestion for two unknowns that are one exchange of a position into another security, booked only when the user confirms the cost basis carried over.
_Avoid_: proposal dict, swap payload

**Cost-basis facts**:
The old position's cost-basis amount and currency for the removed shares, fetched from Wealthfolio and handed to the completion as plain values.
_Avoid_: basis tuple, swap result
