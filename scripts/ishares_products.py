"""Writes ``src/brokersync/ishares_products.json``: ISIN -> iShares product number, from the country fund finders,
and ``fund_products.json``: ISIN -> Vanguard portfolio id and VanEck holdings block (issuers whose source needs an
id of its own).

Usage: python3 scripts/ishares_products.py             # asks the fund finders (acquisition.ISHARES_SCREENERS)
       python3 scripts/ishares_products.py FILE ...    # or reads answers saved before (curl -o FILE <finder>)

Every number already in the file stays (a product's number never changes; a closed fund only stops answering).
Fails when no answer named a product, so the weekly workflow says so instead of writing nothing.
"""

import json
import sys
from pathlib import Path

from brokersync import acquisition


def answers(paths: list[str], fetch_pass: acquisition.Pass):
    if paths:
        for path in paths:
            yield path, Path(path).read_bytes()
        return
    for url, data in fetch_pass.ishares_answers():
        print(f"{url[:60]}…: {len(data)} bytes", file=sys.stderr)
        yield url, data


fetch_pass = acquisition.Pass(timeout=300)
products = dict(acquisition.KNOWN)
named = 0
for source, data in answers(sys.argv[1:], fetch_pass):
    try:
        rows = json.loads(data)
    except ValueError:
        print(f"{source}: no JSON", file=sys.stderr)
        continue
    for isin, (number, _), _ in acquisition.finder_rows(rows):
        products.setdefault(isin, number)
        named += 1
if not named:
    fetch_pass.close()
    sys.exit("No fund finder answer named a product - nothing written.")
acquisition.PRODUCTS_FILE.write_text(json.dumps(dict(sorted(products.items())), indent=0) + "\n")
print(f"{len(products)} products ({len(products) - len(acquisition.KNOWN)} new) in {acquisition.PRODUCTS_FILE}")
if not sys.argv[1:]:  # the other issuers whose source needs an id of its own
    funds = {k: dict(v) for k, v in acquisition.PRODUCTS.items()}
    for issuer in ("Vanguard", "VanEck", "ARK"):
        try:
            for isin, fund in fetch_pass.finder_ids(issuer).items():
                funds.setdefault(issuer, {}).setdefault(isin, fund)
        except acquisition.SourceError as e:
            print(f"{issuer}: {e}", file=sys.stderr)
    acquisition.FUNDS_FILE.write_text(json.dumps(funds, indent=0, sort_keys=True) + "\n")
    print(f"{sum(map(len, funds.values()))} ids of other issuers in {acquisition.FUNDS_FILE}")
fetch_pass.close()
