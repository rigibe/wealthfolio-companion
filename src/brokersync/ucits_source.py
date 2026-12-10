"""UCITS issuer adapter, using the Companion's guarded HTTP client."""

import time
from decimal import Decimal
from typing import Any

import httpx
from ucits_etf_issuer_holdings import FundNotFound, HoldingsClient
from ucits_etf_issuer_holdings.http import Response
from ucits_etf_issuer_holdings.models import Fund

from . import lookthrough
from .xray import Constituent


class SafeTransport:
    def __init__(self, sources: lookthrough.Sources):
        self.sources = sources
        self.error: lookthrough.SourceError | None = None

    def request(self, method: str, url: str, *, params: dict[str, str] | None = None,
                json: Any = None, headers: dict[str, str] | None = None, ttl: float | None = None) -> Response:
        s = self.sources
        if s.limited:
            raise lookthrough.SourceError(s.limited)
        time.sleep(max(0.0, s._sent + lookthrough.PAUSE - time.monotonic()))
        s._sent = time.monotonic()
        try:
            with s._http.stream(method, url, params=params, json=json, headers=headers) as response:
                if response.status_code == 429:
                    s.limited = "UCITS: zu viele Anfragen (HTTP 429)."
                    self.error = lookthrough.SourceError(s.limited)
                    raise self.error
                if response.status_code >= 400 and response.status_code != 404:
                    self.error = lookthrough.SourceError(f"UCITS: HTTP {response.status_code}.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > lookthrough.ISHARES_MAX_BYTES:
                        self.error = lookthrough.SourceError("UCITS: Antwort zu groß.")
                        raise self.error
                return Response(response.status_code, bytes(data), response.headers.get("content-type", ""),
                                str(response.url))
        except httpx.HTTPError as exc:
            self.error = lookthrough.SourceError(f"UCITS: Anfrage fehlgeschlagen ({type(exc).__name__}).")
            raise self.error from exc


def convert(fund: Fund) -> tuple[Constituent, ...]:
    return tuple(Constituent(lookthrough._key(h.isin or "", h.ticker or "", "", h.name), h.name,
                             Decimal(str(h.weight)) / 100, h.country or "", h.sector or "", h.currency or "")
                 for h in fund.holdings if h.name and h.weight)


def holdings(isin: str, issuer: str, *, transport: Any) -> tuple[Constituent, ...]:
    with HoldingsClient(transport=transport) as client:
        fund = client.get(isin, issuer=issuer)
    return lookthrough._usable(convert(fund), issuer)


def _acquire(sources: lookthrough.Sources, isin: str, issuer: str) -> tuple[Constituent, ...] | None:
    """Interpret a library lookup together with errors observed by guarded transport."""
    transport = SafeTransport(sources)
    try:
        lines = holdings(isin, issuer.lower(), transport=transport)
    except FundNotFound:
        if transport.error:
            raise transport.error from None
        return None
    if issuer in {"Amundi", "Invesco"}:
        sources.note = "fund_holdings"
    return lines
