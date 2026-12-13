#!/usr/bin/env python3
"""Optional live check; sends only a public test ISIN to Invesco, never portfolio data."""

from decimal import Decimal

from brokersync.acquisition import ListNote, NoSource, Pass, SourceError

ISIN = "IE000716YHJ7"  # public library contract example


def main() -> int:
    fetch_pass = Pass(timeout=15)
    try:
        result = fetch_pass.fetch(ISIN, by="Invesco")
    except NoSource:
        print(f"Invesco {ISIN}: unavailable (no usable holdings); no data changed")
        return 1
    except SourceError as e:
        print(f"Invesco {ISIN}: unavailable ({e}); no data changed")
        return 1
    finally:
        fetch_pass.close()
    kind = "fund" if result.note is ListNote.FUND_HOLDINGS else "index"
    total = sum((c.weight for c in result.constituents), Decimal(0))
    print(f"Invesco {ISIN}: {len(result.constituents)} holdings ({kind} list), {total * 100:.2f}% total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
