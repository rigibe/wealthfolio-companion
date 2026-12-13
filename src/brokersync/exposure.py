"""Exposure interpretation: fund lines prepared once per pass, then read three ways.

Preparation (``prepare``) infers each line's country from the name another fund's issuer gives for the same
company, substitutes an issuer's own country breakdown for the lines' countries, and attaches each fund's
Finanzfluss fallback breakdown. The classification tables below (sector aliases, country names and the
deliberate non-categories) live here, with the interpretations that use them:

- ``taxonomy`` writes Wealthfolio categories: names are mapped before counting, so equivalent spellings
  merge, overweight totals are scaled down per taxonomy and weights truncated to basis points; the fallback
  is taken per taxonomy below 5000 bp mapped coverage when it covers more (exactly half keeps the primary).
- ``display`` shows the issuer's names as supplied: spellings stay distinct, deliberate non-categories are
  filtered, overweight lists are scaled down, and the fallback is taken below half fractional coverage.
- ``findings_groups`` is the raw policy of the X-Ray risk findings: unified Exposure rows grouped by their
  stripped country/sector name, with no inference, fallback, filtering or scaling.

Pure computation: no state access and no Wealthfolio client. Callers pass the stored fund facts, depot
position values or exposure rows, and the category ids fetched from Wealthfolio.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

# A company name reduced for matching across issuers: legal forms, share classes and par values removed
# ("APPLE INC" and "Apple Inc." are one company, "ALPHABET INC CLASS A" too; "APPLE INC USD0.00001" as
# Invesco writes it). Used to infer a line's country from another fund's line for the same company.
_FORMS = re.compile(r"\b(INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|AG|SA|SE|NV|AB|ASA|OYJ|"
                    r"SPA|HOLDINGS?|GROUP|CLASS [A-Z]|CL [A-Z]|REG|REGISTERED|ADR|ORD|SHS)\b")
_PAR = re.compile(r"\s(?:[A-Z]{3}\d+(?:[.,]\d+)?|NPV)\b")


def plain(name: str) -> str:
    """A company name as matched across issuers: upper case, without legal forms, classes or par values."""
    return " ".join(_FORMS.sub(" ", re.sub(r"[^A-Z0-9 ]", " ", _PAR.sub(" ", name.upper()))).split())


def category_name(name: str) -> str:
    """A country or sector name as compared for taxonomy mapping: lower case, without commas, one space
    between words (SPDR: "Oil Gas & Consumable Fuels")."""
    return " ".join(name.replace(",", " ").lower().split())


# The issuers' sector names that differ from Wealthfolio's GICS sectors (all lower case), German ones included -
# iShares' German download and DWS name them in German.
_SECTOR_ALIASES = {"communication": "communication services", "telecommunication services": "communication services",
           "telecommunications": "communication services", "it": "information technology",
           "informationstechnologie": "information technology", "finanzwesen": "financials",
           "finanzen": "financials", "gesundheitswesen": "health care", "gesundheitsversorgung": "health care",
           "gesundheit": "health care", "industrie": "industrials", "nicht-basiskonsumgüter": "consumer discretionary",
           "zyklische konsumgüter": "consumer discretionary", "basiskonsumgüter": "consumer staples",
           "nichtzyklische konsumgüter": "consumer staples", "kommunikation": "communication services",
           "kommunikationsdienste": "communication services", "energie": "energy", "materialien": "materials",
           "roh-, hilfs- & betriebsstoffe": "materials", "grundstoffe": "materials", "versorger": "utilities",
           "versorgungsbetriebe": "utilities", "immobilien": "real estate",
           # DWS (Xtrackers) names its sectors in German, ICB style
           "technologie": "information technology", "industrieunternehmen": "industrials",
           "verbrauchsgüter": "consumer discretionary", "finanzdienstleister": "financials",
           "telekommunikation": "communication services", "versorgungsunternehmen": "utilities",
           "material": "materials",
           # GICS 2023 names the issuers use, where Wealthfolio's taxonomy still has the earlier ones
           "airlines": "passenger airlines", "automobile components": "auto components",
           "ground transportation": "road & rail", "marine transportation": "marine",
           "personal care products": "personal products",
           # Bloomberg's bond sectors (iShares bond funds name the sector of every holding so): a corporate
           # issuer's sector by its business - Basic Industry is chemicals, metals & mining and paper
           # (Materials), REITs are Real Estate in GICS; the government-related and securitized sectors
           # further below are no GICS sector at all and stay unassigned (deliberate non-categories)
           "banking": "financials", "brokerage/asset managers/exchanges": "financials",
           "finance companies": "financials", "financial other": "financials", "insurance": "financials",
           "communications": "communication services", "consumer cyclical": "consumer discretionary",
           "consumer non-cyclical": "consumer staples", "healthcare": "health care",
           "technology": "information technology", "electric": "utilities", "natural gas": "utilities",
           "utility other": "utilities", "other utility": "utilities",
           "stranded cost utility": "utilities", "capital goods": "industrials",
           "transportation": "industrials", "industrial other": "industrials",
           "other industrial": "industrials", "basic industry": "materials", "reits": "real estate",
           # Finanzfluss' industries without a GICS sector of their own (#166): each to the GICS industry it
           # belongs to (rolled up to the sector) - waste management is Commercial Services & Supplies
           # (Industrials), education Diversified Consumer Services (Consumer Discretionary), agriculture
           # Agricultural Products & Services (Consumer Staples), medical diagnostics & research Life Sciences
           # Tools & Services (Health Care)
           "abfallwirtschaft": "environmental & facilities services", "bildung": "education services",
           "forsterzeugnisse": "paper & forest products",
           "kleidung & accessoires": "apparel accessories & luxury goods",
           "konglomerate": "industrial conglomerates", "landwirtschaft": "agricultural products",
           "med. diagnostik & forschung": "life sciences tools & services",
           "unternehmensdienste": "commercial & professional services"}
# Names that are no country or sector at all - cash, derivatives, "other", unknown, XE (no ISO code): never given
# a category, and listed apart from the names Wealthfolio merely lacks a category for (#166). The Bloomberg
# bond sectors of government-related (treasuries, agencies, sovereigns, supranationals, local authorities) and
# securitized (mortgage/covered collateralized, CMBS, whole business) bonds are no GICS sector either: their
# issuer is a state or a pool of assets, not an industry - a bond fund's bulk stays unassigned on purpose.
_NO_CATEGORY = frozenset({"barmittel & derivate", "barmittel und/oder derivate", "cash und/oder derivate",
                         "cash and/or derivatives", "cash", "derivate", "derivatives", "other", "others", "sonstige",
                         "andere", "unbekannt", "unknown", "xe", "-", "treasuries", "treasury",
                         "agency fixed rate", "agency cmbs", "non-agency cmbs", "cmbs",
                         "owned no guarantee", "government owned no guarantee", "government guaranteed",
                         "government guarantee", "government sponsored", "local government",
                         "local government guarantee", "local government no guarantee", "local authorities",
                         "sovereign", "sovereigns", "supranational", "mortgage collateralized",
                         "public sector collateralized", "hybrid collateralized", "covered other",
                         "whole business"})
# A country as ISO 3166-1 alpha-2, as Wealthfolio keys its regions (``country_US``): the issuers' spellings that
# aren't Wealthfolio's English name - German ones (iShares' German download, DWS, VanEck) and English variants.
# A two-letter code (Vanguard) is taken as it is. Names Wealthfolio has, in English, need no entry.
_COUNTRY_NAMES = {
    "usa": "us", "united states of america": "us", "vereinigte staaten": "us", "vereinigte staaten von amerika": "us",
    "uk": "gb", "great britain": "gb", "vereinigtes königreich": "gb", "großbritannien": "gb",
    "korea": "kr", "korea (south)": "kr", "korea, republic of": "kr", "south korea": "kr", "republic of korea": "kr",
    "südkorea": "kr", "korea (süd)": "kr", "republik korea": "kr", "netherlands (the)": "nl", "niederlande": "nl",
    "russian federation": "ru", "russland": "ru", "russische föderation": "ru", "taiwan, province of china": "tw",
    "taiwan (republik china)": "tw", "hong kong sar": "hk", "hongkong": "hk", "czech republic": "cz",
    "tschechien": "cz", "tschechische republik": "cz", "türkiye": "tr", "turkey": "tr", "türkei": "tr",
    "kanada": "ca", "frankreich": "fr", "deutschland": "de", "schweiz": "ch", "indien": "in", "brasilien": "br",
    "australien": "au", "spanien": "es", "italien": "it", "schweden": "se", "dänemark": "dk", "norwegen": "no",
    "finnland": "fi", "irland": "ie", "belgien": "be", "österreich": "at", "singapur": "sg", "neuseeland": "nz",
    "mexiko": "mx", "südafrika": "za", "saudi-arabien": "sa", "vereinigte arabische emirate": "ae", "katar": "qa",
    "indonesien": "id", "philippinen": "ph", "polen": "pl", "griechenland": "gr", "kolumbien": "co",
    "argentinien": "ar", "ungarn": "hu", "luxemburg": "lu", "kaimaninseln": "ky", "cayman-inseln": "ky",
    "insel man": "im", "ägypten": "eg", "zypern": "cy", "estland": "ee", "lettland": "lv", "litauen": "lt",
    "slowenien": "si", "slowakei": "sk", "rumänien": "ro", "kroatien": "hr", "marokko": "ma", "kenia": "ke",
    "kasachstan": "kz", "britische jungferninseln": "vg", "jordanien": "jo", "bangladesch": "bd", "island": "is",
    "china (volksrepublik)": "cn", "volksrepublik china": "cn", "macao": "mo", "makau": "mo",
    "großbritannien (uk)": "gb", "süd korea": "kr", "süd-korea": "kr", "taiwan region": "tw", "hong kong": "hk"}

_COUNTRY_ALIASES = {category_name(name): code for name, code in _COUNTRY_NAMES.items()}
_SECTORS_BY_ALIAS = {category_name(name): sector for name, sector in _SECTOR_ALIASES.items()}

# The fallbacks' thresholds, each in its own units: taxonomy writing compares basis points, the display
# fractions of a fund. Below the threshold the fallback wins only when it covers more; at exactly the
# threshold the primary list wins.
_TAXONOMY_FALLBACK_BELOW = 5000
_DISPLAY_FALLBACK_BELOW = Decimal("0.5")

# The key of the unified Exposure row that collects what the funds' weights leave open (xray.UNASSIGNED).
_UNASSIGNED = ""

_ATTRIBUTES = ("country", "sector")
_COLUMNS = {"country": 3, "sector": 4}


@dataclass(frozen=True)
class PreparedFund:
    """One fund's lines after preparation, with its Finanzfluss fallback breakdowns as (name, weight) pairs."""
    lines: tuple[tuple[str, ...], ...]  # [key, name, weight, country, sector, currency] as supplied, country prepared
    fallback_country: tuple[tuple[str, Decimal], ...]
    fallback_sector: tuple[tuple[str, Decimal], ...]


class Prepared:
    """The funds of one pass, prepared once: inference and breakdown substitution already applied."""

    def __init__(self, funds: Mapping[str, PreparedFund]) -> None:
        self._funds = MappingProxyType(dict(funds))

    def fund(self, asset_id: str) -> PreparedFund | None:
        """The prepared fund of an asset, or None when neither a list nor a fallback is stored for it."""
        return self._funds.get(asset_id)


def _fallback_pairs(status: Mapping, key: str) -> tuple[tuple[str, Decimal], ...]:
    return tuple((str(name), Decimal(str(weight))) for name, weight in status.get(key) or [])


def prepare(funds: Mapping[str, Mapping], status: Mapping[str, Mapping]) -> Prepared:
    """Prepare the stored fund facts once for a pass.

    ``funds`` is the stored shape ``{asset id: {"constituents": [[key, name, weight, country, sector,
    currency], ...]}}`` and ``status`` the stored per-fund status (its ``regions`` issuer breakdown and
    ``ff_regions``/``ff_sectors`` Finanzfluss breakdowns). A line without a country takes the one another
    fund's issuer names for the same company (last named wins); a fund whose issuer gives its own country
    breakdown has every line's country replaced by it, the breakdown rows appended as lines of their own.
    """
    known = {plain(line[1]): line[3] for fund in funds.values() for line in fund["constituents"] if line[3]}
    prepared: dict[str, PreparedFund] = {}
    for asset_id in [*funds, *(asset_id for asset_id in status if asset_id not in funds)]:
        st = status.get(asset_id) or {}
        constituents = funds[asset_id]["constituents"] if asset_id in funds else []
        if breakdown := st.get("regions"):
            lines = [(*line[:3], "", *line[4:]) for line in constituents]
            lines += [("", "", str(weight), str(code), "", "") for code, weight in breakdown]
        else:
            lines = [(*line[:3], line[3] or known.get(plain(line[1]), ""), *line[4:]) for line in constituents]
        prepared[asset_id] = PreparedFund(tuple(tuple(str(cell) for cell in line) for line in lines),
                                          _fallback_pairs(st, "ff_regions"), _fallback_pairs(st, "ff_sectors"))
    return Prepared(prepared)


def _accumulate(items: Iterable[tuple[str, Decimal]], resolve, *, positive: bool, strip: bool) -> dict[str, Decimal]:
    """Sum weights per resolved name; each interpretation supplies its own naming policy through ``resolve``."""
    weights: dict[str, Decimal] = {}
    for name, weight in items:
        name = name.strip() if strip else name
        if not name or (positive and weight <= 0):
            continue
        key = resolve(name)
        if key is not None:
            weights[key] = weights.get(key, Decimal(0)) + weight
    return weights


def _overweight(weights: Mapping[str, Decimal]) -> Decimal:
    """The factor overweight coverage is scaled down by; incomplete coverage is never scaled up."""
    return max(Decimal(1), sum(weights.values(), Decimal(0)))


def _mapped(name: str, categories: Mapping[str, str], aliases: Mapping[str, str], reported: set[str]) -> str | None:
    normalized = category_name(name)
    if not normalized:
        return None
    category = None if normalized in _NO_CATEGORY else categories.get(aliases.get(normalized, normalized))
    if category is None:
        reported.add(name)
    return category


def _basis_points(items: Iterable[tuple[str, Decimal]], categories: Mapping[str, str],
                  aliases: Mapping[str, str], reported: set[str]) -> tuple[tuple[str, int], ...]:
    """Weight per Wealthfolio category in basis points, truncated; a name without a category stays out.
    Negative weights count (negative cash or derivative lines can push the rest above 100 %)."""
    out = _accumulate(((name, weight) for name, weight in items if name.strip()),
                      lambda name: _mapped(name, categories, aliases, reported), positive=False, strip=True)
    scale = 1 / _overweight(out)
    return tuple(sorted((c, bp) for c, w in out.items() if (bp := int(w * scale * 10000)) >= 1))


@dataclass(frozen=True)
class TaxonomyResult:
    """One asset's taxonomy assignments per attribute, which of them took the Finanzfluss fallback, and the
    names Wealthfolio has no category for - reported apart: the deliberate non-categories and the rest."""
    assignments: Mapping[str, tuple[tuple[str, int], ...]]  # "country"/"sector" -> (category id, basis points)
    fallback: tuple[str, ...]  # the attributes ("country"/"sector") that took the fallback
    unmatched: tuple[str, ...]
    deliberate: tuple[str, ...]


def taxonomy(prepared: Prepared, asset_id: str, *, categories: Mapping[str, Mapping[str, str]]) -> TaxonomyResult:
    """Countries and sectors of one asset as Wealthfolio categories, in basis points.

    ``categories`` maps "country"/"sector" to the caller's Wealthfolio category ids by normalised name
    (sector subcategories already rolled up to their sector); a two-letter country code also matches the
    ``country_<XX>`` id it names. Per attribute the fallback is taken when mapped coverage is below
    5000 bp and the fallback covers more; exactly 5000 bp keeps the primary list.
    """
    fund = prepared.fund(asset_id)
    lines = fund.lines if fund else ()
    fallbacks = {"country": fund.fallback_country if fund else (), "sector": fund.fallback_sector if fund else ()}
    country_ids = dict(categories.get("country", {}))
    country_ids.update({c[len("country_"):].lower(): c for c in list(country_ids.values())
                        if c.startswith("country_")})
    by_attribute = {"country": (country_ids, _COUNTRY_ALIASES),
                    "sector": (categories.get("sector", {}), _SECTORS_BY_ALIAS)}
    assignments: dict[str, tuple[tuple[str, int], ...]] = {}
    taken: list[str] = []
    reported: set[str] = set()
    for attribute in _ATTRIBUTES:
        column = _COLUMNS[attribute]
        ids, aliases = by_attribute[attribute]
        primary = _basis_points(((line[column], Decimal(line[2])) for line in lines), ids, aliases, reported)
        fallback = _basis_points(fallbacks[attribute], ids, aliases, reported)
        coverage, alternative = sum(bp for _, bp in primary), sum(bp for _, bp in fallback)
        if coverage < _TAXONOMY_FALLBACK_BELOW and alternative > coverage:
            primary = fallback
            taken.append(attribute)
        assignments[attribute] = primary
    deliberate = tuple(sorted(name for name in reported if category_name(name) in _NO_CATEGORY))
    unmatched = tuple(sorted(name for name in reported if category_name(name) not in _NO_CATEGORY))
    return TaxonomyResult(MappingProxyType(assignments), tuple(taken), unmatched, deliberate)


def _display_name(name: str) -> str | None:
    return None if category_name(name) in _NO_CATEGORY else name


def display(prepared: Prepared, positions: Iterable[tuple[str, Decimal]], *, attribute: str
            ) -> tuple[tuple[tuple[str, Decimal], ...], Decimal]:
    """The depot's country (or sector) shares as the page shows them, and the unassigned share.

    ``positions`` are (asset id, value) pairs. Issuer names count as supplied - distinct spellings stay
    distinct - deliberate non-categories are filtered out and each fund's overweight list scaled down.
    The fallback breakdown is taken per fund below half fractional coverage when it covers more.
    """
    column = _COLUMNS[attribute]
    groups: dict[str, Decimal] = {}
    total = Decimal(0)
    unknown = Decimal(0)
    for asset_id, value in positions:
        fund = prepared.fund(asset_id)
        total += value
        unknown += value
        if fund is None:
            continue
        primary = _accumulate(((line[column], Decimal(line[2])) for line in fund.lines if line[column].strip()),
                              _display_name, positive=True, strip=True)
        fallback_pairs = fund.fallback_country if attribute == "country" else fund.fallback_sector
        # the stored breakdown by name first (a repeated name counts once, its last weight), as supplied
        fallback = _accumulate(dict(fallback_pairs).items(), _display_name, positive=True, strip=False)
        coverage = sum(primary.values(), Decimal(0))
        covers_more = sum(fallback.values(), Decimal(0)) > coverage
        selected = fallback if coverage < _DISPLAY_FALLBACK_BELOW and covers_more else primary
        scale = _overweight(selected)
        for name, weight in selected.items():
            share = value * weight / scale
            groups[name] = groups.get(name, Decimal(0)) + share
            unknown -= share
    shown = tuple(sorted(((name, amount / total) for name, amount in groups.items()), key=lambda item: -item[1])) \
        if total else ()
    return shown, unknown / total if total else Decimal(0)


def findings_groups(rows: Iterable) -> Mapping[str, Mapping[str, Decimal]]:
    """Unified Exposure rows grouped by their stripped country and sector name, shares summed as they are.

    The raw policy: spellings stay distinct beyond stripping, deliberate non-categories are not filtered,
    nothing is inferred, substituted or scaled, and the unassigned remainder never contributes. A row's
    details are its first occurrence's - the caller (xray.exposures) already united the rows that way.
    """
    groups: dict[str, dict[str, Decimal]] = {"country": {}, "sector": {}}
    for row in rows:
        if row.key == _UNASSIGNED:
            continue
        for attribute in _ATTRIBUTES:
            name = getattr(row, attribute).strip()
            if name:
                groups[attribute][name] = groups[attribute].get(name, Decimal(0)) + row.share
    return MappingProxyType({attribute: MappingProxyType(values) for attribute, values in groups.items()})
