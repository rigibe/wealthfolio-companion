"""A fund's constituents from its issuer's holdings file (waldonso2/wealthfolio-importer-addon#139).

``parse`` reads a CSV as the issuers publish it - iShares (a few lines of fund details above the header,
weights in percent, no ISIN), or any list with a name and a weight column, in English or German, with
``,``/``;``/tab and decimal point or comma. Each line becomes a ``xray.Constituent``; its key is the ISIN
when there is a valid one, else ticker and exchange, else the name. Weights are a share of the fund
(0..1); what they leave open stays open (``xray.UNASSIGNED``).

``acquisition.Pass.fetch`` gets a supported issuer's list by ISIN through the one guarded transport
(the UCITS library is an internal detail there); other issuers use uploads. ``Syncer.update_funds``
refreshes due lists after a run, but never replaces an upload; a fetched list is capped and checked
for completeness inside acquisition before it replaces the stored one.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from . import acquisition, costs, exposure, firds, fund_snapshot, meta_keys, xray
from .acquisition import NoSource, SourceError, constituent_key
from .fund_snapshot import FundSnapshot
from .logos import isin_of
from .model import when
from .state import State, now
from .wealthfolio import WealthfolioError
from .web.i18n import N_
from .xray import Constituent

log = logging.getLogger(__name__)

# The Finanzfluss page is parsed in acquisition (it is read there); the name stays here for its readers.
finanzfluss_page = acquisition.finanzfluss_page

WEIGHT = ("weight (%)", "gewichtung (%)", "weighting", "gewichtung", "weight", "anteil (%)", "% of net assets",
          "percent of fund", "constituent weight (base)")
NAME = ("name", "bezeichnung", "emittent", "security name", "security description", "wertpapiere")
ISIN = ("isin",)
TICKER = ("ticker", "emittententicker")
EXCHANGE = ("exchange", "börse")
COUNTRY = ("location", "standort", "country", "land", "sitz", "trade country name", "exposure country")
SECTOR = ("sector", "sektor", "industry classification", "branche")
CURRENCY = ("market currency", "marktwährung", "currency", "währung", "trading currency")


def _text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(N_("Unbekannte Zeichenkodierung - bitte die CSV-Datei des Anbieters hochladen."))


def _column(header: list[str], names: tuple[str, ...]) -> int | None:
    return next((header.index(n) for n in names if n in header), None)


def _number(value: str) -> Decimal | None:
    value = value.strip().replace("%", "").replace("\xa0", "").replace(" ", "")
    if "," in value and "." in value:  # the later one is the decimal mark
        comma_last = value.rfind(",") > value.rfind(".")
        value = value.replace(".", "").replace(",", ".") if comma_last else value.replace(",", "")
    else:
        value = value.replace(",", ".")
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _header(line: str) -> tuple[str, list[str]] | None:
    """Delimiter and column names, if the line is the header (it names a name and a weight column)."""
    delimiter = max(";,\t", key=line.count)
    header = [h.strip().lower() for h in next(csv.reader([line], delimiter=delimiter), [])]
    return (delimiter, header) if _column(header, WEIGHT) is not None and _column(header, NAME) is not None else None


def parse(data: bytes) -> tuple[Constituent, ...]:
    text = _text(data)
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _header(line)), None)
    if start is None:
        raise ValueError(N_("Keine Positionsliste: Spalten für Name und Gewichtung fehlen."))
    delimiter, header = _header(lines[start]) or (",", [])
    weight, name = _column(header, WEIGHT), _column(header, NAME)
    isin, ticker, exchange = _column(header, ISIN), _column(header, TICKER), _column(header, EXCHANGE)
    country, sector, currency = _column(header, COUNTRY), _column(header, SECTOR), _column(header, CURRENCY)

    def cell(row: list[str], i: int | None) -> str:
        return row[i].strip() if i is not None and i < len(row) else ""

    found: list[tuple[str, str, Decimal, list[str]]] = []
    for row in csv.reader(io.StringIO("\n".join(lines[start + 1:])), delimiter=delimiter):
        w = _number(cell(row, weight))
        if not w or not cell(row, name):  # footer, empty and zero lines
            continue
        found.append((constituent_key(cell(row, isin), cell(row, ticker), cell(row, exchange),
                                       cell(row, name)), cell(row, name), w, row))
    if not found:
        raise ValueError(N_("Die Positionsliste enthält keine Zeile mit Gewichtung."))
    # Weights in percent (iShares, most issuers) or already as a share.
    scale = Decimal(100) if sum(w for _, _, w, _ in found) > Decimal("1.5") else Decimal(1)
    return tuple(Constituent(key, label, w / scale, cell(row, country), cell(row, sector), cell(row, currency))
                 for key, label, w, row in found)


# ── fetching due dates ───────────────────────────────────────────────────────
MAX_COLUMN = 16384  # Excel's last column, XFD
REFRESH_DAYS = 0.75  # daily: the timer runs once a day, so the next day's run must find a list due
NONE_DAYS = 30  # an ISIN no source knows is asked again after this
TER_DAYS = 30  # Finanzfluss is asked for a fund's TER again after this
# The shipped ISIN lists that tell the issuer (``fund_snapshot.ISHARES``, acquisition's ``KNOWN``/``PRODUCTS``)
# live with the snapshot/acquisition now; the L&G saved-page shape (``fund_snapshot.lgim_doc``) with it too.

def xlsx_rows(data: bytes) -> list[list[str]]:
    """The first sheet of an XLSX as rows of text - enough for a holdings export, no styles or formulas."""
    try:
        book = zipfile.ZipFile(io.BytesIO(data))
        if sum(i.file_size for i in book.infolist()) > 2 * acquisition.MAX_BYTES:  # a zip bomb, not a holdings list
            raise SourceError(N_("Die XLSX-Datei ist zu groß."))
        names = book.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            # Python's expat refuses entity expansion attacks; ElementTree resolves no external entities.
            root = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))  # noqa: S314 - see above
            shared = ["".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")) for si in root
                      if si.tag.endswith("}si")]
        sheet = next((n for n in sorted(names) if n.startswith("xl/worksheets/sheet")), None)
        if sheet is None:
            raise SourceError(N_("Die XLSX-Datei enthält keine Tabelle."))
        root = ElementTree.fromstring(book.read(sheet))  # noqa: S314 - see above
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError) as e:
        raise SourceError(N_("Keine lesbare XLSX-Datei.")) from e
    rows = []
    for row in (e for e in root.iter() if e.tag.endswith("}row")):
        cells: dict[int, str] = {}
        for c in (e for e in row if e.tag.endswith("}c")):
            column = 0
            for ch in re.match(r"[A-Z]*", c.get("r", "")).group(0)[:3]:  # type: ignore[union-attr]
                column = column * 26 + ord(ch) - 64
            if column > MAX_COLUMN:  # beyond Excel's last column: no list of ours, and a row that big is a bomb
                continue
            value = next((v.text or "" for v in c.iter() if v.tag.endswith("}v")), "")
            if c.get("t") == "s":
                value = shared[int(value)] if value.isdigit() and int(value) < len(shared) else ""
            elif c.get("t") == "inlineStr":
                value = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
            cells[(column or len(cells) + 1) - 1] = value
        rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return rows


SS = "{urn:schemas-microsoft-com:office:spreadsheet}"


def _rows_to_csv(rows: list[list[str]]) -> bytes:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue().encode()


def parse_file(data: bytes) -> tuple[Constituent, ...]:
    """A holdings file as CSV or XLSX (also when it is named .xls, like UBS' download)."""
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # the binary Excel 97 format (OLE2)
        raise SourceError(N_("Altes Excel-Format (XLS): bitte in Excel als XLSX oder CSV speichern und hochladen."))
    if data[:2] != b"PK":
        return parse(data)
    return parse(_rows_to_csv(xlsx_rows(data)))


# ── the depot ────────────────────────────────────────────────────────────────
@dataclass
class Depot:
    # {id, isin, name, currency, value, cost, parts: {account id: value}, trades: [costs.Trade]} per asset,
    # largest first
    positions: list[dict] = field(default_factory=list)
    cash: dict[str, Decimal] = field(default_factory=dict)  # per account name, in the base currency
    base: str = "EUR"

    @property
    def total(self) -> Decimal:
        return sum((p["value"] for p in self.positions), Decimal(0)) + sum(self.cash.values(), Decimal(0))

    @property
    def gain_share(self) -> Decimal | None:
        """Part of the securities' value that is gain (for the tax of a sale), from Wealthfolio's cost basis."""
        known = [p for p in self.positions if p.get("cost")]
        value = sum((p["value"] for p in known), Decimal(0))
        return max(Decimal(0), 1 - sum((p["cost"] for p in known), Decimal(0)) / value) if value else None


def _dec(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def read_depot(wf, learned: dict[str, str] | None = None) -> Depot:
    """Every open position of every Wealthfolio account, added up per asset, values in the base currency.
    ``learned``: asset id -> ISIN the sync learned, for assets Wealthfolio keeps without one."""
    depot = Depot()
    isins = {a.get("id"): isin_of(a) or (learned or {}).get(a.get("id") or "", "") for a in wf.list_assets()}
    positions: dict[str, dict] = {}
    accounts = wf.list_accounts()
    for account in accounts:
        for h in wf.holdings(account.id):
            inst = h.get("instrument") or {}
            value = _dec((h.get("marketValue") or {}).get("base"))
            depot.base = h.get("baseCurrency") or depot.base
            kind = (h.get("holdingType") or "").lower()
            if kind == "cash":
                amount = value or _dec(h.get("quantity"))
                depot.cash[account.name] = depot.cash.get(account.name, Decimal(0)) + amount
            if kind != "security" or h.get("isClosed") or not inst.get("id"):
                continue
            isin = isins.get(inst["id"]) or isin_of({"instrumentSymbol": inst.get("symbol")}) or ""
            p = positions.setdefault(inst["id"], {"id": inst["id"], "isin": isin,
                                                  "name": inst.get("name") or inst.get("symbol") or inst["id"],
                                                  "currency": h.get("localCurrency") or "", "value": Decimal(0),
                                                  "cost": Decimal(0), "parts": {}, "trades": []})
            p["value"] += value
            p["parts"][account.id] = p["parts"].get(account.id, Decimal(0)) + value
            p["cost"] += _dec((h.get("costBasis") or {}).get("base"))
    depot.positions = sorted((p for p in positions.values() if p["value"] > 0), key=lambda p: -p["value"])
    if depot.positions:
        # shortcut: fees in the activity's currency, taken as the base currency; convert with fxRate if needed.
        for a in wf.search_activities([acc.id for acc in accounts], date(1970, 1, 1), date(2100, 1, 1)):
            held = positions.get(a.get("assetId") or "")
            if held is not None and a.get("activityType") in ("BUY", "SELL") and a.get("date"):
                held["trades"].append(costs.Trade(when(a["date"]).date(), a["activityType"],
                                               _dec(a.get("quantity")) * _dec(a.get("unitPrice")),
                                               _dec(a.get("fee")), _dec(a.get("tax")), a.get("accountId") or ""))
    return depot


# ── after a run ──────────────────────────────────────────────────────────────
BUDGET = 300  # seconds a pass may fetch; it runs under the sync lock, after the brokers


@dataclass
class Result:
    fetched: int = 0
    none: int = 0
    errors: list[str] = field(default_factory=list)


def _days(at: str | None) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(at)).total_seconds() / 86400 if at else 1e9


# The per-position facts (issuer, fund-ness, TER, missing-list reason, constituents) and the status
# recording of a pass live in ``fund_snapshot`` now - ``FundSnapshot(state, depot)`` is the one home.
def update(state: State, depot: Depot, sources: acquisition.Pass, *, force: bool = False, budget: float = BUDGET,
           only: str = "") -> Result:
    """Fetch due holdings; uploaded files are kept. ``force`` ignores age, ``only`` selects one asset."""
    deadline = time.monotonic() + budget
    try:
        return _update(state, depot, sources, force, deadline, only)
    finally:
        state.delete_meta(meta_keys.FUNDS_PROGRESS())


def _update(state: State, depot: Depot, sources: acquisition.Pass, force: bool, deadline: float, only: str) -> Result:
    result = Result()
    snapshot = FundSnapshot(state, depot)
    todo = [p for p in depot.positions if p["id"] == only] if only else depot.positions
    for n, p in enumerate(todo, 1):
        if time.monotonic() > deadline:  # the rest is due again next run
            log.info("look-through: time budget used up, the remaining funds next run")
            break
        state.set_meta(meta_keys.FUNDS_PROGRESS(), json.dumps({"n": n, "m": len(todo), "name": p["name"]}))
        fact = snapshot.facts(p["id"])
        if fact.status == "upload":
            continue
        due = {"ok": REFRESH_DAYS, "none": NONE_DAYS, "error": REFRESH_DAYS}.get(fact.status, 0)
        if not force and _days(fact.checked_at) < due:
            continue
        try:
            if not p["isin"]:
                if not fact.is_fund:
                    continue
                raise SourceError("Wealthfolio kennt keine ISIN zu diesem ETF. Lade die Positionsliste hoch.")
            fetched = sources.fetch(p["isin"], by=fact.issuer)
        except NoSource:
            if fact.is_fund:
                result.errors.append(f"{p['name']}: {snapshot.record_unknown_issuer(p['id'])}")
                continue
            snapshot.record_none(p["id"])
            result.none += 1
        except SourceError as e:
            snapshot.record_error(p["id"], str(e))
            if fact.is_fund:  # a stock the search couldn't check isn't shown, so it isn't counted either
                result.errors.append(f"{p['name']}: {e}")
        else:
            snapshot.record_fetch(p["id"], fetched)
            result.fetched += 1
    _fill_ters(snapshot, sources, deadline, only, force)
    record(state, fetched=result.fetched, none=result.none, failed=len(result.errors),
           finder=sources.summary().finder_error)
    return result


def _fill_ters(snapshot: FundSnapshot, sources: acquisition.Pass, deadline: float, only: str, force: bool) -> None:
    """Every fund's Finanzfluss page, every ``TER_DAYS``: its TER where the issuer lists none (the user's own stays
    first), and its countries and industries - the last resort for Wealthfolio's taxonomies (``_write_asset``)."""
    for p in snapshot.depot.positions:
        fact = snapshot.facts(p["id"])
        if (only and p["id"] != only) or not p["isin"] or not (fact.has_list or fact.is_fund):
            continue
        if not force and _days(fact.ter_asked_at) < TER_DAYS:
            continue  # asked lately (with or without an answer)
        if time.monotonic() > deadline:
            break
        try:
            ff = sources.finanzfluss(p["isin"])
        except SourceError as e:
            log.info("look-through: nothing from Finanzfluss for %s: %s", p["isin"], e)
            continue
        # An empty answer (Finanzfluss changed its page?) never replaces what was read before (#134 D1).
        if snapshot.record_finanzfluss(p["id"], ff):
            log.warning("look-through: Finanzfluss' page for %s gave nothing - has its layout changed?", p["isin"])


def record(state: State, **values) -> None:
    """The last pass, for the page's header: {at, fetched, none, failed, finder, error}."""
    state.set_meta(meta_keys.FUNDS_LAST(), json.dumps({**values, "at": now()}))


def last_pass(state: State) -> dict:
    return json.loads(state.meta(meta_keys.FUNDS_LAST()) or "{}")


def model(saved: dict[str, str]) -> costs.Model:
    return costs.Model(*(Decimal(saved[k]) if saved.get(k) else None for k in ("fixed", "percent", "spread",
                                                                                "custody")))


def cost(state: State, depot: Depot, cfg) -> costs.DepotCost:
    """The depot's costs from buy to sale, with the brokers' fee models (``Config.cost_models``); each
    position's TER is its snapshot fact's."""
    snapshot = FundSnapshot(state, depot)
    broker = {a: key for key, b in cfg.brokers.items()
              for a in (b.cash_account_id, b.portfolio_account_id, b.savings_account_id) if a}
    positions = [costs.Position(p["id"], p["name"], p["value"], p["cost"], p.get("parts", {}),
                                tuple(p.get("trades", ())), snapshot.facts(p["id"]).ter) for p in depot.positions]
    return costs.depot(positions, datetime.now(UTC).date(), broker,
                       {k: model(v) for k, v in cfg.cost_models.items()})


# Constituents as stored rows - the converter lives with the snapshot that records them.
rows = fund_snapshot.rows


def holdings(state: State, depot: Depot) -> list[xray.Holding]:
    """The depot for ``xray``: a position with a holdings list is a fund, any other one stock of its own."""
    return FundSnapshot(state, depot).holdings()


def limits(saved: dict[str, str]) -> dict[str, Decimal]:
    out = dict(xray.LIMITS)
    for k, v in saved.items():
        if k in out:
            try:
                out[k] = Decimal(v)
            except InvalidOperation:
                continue
    return out


def accepted(state: State) -> set[str]:
    return set(json.loads(state.meta(meta_keys.XRAY_ACCEPTED()) or "[]"))


def new_risks(state: State, found: list[xray.Finding]) -> list[xray.Finding]:
    """The risks neither accepted nor notified before; remembers the current ones as notified (one that goes
    away and comes back is new again)."""
    current = [f for f in found if f.key not in accepted(state)]
    told = set(json.loads(state.meta(meta_keys.XRAY_NOTIFIED()) or "[]"))
    state.set_meta(meta_keys.XRAY_NOTIFIED(), json.dumps(sorted(f.key for f in current)))
    return [f for f in current if f.key not in told]


# ── into Wealthfolio's taxonomies ────────────────────────────────────────────
SOURCE = "BROKERSYNC"  # the assignments' source: ours; AUTO is Yahoo's, anything else the user's
# Taxonomy, the line's attribute, and which of its categories count (countries; every GICS level - an industry
# group or industry, as SPDR and Vanguard name them, counts for its sector).
TAXONOMIES = (("regions", "country", lambda c: str(c.get("id", "")).startswith("country_")),
              ("industries_gics", "sector", lambda c: True))


@dataclass
class Written:
    written: int = 0  # taxonomies of assets replaced
    manual: int = 0  # left alone: the user assigned them
    unmatched: list[str] = field(default_factory=list)  # names Wealthfolio has no category for
    deliberate: list[str] = field(default_factory=list)  # names that are no country or sector


def _names(found: list[dict], counts) -> dict[str, str]:
    """Category name (lower case) -> the id to assign: a GICS subcategory rolls up to its sector."""
    parent: dict[str, str] = {c["id"]: c["parentId"] for c in found if c.get("parentId")}

    def top(cid: str) -> str:
        seen: set[str] = set()
        while cid in parent and cid not in seen:
            seen.add(cid)
            cid = parent[cid]
        return cid
    return {_norm(str(c.get("name", ""))): c["id"] if str(c["id"]).startswith("country_") else top(c["id"])
            for c in found if counts(c)}


def _norm(name: str) -> str:
    """A category name as compared: lower case, without commas (SPDR: "Oil Gas & Consumable Fuels")."""
    return exposure.category_name(name)


def write_taxonomies(state: State, wf, depot: Depot) -> Written:
    """Countries and sectors of every fund with a holdings list into Wealthfolio, so its own allocation views
    see through the funds. Only Yahoo's (``AUTO``) and our own assignments are replaced; unchanged ones are
    not written again."""
    result, unmatched, deliberate = Written(), set[str](), set[str]()
    categories = {attr: _names(wf.taxonomy_categories(tax), counts) for tax, attr, counts in TAXONOMIES}
    snapshot = FundSnapshot(state, depot)
    prepared = snapshot.prepared()  # country inference and breakdowns, once for the pass
    for p in depot.positions:
        fact = snapshot.facts(p["id"])
        fund = prepared.fund(p["id"])
        if not fact.has_list and not (fund and (fund.fallback_country or fund.fallback_sector)):
            continue
        try:
            interpreted = exposure.taxonomy(prepared, p["id"], categories=categories)
            unmatched.update(interpreted.unmatched)
            deliberate.update(interpreted.deliberate)
            used = _write_asset(wf, p["id"], interpreted, result)
            if tuple(used) != fact.fallback_used:
                snapshot.record_fallback_used(p["id"], used)  # shown at the fund's card
        except WealthfolioError:  # one fund Wealthfolio refuses never keeps the others out
            log.exception("look-through: countries and sectors of %s not written", p["id"])
    result.deliberate = sorted(deliberate)[:20]
    result.unmatched = sorted(unmatched)[:20]
    state.set_meta(meta_keys.TAXONOMIES_LAST(), json.dumps({"written": result.written, "manual": result.manual,
                                                            "unmatched": result.unmatched,
                                                            "deliberate": result.deliberate, "at": now()}))
    return result


def _write_asset(wf, asset_id: str, interpreted: exposure.TaxonomyResult, result: Written) -> list[str]:
    """Write the asset's interpreted taxonomies; returns those that took Finanzfluss' breakdown."""
    existing, used = wf.asset_assignments(asset_id), list[str]()
    for tax, attr, _ in TAXONOMIES:
        new = list(interpreted.assignments[attr])
        if attr in interpreted.fallback:
            used.append(tax)  # the issuer's list names too little: the last resort
        current = [a for a in existing if a.get("taxonomyId") == tax]
        if any(str(a.get("source", "")).upper() not in ("AUTO", SOURCE) for a in current):
            result.manual += 1
            continue
        if not new:  # the list no longer names countries or sectors: ours go, Yahoo's stay
            for a in current:
                if a.get("source") == SOURCE:
                    wf.delete_assignment(a["id"])
            continue
        if sorted((a.get("categoryId"), a.get("weight")) for a in current) == new and all(
                a.get("source") == SOURCE for a in current):
            continue
        wf.replace_assignments(asset_id, tax, [{"assetId": asset_id, "taxonomyId": tax, "categoryId": c,
                                                "weight": w, "source": SOURCE} for c, w in new])
        result.written += 1
    return used


# ── asset classes (waldonso2/wealthfolio-importer-addon#141) ────────────────
ASSET_CLASSES = "asset_classes"
# Wealthfolio's own fund-name rules (auto_classification.rs: is_bond_fund_name, is_physical_precious_metal_name),
# upper case: what it would assign itself if it found the fund at a quote provider. Nothing else is inferred - a
# fund's name without these words gets no class (an equity fund is never assumed).
BOND_WORDS = (" BOND", "BOND ", "BONDS", "FIXED INCOME", "TREASURY", "T-BILL", "T-NOTE", "T-BOND", " GILT", "GILTS",
              "GOVERNMENT BOND", "GOVT BOND", "SOVEREIGN", "BUNDESREPUBLIK", "BUNDESOBLIGATION")
METALS = ("GOLD", "SILVER", "PLATINUM", "PALLADIUM")
PHYSICAL = ("PHYSICAL", "BULLION", " ETC", " ETC/", " ETP")


def name_class(name: str) -> str | None:
    """The asset class a fund's name names: FIXED_INCOME, COMMODITIES (physical precious metal) or None."""
    n = name.upper()
    if any(w in n for w in BOND_WORDS):
        return "FIXED_INCOME"
    return "COMMODITIES" if any(w in n for w in METALS) and any(w in n for w in PHYSICAL) else None


def firds_class(state: State, isin: str) -> str | None:
    """The class ESMA's FIRDS names for ``isin`` (``firds.asset_class`` of its CFI codes). What the register
    listed is kept, so a known ISIN is never asked twice; one it does not list is asked again after
    ``firds.RETRY_DAYS``. ``firds.Unavailable`` when the register doesn't answer (nothing is kept)."""
    key = meta_keys.FIRDS(isin)
    entry = json.loads(state.meta(key) or "null")
    if entry and (entry["codes"] or _days(entry["at"]) < firds.RETRY_DAYS):
        return firds.asset_class(entry["codes"])
    codes = firds.cfi_codes(isin)
    state.set_meta(key, json.dumps({"codes": codes, "at": now()}))
    time.sleep(firds.PAUSE)
    return firds.asset_class(codes)


def asset_classes(state: State, wf, depot: Depot, write: bool, lookup: bool = False) -> dict:
    """Positions Wealthfolio has no asset class for (its allocation counts them as "Unknown"), kept for *Prüfung*
    and the service's page. With ``write`` a fund whose name names its class (``name_class``) gets it with 100 %
    and ``source: AUTO``, so Wealthfolio replaces it with a quote provider's real breakdown; with ``lookup`` one
    that stays without asks ESMA's FIRDS (``firds_class``, the ISIN only). An asset with any asset class - the
    user's above all - is never touched."""
    known = {str(c.get("id")) for c in wf.taxonomy_categories(ASSET_CLASSES)} if write else set()
    snapshot = FundSnapshot(state, depot)
    before = json.loads(state.meta(meta_keys.ASSET_CLASSES()) or "{}").get("named", {})
    missing, named, asking = [], {}, write and lookup
    for p in depot.positions:
        current = [a for a in wf.asset_assignments(p["id"]) if a.get("taxonomyId") == ASSET_CLASSES]
        if current:
            if p["id"] in before and [(a.get("categoryId"), a.get("source")) for a in current] == [
                    (before[p["id"]]["class"], "AUTO")]:
                named[p["id"]] = before[p["id"]]  # still ours from the name: keep showing where it came from
            continue
        cls = name_class(p["name"]) if snapshot.facts(p["id"]).is_fund else None
        origin = "name"
        if cls is None and asking and p["isin"]:
            try:
                cls, origin = firds_class(state, p["isin"]), "firds"
            except firds.Unavailable as e:
                log.info("FIRDS unavailable (%s) - the rest is asked at the next pass", e)
                asking = False
        if write and cls in known:
            wf.replace_assignments(p["id"], ASSET_CLASSES, [{"assetId": p["id"], "taxonomyId": ASSET_CLASSES,
                                                              "categoryId": cls, "weight": 10000, "source": "AUTO"}])
            named[p["id"]] = {"name": p["name"], "class": cls, "from": origin}
            continue
        missing.append({"id": p["id"], "name": p["name"], "isin": p["isin"]})
    found = {"missing": missing, "named": named, "at": now()}
    state.set_meta(meta_keys.ASSET_CLASSES(), json.dumps(found))
    return found


def remove_taxonomies(wf) -> int:
    """Take our assignments out of Wealthfolio again (Yahoo fills its own back in), also of assets sold
    since; returns how many."""
    removed = 0
    for asset in wf.list_assets():
        for a in wf.asset_assignments(asset["id"]):
            if a.get("source") == SOURCE:
                wf.delete_assignment(a["id"])
                removed += 1
    return removed
