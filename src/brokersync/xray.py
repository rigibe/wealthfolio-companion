"""ETF look-through (waldonso2/wealthfolio-importer-addon#139): what the depot really holds - pure, no I/O.

A holding is a fund with its constituents (weights as a share of the fund, from the issuer's file) or a
single stock (itself at weight 1). From them:

- ``exposures``: every company once, its share of the depot and through which holdings - a stock in
  three ETFs and held directly is one row. What a fund's weights leave open is ``UNASSIGNED``, never
  scaled away.
- ``overlap``: how much of two holdings is the same (sum over companies of the smaller weight).
- ``own_share``: the part of a holding no other holding brings.
- ``effective_count``: 1 / sum of squared shares - how many equally weighted stocks the depot is worth.
- ``etf_value_coverage``: the value-weighted represented portion of the ETF lists (separate from the
  fund count): each ETF contributes its value times its list's stated weight sum, clamped to 0..1, so
  an incomplete list counts only what it represents (never scaled up) and an overweight/rounded one
  never more than itself. Direct holdings and cash are not ETFs and never enter. A synthetic basket
  list (swap/fund holdings) is left out of both sums - its weight sum says nothing about index
  coverage - and reported as excluded; without countable ETFs the share is unavailable, and without
  ETFs at all not applicable, never a fabricated percentage.

Companies are matched by ``Constituent.key`` (the ISIN, else what the source gives); lines of one fund
with the same key (share classes) are added up. ``unify`` first gives a line without an ISIN (iShares files
have none) the ISIN of a line elsewhere with the same plain name. ``findings`` are the cluster risks over
``LIMITS``: a single stock, a country, a sector, foreign currency, two overlapping funds, too few effective
stocks, cash above the deposit guarantee on one account, a cost rate above its limit (#142).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations

from . import exposure

UNASSIGNED = ""  # key of what the funds' weights leave open


@dataclass(frozen=True)
class Constituent:
    key: str
    name: str
    weight: Decimal  # share of the fund, 0..1
    country: str = ""
    sector: str = ""
    currency: str = ""


@dataclass(frozen=True)
class Holding:
    id: str  # Wealthfolio asset id
    name: str
    value: Decimal  # in the base currency
    constituents: tuple[Constituent, ...]


def stock(id: str, isin: str, name: str, value: Decimal, **details: str) -> Holding:
    return Holding(id, name, value, (Constituent(isin, name, Decimal(1), **details),))


@dataclass
class Exposure:
    key: str
    name: str
    country: str
    sector: str
    currency: str
    value: Decimal = Decimal(0)
    share: Decimal = Decimal(0)  # of the depot
    via: dict[str, Decimal] = field(default_factory=dict)  # holding id -> share of the depot


def weights(holding: Holding) -> dict[str, Decimal]:
    """Weight per company key; lines with the same key added up. Kept on the holding: the page asks it for every
    pair of funds (overlap) - don't change the dict."""
    if (out := holding.__dict__.get("_weights")) is not None:
        return out
    out = {}
    for c in holding.constituents:
        out[c.key] = out.get(c.key, Decimal(0)) + c.weight
    object.__setattr__(holding, "_weights", out)  # frozen: the cache only
    return out


def exposures(holdings: list[Holding]) -> list[Exposure]:
    """Every company once, largest first; ``UNASSIGNED`` collects what the funds leave open."""
    total = sum((h.value for h in holdings), Decimal(0))
    rows: dict[str, Exposure] = {}

    def add(key: str, c: Constituent | None, holding: Holding, weight: Decimal) -> None:
        row = rows.get(key) or rows.setdefault(key, Exposure(
            key, c.name if c else "", c.country if c else "", c.sector if c else "", c.currency if c else ""))
        value = holding.value * weight
        row.value += value
        row.via[holding.id] = row.via.get(holding.id, Decimal(0)) + value / total

    for h in holdings:
        first = {c.key: c for c in reversed(h.constituents)}  # name, country ... of a key's first line
        for key, weight in weights(h).items():
            add(key, first[key], h, weight)
        rest = 1 - sum((c.weight for c in h.constituents), Decimal(0))
        if rest > 0:
            add(UNASSIGNED, None, h, rest)
    for row in rows.values():
        row.share = row.value / total if total else Decimal(0)
    return sorted(rows.values(), key=lambda r: (r.key == UNASSIGNED, -r.value))


def overlap(a: Holding, b: Holding) -> Decimal:
    wa, wb = weights(a), weights(b)
    return sum((min(w, wb[k]) for k, w in wa.items() if k in wb), Decimal(0))


def own_share(holding: Holding, others: list[Holding]) -> Decimal:
    elsewhere = {k for o in others if o.id != holding.id for k in weights(o)}
    return sum((w for k, w in weights(holding).items() if k not in elsewhere), Decimal(0))


def effective_count(rows: list[Exposure]) -> Decimal:
    squares = sum((r.share * r.share for r in rows if r.key != UNASSIGNED), Decimal(0))
    return 1 / squares if squares else Decimal(0)


@dataclass(frozen=True)
class EtfValue:
    """One depot position for ``etf_value_coverage``: its value, its list's stated weight sum
    (``None`` without a list) and whether it is an ETF at all / a synthetic basket list."""
    value: Decimal
    weight_sum: Decimal | None
    is_etf: bool = True
    synthetic: bool = False


@dataclass(frozen=True)
class EtfCoverage:
    """``share`` of the countable ETF value a list represents (``None`` unless ``state`` is ``"ok"``;
    ``"not_applicable"`` without ETFs, ``"unavailable"`` when no countable ETF value remains).
    ``excluded``/``excluded_value``: the synthetic basket lists left out of both sums, count and value."""
    share: Decimal | None
    state: str
    excluded: int = 0
    excluded_value: Decimal = Decimal(0)


def etf_value_coverage(entries: Iterable[EtfValue]) -> EtfCoverage:
    """The value-weighted represented portion of the ETF lists, over every depot position handed in:
    only ETFs count (direct holdings and cash excluded), a missing list contributes its value to the
    denominator and nothing to the numerator, and every list's weight sum is clamped to 0..1 - an
    incomplete list is never scaled up, an overweight/rounded one never counts more than the fund,
    a negative sum nothing. A synthetic basket list contributes to neither sum (reported as excluded,
    its positive value in ``excluded_value``); a position of zero or below contributes nothing. No
    ETFs at all is ``not_applicable``; ETFs but no countable value (all synthetic, or none positive)
    is ``unavailable`` - never a fabricated percentage."""
    total = represented = Decimal(0)
    excluded = 0
    excluded_value = Decimal(0)
    found = False
    for entry in entries:
        if not entry.is_etf:
            continue
        found = True
        if entry.synthetic:
            excluded += 1
            excluded_value += max(entry.value, Decimal(0))
        elif entry.value > 0:
            total += entry.value
            fraction = min(max(entry.weight_sum or Decimal(0), Decimal(0)), Decimal(1))
            represented += entry.value * fraction
    if not found:
        return EtfCoverage(None, "not_applicable")
    if total <= 0:
        return EtfCoverage(None, "unavailable", excluded, excluded_value)
    return EtfCoverage(represented / total, "ok", excluded, excluded_value)


ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")
# A company name reduced for matching across issuers (legal forms, classes, par values removed) - the
# exposure module owns it, as its country inference matches names the same way.
plain = exposure.plain


def unify(holdings: list[Holding]) -> list[Holding]:
    """Lines without an ISIN take the ISIN of a line with the same plain name; the rest meet by that name.
    shortcut: names only - a company named differently by two issuers stays two rows; OpenFIGI if it matters."""
    alias: dict[str, str] = {}
    for h in holdings:
        for c in h.constituents:
            if ISIN.match(c.key):
                alias.setdefault(plain(c.name), c.key)

    def key(c: Constituent) -> str:
        return c.key if ISIN.match(c.key) else alias.get(plain(c.name)) or f"~{plain(c.name) or c.key}"

    return [Holding(h.id, h.name, h.value, tuple(Constituent(key(c), c.name, c.weight, c.country, c.sector,
                                                             c.currency) for c in h.constituents))
            for h in holdings]


# Defaults of the page *Durchschau*; each can be changed there. Shares are of the depot, cash in EUR.
LIMITS = {"stock": Decimal("0.05"), "country": Decimal("0.60"), "sector": Decimal("0.30"),
          "currency": Decimal("0.50"), "overlap": Decimal("0.50"), "effective": Decimal(30),
          "cash": Decimal(100000), "cost": Decimal("0.005")}


@dataclass(frozen=True)
class Finding:
    key: str  # what the user accepts, e.g. "country:United States"
    kind: str  # a key of LIMITS
    name: str
    value: Decimal  # share of the depot, overlap, number of stocks or cash
    limit: Decimal


def findings(holdings: list[Holding], limits: dict[str, Decimal], base: str,
             cash: dict[str, Decimal] | None = None, cost: Decimal | None = None) -> list[Finding]:
    """Cluster risks over the limits, largest first within each kind. ``cash``: cash per account name;
    ``cost``: the depot's cost rate a year (``costs.DepotCost.rate``)."""
    rows = exposures(holdings)
    out = [Finding(f"stock:{r.key}", "stock", r.name, r.share, limits["stock"])
           for r in rows if r.key != UNASSIGNED and r.share > limits["stock"]]
    grouped = exposure.findings_groups(rows)
    for kind in ("country", "sector"):
        groups = sorted(grouped[kind].items(), key=lambda g: -g[1])
        out += [Finding(f"{kind}:{name}", kind, name, share, limits[kind]) for name, share in groups
                if share > limits[kind]]
    # shortcut: a constituent's own currency; a currency-hedged tranche still counts as foreign.
    foreign = sum((r.share for r in rows if r.currency and r.currency != base), Decimal(0))
    if foreign > limits["currency"]:
        out.append(Finding("currency", "currency", base, foreign, limits["currency"]))
    funds = [h for h in holdings if len(h.constituents) > 1]
    out += [Finding(f"overlap:{a.id}:{b.id}", "overlap", f"{a.name} / {b.name}", o, limits["overlap"])
            for a, b in combinations(funds, 2) if (o := overlap(a, b)) > limits["overlap"]]
    count = effective_count(rows)
    if count and count < limits["effective"]:
        out.append(Finding("effective", "effective", "", count, limits["effective"]))
    out += [Finding(f"cash:{name}", "cash", name, amount, limits["cash"])
            for name, amount in sorted((cash or {}).items()) if amount > limits["cash"]]
    if cost is not None and cost > limits["cost"]:
        out.append(Finding("cost", "cost", "", cost, limits["cost"]))
    return out
