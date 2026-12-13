"""The fund snapshot: the facts held for one depot position, in one place.

A ``FundSnapshot`` is built over the state and a depot supplied by the caller (reading the depot from
Wealthfolio and the web context's cache stay outside). It joins the two stores a fund lives in — its
listed constituents (the ``funds`` table) and its recorded status (``meta`` ``fund:<asset id>``) — and
answers per position, as ``PositionFacts``: the issuer, whether it is a fund, its list and where that
list came from, its TER and where that came from, why a list is missing, and the breakdowns beside the
list (the issuer's own country breakdown and the Finanzfluss fallback's). Consumers (the look-through
page and pass pages, taxonomy writing, the sync sequence's costs and findings, the X-Ray addon build)
read facts; nobody re-derives them from stored keys.

Recording during a pass goes through the named verbs below — they are the only writers of a fund's
status, so the stored key names have exactly one home here. They keep the stored format as it was
written before this module existed (same keys, same merge semantics, ``at`` stamped on every write),
with one additive key since #30: ``error_at``, the moment a failure was recorded. It exists because
``at`` also moves on later TER/Finanzfluss writes that merge over a recorded error, so ``at`` alone
cannot honestly label the failure's instant; the list's own date stays the ``funds`` row's ``at``.
No migration (the meta is one JSON blob, older code ignores the key), and a dict written by an older
version still reads correctly - its ``error_at`` is ``None``, i.e. no separate failure moment stored.

``prepared`` hands the facts to the exposure module in its own input shape; ``holdings`` is the one
join the X-Ray findings need (a fund with its list, any other position a stock of its own).

Design record (#22 ticket 3, design-it-twice): the chosen interface is the prebuilt snapshot —
``FundSnapshot(state, depot)`` joined once, one read type (``PositionFacts``), named recording verbs
(no generic patch), plus only the two join-shaped projections ``holdings()`` and ``any_funds``.
Rejected: granular per-fact queries with injectable resolvers (the interface would mirror the
implementation and the combinations — missing reason, origin, TER source — would drift back into
callers); task-shaped bulk views such as ``page()``/``addon_entries()`` (they bake the page's display
policy into the snapshot and leak the X-Ray addon's contract mapping into it — the addon keeps owning
its mapping from the facts' ``list_origin``/``ter_source``). The depot is supplied by the caller:
reading it from Wealthfolio and the web cache stay outside, and the stored format is unchanged.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING

from . import acquisition, exposure, meta_keys, xray
from .acquisition import UCITS_ISSUERS, FetchResult, ListNote
from .state import State, now
from .xray import Constituent

if TYPE_CHECKING:
    from .lookthrough import Depot


class ListOrigin(Enum):
    """Where a fund's list came from: fetched from its issuer, a page the user saved, or an upload."""
    ISSUER = "issuer"
    SAVED_PAGE = "saved_page"
    UPLOAD = "upload"


# Issuers recognized from the fund's name in Wealthfolio.
ISSUERS = {"iShares": r"\bishares\b", "SPDR": r"\bspdr\b|state street", "Xtrackers": r"x-?trackers",
           "Amundi": r"\bamundi\b|\blyxor\b", "Invesco": r"\binvesco\b", "Vanguard": r"\bvanguard\b",
           "L&G": r"\bl ?& ?g\b|legal ?& ?general", "VanEck": r"\bvan ?eck\b", "WisdomTree": r"wisdom ?tree",
           "HSBC": r"\bhsbc\b", "UBS": r"\bubs\b", "Franklin": r"\bfranklin\b",
           "J.P. Morgan": r"\bjpm\b|j\.? ?p\.? ?morgan", "Fidelity": r"\bfidelity\b", "Global X": r"\bglobal ?x\b",
           "Deka": r"\bdeka\b", "First Trust": r"first trust", "ARK": r"\bark\b|\brize\b",
           "BNP Paribas": r"\bbnp\b",
           "HANetf": r"\bhan-?etf\b|future of defence|\bemqq\b"}
FUND_NAME = re.compile(r"\b(?:etf|ucits|fonds|fund|index|msci|ftse|s&p ?500|stoxx|nasdaq)\b", re.I)

# Only while the fund finder is down: product ids confirmed by another project's live check (dmxch/openfolio,
# 2026-06). Never a guess - a wrong id can be another fund's list.
ISHARES = {
    "IE00B4L5Y983": ("251882", "ishares-msci-world-ucits-etf-acc-fund"),
    "IE00BKM4GZ66": ("264659", "ishares-msci-emerging-markets-imi-ucits-etf"),
}

# L&G: a fund's daily holdings CSV ("Fundholdings.csv") keeps its document id; the user saves its address once.
_LGIM_DOC = re.compile(r"^https://fundcentres\.(?:lgim|landg)\.com/srp/documents-id/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                       r"[0-9a-f]{4}-[0-9a-f]{12}/[A-Za-z0-9._-]{1,80}$")


def lgim_doc(url: str) -> bool:
    return bool(_LGIM_DOC.match(url.strip()))


def rows(lines: tuple[Constituent, ...]) -> list[list[str]]:
    """Constituents as the stored row shape: [key, name, weight, country, sector, currency]."""
    return [[c.key, c.name, str(c.weight), c.country, c.sector, c.currency] for c in lines]


def _unknown(by: str, isin: str) -> str:
    """Why a fund got no list: its issuer doesn't know the ISIN, or there is no source for its issuer yet."""
    if by in UCITS_ISSUERS:
        return f"{by}: Keine Positionsliste für {isin} gefunden. Lade sie unter „Einstellungen dieses ETFs“ hoch."
    upload = " Lade seine Positionsliste unter „Einstellungen dieses ETFs“ hoch."
    return (f"Für {by} gibt es keinen automatischen Abruf.{upload}" if by else
            f"Der Anbieter dieses ETFs ist unbekannt - kein automatischer Abruf.{upload}")


def _pairs(saved) -> tuple[tuple[str, Decimal], ...]:
    return tuple((str(name), Decimal(str(weight))) for name, weight in saved or [])


def _share(saved) -> Decimal | None:
    """A stored TER share, or None when none is stored (``""`` is the cleared manual TER)."""
    return Decimal(str(saved)) if saved not in (None, "") else None


def _stored_note(saved) -> ListNote | str | None:
    """A stored list ``note`` as a fact: the three spellings acquisition writes read as ``ListNote``;
    ``None`` (never recorded) stays ``None`` — the X-Ray addon contract emits it as null, so folding it
    into ``ListNote.PLAIN`` would change those bytes; any other stored string (a hand-edited or older
    dict) passes through untouched at this storage edge, as the merge semantics always have."""
    if saved is None:
        return None
    try:
        return ListNote(str(saved))
    except ValueError:
        return str(saved)


@dataclass(frozen=True)
class PositionFacts:
    """Everything held for one depot position. ``issuer``/``is_fund`` follow the precedence the page,
    the pass, the addon and the taxonomies have always agreed on; ``ter`` is the user's manual TER
    first, then the stored one with its source. ``missing_reason`` is set only for a fund without a
    list: the recorded failure, or why no automatic fetch exists for its issuer/ISIN."""
    asset_id: str
    name: str  # the depot position's name, or the listed fund's for an asset no longer in the depot
    isin: str
    issuer: str
    is_fund: bool
    has_list: bool
    status: str  # ok | upload | none | error, "" when never recorded
    source: str  # the stored source of the list, "" when none
    list_origin: ListOrigin
    # ListNote for the spellings acquisition writes, None when never recorded (the addon emits null
    # for it), any other stored string untouched - see _stored_note.
    note: ListNote | str | None
    last_error: str
    error_at: str | None  # when the recorded failure happened; None for legacy dicts (no separate fact)
    checked_at: str | None  # when the status was last recorded (any verb; drifts past a failure)
    fetched_at: str | None  # when the listed constituents were stored
    listed_name: str | None  # the name in the funds table
    constituents: tuple[Constituent, ...]
    constituent_rows: tuple[tuple[str, ...], ...]  # as stored, cell for cell
    ter: Decimal | None
    ter_source: str  # manual | the stored source (an issuer, Finanzfluss), "" when no TER
    manual_ter: Decimal | None
    ter_asked_at: str | None  # when Finanzfluss was last asked for this fund's TER
    issuer_breakdown: tuple[tuple[str, str], ...]  # (country, weight) as the issuer names them
    finanzfluss_regions: tuple[tuple[str, Decimal], ...]
    finanzfluss_sectors: tuple[tuple[str, Decimal], ...]
    fallback_used: tuple[str, ...]  # the taxonomies that took the Finanzfluss fallback
    missing_reason: str | None

    @property
    def is_etf(self) -> bool:
        """Whether the pages show this position as an ETF: one with a holdings list stored, or one the
        snapshot reads as a fund (``has_list or is_fund`` - the one ETF predicate every consumer uses)."""
        return self.has_list or self.is_fund

    @property
    def weight_sum(self) -> Decimal | None:
        """The stated weight sum of the stored list (the exact ``Decimal`` sum of its constituents'
        weights), or ``None`` when no list is stored - an empty list sums to 0."""
        return sum((c.weight for c in self.constituents), Decimal(0)) if self.has_list else None


class FundSnapshot:
    """The funds of one supplied depot, joined with the state (the ``funds`` table and each fund's
    ``meta`` status). ``isins`` optionally supplies ISINs learned elsewhere for positions Wealthfolio
    keeps without one; it is used only to word the missing-list reason, as the addon build always did.
    Recording updates the snapshot, so a pass reads its own writes back."""

    def __init__(self, state: State, depot: Depot, isins: Mapping[str, str] | None = None) -> None:
        self._state = state
        self._depot = depot
        self._isins = dict(isins or {})
        self._positions = {p["id"]: p for p in depot.positions}
        self._funds = state.funds()
        self._status = {asset_id: self._read_status(asset_id)
                        for asset_id in [*self._positions, *(a for a in self._funds if a not in self._positions)]}

    # ── reading ───────────────────────────────────────────────────────────────

    def _read_status(self, asset_id: str) -> dict:
        return json.loads(self._state.meta(meta_keys.FUND(asset_id)) or "{}")

    def _raw(self, asset_id: str) -> dict:
        if asset_id not in self._status:
            self._status[asset_id] = self._read_status(asset_id)
        return self._status[asset_id]

    @property
    def depot(self) -> Depot:
        return self._depot

    @property
    def any_funds(self) -> bool:
        """Whether any fund has a list stored - the sync's gate against counting every ETF as one stock."""
        return bool(self._funds)

    def facts(self, asset_id: str) -> PositionFacts:
        """The facts of one position; an asset never recorded answers with empty facts, never an error."""
        position = self._positions.get(asset_id) or {}
        fund = self._funds.get(asset_id)
        st = self._raw(asset_id)
        name = position.get("name") or (fund["name"] if fund else "")
        isin = position.get("isin") or ""
        if st.get("source") and st["source"] != "Upload":
            issuer = st["source"]
        elif st.get("url"):
            issuer = "L&G" if lgim_doc(st["url"]) else "iShares"
        else:
            issuer = (next((k for k, pattern in ISSUERS.items() if re.search(pattern, name, re.I)), "")
                      or ("iShares" if isin in acquisition.KNOWN or isin in ISHARES else "")
                      or next((k for k, ids in acquisition.PRODUCTS.items() if isin in ids), ""))
        is_fund = bool(st.get("source") or st.get("url") or issuer or FUND_NAME.search(name))
        has_list = fund is not None
        rows_ = fund["constituents"] if fund else []
        manual = _share(st.get("ter_manual"))
        stored_ter = _share(st.get("ter"))
        ter, ter_source = ((manual, "manual") if manual is not None
                           else (stored_ter, st.get("ter_source", "") or "") if stored_ter is not None
                           else (None, ""))
        origin = (ListOrigin.UPLOAD if st.get("status") == "upload" or st.get("source") == "Upload"
                  else ListOrigin.SAVED_PAGE if st.get("url") else ListOrigin.ISSUER)
        reason = None
        if is_fund and not has_list:
            reason = st.get("error") or _unknown(issuer, isin or self._isins.get(asset_id, ""))
        return PositionFacts(
            asset_id=asset_id, name=name, isin=isin, issuer=issuer, is_fund=is_fund, has_list=has_list,
            status=st.get("status") or "", source=st.get("source") or "", list_origin=origin,
            note=_stored_note(st.get("note")), last_error=st.get("error") or "",
            error_at=st.get("error_at") or None, checked_at=st.get("at"),
            fetched_at=fund["at"] if fund else None, listed_name=fund["name"] if fund else None,
            constituents=tuple(Constituent(k, n, Decimal(w), co, se, cu) for k, n, w, co, se, cu in rows_),
            constituent_rows=tuple(tuple(str(cell) for cell in row) for row in rows_),
            ter=ter, ter_source=ter_source, manual_ter=manual, ter_asked_at=st.get("ter_asked"),
            issuer_breakdown=tuple((str(code), str(weight)) for code, weight in st.get("regions") or []),
            finanzfluss_regions=_pairs(st.get("ff_regions")), finanzfluss_sectors=_pairs(st.get("ff_sectors")),
            fallback_used=tuple(st.get("from_finanzfluss") or []), missing_reason=reason)

    def all(self) -> tuple[PositionFacts, ...]:
        """The facts of every depot position, in depot order."""
        return tuple(self.facts(p["id"]) for p in self._depot.positions)

    def stored(self) -> tuple[PositionFacts, ...]:
        """The facts of every asset with a list stored, whether or not it is still in the depot."""
        return tuple(self.facts(asset_id) for asset_id in self._funds)

    def holdings(self) -> list[xray.Holding]:
        """The depot for ``xray``: a position with a holdings list is a fund, any other one stock of its own."""
        out = []
        for p in self._depot.positions:
            fact = self.facts(p["id"])
            if fact.has_list:
                out.append(xray.Holding(p["id"], p["name"], p["value"], fact.constituents))
            else:
                out.append(xray.stock(p["id"], p["isin"] or p["id"], p["name"], p["value"], currency=p["currency"]))
        return xray.unify(out)

    def prepared(self) -> exposure.Prepared:
        """The funds' facts prepared once for exposure: the stored funds and the depot positions."""
        inputs: dict[str, exposure.FundInput] = {}
        for asset_id in [*self._funds, *(p["id"] for p in self._depot.positions if p["id"] not in self._funds)]:
            fact = self.facts(asset_id)
            inputs[asset_id] = exposure.FundInput(fact.constituent_rows, fact.issuer_breakdown,
                                                  fact.finanzfluss_regions, fact.finanzfluss_sectors)
        return exposure.prepare(inputs)

    # ── recording (the only writers; the stored format is unchanged) ────────

    def _set_status(self, asset_id: str, **values) -> None:
        merged = {**self._raw(asset_id), **values, "at": now()}
        self._state.set_meta(meta_keys.FUND(asset_id), json.dumps(merged))
        self._status[asset_id] = merged

    def _record_fund(self, asset_id: str, constituents: list[list[str]]) -> None:
        name = (self._positions.get(asset_id) or {}).get("name") or (self._funds.get(asset_id) or {}).get("name", "")
        self._state.set_fund(asset_id, name, constituents)
        self._funds = self._state.funds()

    def record_fetch(self, asset_id: str, fetched: FetchResult) -> None:
        """A fetched list replaces the stored one: its rows, source, note, issuer country breakdown
        and TER (only when the fetch read one)."""
        self._record_fund(asset_id, rows(fetched.constituents))
        values: dict = {"status": "ok", "source": fetched.source, "error": "", "error_at": "",
                        "lines": len(fetched.constituents), "product": None, "note": fetched.note.value,
                        "regions": [[fetched.fund_country, "1"]] if fetched.fund_country else []}
        if fetched.ter is not None:
            values |= {"ter": str(fetched.ter), "ter_source": fetched.source, "ter_at": now()}
        self._set_status(asset_id, **values)

    def record_upload(self, asset_id: str, lines: tuple[Constituent, ...]) -> None:
        """An uploaded list replaces the stored one and is kept until the next upload."""
        self._record_fund(asset_id, rows(lines))
        self._set_status(asset_id, status="upload", source="Upload", url="", error="", error_at="",
                         lines=len(lines))

    def record_none(self, asset_id: str) -> None:
        """No source knows this (non-fund) position: nothing to ask again for a month."""
        self._set_status(asset_id, status="none", source="", error="", error_at="")

    def record_error(self, asset_id: str, error: str) -> None:
        """A source answered without a usable list: the failure is the fund's missing-list reason.
        The stored list (if any) is untouched; ``error_at`` stamps this failure itself."""
        self._set_status(asset_id, status="error", error=error, error_at=now())

    def record_unknown_issuer(self, asset_id: str) -> str:
        """No source knows the ISIN: record why and return the text (for the pass's error list)."""
        fact = self.facts(asset_id)
        text = _unknown(fact.issuer, fact.isin or self._isins.get(asset_id, ""))
        self._set_status(asset_id, status="error", error=text, error_at=now())
        return text

    def set_manual_ter(self, asset_id: str, share: Decimal | None) -> None:
        """The user's own TER (a share), used before the issuer's; None clears it."""
        self._set_status(asset_id, ter_manual=str(share) if share is not None else "")

    def record_finanzfluss(self, asset_id: str, page: Mapping) -> bool:
        """One Finanzfluss page (``{ter, regions, sectors}``): its breakdowns where non-empty, its TER
        unless an issuer's is stored, and ``ter_asked`` always. Returns whether the page gave nothing."""
        found: dict = {k: page[v] for k, v in (("ff_regions", "regions"), ("ff_sectors", "sectors")) if page.get(v)}
        gave_nothing = not found and page.get("ter") is None
        stored = self._raw(asset_id)
        if page.get("ter") is not None and not (stored.get("ter") and stored.get("ter_source") != "Finanzfluss"):
            found |= {"ter": str(page["ter"]), "ter_source": "Finanzfluss", "ter_at": now()}
        self._set_status(asset_id, **{"ter_asked": now()}, **found)
        return gave_nothing

    def record_fallback_used(self, asset_id: str, used) -> None:
        """Which taxonomies took the Finanzfluss fallback for this fund (shown on the service page)."""
        self._set_status(asset_id, from_finanzfluss=list(used))
