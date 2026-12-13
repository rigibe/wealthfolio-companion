"""Issuer acquisition: one guarded transport for every holdings fetch.

A ``Pass`` is one look-through pass: it owns the HTTP client, the pacing timestamp and the
rate-limit latch. ``Pass.fetch`` returns everything a caller needs about one fund as a
``FetchResult`` — constituents, source, note, TER and fund country — never as mutable side
fields read after the fact.

Direct fetches (the iShares fund finder, Finanzfluss, the finder-id lookups) and fetches through
the pinned ``ucits-etf-issuer-holdings`` library share the one transport below; the library is an
internal adapter detail, reached only through ``_LibraryTransport``. The transport's mechanism is
single (``_send``: pacing, the 429 latch, streaming), but its two caps are deliberately per-edge
policy, defined together at ``MAX_BYTES``/``LIBRARY_MAX_BYTES``: the direct edge reads at most 20 MiB
as it always has, the library edge at most 50 MiB (large iShares documents), so neither edge's
effective cap changes — see the comment there for why they stay ununified.

Invesco is read from its index list first (ADR 0001): the pinned library reads ``holdings/fund``
only, which for a swap ETF is the collateral basket, so the index endpoint is asked first and the
fund list is only the fallback, marked ``note: fund_holdings``. An iShares list whose swap-index
line dominates is marked ``note: swap`` instead of being presented as index exposure.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
from ucits_etf_issuer_holdings import HoldingsClient
from ucits_etf_issuer_holdings.errors import FundNotFound
from ucits_etf_issuer_holdings.http import Response
from ucits_etf_issuer_holdings.models import Fund

from .assets import valid_isin
from .xray import Constituent

log = logging.getLogger(__name__)

HOSTS = ("www.ishares.com", "www.blackrock.com", "etf.dws.com", "etf.deutsche-am.com", "www.ssga.com",
         "www.amundietf.de", "www.de.vanguard",
         "dng-api.invesco.com", "www.vanguard.co.uk", "www.vaneck.com", "europe.ark-funds.com",
         "fundcentres.lgim.com", "fundcentres.landg.com", "hanetf.com", "www.finanzfluss.de")
BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
# One guarded transport (``Pass._send`` below), two response-size caps — deliberately not unified into
# one value. The *mechanism* cannot diverge: every request, direct or through the pinned library, is
# paced, 429-latched and streamed against its cap by that one method. The two *values* are per-edge
# policy preserved from before this module existed: direct fetches have always read at most 20 MiB,
# the library path at most 50 MiB (large iShares SpreadsheetML documents need it). Unifying down to
# 20 MiB would refuse those large library documents; unifying up to 50 MiB would loosen every direct
# fetch. Changing either value is a behaviour decision per edge, not a refactor of the transport.
MAX_BYTES = 20 * 1024 * 1024  # the direct edge's cap
LIBRARY_MAX_BYTES = 50 * 1024 * 1024  # the library edge's cap (was ISHARES_MAX_BYTES: every library request)
PAUSE = 1.5  # seconds between two requests to an issuer: iShares answers a burst with HTTP 429
UCITS_ISSUERS = frozenset({"iShares", "Xtrackers", "SPDR", "Amundi", "Invesco", "Vanguard"})
INVESCO = "https://dng-api.invesco.com/cache/v1/accounts/en_GB/shareclasses/{isin}/holdings/{kind}"


class SourceError(Exception):
    """The source answered, but not with a usable holdings list; the text is shown on the page."""


class NoSource(Exception):
    """No source knows this ISIN (a stock, or a fund of another issuer): upload only."""


class _Refused(SourceError):
    """The pass is rate-limited: no request was issued. The library edge does not record this as
    its own error, so a blocked follow-up lookup reads as not-found, as it always has."""


class _Failed(SourceError):
    """A request was issued and failed (429, oversize or unreachable); the library edge records it."""


def constituent_key(isin: str, ticker: str, exchange: str, name: str) -> str:
    """A constituent's key: its ISIN when valid, else ticker and exchange, else its name."""
    code = isin.strip().upper()
    # shortcut: without an ISIN, funds of different issuers only meet by ticker or name; OpenFIGI later.
    return code if len(code) == 12 and code.isalnum() and valid_isin(code) else (
        f"{ticker}:{exchange}".upper() if ticker else name.strip().upper())


def _usable(lines: tuple[Constituent, ...], source: str) -> tuple[Constituent, ...]:
    """The completeness gate: at least 5 lines and 0.5–1.1 of stated weight (licence-delayed,
    rounded index lists included). Uploads are not gated."""
    total = sum((c.weight for c in lines), Decimal(0))
    if len(lines) < 5 or not Decimal("0.5") <= total <= Decimal("1.1"):
        raise SourceError(f"{source}: unvollständige Positionsliste ({len(lines)} Zeilen, {total * 100:.0f} %).")
    return lines


def _from_library(fund: Fund) -> tuple[Constituent, ...]:
    """Constituents from a library result; weights come in percent, zero-weight lines are dropped."""
    return tuple(Constituent(constituent_key(h.isin or "", h.ticker or "", "", h.name), h.name,
                             Decimal(str(h.weight)) / 100, h.country or "", h.sector or "", h.currency or "")
                 for h in fund.holdings if h.name and h.weight)


def _is_swap_line(line: Constituent) -> bool:
    """A swap-index line: ticker ``SPTR`` (its key is ``SPTR`` or ``SPTR:<exchange>``), or a name
    naming a total-return index — whichever field the source supplied.

    Both arms are ADR 0001's evidence, not a guess: the checked iShares swap file
    (``IE00BMTX1Y45``, 2026-12-12) names its one swap line ``SPTR`` / "S&P 500 TOTAL RETURN INDEX 500"
    at +99.94418 %. The name arm exists because the library may supply no ticker for that line — then
    its key is the upper-cased name, never ``SPTR`` — and because a total-return index is not a security
    a physical fund holds, so a dominant line named so is the swap index either way. Dominance itself
    is the guard (see ``_is_swap_list``): a named line carrying at most half the weight marks nothing.
    """
    return line.key == "SPTR" or line.key.startswith("SPTR:") or "TOTAL RETURN INDEX" in line.name.upper()


def _is_swap_list(lines: tuple[Constituent, ...]) -> bool:
    """An iShares list is a swap basket when a swap-index line dominates it: one swap-index line
    (see ``_is_swap_line``) carries more than half the fund's stated weight. Its offsetting basket
    pairs already net out in the weight computation; this only marks the list."""
    return any(line.weight > Decimal("0.5") and _is_swap_line(line) for line in lines)


# The fields that carry the TER in percent (#142): iShares' screener has "ter" ("-" when empty) and "ter_ocf", SPDR's
# fund finder "ter" as ["0,30%", 0.3], Amundi's product API the characteristic "TER".
TER_FIELDS = ("ter", "ter_ocf", "onGoingCharges", "fees", "totalExpenseRatio")


def _ter(row: dict) -> Decimal | None:
    """The TER of a fund finder row as a share, if one of ``TER_FIELDS`` holds a plausible percentage."""
    for key in TER_FIELDS:
        value = row.get(key)
        if isinstance(value, dict):  # {"r": 0.2, "d": "0.20"}: raw and display value
            value = value.get("r", value.get("raw", value.get("d")))
        if isinstance(value, list):  # ["0,30%", 0.3]: display and raw value
            value = value[-1] if value else None
        try:
            number = Decimal(str(value).replace("%", "").replace(",", ".").strip())
        except InvalidOperation:
            continue
        if number.is_finite() and 0 <= number <= 3:
            return number / 100
    return None


# Finanzfluss: every ETF's page names its TER in the page's FAQ data ("… hat eine Gesamtkostenquote (TER) von 0,22%") -
# the TER of a fund whose issuer lists none (Xtrackers, Invesco, Vanguard, VanEck, UBS, …), by ISIN.
FINANZFLUSS = "https://www.finanzfluss.de/informer/etf/{isin}/"
FINANZFLUSS_TER = re.compile(r"Gesamtkostenquote \(TER\) von (\d+(?:,\d+)?)\s*%")
# The same page breaks the fund down: countries (ISO code, weight in %) and its own industries (German name, weight).
FINANZFLUSS_COUNTRY = re.compile(r'sr-only[^>]*>([A-Z]{2})</span>.*?<progress[^>]*\svalue="([\d.]+)"', re.S)
FINANZFLUSS_SECTOR = re.compile(r'class="label[^"]*">([^<]+)</div>.*?<progress[^>]*\svalue="([\d.]+)"', re.S)
# Finanzfluss' industries -> GICS sector, by the first word part that matches (checked in this order); a name none
# matches stays unassigned and is listed under "Ohne passende Kategorie".
FINANZFLUSS_SECTORS = (
    (("kommunikationsgerät", "halbleiter", "software", "hardware", "it-", "elektron", "technologie"),
     "Information Technology"),
    (("bank", "versicher", "kredit", "finanz", "kapitalm", "börse", "vermögensverwalt"), "Financials"),
    (("pharma", "biotech", "medizin", "gesundheit", "life science", "biowissenschaft"), "Health Care"),
    (("lebensmittel", "getränk", "tabak", "haushalt", "körperpflege", "basiskonsum", "drogerie"), "Consumer Staples"),
    (("fahrzeug", "automob", "zykl", "einzelhandel", "hotel", "restaurant", "freizeit", "bekleid", "luxus",
      "gebrauchsg", "verbraucherdienst"), "Consumer Discretionary"),
    (("medien", "telekom", "unterhaltung", "kommunikation"), "Communication Services"),
    (("baustoff", "chemi", "metall", "bergbau", "rohstoff", "verpack", "papier", "material", "stahl", "gold"),
     "Materials"),
    (("öl", "gas", "energie", "kohle"), "Energy"),
    (("versorg", "strom", "wasser"), "Utilities"),
    (("immobil", "reit"), "Real Estate"),
    (("industrie", "luft", "raumfahrt", "verteidigung", "maschinen", "transport", "logistik", "bau", "elektrische",
      "investitionsg", "gewerbl", "dienstleist"), "Industrials"))


def _gics(name: str) -> str:
    lower = name.lower()
    return next((sector for parts, sector in FINANZFLUSS_SECTORS if any(p in lower for p in parts)), name)


def finanzfluss_page(page: str) -> dict:
    """TER, countries and industries of a Finanzfluss ETF page; the industries as GICS sectors where one fits."""
    def block(start: str, end: str) -> str:
        i = page.find(start)
        j = page.find(end, i + 1) if i >= 0 else -1
        return page[i:j] if i >= 0 and j > i else ""

    ter = _ter({"ter": m.group(1)}) if (m := FINANZFLUSS_TER.search(page)) else None
    regions = [[code, str(Decimal(w) / 100)] for code, w in FINANZFLUSS_COUNTRY.findall(block(">Länder", ">Regionen"))]
    sectors = [[_gics(html.unescape(name).strip()), str(Decimal(w) / 100)]
               for name, w in FINANZFLUSS_SECTOR.findall(block(">Branchen", ">Anlageklassen"))]
    return {"ter": ter, "regions": regions, "sectors": sectors}


# Issuer identifiers used by the product-list renewal script.
VANGUARD = "https://www.vanguard.co.uk/gpx/graphql"
VANGUARD_HEADERS = {"X-Consumer-ID": "uk2"}  # the consumer the site's own pages send
VANGUARD_IDS = ('query($portIds: [String!]!) { funds(portIds: $portIds) { portId profile { '
                'identifiers(altIds: ["ISIN"]) { altIdCode altIdValue } } } }')
VANECK = "https://www.vaneck.com"
VANECK_LIST = VANECK + "/de/de/factsheets/etfs/"
VANECK_PAGE = VANECK + "/de/de/anlagen/{slug}/positionen/"
ARK = "https://europe.ark-funds.com"
ARK_LIST = ARK + "/de/funds/"

# The fund finder's data: {portfolioId: {isin, productPageUrl, fundName, ...}} for every product the country's site
# sells. A product has the same number on every site; since the German and UK sites were rebuilt (10/2026) only some
# countries still answer, and each lists other funds - asked in turn until one knows the ISIN. The German site's new
# product list reads the same rows from a screener server (first: it also lists the German-domiciled (DE) funds).
ISHARES_SCREENERS = (
    "https://www.ishares.com/varnish-api/blk-product-screener-server/api/v1/product-screener/product-data"
    "?country=de&language=de&siteName=de-ishares-v2&userType=individual",
    *(f"https://www.ishares.com/{site}/product-screener/product-screener-v3.1.jsn?dcrPath=/templatedata/config/"
    f"product-screener-v3/data/{data}/product-screener/ishares-product-screener-backend-config"
    "&siteEntryPassthrough=true"
    for site, data in (("nl/particuliere-belegger/nl", "nl/nl"), ("it/investitore-privato/it", "it/it"),
                       ("es/inversor-particular/es", "es/es"), ("uk/individual/en", "en/uk"))))
# The page's name after the number is optional: links often end at the number (.../produkte/308858/).
PRODUCT_PATH = re.compile(r"/(?:products|produkte)/(\d{4,8})(?:/([a-z0-9-]{3,120}))?")


def _product(m: re.Match) -> tuple[str, str]:
    # Any name serves: the export finds the list by the number (``holdings`` like the reference implementation).
    return m.group(1), m.group(2) or "holdings"


def _raw(value):
    """The fund finder's value: plain, or {"d": shown, "r": raw} like its numbers."""
    return (value.get("r") or value.get("d")) if isinstance(value, dict) else value


def finder_rows(rows: object) -> Iterator[tuple[str, tuple[str, str], dict]]:
    """ISIN, product (number, page name) and the row of every product in a fund finder's answer: the number from
    the page link, else ``portfolioId``, else the list's key."""
    for key, row in rows.items() if isinstance(rows, dict) else ():
        code = _raw(row.get("isin")) if isinstance(row, dict) else None
        if not isinstance(code, str):
            continue
        m = PRODUCT_PATH.search(str(_raw(row.get("productPageUrl")) or ""))
        number = str(_raw(row.get("portfolioId")) or key)
        if m or re.fullmatch(r"\d{4,8}", number):
            yield code.strip().upper(), _product(m) if m else (number, "holdings"), row


# ISIN -> product number of every iShares fund the fund finders listed, shipped with the release
# (scripts/ishares_products.py, renewed weekly by .github/workflows/ishares-products.yml): no container has to
# read the finders' megabytes for a fund in it. A number never changes, so the file only grows.
PRODUCTS_FILE = Path(__file__).with_name("ishares_products.json")
KNOWN: dict[str, str] = json.loads(PRODUCTS_FILE.read_text()) if PRODUCTS_FILE.exists() else {}
# The same for other issuers whose source needs an id of their own: {issuer: {ISIN: id}} (Vanguard's portfolio ids).
FUNDS_FILE = Path(__file__).with_name("fund_products.json")
PRODUCTS: dict[str, dict[str, str]] = json.loads(FUNDS_FILE.read_text()) if FUNDS_FILE.exists() else {}


def _only_sources(request: httpx.Request) -> None:
    if request.url.scheme != "https" or request.url.host not in HOSTS:
        raise httpx.UnsupportedProtocol(f"Anfrage an {request.url.host} abgelehnt")


class ListNote(StrEnum):
    """What kind of list a fetch returned, as the stored ``note`` names it: ``PLAIN`` for a plain
    holdings list, ``FUND_HOLDINGS`` for a fund's own (basket) list and ``SWAP`` for an iShares list
    recognised as a swap basket. String-valued so it compares equal to the stored spellings, but the
    closed set is the type: acquisition only ever produces these three. The stored meta and the X-Ray
    addon contract keep the plain strings — the snapshot stores ``note.value`` and the addon maps back
    (see ``fund_snapshot.PositionFacts`` for the legacy spellings that pass through untouched)."""

    PLAIN = ""
    FUND_HOLDINGS = "fund_holdings"
    SWAP = "swap"


@dataclass(frozen=True)
class FetchResult:
    """One fund's fetch, whole: what the list is and where it comes from. ``ter`` is a share
    (0.002 = 0.20 %); ``fund_country`` is the one country a single-country fund's issuer names, as it
    names it."""
    constituents: tuple[Constituent, ...]
    source: str
    note: ListNote = ListNote.PLAIN
    ter: Decimal | None = None
    fund_country: str | None = None

    def __post_init__(self) -> None:
        # A plain string is coerced (tests and older callers spell the stored value); anything else
        # is a programming error the boundary refuses rather than storing.
        object.__setattr__(self, "note", ListNote(self.note))


@dataclass(frozen=True)
class PassSummary:
    """What a finished pass has to report about itself, returned as one value by ``Pass.summary``
    instead of being read off mutable pass fields after the fact. ``finder_error`` is why the iShares
    fund finder gave no products this pass (``""`` when it answered, or was never asked): an unknown
    ISIN may still be an iShares'."""

    finder_error: str = ""


class _LibraryTransport:
    """The pinned library's transport, on the pass's guarded client. Keeps the library edge's
    error shape: a failure status is recorded in ``error`` and still returned as a ``Response`` for
    the library to classify; the pass resurfaces ``error`` only when the library finds nothing."""

    def __init__(self, passed: Pass):
        self._pass = passed
        self.error: SourceError | None = None

    def request(self, method: str, url: str, *, params: dict[str, str] | None = None,
                json: Any = None, headers: dict[str, str] | None = None, ttl: float | None = None) -> Response:
        try:
            status, data, content_type, final_url = self._pass._send(
                method, url, params=params, json_body=json, headers=headers, max_bytes=LIBRARY_MAX_BYTES,
                limited_text="UCITS: zu viele Anfragen (HTTP 429).", oversize_text="UCITS: Antwort zu groß.",
                unreachable=lambda e: f"UCITS: Anfrage fehlgeschlagen ({type(e).__name__}).")
        except _Refused:
            raise
        except _Failed as e:
            self.error = e
            raise
        if status >= 400 and status != 404:
            self.error = SourceError(f"UCITS: HTTP {status}.")
        return Response(status, data, content_type, final_url)


class Pass:
    """One look-through pass's issuer access: the guarded client, pacing and rate-limit state,
    and the iShares finder facts read once a pass. ``pause=None`` reads the module ``PAUSE`` at
    request time."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None, timeout: float = 60.0,
                 pause: float | None = None):
        # Redirects only to the sources themselves; a browser's name, or the issuers' CDN refuses.
        self._http = httpx.Client(timeout=timeout, transport=transport, follow_redirects=True,
                                  headers={"User-Agent": BROWSER, "Accept": "*/*"},
                                  event_hooks={"request": [_only_sources]})
        self._pause = pause
        self._ishares: dict[str, tuple[str, str]] | None = None
        self._finder_ok = False  # one fund finder answered with products this pass
        self._known_ter: dict[str, Decimal] = {}
        self._known_country: dict[str, str] = {}  # iShares' fund finder: the one country a fund invests in
        self._finder_error = ""  # why the fund finder gave no products this pass; reported via summary()
        self._limited = ""  # an issuer said "too many requests" (429): nothing more is asked this pass
        self._sent = 0.0

    def close(self) -> None:
        self._http.close()

    def summary(self) -> PassSummary:
        """The pass's completion summary: what the caller records about the pass as a whole. This is
        the only way the finder outcome leaves the pass — no caller reads its mutable fields."""
        return PassSummary(self._finder_error)

    # ── the single guarded transport ──────────────────────────────────────────

    def _send(self, method: str, url: str, *, params: dict[str, str] | None = None, json_body: Any = None,
              headers: dict[str, str] | None = None, max_bytes: int, limited_text: str, oversize_text: str,
              unreachable) -> tuple[int, bytes, str, str]:
        """One request, paced and capped, streamed. Returns (status, body, content type, final
        url); the edges map the status. A 429 latches the pass — further requests are refused
        without issuing — and every failure raises with the edge's own message."""
        if self._limited:
            raise _Refused(self._limited)
        pause = PAUSE if self._pause is None else self._pause
        time.sleep(max(0.0, self._sent + pause - time.monotonic()))
        self._sent = time.monotonic()
        try:
            with self._http.stream(method, url, params=params, json=json_body, headers=headers) as r:
                if r.status_code == 429:
                    self._limited = limited_text
                    raise _Failed(limited_text)
                data = bytearray()  # not bytes +=: that copies the whole buffer for every chunk
                for chunk in r.iter_bytes():
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise _Failed(oversize_text)
                return r.status_code, bytes(data), r.headers.get("content-type", ""), str(r.url)
        except httpx.HTTPError as e:
            raise _Failed(unreachable(e)) from e

    def _get(self, url: str, source: str, body: dict | None = None, headers: dict | None = None,
             *, max_bytes: int | None = None) -> bytes | None:
        """The body, or None for 404; read no more than ``MAX_BYTES``. Requests are spaced by
        ``PAUSE``; after a 429 none is sent this pass."""
        limit = MAX_BYTES if max_bytes is None else max_bytes
        status, data, _, _ = self._send(
            "POST" if body else "GET", url, json_body=body, headers=headers, max_bytes=limit,
            limited_text=(f"{source}: zu viele Anfragen (HTTP 429) - beim nächsten Abruf wird wieder "
                          "gefragt."),
            oversize_text=f"{source}: Antwort größer als {limit // 1024 // 1024} MB",
            unreachable=lambda e: f"{source} ist nicht erreichbar ({type(e).__name__}).")
        if status == 404:
            return None
        if status >= 400:
            raise SourceError(f"{source}: HTTP {status}")
        return data

    # ── holdings ──────────────────────────────────────────────────────────────

    def fetch(self, isin: str, *, by: str = "") -> FetchResult:
        """The fund's constituents from its issuer, by ISIN, with its source, note, TER and fund
        country. Raises ``NoSource`` when no source knows the ISIN, ``SourceError`` when a source
        answered without a usable list."""
        if by not in UCITS_ISSUERS or not valid_isin(isin):
            raise NoSource(isin)
        lines: tuple[Constituent, ...]
        if by == "Invesco":  # ADR 0001: index constituents first, the fund list only as fallback
            got = self._fetch_invesco(isin)
            if got is None:
                raise NoSource(isin)
            lines, note = got
        else:
            fetched_lines = self._fetch_library(isin, by)
            if fetched_lines is None:
                raise NoSource(isin)
            lines = fetched_lines
            note = ListNote.FUND_HOLDINGS if by == "Amundi" else (
                ListNote.SWAP if by == "iShares" and _is_swap_list(lines) else ListNote.PLAIN)
        ter, fund_country = self._finder_snapshot(isin)
        return FetchResult(lines, by, note, ter, fund_country)

    def _fetch_library(self, isin: str, issuer: str) -> tuple[Constituent, ...] | None:
        """Interpret a library lookup together with errors observed by the guarded transport."""
        transport = _LibraryTransport(self)
        try:
            with HoldingsClient(transport=transport) as client:
                fund = client.get(isin, issuer=issuer.lower())
        except FundNotFound:
            if transport.error:
                raise transport.error from None
            return None
        return _usable(_from_library(fund), issuer.lower())

    @staticmethod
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
            lines.append(Constituent(constituent_key(str(row.get("isin") or ""), "", "", name), name,
                                     weight / 100, "", "", str(row.get("currency") or "")))
        return tuple(lines)

    def _invesco_kind(self, isin: str, kind: str, transport: _LibraryTransport) -> tuple[Constituent, ...] | None:
        """One Invesco list (`index` or `fund`); None when the answer is no list - the caller falls back."""
        response = transport.request("GET", INVESCO.format(isin=isin, kind=kind), params={"idType": "isin"})
        if response.status != 200:
            return None
        try:
            data = json.loads(response.content)
        except ValueError:
            return None
        rows = data.get("holdings") if isinstance(data, dict) else None
        return self._invesco_rows(rows) if isinstance(rows, list) else None

    def _fetch_invesco(self, isin: str) -> tuple[tuple[Constituent, ...], ListNote] | None:
        """The index constituents as the exposure (ADR 0001), else the fund's own list, marked
        ``fund_holdings``. A list that does not look complete does not count as the index list -
        the fund list is tried instead. None when neither list answers (a recorded transport
        refusal is resurfaced as ``SourceError``)."""
        transport = _LibraryTransport(self)
        for kind in ("index", "fund"):
            lines = self._invesco_kind(isin, kind, transport)
            if not lines:
                continue
            try:
                return _usable(lines, "invesco"), (ListNote.FUND_HOLDINGS if kind == "fund" else ListNote.PLAIN)
            except SourceError:
                if kind == "fund":
                    raise
        if transport.error:
            raise transport.error from None
        return None

    # ── the iShares finder facts (TER, single country), read once a pass ──────

    def _read_finder(self, url: str, known: dict[str, tuple[str, str]]) -> None:
        rows: object = None
        try:
            data = self._get(url, "iShares-Fondsfinder")
            rows = json.loads(data) if data is not None else None
            error = "" if data is not None else "iShares-Fondsfinder: HTTP 404"
        except SourceError as e:
            error = str(e)
        except ValueError:
            error = "iShares-Fondsfinder: Antwort ist kein JSON (vermutlich eine Zwischenseite)."
        found = 0
        for code, product, row in finder_rows(rows):
            if not known:  # names only, no values: which field holds the TER (#142)
                log.info("iShares fund finder: fields of a product: %s", ", ".join(sorted(map(str, row))))
            known.setdefault(code, product)
            if (ter := _ter(row)) is not None:
                self._known_ter.setdefault(code, ter)
            if (country := str(row.get("aladdinCountry") or "").strip()) and country != "Weitere":
                self._known_country.setdefault(code, country)  # a single-country fund's country ("Indien")
            found += 1
        if found:
            self._finder_ok, self._finder_error = True, ""
        elif not self._finder_ok:
            if not error:
                first = next(iter(rows.values()), None) if isinstance(rows, dict) else None
                log.warning("iShares fund finder: no products; answer %s, first %s: %s", type(rows).__name__,
                            type(first).__name__, ", ".join(sorted(map(str, first)))[:500]
                            if isinstance(first, dict) else "-")
                error = ("iShares-Fondsfinder: Antwort ohne Produkte mit ISIN und Produktseite "
                         f"({len(rows) if isinstance(rows, dict | list) else 0} Einträge).")
            self._finder_error = error

    def _finder_facts(self, isin: str) -> None:
        """A fund found in the shipped list skipped the fund finder; its TER and country are read there once a
        pass (the German screener: it lists every fund the shipped list has)."""
        if isin in KNOWN and self._ishares is None:
            self._ishares = {}
            self._read_finder(ISHARES_SCREENERS[0], self._ishares)

    def _finder_snapshot(self, isin: str) -> tuple[Decimal | None, str | None]:
        self._finder_facts(isin)
        return self._known_ter.get(isin), self._known_country.get(isin)

    # ── Finanzfluss and the finder-id lookups (entries for the pass and the scripts) ───

    def finanzfluss(self, isin: str) -> dict:
        """The fund's page at Finanzfluss: {ter, regions: [[code, w]], sectors: [[GICS sector, w]]}."""
        return finanzfluss_page((self._get(FINANZFLUSS.format(isin=isin.lower()), "Finanzfluss") or b"")
                                .decode(errors="replace"))

    def _graphql(self, query: str, variables: dict) -> dict:
        try:
            answer = json.loads(self._get(VANGUARD, "Vanguard", {"query": query, "variables": variables},
                                          VANGUARD_HEADERS) or b"{}")
        except ValueError as e:
            raise SourceError("Vanguard: Antwort ist kein JSON.") from e
        return answer.get("data") or {}

    def _vanguard_ids(self) -> dict[str, str]:
        """ISIN -> portfolio id of every Vanguard fund: the ids are four digits, asked a thousand at a time."""
        found: dict[str, str] = {}
        for start in range(0, 10000, 1000):
            for f in self._graphql(VANGUARD_IDS, {"portIds": [f"{n:04d}" for n in range(start, start + 1000)]}
                                   ).get("funds") or []:
                for i in (f.get("profile") or {}).get("identifiers") or []:
                    if valid_isin(str(i.get("altIdValue") or "")):
                        found.setdefault(str(i["altIdValue"]), str(f.get("portId")))
        return found

    def _vaneck_ids(self) -> dict[str, str]:
        """ISIN -> "block:page:ticker" of every VanEck fund whose holdings page names its ISIN."""
        found: dict[str, str] = {}
        listing = (self._get(VANECK_LIST, "VanEck") or b"").decode(errors="replace")
        for slug in sorted(set(re.findall(r'href="/de/de/anlagen/([a-z0-9-]+)/"', listing))):
            page = (self._get(VANECK_PAGE.format(slug=slug), "VanEck") or b"").decode(errors="replace")
            block = re.search(r'<ve-holdingsblock[^>]*data-blockid="(\d+)"[^>]*data-pageid="(\d+)"', page)
            ticker = re.search(r"<ve-fundticker[^>]*>([A-Z0-9]+)<", page)
            if block and ticker:
                for code in set(re.findall(r"\b(?:IE|NL|LU)[A-Z0-9]{9}\d\b", page)):
                    if valid_isin(code):
                        found.setdefault(code, f"{block[1]}:{block[2]}:{ticker[1]}")
        return found

    def _ark_ids(self) -> dict[str, str]:
        """ISIN -> "<kind>/<slug>" of every fund on ARK Europe's fund list."""
        found: dict[str, str] = {}
        listing = (self._get(ARK_LIST, "ARK") or b"").decode(errors="replace")
        for fund in sorted(set(re.findall(r'href="/de/funds/([a-z-]+/[a-z0-9-]+)/"', listing))):
            page = (self._get(f"{ARK_LIST}{fund}/", "ARK") or b"").decode(errors="replace")
            for code in set(re.findall(r"\bIE[A-Z0-9]{9}\d\b", page)):
                if valid_isin(code):
                    found.setdefault(code, fund)
        return found

    def finder_ids(self, issuer: str) -> dict[str, str]:
        """ISIN -> the issuer's own id, for the product-list renewal script (Vanguard, VanEck, ARK)."""
        lookups = {"Vanguard": self._vanguard_ids, "VanEck": self._vaneck_ids, "ARK": self._ark_ids}
        try:
            return lookups[issuer]()
        except KeyError:
            raise ValueError(f"no finder id lookup for {issuer!r}") from None

    def ishares_answers(self) -> Iterator[tuple[str, bytes]]:
        """The country fund finders' answers (url, body) for the product-list renewal script: every
        screener that answers, through the guarded transport. A screener that does not answer is
        logged and skipped, as the script has always skipped it."""
        for url in ISHARES_SCREENERS:
            try:
                data = self._get(url, "iShares-Fondsfinder")
            except SourceError as e:
                log.warning("iShares fund finder %s: %s", url[:60], e)
                continue
            if data is not None:
                yield url, data
