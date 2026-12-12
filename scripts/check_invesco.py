#!/usr/bin/env python3
"""Optional live check; sends only a public test ISIN to Invesco, never portfolio data."""

from decimal import Decimal

from ucits_etf_issuer_holdings import FundNotFound

from brokersync.lookthrough import SourceError, Sources
from brokersync.ucits_source import SafeTransport, invesco_holdings

ISIN = "IE000716YHJ7"  # public library contract example


def main() -> int:
    sources = Sources(timeout=15)
    transport = SafeTransport(sources)
    try:
        lines, kind = invesco_holdings(ISIN, transport=transport)
    except (FundNotFound, SourceError):
        print(f"Invesco {ISIN}: unavailable ({transport.error or 'no usable holdings'}); no data changed")
        return 1
    finally:
        sources.close()
    total = sum((line.weight for line in lines), Decimal(0))
    print(f"Invesco {ISIN}: {len(lines)} holdings ({kind} list), {total * 100:.2f}% total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
