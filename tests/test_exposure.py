"""Exposure interpretation through its own interface: preparation once per pass, then the taxonomy,
display and findings policies - no Wealthfolio fake and no stored state involved."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from brokersync import exposure

D = Decimal


def _fund(*lines, breakdown=(), ff_regions=(), ff_sectors=()):
    return exposure.FundInput(
        tuple(tuple(line) for line in lines),
        tuple(tuple(pair) for pair in breakdown),
        tuple((name, D(weight)) for name, weight in ff_regions),
        tuple((name, D(weight)) for name, weight in ff_sectors))


def _prepare(funds):
    return exposure.prepare(funds)


# ── preparation ──────────────────────────────────────────────────────────────

def test_preparation_substitutes_the_issuers_country_breakdown_for_every_line():
    prepared = _prepare({"f": _fund(["1", "A", "0.5", "US", "IT", "USD"], ["2", "B", "0.3", "", "Health", "EUR"],
                                     breakdown=[["DE", "0.75"], ["FR", "0.25"]])})
    lines = prepared.fund("f").lines
    # every line's own country is blanked; the breakdown rows carry the fund's geography
    assert [(line[1], line[3], line[4]) for line in lines] == [("A", "", "IT"), ("B", "", "Health"),
                                                               ("", "DE", ""), ("", "FR", "")]
    assert [line[2] for line in lines] == ["0.5", "0.3", "0.75", "0.25"]


def test_preparation_infers_a_country_from_the_plain_name_another_fund_gives():
    prepared = _prepare({
        "a": _fund(["1", "Example Inc", "0.5", "", "IT", ""]),
        "b": _fund(["2", "EXAMPLE INC.", "0.5", "US", "IT", ""]),  # same company, legal form differs
        "c": _fund(["3", "Other Corp", "0.5", "DE", "Health", ""]),
    })
    assert prepared.fund("a").lines[0][3] == "US"
    assert prepared.fund("c").lines[0][3] == "DE"  # its own country stands


def test_preparation_keeps_the_last_country_named_for_the_same_company():
    prepared = _prepare({
        "a": _fund(["1", "Example", "0.5", "DE", "IT", ""]),
        "b": _fund(["2", "Example", "0.5", "US", "IT", ""]),
        "c": _fund(["3", "Example", "0.5", "", "IT", ""]),  # bare, and last: takes the winner's country
    })
    assert prepared.fund("c").lines[0][3] == "US"


def test_preparation_attaches_each_funds_fallback_breakdown_as_weights():
    prepared = _prepare({"f": _fund(["1", "A", "0.5", "US", "IT", ""],
                                     ff_regions=[["US", "0.9"]], ff_sectors=[["Technology", "0.8"]]),
                         "only-fallback": _fund(ff_regions=[["DE", "1"]], ff_sectors=[["Health Care", "1"]])})
    fund = prepared.fund("f")
    assert fund.fallback_country == (("US", D("0.9")),)
    assert fund.fallback_sector == (("Technology", D("0.8")),)
    fallback_only = prepared.fund("only-fallback")
    assert fallback_only.lines == () and fallback_only.fallback_country == (("DE", D(1)),)
    assert prepared.fund("unknown") is None


# ── taxonomy writing ─────────────────────────────────────────────────────────

COUNTRY_CATEGORIES = {"united states": "country_US", "germany": "country_DE", "france": "country_FR"}
SECTOR_CATEGORIES = {"information technology": "45", "industrials": "20", "health care": "35", "financials": "40"}


def _taxonomy(funds, asset, countries=COUNTRY_CATEGORIES, sectors=SECTOR_CATEGORIES):
    return exposure.taxonomy(_prepare(funds), asset,
                             categories={"country": countries, "sector": sectors})


@pytest.mark.parametrize("country,category", [
    ("USA", "country_US"),        # an alias, not Wealthfolio's spelling
    ("US", "country_US"),         # a bare ISO code, as Wealthfolio keys it
    ("Deutschland", "country_DE"),  # the German name
    ("vereinigte staaten von amerika", "country_US"),
])
def test_taxonomy_maps_country_names_to_wealthfolios_categories(country, category):
    result = _taxonomy({"f": _fund(["1", "A", "1", country, "", ""])}, "f")
    assert result.assignments["country"] == ((category, 10000),)
    assert result.fallback == ()


def test_taxonomy_merges_the_spellings_of_one_country_and_one_sector():
    result = _taxonomy({"f": _fund(["1", "A", "0.3", "USA", "IT", ""],
                                    ["2", "B", "0.3", "us", "Information Technology", ""],
                                    ["3", "C", "0.3", "United States", "Technologie", ""] )}, "f")
    assert result.assignments["country"] == (("country_US", 9000),)
    assert result.assignments["sector"] == (("45", 9000),)  # IT / Technologie count for Information Technology


def test_taxonomy_reports_unmatched_and_deliberate_apart_and_drops_empty_names():
    result = _taxonomy({"f": _fund(["1", "A", "0.4", "Narnia", "Cash", ""],
                                    ["2", "B", "0.3", ",", "Other", ""],
                                    ["3", "C", "0.3", "Germany", "Treasuries", ""] )}, "f")
    assert result.unmatched == ("Narnia",)
    assert result.deliberate == ("Cash", "Other", "Treasuries")
    assert result.assignments["country"] == (("country_DE", 3000),)
    assert result.assignments["sector"] == ()


def test_taxonomy_includes_negative_weights_and_scales_overweight_down():
    # a negative mapped line counts in the total the overweight is scaled by
    result = _taxonomy({"f": _fund(["1", "A", "1.1", "United States", "", ""],
                                    ["2", "B", "-0.05", "Germany", "", ""] )}, "f")
    assert result.assignments["country"] == (("country_US", 10476),)  # 1.1 / 1.05, truncated


def test_taxonomy_truncates_to_basis_points_and_never_scales_up():
    result = _taxonomy({"f": _fund(["1", "A", "0.33335", "United States", "", ""],
                                    ["2", "B", "0.00009", "Germany", "", ""] )}, "f")
    assert result.assignments["country"] == (("country_US", 3333),)  # a fraction of a bp drops below 1


@pytest.mark.parametrize("primary,fallback,winner", [
    ("0.6", "1", "country_US"),    # above half: the fallback never wins
    ("0.5", "1", "country_US"),    # exactly half: the primary wins
    ("0.4", "1", "country_DE"),    # below half and the fallback covers more: it wins
    ("0.4", "0.4", "country_US"),  # below half but not more: the primary stays
    ("0.4", "0.3", "country_US"),
])
def test_taxonomy_takes_the_fallback_only_below_5000_bp_when_it_covers_more(primary, fallback, winner):
    result = _taxonomy({"f": _fund(["1", "A", primary, "United States", "", ""],
                                   ff_regions=[["DE", fallback]])}, "f")
    assert result.assignments["country"][0][0] == winner
    assert result.fallback == (("country",) if winner == "country_DE" else ())


def test_taxonomy_decides_the_fallback_per_attribute():
    result = _taxonomy({"f": _fund(["1", "A", "0.6", "United States", "", ""],
                                    ["2", "B", "0.4", "", "IT", ""],
                                    ff_regions=[["DE", "1"]], ff_sectors=[["Health Care", "1"]])}, "f")
    # country coverage is above half (primary), sector coverage below it (fallback)
    assert result.assignments["country"] == (("country_US", 6000),)
    assert result.assignments["sector"] == (("35", 10000),)
    assert result.fallback == ("sector",)


def test_taxonomy_uses_the_fallback_lines_a_fund_without_a_list_carries():
    result = _taxonomy({"f": _fund(ff_regions=[["DE", "0.9"]], ff_sectors=[["Banking", "0.9"]])}, "f")
    assert result.assignments["country"] == (("country_DE", 9000),)
    assert result.assignments["sector"] == (("40", 9000),)  # Banking is a corporate bond sector: Financials
    assert result.fallback == ("country", "sector")


# ── display ──────────────────────────────────────────────────────────────────

def _display(funds, positions, attribute="country"):
    prepared = _prepare(funds)
    return exposure.display(prepared, [(p["id"], p["value"]) for p in positions], attribute=attribute)


def test_display_keeps_spellings_distinct_filters_deliberate_and_scales_overweight():
    positions = [{"id": "a", "value": D(50)}, {"id": "b", "value": D(50)}]
    funds = {"a": _fund(["1", "X", "0.8", "United States", "IT", ""], ["2", "Y", "0.4", "US", "IT", ""]),
             "b": _fund(["3", "Z", "0.5", "Cash", "Other", ""])}
    shown, unknown = _display(funds, positions)
    # United States is not US on the page; b's Cash is a deliberate non-category and stays unassigned.
    assert shown == (("United States", D(50) * D("0.8") / D("1.2") / D(100)),
                     ("US", D(50) * D("0.4") / D("1.2") / D(100)))
    assert unknown == D("0.5")  # fund a is fully assigned after scaling; fund b has no country to show


@pytest.mark.parametrize("primary,fallback,winner", [
    ("0.6", "1", "DE"),    # above half fractional coverage: the primary stands
    ("0.5", "1", "DE"),    # exactly half: the primary wins (the approved fix)
    ("0.49", "1", "US"),   # below half and strictly more: the fallback wins
    ("0.4", "0.4", "DE"),  # not strictly more: the primary stays
])
def test_display_takes_the_fallback_only_below_half_coverage(primary, fallback, winner):
    positions = [{"id": "f", "value": D(100)}]
    shown, unknown = _display({"f": _fund(["1", "A", primary, winner if winner == "DE" else "DE", "", ""],
                                           ff_regions=[["US", fallback]])}, positions)
    if winner == "DE":
        assert shown == (("DE", D(primary)),) and unknown == 1 - D(primary)
    else:
        assert shown == (("US", D(fallback)),) and unknown == 1 - D(fallback)


def test_display_drops_non_positive_weights_and_leaves_direct_holdings_unassigned():
    positions = [{"id": "f", "value": D(80)}, {"id": "direct", "value": D(20)}]
    funds = {"f": _fund(["1", "A", "0.5", "DE", "", ""], ["2", "B", "-0.5", "FR", "", ""],
                        ["3", "C", "0", "IT", "", ""])}
    shown, unknown = _display(funds, positions)
    assert shown == (("DE", D("0.4")),)
    assert unknown == D("0.6")


def test_display_uses_breakdowns_and_inferred_countries_like_taxonomy_writing():
    positions = [{"id": "a", "value": D(50)}, {"id": "b", "value": D(50)}]
    funds = {"a": _fund(["1", "Example Inc", "0.8", "", "IT", ""]),
             "b": _fund(["2", "Example Inc.", "0.5", "US", "IT", ""])}
    funds["a"] = _fund(["1", "Example Inc", "0.8", "", "IT", ""], breakdown=[["DE", "0.75"]])
    shown, _ = _display(funds, positions)
    assert dict(shown) == {"DE": D("0.375"), "US": D("0.25")}  # a follows its breakdown, b names US itself


def test_display_with_no_positions_assigns_nothing():
    assert _display({}, []) == ((), D(0))


# ── findings ─────────────────────────────────────────────────────────────────

def _row(key, country, sector, share):
    return SimpleNamespace(key=key, country=country, sector=sector, share=D(share))


def test_findings_group_by_the_stripped_name_as_supplied():
    groups = exposure.findings_groups([_row("a", " United States ", "IT", "0.4"),
                                       _row("b", "US", "Tech", "0.3"),
                                       _row("", "US", "IT", "0.3")])  # unassigned never contributes
    assert groups["country"] == {"United States": D("0.4"), "US": D("0.3")}  # distinct spellings stay distinct
    assert groups["sector"] == {"IT": D("0.4"), "Tech": D("0.3")}


def test_findings_filter_nothing_scale_nothing_and_keep_every_share():
    groups = exposure.findings_groups([_row("a", "Cash", "Other", "0.7"),
                                       _row("b", "Cash", "Other", "0.5"),   # deliberate names still group
                                       _row("c", "", "", "0.2"),            # no detail: contributes nothing
                                       _row("d", "DE", "IT", "0"),
                                       _row("e", "DE", "IT", "-0.1")])
    assert groups["country"] == {"Cash": D("1.2"), "DE": D("-0.1")}  # over 100 % is not scaled down
    assert groups["sector"] == {"Other": D("1.2"), "IT": D("-0.1")}
