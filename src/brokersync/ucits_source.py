"""UCITS issuer adapter, using the Companion's guarded HTTP client.

Invesco is the exception (ADR 0001): the pinned library reads ``holdings/fund`` only, which for a
swap ETF is the collateral basket, not the exposure. ``invesco_holdings`` therefore asks the same
endpoint's ``holdings/index`` first and falls back to ``holdings/fund`` when no usable index list
exists, like the pre-library fetcher did.
"""

import html
import json
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from ucits_etf_issuer_holdings import FundNotFound, HoldingsClient
from ucits_etf_issuer_holdings.http import Response
from ucits_etf_issuer_holdings.models import Fund

from . import lookthrough
from .xray import Constituent

INVESCO = "https://dng-api.invesco.com/cache/v1/accounts/en_GB/shareclasses/{isin}/holdings/{kind}"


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


def _invesco_rows(rows: list) -> tuple[Constituent, ...]:
    """Constituents from one Invesco answer (the library adapter's fields, weights in percent)."""
    lines: list[Constituent] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        try:
            weight = Decimal(str(row.get("weight")))
        except InvalidOperation:
            continue
        if not weight.is_finite() or not weight:  # a fund list carries zero-weight basket rows
            continue
        name = html.unescape(str(row["name"]))
        lines.append(Constituent(lookthrough._key(str(row.get("isin") or ""), "", "", name), name, weight / 100,
                                 "", "", str(row.get("currency") or "")))
    return tuple(lines)


def _invesco_kind(isin: str, kind: str, transport: Any) -> tuple[Constituent, ...] | None:
    """One Invesco list (`index` or `fund`); None when the answer is no list - the caller falls back."""
    response = transport.request("GET", INVESCO.format(isin=isin, kind=kind), params={"idType": "isin"})
    if response.status != 200:
        return None
    try:
        data = json.loads(response.content)
    except ValueError:
        return None
    rows = data.get("holdings") if isinstance(data, dict) else None
    return _invesco_rows(rows) if isinstance(rows, list) else None


def invesco_holdings(isin: str, *, transport: Any) -> tuple[tuple[Constituent, ...], str]:
    """The index constituents as the exposure (ADR 0001), else the fund's own list as `fund`.

    A list that does not look complete (`_usable`) does not count as the index list - the fund list
    is tried instead; when both are missing the ISIN is not listed at Invesco (`FundNotFound`, with
    `transport.error` carrying a refusal like HTTP 406 for the caller to surface).
    """
    for kind in ("index", "fund"):
        lines = _invesco_kind(isin, kind, transport)
        if not lines:
            continue
        try:
            return lookthrough._usable(lines, "invesco"), kind
        except lookthrough.SourceError:
            if kind == "fund":
                raise
    raise FundNotFound(isin, {"invesco": "no holdings index or fund list"})


def holdings(isin: str, issuer: str, *, transport: Any) -> tuple[Constituent, ...]:
    if issuer == "invesco":
        return invesco_holdings(isin, transport=transport)[0]
    with HoldingsClient(transport=transport) as client:
        fund = client.get(isin, issuer=issuer)
    return lookthrough._usable(convert(fund), issuer)


def _acquire(sources: lookthrough.Sources, isin: str, issuer: str) -> tuple[Constituent, ...] | None:
    """Interpret a library lookup together with errors observed by guarded transport."""
    transport = SafeTransport(sources)
    try:
        if issuer == "Invesco":  # ADR 0001: index constituents first, the fund list only as fallback
            lines, kind = invesco_holdings(isin, transport=transport)
            sources.note = "fund_holdings" if kind == "fund" else ""
            return lines
        lines = holdings(isin, issuer.lower(), transport=transport)
    except FundNotFound:
        if transport.error:
            raise transport.error from None
        return None
    if issuer == "Amundi":
        sources.note = "fund_holdings"
    return lines
