from datetime import date
from decimal import Decimal as D

import pytest

from brokersync.lookthrough import parse

# Fabricated files in the issuers' layouts (no real fund data).
ISHARES = """﻿iShares Example UCITS ETF
Fund Holdings as of,"01.Oct.2026"
\xa0
Ticker,Name,Sector,Asset Class,Market Value,Weight (%),Location,Exchange,Currency,Market Currency
"AAA","EXAMPLE ONE INC","Information Technology","Equity","1,000,000.00","4.50","United States","NASDAQ","USD","USD"
"BBB","EXAMPLE TWO AG","Industrials","Equity","500,000.00","2.25","Germany","Xetra","EUR","EUR"
"USD","USD CASH","Cash and/or Derivatives","Cash","10,000.00","0.01","United States","-","USD","USD"
\xa0
"The content contained herein is owned or licensed by BlackRock."
""".encode()

GERMAN = """ISIN;Bezeichnung;Land;Branche;Gewichtung
US0378331005;Example Three Inc.;USA;IT;1,50
XX0000000000;Kein echtes ISIN;Japan;Industrie;0,5
;Leer;;;
""".encode("cp1252")


def test_ishares_file_with_fund_details_above_and_text_below():
    lines = parse(ISHARES)
    assert [c.key for c in lines] == ["AAA:NASDAQ", "BBB:XETRA", "USD:-"]
    assert lines[0].weight == D("0.045")
    assert (lines[1].name, lines[1].country, lines[1].sector, lines[1].currency) == (
        "EXAMPLE TWO AG", "Germany", "Industrials", "EUR")


def test_german_list_with_isin_semicolons_and_decimal_comma():
    lines = parse(GERMAN)
    assert lines[0].key == "US0378331005"
    assert lines[0].weight == D("0.015")
    assert lines[1].key == "KEIN ECHTES ISIN"  # check digit wrong: falls back to the name
    assert len(lines) == 2


def test_weights_already_given_as_shares_are_kept():
    lines = parse(b"Name,Weight\nA,0.6\nB,0.4\n")
    assert [c.weight for c in lines] == [D("0.6"), D("0.4")]


def test_thousands_and_decimal_marks():
    lines = parse(b'Name;Gewichtung (%)\nA;"1.234,5"\nB;"1,234.5"\n')
    assert [c.weight for c in lines] == [D("12.345"), D("12.345")]


@pytest.mark.parametrize("data", [b"Ticker,Price\nA,1\n", b"Name,Weight\nA,\n", b"\xff\xfe\x00"])
def test_not_a_holdings_list(data):
    with pytest.raises(ValueError):
        parse(data)


# ── fetching ─────────────────────────────────────────────────────────────────
import io  # noqa: E402
import json  # noqa: E402
import zipfile  # noqa: E402

import httpx  # noqa: E402

from brokersync import config as config_mod  # noqa: E402
from brokersync import costs, lookthrough, meta_keys  # noqa: E402
from brokersync.acquisition import NoSource, Pass  # noqa: E402
from brokersync.lookthrough import Depot, SourceError, parse_file  # noqa: E402
from brokersync.state import State  # noqa: E402

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def xlsx(rows: list[list[str]]) -> bytes:
    """A minimal XLSX like the Xtrackers export: text as shared strings, numbers inline."""
    shared: list[str] = []
    cells = []
    for r, row in enumerate(rows, 1):
        out = []
        for c, value in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if value.replace(".", "", 1).isdigit():
                out.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                shared.append(value)
                out.append(f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>')
        cells.append(f'<row r="{r}">{"".join(out)}</row>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst {NS}>" + "".join(f"<si><t>{s}</t></si>" for s in shared) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {NS}><sheetData>{''.join(cells)}</sheetData></worksheet>")
    return buf.getvalue()


# Fabricated, in the layout of an Xtrackers constituent export (title rows above the header).
XTRACKERS = xlsx([["Xtrackers Example UCITS ETF"], ["As of 01/10/2026"], [],
                  ["ISIN", "Name", "Country", "Industry Classification", "Weighting", "Type of Security"]]
                 + [[isin, f"EXAMPLE {n} INC", "United States", "Information Technology", "0.19", "Equity"]
                    for n, isin in enumerate(["US0000000002", "US0000000010", "US0000000028", "US0000000036",
                                              "US0000000044"])])
ISHARES_ROWS = "".join(f'"T{n}","EXAMPLE {n} INC","IT","Equity","1","19.00","United States","NASDAQ","USD","USD"\n'
                       for n in range(5))
ISHARES_FULL = ISHARES.split(b'"AAA"')[0] + ISHARES_ROWS.encode()


def ishares_holdings() -> httpx.Response:
    """A holdings-component answer in the library's column shape, for the five EXAMPLE rows."""
    rows = [(f"EXAMPLE {n} INC", f"T{n}", 19.0) for n in range(5)]
    points = {"issueName": {"value": [r[0] for r in rows]}, "holdingPercent": {"value": [r[2] for r in rows]},
              "isin": {"value": [None] * 5}, "ticker": {"value": [r[1] for r in rows]},
              "countryOfRisk": {"value": ["United States"] * 5},
              "sectorName": {"value": ["Information Technology"] * 5},
              "marketCurrencyCode": {"value": ["USD"] * 5}, "assetClass": {"value": ["Equity"] * 5},
              "asOfDate": {"value": "20261001"}}
    node = points
    for key in ("dataPointsByNameMap", "all", "containersByNameMap", "holdings", "componentsByNameMap"):
        node = {key: node}
    return httpx.Response(200, json=node)


def test_xlsx_rows_turn_into_holdings():
    lines = parse_file(XTRACKERS)
    assert len(lines) == 5 and lines[0].key == "US0000000002" and lines[0].weight == D("0.19")  # a share


def test_an_uploaded_ubs_list_is_read():
    # fabricated, in the layout of UBS' "Constituents" download: fund name and ISIN above the header
    doc = xlsx([["UBS Example UCITS ETF"], ["ISIN: : LU0000000000"],
                ["Wertpapiere", "ISIN", "Sedol-Code", "Währung", "Kurs", "Gewichtung (%)"]]
               + [[f"EXAMPLE {n} CORP", i, "0000000", "USD", "1'430.00", "19.9"] for n, i in enumerate(FIVE)])
    lines = parse_file(doc)
    assert len(lines) == 5 and lines[0].name == "EXAMPLE 0 CORP" and lines[0].weight == D("0.199")
    with pytest.raises(SourceError, match="XLSX oder CSV"):
        parse_file(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(504))

# Fabricated, in the layout of iShares' fund finder data (product-screener-v3.1.jsn).
SCREENER = json.dumps({
    "251882": {"portfolioId": 251882, "isin": "IE00B4L5Y983", "fundName": "Example World",
               "productPageUrl": "/uk/individual/en/products/251882/ishares-msci-world-ucits-etf-acc-fund"},
    "999999": {"portfolioId": 999999, "isin": "IE0000000017", "fundName": "Example Other", "ter": {"r": 0.07},
               "productPageUrl": "/uk/individual/en/products/999999/example-other-fund"},
    "broken": {"isin": None}, "list": [1, 2]}).encode()


def sources(handler) -> Pass:
    def answer(request: httpx.Request) -> httpx.Response:
        if "product-screener" in request.url.path:
            return httpx.Response(200, content=SCREENER)
        return handler(request)

    return Pass(transport=httpx.MockTransport(answer))


def search(hits) -> Pass:
    """The fund finder gone (404, as in 10/2026), the site's search answering ``hits``."""
    def answer(request: httpx.Request) -> httpx.Response:
        if "product-screener" in request.url.path:
            return httpx.Response(404)
        if "autoComplete" in request.url.path:
            return httpx.Response(200, content=hits) if isinstance(hits, bytes) else httpx.Response(200, json=hits)
        return httpx.Response(200, content=ISHARES_FULL)

    return Pass(transport=httpx.MockTransport(answer))


def test_update_fetches_what_is_due_keeps_uploads_and_remembers_funds_without_source(tmp_path):
    state = State(tmp_path)
    depot = Depot(positions=[
        {"id": "a-world", "isin": "IE00B4L5Y983", "name": "iShares World", "currency": "EUR", "value": D(100)},
        {"id": "a-stock", "isin": "US0378331005", "name": "Stock", "currency": "USD", "value": D(50)},
        {"id": "a-own", "isin": "IE00BJ0KDQ92", "name": "Own", "currency": "EUR", "value": D(10)}])
    lookthrough.set_status(state, "a-own", status="upload")
    calls = []

    def answer(request):
        calls.append(request.url.host)
        return ishares_holdings() if "get-product-data" in request.url.path else httpx.Response(404)

    r = lookthrough.update(state, depot, sources(answer))
    assert (r.fetched, r.none, r.errors) == (1, 1, [])
    assert state.funds()["a-world"]["name"] == "iShares World" and "a-own" not in state.funds()
    assert lookthrough.status(state, "a-stock")["status"] == "none"
    calls.clear()
    assert lookthrough.update(state, depot, sources(answer)).fetched == 0 and calls == []  # nothing due
    assert lookthrough.update(state, depot, sources(answer), force=True).fetched == 1


def test_a_cluster_risk_is_notified_once_and_never_when_accepted(tmp_path):
    from brokersync.xray import Finding

    state = State(tmp_path)
    one, two = Finding("stock:A", "stock", "A", D("0.2"), D("0.05")), Finding("country:US", "country", "US",
                                                                            D("0.7"), D("0.6"))
    assert lookthrough.new_risks(state, [one]) == [one]
    assert lookthrough.new_risks(state, [one]) == []
    state.set_meta(meta_keys.XRAY_ACCEPTED(), json.dumps(["country:US"]))
    assert lookthrough.new_risks(state, [one, two]) == []
    assert lookthrough.new_risks(state, []) == [] and lookthrough.new_risks(state, [one]) == [one]  # back again


def test_after_a_run_the_funds_are_fetched_and_new_risks_notified(tmp_path):
    from .fakes import FakeWealthfolio
    from .test_sync import setup

    wf = FakeWealthfolio()
    syncer, notifier = setup(tmp_path, wf)
    syncer.run()
    assert not any(t == "Klumpenrisiko" for t, _, _ in notifier.sent)  # no list yet: no false alarm
    State(tmp_path).delete_meta(meta_keys.FUND("IE00B4L5Y983"))  # iShares had no list: due again
    syncer._fund_sources = lambda: sources(
        lambda r: ishares_holdings() if "get-product-data" in r.url.path else httpx.Response(404))
    syncer.run()
    assert len(State(tmp_path).funds()["IE00B4L5Y983"]["constituents"]) == 5
    risks = [m for t, m, link in notifier.sent if t == "Klumpenrisiko"]
    assert len(risks) == 1 and "neue Klumpenrisiken" in risks[0]
    syncer.run()
    assert len([t for t, _, _ in notifier.sent if t == "Klumpenrisiko"]) == 1  # told once


# ── into Wealthfolio's taxonomies ────────────────────────────────────────────
def _wf():
    from brokersync.wealthfolio import WealthfolioClient

    from .fakes import PASSWORD, FakeWealthfolio

    fake = FakeWealthfolio()
    return fake, WealthfolioClient("http://wf.local:8080", PASSWORD, transport=fake.transport())


FUND_LINES = [["US0000000002", "A", "0.5", "USA", "Information Technology", "USD"],
              ["DE0000000001", "B", "0.3", "Germany", "Industrials", "EUR"],
              ["XX0000000001", "C", "0.15", "Narnia", "Software & Services", "EUR"]]


def test_risk_findings_use_constituents_not_fund_breakdowns_or_fallbacks(tmp_path):
    from brokersync import xray

    state = State(tmp_path)
    state.set_fund("a", "Fund A", [["~A", "Example Inc", "0.6", "", "IT", ""],
                                  ["~B", "Other", "0.2", "US", "", ""]])
    state.set_fund("b", "Fund B", [["US0000000002", "Example Inc.", "0.8", "DE", "Health", ""]])
    lookthrough.set_status(state, "a", regions=[["FR", "1"]], ff_sectors=[["Tech", "1"]])
    depot = Depot(positions=[{"id": "a", "isin": "", "name": "A", "currency": "EUR", "value": D(50)},
                             {"id": "b", "isin": "", "name": "B", "currency": "EUR", "value": D(25)},
                             {"id": "direct", "isin": "", "name": "Direct", "currency": "EUR", "value": D(25)}])
    limits = {**xray.LIMITS, "country": D("0.09"), "sector": D("0.09")}
    found = xray.findings(lookthrough.holdings(state, depot), limits, "EUR")
    assert [(f.key, f.value) for f in found if f.kind in ("country", "sector")] == [
        ("country:US", D("0.1")), ("sector:IT", D("0.5"))]


def test_countries_and_sectors_go_into_wealthfolio_without_touching_the_users_own(tmp_path):
    state = State(tmp_path)
    state.set_fund("a-world", "World", FUND_LINES)
    depot = Depot(positions=[{"id": "a-world", "isin": "", "name": "World", "currency": "EUR", "value": D(1)},
                             {"id": "a-stock", "isin": "", "name": "Stock", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    fake.assignments.append({"id": "y1", "assetId": "a-world", "taxonomyId": "regions", "categoryId": "country_DE",
                             "weight": 10000, "source": "AUTO"})  # Yahoo: only the domicile
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert (r.written, r.manual) == (2, 0) and r.unmatched == ["Narnia"]
    mine = sorted((a["taxonomyId"], a["categoryId"], a["weight"]) for a in fake.assignments)
    # A subcategory (Software & Services) counts for its sector; Narnia has no country: it stays unassigned.
    assert mine == [("industries_gics", "20", 3000), ("industries_gics", "45", 6500),
                    ("regions", "country_DE", 3000), ("regions", "country_US", 5000)]
    assert all(a["source"] == "BROKERSYNC" for a in fake.assignments)
    assert lookthrough.write_taxonomies(state, wf, depot).written == 0  # unchanged: not written again
    # The user sets the sector by hand: from now on it is left alone.
    fake.assignments = [a for a in fake.assignments if a["taxonomyId"] != "industries_gics"]
    fake.assignments.append({"id": "u1", "assetId": "a-world", "taxonomyId": "industries_gics", "categoryId": "45",
                             "weight": 10000, "source": "MANUAL"})
    state.set_fund("a-world", "World", [FUND_LINES[0], [*FUND_LINES[1][:2], "0.4", *FUND_LINES[1][3:]]])
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert (r.written, r.manual) == (1, 1)
    fake.assets = [{"id": "a-world"}, {"id": "a-stock"}]
    assert lookthrough.remove_taxonomies(wf) == 2
    assert [a["source"] for a in fake.assignments] == ["MANUAL"]


def test_german_country_and_sector_names_and_iso_codes_find_wealthfolios_categories(tmp_path):
    state = State(tmp_path)
    state.set_fund("a-world", "World", [["US0000000002", "A", "0.4", "Vereinigte Staaten von Amerika",
                                         "Informationstechnologie", "USD"],
                                        ["US0000000010", "B", "0.3", "US", "IT", "USD"],  # Vanguard: ISO codes
                                        ["DE0000000001", "C", "0.2", "Deutschland", "Industrie", "EUR"],
                                        ["IT0000000001", "D", "0.1", "IT", "", "EUR"]])  # Italy, no Wealthfolio
    depot = Depot(positions=[{"id": "a-world", "isin": "", "name": "World", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    r = lookthrough.write_taxonomies(state, wf, depot)
    mine = sorted((a["taxonomyId"], a["categoryId"], a["weight"]) for a in fake.assignments)
    assert ("regions", "country_US", 7000) in mine and ("regions", "country_DE", 2000) in mine
    assert ("industries_gics", "45", 7000) in mine and ("industries_gics", "20", 2000) in mine
    assert r.unmatched == ["IT"]  # Italy is no category of this fake: unassigned, never "Information Technology"


def test_taxonomies_ignore_names_that_normalize_to_empty(tmp_path):
    state = State(tmp_path)
    state.set_fund("a", "Fund", [["1", "A", "0.5", ",", ", ,", ""],
                                  ["2", "B", "0.5", "Narnia", "Mystery", ""]])
    depot = Depot(positions=[{"id": "a", "isin": "", "name": "Fund", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    result = lookthrough.write_taxonomies(state, wf, depot)
    assert result.unmatched == ["Mystery", "Narnia"]
    assert result.deliberate == []
    assert fake.assignments == []


def test_taxonomy_fallback_threshold_and_manual_assignment_are_independent(tmp_path):
    state = State(tmp_path)
    state.set_fund("a", "Fund", [["1", "A", "0.5", "USA", "IT", ""],
                                 ["2", "B", "0.3", "", "", ""]])
    lookthrough.set_status(state, "a", ff_regions=[["DE", "0.9"]], ff_sectors=[["Industrials", "0.9"]])
    depot = Depot(positions=[{"id": "a", "isin": "", "name": "Fund", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    fake.assignments.append({"id": "user", "assetId": "a", "taxonomyId": "industries_gics",
                             "categoryId": "20", "weight": 10000, "source": "MANUAL"})

    result = lookthrough.write_taxonomies(state, wf, depot)
    assert (result.written, result.manual) == (1, 1)
    assert {(a["taxonomyId"], a["categoryId"], a["weight"], a["source"]) for a in fake.assignments} == {
        ("regions", "country_US", 5000, "BROKERSYNC"), ("industries_gics", "20", 10000, "MANUAL")}
    assert lookthrough.status(state, "a").get("from_finanzfluss", []) == []


def test_a_run_writes_the_taxonomies_when_turned_on(tmp_path):
    from .fakes import FakeWealthfolio
    from .test_sync import setup

    wf = FakeWealthfolio()
    syncer, _ = setup(tmp_path, wf)
    syncer.run()
    State(tmp_path).set_fund("IE00B4L5Y983", "World", FUND_LINES)
    wf.assets = [{"id": "IE00B4L5Y983"}]
    syncer.run()
    assert wf.assignments == []  # off by default
    config_mod.update(tmp_path, lambda c: setattr(c, "lookthrough_write", True))
    syncer.run()
    assert {a["categoryId"] for a in wf.assignments} == {"country_US", "country_DE", "45", "20"}
    assert syncer.remove_taxonomies() == 4 and wf.assignments == []


def test_the_fund_finder_gives_the_ter_and_a_fetch_keeps_it_with_its_source(tmp_path, monkeypatch):
    from brokersync import acquisition

    state = State(tmp_path)
    depot = Depot(positions=[{"id": "a", "isin": "IE00B4L5Y983", "name": "iShares Other", "currency": "EUR",
                              "value": D(100)}])
    # In the shipped list, so the fetch reads the German screener's TER ("0,20 %" as a share).
    monkeypatch.setattr(acquisition, "KNOWN", {"IE00B4L5Y983": "251882"})

    def answer(request):
        if "get-product-data" in request.url.path:
            return ishares_holdings()
        if "product-screener" in request.url.path:
            return httpx.Response(200, json={"251882": {"isin": "IE00B4L5Y983", "portfolioId": 251882,
                                                        "fundName": "Example", "ter": "0,20 %"}})
        return httpx.Response(404)

    lookthrough.update(state, depot, Pass(transport=httpx.MockTransport(answer)))
    st = lookthrough.status(state, "a")
    assert lookthrough.ter(st) == (D("0.002"), "iShares") and st["ter_at"]
    lookthrough.set_status(state, "a", ter_manual="0.001")
    assert lookthrough.ter(lookthrough.status(state, "a")) == (D("0.001"), "manual")  # the user's first


def test_the_depot_reads_each_positions_trades_from_wealthfolio(tmp_path):
    fake, wf = _wf()
    fake.add_existing(accountId="acc-depot", activityType="BUY", date="2026-01-02T10:00:00Z", quantity="5",
                      unitPrice="1", fee="1", tax="0", amount="6", currency="EUR", assetId="IE00B4L5Y983")
    fake.add_existing(accountId="acc-depot", activityType="DEPOSIT", date="2026-01-02T10:00:00Z", amount="6",
                      currency="EUR")
    depot = lookthrough.read_depot(wf)
    [p] = depot.positions
    assert list(p["parts"]) == ["acc-depot"]
    assert p["trades"] == [costs.Trade(date(2026, 1, 2), "BUY", D(5), D(1), D(0), "acc-depot")]


def test_weights_above_100_percent_are_scaled_down_and_a_refused_fund_stops_no_other(tmp_path):
    state = State(tmp_path)
    # A negative cash line leaves the stocks at 110 %: Wealthfolio refuses more than 10000 basis points.
    state.set_fund("a-1", "One", [["US0000000002", "A", "0.6", "USA", "Industrials", "USD"],
                                  ["DE0000000001", "B", "0.5", "Germany", "Industrials", "EUR"],
                                  ["", "Cash", "-0.1", "", "", "EUR"]])
    state.set_fund("a-2", "Two", FUND_LINES)
    depot = Depot(positions=[{"id": "a-1", "isin": "", "name": "One", "currency": "EUR", "value": D(2)},
                             {"id": "a-2", "isin": "", "name": "Two", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    assert lookthrough.write_taxonomies(state, wf, depot).written == 4
    one = {(a["taxonomyId"], a["categoryId"]): a["weight"] for a in fake.assignments if a["assetId"] == "a-1"}
    assert one == {("regions", "country_US"): 5454, ("regions", "country_DE"): 4545, ("industries_gics", "20"): 10000}
    fake.assignments = []
    real = wf.replace_assignments

    def refuse_one(asset_id, *args):
        if asset_id == "a-1":
            raise lookthrough.WealthfolioError("refused")
        real(asset_id, *args)

    wf.replace_assignments = refuse_one  # type: ignore[method-assign]
    assert lookthrough.write_taxonomies(state, wf, depot).written == 2
    assert {a["assetId"] for a in fake.assignments} == {"a-2"}


def test_our_assignments_go_when_the_list_no_longer_names_them_and_remove_finds_sold_funds(tmp_path):
    state = State(tmp_path)
    state.set_fund("a-world", "World", FUND_LINES)
    depot = Depot(positions=[{"id": "a-world", "isin": "", "name": "World", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    lookthrough.write_taxonomies(state, wf, depot)
    state.set_fund("a-world", "World", [[k, n, w, "", s, c] for k, n, w, _, s, c in FUND_LINES])  # no countries
    lookthrough.write_taxonomies(state, wf, depot)
    assert {a["taxonomyId"] for a in fake.assignments} == {"industries_gics"}
    fake.assets = [{"id": "a-world"}]  # sold since: no position any more, our assignments still go
    assert lookthrough.remove_taxonomies(wf) == 2 and fake.assignments == []


def test_an_xlsx_cell_beyond_the_last_column_is_ignored():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {NS}><sheetData><row r="1"><c r="A1" t="inlineStr">'
                   '<is><t>Name</t></is></c><c r="ZZZZZZZZZZZZ1"><v>1</v></c></row></sheetData></worksheet>')
    assert lookthrough.xlsx_rows(data.getvalue()) == [["Name"]]


def test_a_pass_stops_when_its_time_is_up(tmp_path):
    depot = Depot(positions=[{"id": "a", "isin": "IE00B4L5Y983", "name": "World", "currency": "EUR",
                              "value": D(1)}])
    asked: list[str] = []
    result = lookthrough.update(State(tmp_path), depot, sources(lambda r: asked.append(str(r.url))), budget=-1)
    assert (result.fetched, result.none, asked) == (0, 0, [])


def test_one_position_can_be_fetched_alone_and_lists_are_due_again_the_next_day(tmp_path):
    depot = Depot(positions=[{"id": i, "isin": i, "name": "iShares " + i, "currency": "EUR", "value": D(1)}
                             for i in ("IE00B4L5Y983", "IE00B5BMR087")])
    asked: list[str] = []
    by_portfolio = {"251882": "IE00B4L5Y983", "999999": "IE00B5BMR087"}

    def answer(request):
        if "get-product-data" in request.url.path:
            asked.append(by_portfolio[request.url.params["portfolioId"]])
            return ishares_holdings()
        if "product-screener" in request.url.path:
            return httpx.Response(200, json={
                pid: {"isin": isin, "portfolioId": int(pid), "fundName": "Example"}
                for pid, isin in by_portfolio.items()})
        return httpx.Response(404)

    state = State(tmp_path)
    assert lookthrough.update(state, depot, Pass(transport=httpx.MockTransport(answer)), force=True,
                              only="IE00B5BMR087").fetched == 1
    assert asked == ["IE00B5BMR087"]
    assert lookthrough.REFRESH_DAYS < 1  # the daily timer finds yesterday's list due


def test_safe_mode_still_refreshes_the_lists_but_contacts_no_broker(tmp_path):
    from .fakes import FakeWealthfolio
    from .test_sync import setup

    wf = FakeWealthfolio()
    syncer, _ = setup(tmp_path, wf)
    syncer._fund_sources = lambda: sources(lambda r: httpx.Response(404))
    syncer.run()
    State(tmp_path).delete_meta(meta_keys.FUND("IE00B4L5Y983"))  # due again
    config_mod.update(tmp_path, lambda c: setattr(c, "sync_mode", "safe"))
    syncer._fund_sources = lambda: sources(
        lambda r: ishares_holdings() if "get-product-data" in r.url.path else httpx.Response(404))
    created = len(wf.created)
    assert syncer.run() == []  # no broker in safe mode
    assert len(wf.created) == created and "IE00B4L5Y983" in State(tmp_path).funds()


def test_an_ishares_fund_without_a_list_gets_its_reason_and_the_pass_is_recorded(tmp_path):
    state = State(tmp_path)
    depot = Depot(positions=[
        {"id": "a-unknown", "isin": "IE00B5BMR087", "name": "iShares Core S&P 500", "currency": "EUR", "value": D(9)},
        {"id": "a-noisin", "isin": "", "name": "iShares Example", "currency": "EUR", "value": D(8)},
        {"id": "a-other", "isin": "IE00BK5BQT80", "name": "Vanguard All-World", "currency": "EUR", "value": D(7)},
        {"id": "a-stock", "isin": "US0378331005", "name": "Apple", "currency": "USD", "value": D(6)}])
    r = lookthrough.update(state, depot, sources(lambda req: httpx.Response(404)))
    assert (r.fetched, r.none, len(r.errors)) == (0, 1, 3)
    assert "Keine Positionsliste für IE00B5BMR087" in lookthrough.status(state, "a-unknown")["error"]
    assert "keine ISIN" in lookthrough.status(state, "a-noisin")["error"]
    assert "Vanguard: Keine Positionsliste für IE00BK5BQT80" in lookthrough.status(state, "a-other")["error"]
    assert lookthrough.status(state, "a-stock")["status"] == "none"  # a stock is no fund: no error
    assert lookthrough.last_pass(state) | {"at": ""} == {"fetched": 0, "none": 1, "failed": 3, "finder": "", "at": ""}


def test_a_stock_the_search_could_not_check_is_not_counted_as_failed(tmp_path):
    state = State(tmp_path)
    depot = Depot(positions=[
        {"id": "a-etf", "isin": "IE00B5BMR087", "name": "iShares Core S&P 500", "currency": "EUR", "value": D(9)},
        {"id": "a-stock", "isin": "US0378331005", "name": "Apple", "currency": "USD", "value": D(5)}])
    r = lookthrough.update(state, depot, search(b"<html>splash</html>"))
    assert [e.split(":")[0] for e in r.errors] == ["iShares Core S&P 500"]
    assert lookthrough.last_pass(state)["finder"] == ""


# Fabricated, in the layout of the product page's download (Excel 2003 XML, 10/2026): sheets by name, the holdings
# below a line of fund details, numbers typed, a bare & in a name, an empty cell skipped with ss:Index.


def test_the_batch_script_keeps_old_numbers_and_adds_the_finders_ones(tmp_path, monkeypatch):
    import runpy
    import sys
    from pathlib import Path

    answer = tmp_path / "nl.json"
    answer.write_text(json.dumps({"308858": {"isin": "IE00BJ5JNY98"}, "280510": {"isin": "IE00B3WJKG14"}}))
    out = tmp_path / "products.json"
    from brokersync import acquisition

    monkeypatch.setattr(acquisition, "PRODUCTS_FILE", out)
    monkeypatch.setattr(acquisition, "KNOWN", {"IE0000000017": "111111"})
    monkeypatch.setattr(sys, "argv", ["ishares_products.py", str(answer)])
    runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "ishares_products.py"))
    assert json.loads(out.read_text()) == {"IE0000000017": "111111", "IE00B3WJKG14": "280510",
                                           "IE00BJ5JNY98": "308858"}
    answer.write_text("{}")
    with pytest.raises(SystemExit, match="nothing written"):
        runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "ishares_products.py"))


# ── other issuers (fabricated answers in each issuer's layout) ───────────────
FIVE = ["US0000000002", "US0000000010", "US0000000028", "US0000000036", "US0000000044"]


def issuers(answers: dict[str, httpx.Response]) -> tuple[Pass, list[str]]:
    """Passes whose requests are answered by the first key found in the URL; the rest 404."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return next((r for k, r in answers.items() if k in str(request.url)), httpx.Response(404))
    return Pass(transport=httpx.MockTransport(answer)), asked


def test_vanguard_identifier_list_is_read_in_batches():
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        ports = json.loads(request.content)["variables"]["portIds"]
        asked.append(len(ports))
        return httpx.Response(200, json={"data": {"funds": [
            {"portId": "9506", "profile": {"identifiers": [{"altIdCode": "ISIN", "altIdValue": "IE00B8GKDB10"}]}}]
            if "9506" in ports else []}})
    s = Pass(transport=httpx.MockTransport(answer))
    assert s.finder_ids("Vanguard")["IE00B8GKDB10"] == "9506"
    assert asked == [1000] * 10


def test_the_issuer_comes_from_the_name_and_a_stock_is_no_fund():
    def p(name):
        return {"name": name}
    assert lookthrough.issuer(p("State Street SPDR S&P 500 UCITS ETF"), {}) == "SPDR"
    assert lookthrough.issuer(p("Xtrackers NASDAQ 100 UCITS ETF 1C"), {}) == "Xtrackers"
    assert lookthrough.issuer(p("L&G Cyber Security UCITS ETF"), {}) == "L&G"
    assert lookthrough.issuer(p("Vanguard FTSE All-World High Dividend Yield"), {}) == "Vanguard"
    assert lookthrough.issuer(p("Lyxor Core MSCI World"), {}) == "Amundi"
    assert lookthrough.issuer(p("Some fund"), {"url": "https://www.ishares.com/x"}) == "iShares"
    assert not lookthrough.is_fund(p("Allianz SE"), {}) and not lookthrough.is_fund(p("Mercedes-Benz Group AG"), {})
    assert lookthrough.is_fund(p("Unknown Issuer MSCI World UCITS ETF"), {})
    assert lookthrough.issuer(p("Unknown Issuer MSCI World UCITS ETF"), {}) == ""


LGIM_URL = "https://fundcentres.lgim.com/srp/documents-id/00000000-0000-4000-8000-000000000000/Fundholdings.csv"


def test_a_fund_without_the_issuers_ter_gets_finanzfluss_and_asks_again_only_after_a_month(tmp_path):
    state = State(tmp_path)
    depot = Depot(positions=[
        {"id": "a-ubs", "isin": "LU0000000000", "name": "UBS Example UCITS ETF", "currency": "EUR", "value": D(9)},
        {"id": "a-own", "isin": "IE0000000017", "name": "Example UCITS ETF", "currency": "EUR", "value": D(8)}])
    lookthrough.set_status(state, "a-ubs", status="upload")
    lookthrough.set_status(state, "a-own", status="upload", ter="0.002", ter_source="SPDR")
    faq = '"text":"Der Example Fonds hat eine Gesamtkostenquote (TER) von 0,22%. Das bedeutet …"'
    s, asked = issuers({"finanzfluss.de/informer/etf/lu0000000000/": httpx.Response(200, text=faq)})
    lookthrough.update(state, depot, s)
    assert lookthrough.ter(lookthrough.status(state, "a-ubs")) == (D("0.0022"), "Finanzfluss")
    assert lookthrough.ter(lookthrough.status(state, "a-own")) == (D("0.002"), "SPDR")  # the issuer's stays
    assert sorted(asked) == ["https://www.finanzfluss.de/informer/etf/ie0000000017/",  # its breakdown
                             "https://www.finanzfluss.de/informer/etf/lu0000000000/"]
    asked.clear()
    lookthrough.update(state, depot, s)
    assert asked == []  # asked lately


def test_a_fund_without_countries_takes_its_issuers_breakdown_else_the_country_other_funds_name(tmp_path):
    state = State(tmp_path)
    state.set_fund("a-world", "World", [["~A", "APPLE INC", "0.5", "", "IT", "USD"]])  # iShares: no country
    lookthrough.set_status(state, "a-world", regions=[["US", "0.7285"], ["DE", "0.0205"]])
    state.set_fund("a-tech", "Tech", [["~A", "Apple Inc.", "0.6", "", "IT", "USD"],
                                     ["~X", "Unknown Corp", "0.4", "", "IT", "USD"]])
    state.set_fund("a-spdr", "S&P", [["US0378331005", "APPLE INC", "0.07", "United States", "IT", "USD"]])
    depot = Depot(positions=[{"id": k, "isin": "", "name": k, "currency": "EUR", "value": D(1)}
                             for k in ("a-world", "a-tech", "a-spdr")])
    fake, wf = _wf()
    lookthrough.write_taxonomies(state, wf, depot)
    regions = sorted((a["assetId"], a["categoryId"], a["weight"]) for a in fake.assignments
                     if a["taxonomyId"] == "regions")
    # World: the issuer's breakdown (Other and cash stay unassigned); Tech: Apple's country from the S&P fund.
    assert regions == [("a-spdr", "country_US", 700), ("a-tech", "country_US", 6000),
                       ("a-world", "country_DE", 205), ("a-world", "country_US", 7285)]


def test_issuers_spellings_without_commas_dws_sectors_and_a_single_country_fund(tmp_path, monkeypatch):
    state = State(tmp_path)
    state.set_fund("a-x", "X", [["US0000000002", "A", "0.5", "Taiwan Region", "Technologie", "USD"],
                                ["US0000000010", "B", "0.3", "Großbritannien (UK)", "Industrieunternehmen", "USD"]])
    depot = Depot(positions=[{"id": "a-x", "isin": "", "name": "X", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    fake.categories["regions"] += [{"id": "country_TW", "name": "Taiwan", "parentId": "R3020"},
                                   {"id": "country_GB", "name": "United Kingdom", "parentId": "R1010"}]
    fake.categories["industries_gics"].append({"id": "101020", "name": "Oil, Gas & Consumable Fuels",
                                               "parentId": "10"})
    fake.categories["industries_gics"].append({"id": "10", "name": "Energy", "parentId": None})
    lookthrough.write_taxonomies(state, wf, depot)
    mine = sorted((a["categoryId"], a["weight"]) for a in fake.assignments)
    assert mine == [("20", 3000), ("45", 5000), ("country_GB", 3000), ("country_TW", 5000)]
    fake.assignments.clear()
    state.set_fund("a-x", "X", [["US0000000002", "A", "0.5", "", "Oil Gas & Consumable Fuels", "USD"]])  # SPDR
    lookthrough.write_taxonomies(state, wf, depot)
    assert [(a["categoryId"], a["weight"]) for a in fake.assignments] == [("10", 5000)]
    fake.assignments.clear()
    fake.categories["industries_gics"] += [{"id": "2030", "name": "Transportation", "parentId": "20"},
                                           {"id": "203040", "name": "Road & Rail", "parentId": "2030"}]
    state.set_fund("a-x", "X", [["US0000000002", "A", "0.5", "", "Ground Transportation", "USD"]])  # GICS 2023
    lookthrough.write_taxonomies(state, wf, depot)
    assert [(a["categoryId"], a["weight"]) for a in fake.assignments] == [("20", 5000)]
    # iShares' fund finder names a single-country fund's country, also for a fund from the shipped list:
    # the fetch returns it (the same screener row carries the portfolioId the library's index lookup needs).
    from brokersync import acquisition

    monkeypatch.setattr(acquisition, "KNOWN", {"IE00BZCQB185": "280510"})
    rows = {"1": {"isin": "IE00BZCQB185", "portfolioId": 280510, "fundName": "Example India",
                  "productPageUrl": "/de/produkte/280510/x", "aladdinCountry": "Indien"},
            "2": {"isin": "IE00B4L5Y983", "portfolioId": 251882, "fundName": "Example World",
                  "productPageUrl": "/de/produkte/251882/y", "aladdinCountry": "Weitere"}}
    s, asked = issuers({"product-screener": httpx.Response(200, json=rows),
                        "get-product-data": ishares_holdings()})
    assert s.fetch("IE00BZCQB185", by="iShares").fund_country == "Indien"
    with pytest.raises(NoSource):  # not in the shipped list: no fund country, and the finder is not read again
        s.fetch("US0378331005", by="iShares")
    # The screener answered the library's index lookup per fetch and the finder read once a pass.
    assert sum("product-screener" in url for url in asked) == 3


# Fabricated, in the layout of a Finanzfluss ETF page (its country and industry blocks).
FF_PAGE = ('"text":"Der Example Fonds hat eine Gesamtkostenquote (TER) von 0,22%." <h3>Länder</h3>'
           + "".join(f'<span class="sr-only">{c}</span><p class="country-name">{n}</p>'
                     f'<progress class="progress-bar" value="{w}" max="100">{w}</progress>'
                     for c, n, w in (("US", "Vereinigte Staaten", "70"), ("DE", "Deutschland", "20")))
           + "<h3>Regionen</h3> <h3>Branchen</h3>"
           + "".join(f'<div class="label ml-[8px]">{n}</div><progress class="progress-bar" value="{w}" max="100">'
                     for n, w in (("Halbleiter", "50"), ("Fahrzeuge &amp; Komponenten", "30"), ("Exotisches", "5")))
           + "<h3>Anlageklassen</h3>")


def test_finanzfluss_breaks_down_a_fund_whose_list_names_no_countries_or_sectors(tmp_path):
    ff = lookthrough.finanzfluss_page(FF_PAGE)
    assert ff["ter"] == D("0.0022") and ff["regions"] == [["US", "0.7"], ["DE", "0.2"]]
    assert ff["sectors"] == [["Information Technology", "0.5"], ["Consumer Discretionary", "0.3"],
                             ["Exotisches", "0.05"]]
    state = State(tmp_path)
    state.set_fund("a-lg", "L&G", [["~A", "A CORP", "0.6", "", "", "USD"], ["~B", "B CORP", "0.4", "", "", "USD"]])
    lookthrough.set_status(state, "a-lg", ff_regions=ff["regions"], ff_sectors=ff["sectors"])
    state.set_fund("a-own", "Own", [["US0000000002", "C", "0.9", "Germany", "Industrials", "EUR"]])
    lookthrough.set_status(state, "a-own", ff_regions=[["US", "1"]], ff_sectors=[])
    depot = Depot(positions=[{"id": k, "isin": "", "name": k, "currency": "EUR", "value": D(1)}
                             for k in ("a-lg", "a-own")])
    fake, wf = _wf()
    r = lookthrough.write_taxonomies(state, wf, depot)
    mine = sorted((a["assetId"], a["categoryId"], a["weight"]) for a in fake.assignments)
    # L&G's list names nothing: Finanzfluss' breakdown; the own fund's list covers more than Finanzfluss: its own.
    assert mine == [("a-lg", "45", 5000), ("a-lg", "country_DE", 2000), ("a-lg", "country_US", 7000),
                    ("a-own", "20", 9000), ("a-own", "country_DE", 9000)]
    assert "Exotisches" in r.unmatched
    assert lookthrough.status(state, "a-lg")["from_finanzfluss"] == ["regions", "industries_gics"]
    assert not lookthrough.status(state, "a-own").get("from_finanzfluss")


def test_an_empty_finanzfluss_page_keeps_the_breakdown_read_before(tmp_path, caplog):
    """#134 D1: Finanzfluss changing its page must not wipe the countries and sectors it gave last time."""
    state = State(tmp_path)
    depot = Depot(positions=[{"id": "a-ubs", "isin": "LU0000000000", "name": "UBS Example UCITS ETF",
                              "currency": "EUR", "value": D(9)}])
    lookthrough.set_status(state, "a-ubs", status="upload", ff_regions=[["US", "0.6"]], ff_sectors=[["IT", "0.2"]])
    s, _ = issuers({"finanzfluss.de/informer/etf/lu0000000000/": httpx.Response(200, text="<html></html>")})
    lookthrough.update(state, depot, s, force=True)
    st = lookthrough.status(state, "a-ubs")
    assert st["ff_regions"] == [["US", "0.6"]] and st["ff_sectors"] == [["IT", "0.2"]]
    assert "gave nothing" in caplog.text


# Wealthfolio's GICS categories the #166 names map to (ids as in its seed), each under its sector.
GICS_166 = [("15", "Materials", None), ("151050", "Paper & Forest Products", "15"),
            ("20201050", "Environmental & Facilities Services", "20"),
            ("2020", "Commercial & Professional Services", "20"),
            ("201050", "Industrial Conglomerates", "20"), ("25", "Consumer Discretionary", None),
            ("25302010", "Education Services", "25"), ("25203010", "Apparel, Accessories & Luxury Goods", "25"),
            ("30", "Consumer Staples", None), ("30202010", "Agricultural Products", "30"),
            ("35", "Health Care", None), ("352030", "Life Sciences Tools & Services", "35")]


@pytest.mark.parametrize(("name", "sector"), [
    ("Abfallwirtschaft", "20"), ("Bildung", "25"), ("Forsterzeugnisse", "15"), ("Kleidung & Accessoires", "25"),
    ("Konglomerate", "20"), ("Landwirtschaft", "30"), ("Med. Diagnostik & Forschung", "35"),
    ("Unternehmensdienste", "20")])
def test_finanzfluss_industries_without_a_sector_of_their_own_find_their_gics_sector(tmp_path, name, sector):
    """#166: each industry goes to the GICS industry it belongs to, rolled up to its sector."""
    state = State(tmp_path)
    lookthrough.set_status(state, "a-ff", ff_regions=[], ff_sectors=[[name, "0.6"]])
    fake, wf = _wf()
    fake.categories["industries_gics"] += [{"id": i, "name": n, "parentId": p} for i, n, p in GICS_166]
    depot = Depot(positions=[{"id": "a-ff", "isin": "", "name": "F", "currency": "EUR", "value": D(1)}])
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert [(a["categoryId"], a["weight"]) for a in fake.assignments] == [(sector, 6000)]
    assert r.unmatched == [] and r.deliberate == []


def test_cash_other_unknown_and_pseudo_codes_stay_unassigned_and_are_named_apart(tmp_path):
    """#166: what is no country or sector is never given a category and is listed as deliberate; a real country
    Wealthfolio has no category for (Côte d'Ivoire, Jersey) stays a plain "without a category"."""
    state = State(tmp_path)
    state.set_fund("a-w", "W", [["US0000000002", "A", "0.5", "US", "Information Technology", "USD"],
                                ["CI0000000001", "B", "0.1", "CI", "Other", "XOF"],
                                ["JE0000000001", "C", "0.1", "JE", "unbekannt", "GBP"],
                                ["-", "CASH", "0.1", "XE", "Barmittel & Derivate", "EUR"]])
    depot = Depot(positions=[{"id": "a-w", "isin": "", "name": "W", "currency": "EUR", "value": D(1)}])
    fake, wf = _wf()
    fake.categories["industries_gics"].append({"id": "x", "name": "Other", "parentId": None})  # never taken
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert sorted((a["categoryId"], a["weight"]) for a in fake.assignments) == [("45", 5000), ("country_US", 5000)]
    assert r.unmatched == ["CI", "JE"] and r.deliberate == ["Barmittel & Derivate", "Other", "XE", "unbekannt"]
    assert json.loads(state.meta(meta_keys.TAXONOMIES_LAST()))["deliberate"] == r.deliberate


@pytest.mark.parametrize(("name", "sector"), [
    ("Banking", "40"), ("Brokerage/Asset Managers/Exchanges", "40"), ("Finance Companies", "40"),
    ("Financial Other", "40"), ("Insurance", "40"), ("Communications", "50"), ("Consumer Cyclical", "25"),
    ("Consumer Non-Cyclical", "30"), ("Healthcare", "35"), ("Technology", "45"), ("Electric", "55"),
    ("Natural Gas", "55"), ("Utility Other", "55"), ("Capital Goods", "20"), ("Transportation", "20"),
    ("Industrial Other", "20"), ("Basic Industry", "15"), ("Reits", "60")])
def test_bloomberg_bond_sectors_of_a_corporate_issuer_find_their_gics_sector(tmp_path, name, sector):
    """A bond fund's holdings name Bloomberg's sectors (iShares): a corporate issuer's sector counts for the
    GICS sector of its business (Banking for Financials, Basic Industry - chemicals, metals & mining, paper -
    for Materials, REITs for Real Estate)."""
    state = State(tmp_path)
    state.set_fund("a-bond", "Bond", [["US0000000002", "A", "0.6", "US", name, "USD"]])
    fake, wf = _wf()
    fake.categories["industries_gics"] += [{"id": i, "name": n, "parentId": None} for i, n in (
        ("15", "Materials"), ("25", "Consumer Discretionary"), ("30", "Consumer Staples"),
        ("35", "Health Care"), ("40", "Financials"), ("50", "Communication Services"),
        ("55", "Utilities"), ("60", "Real Estate"))]
    depot = Depot(positions=[{"id": "a-bond", "isin": "", "name": "Bond", "currency": "EUR", "value": D(1)}])
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert [(a["categoryId"], a["weight"]) for a in fake.assignments
            if a["taxonomyId"] == "industries_gics"] == [(sector, 6000)]
    assert r.unmatched == [] and r.deliberate == []


def test_bloomberg_bond_sectors_without_a_gics_sector_stay_unassigned_on_purpose(tmp_path):
    """Treasuries, agency and securitized bonds have no GICS sector (their issuer is a state or a pool of
    assets): they are never given one and are named apart as deliberate, not as without a category."""
    state = State(tmp_path)
    names = ["Treasuries", "Agency Fixed Rate", "CMBS", "Government Guaranteed", "Hybrid Collateralized"]
    state.set_fund("a-bond", "Bond", [[f"US000000000{n}", f"B{n}", "0.2", "US", name, "USD"]
                                      for n, name in enumerate(names)])
    fake, wf = _wf()
    depot = Depot(positions=[{"id": "a-bond", "isin": "", "name": "Bond", "currency": "EUR", "value": D(1)}])
    r = lookthrough.write_taxonomies(state, wf, depot)
    assert [a for a in fake.assignments if a["taxonomyId"] == "industries_gics"] == []
    assert r.unmatched == [] and r.deliberate == sorted(names)


def test_a_fund_without_asset_class_gets_the_one_its_name_names_never_a_guessed_one(tmp_path):
    """wealthfolio-importer-addon#141: only Wealthfolio's own name rules, only with no asset class at all,
    as AUTO; everything else is listed for *Prüfung*."""
    state = State(tmp_path)
    pos = [("a-bond", "iShares Core Euro Govt Bond UCITS ETF"), ("a-gold", "Xtrackers Physical Gold ETC"),
           ("a-world", "iShares Core MSCI World UCITS ETF"), ("a-miners", "VanEck Gold Miners UCITS ETF"),
           ("a-user", "Amundi Euro Government Bond UCITS ETF"), ("a-stock", "Bondholder Corp")]
    depot = Depot(positions=[{"id": i, "isin": "", "name": n, "currency": "EUR", "value": D(1)} for i, n in pos])
    fake, wf = _wf()
    fake.assignments.append({"id": "u1", "assetId": "a-user", "taxonomyId": "asset_classes", "categoryId": "EQUITY",
                             "weight": 10000, "source": "MANUAL"})
    found = lookthrough.asset_classes(state, wf, depot, write=False)  # read only: nothing written
    assert len(fake.assignments) == 1 and found["named"] == {}
    assert [p["id"] for p in found["missing"]] == ["a-bond", "a-gold", "a-world", "a-miners", "a-stock"]
    found = lookthrough.asset_classes(state, wf, depot, write=True)
    mine = sorted((a["assetId"], a["categoryId"], a["weight"], a["source"]) for a in fake.assignments)
    assert mine == [("a-bond", "FIXED_INCOME", 10000, "AUTO"), ("a-gold", "COMMODITIES", 10000, "AUTO"),
                    ("a-user", "EQUITY", 10000, "MANUAL")]  # the user's own stays
    assert [p["id"] for p in found["missing"]] == ["a-world", "a-miners", "a-stock"]
    again = lookthrough.asset_classes(state, wf, depot, write=True)  # still shown as taken from the name
    assert sorted(again["named"]) == ["a-bond", "a-gold"] and len(fake.assignments) == 3
    # Wealthfolio's provider replaces ours: no longer "from the name"
    for a in fake.assignments:
        if a["assetId"] == "a-bond":
            a["categoryId"] = "EQUITY"
    assert sorted(lookthrough.asset_classes(state, wf, depot, write=True)["named"]) == ["a-gold"]
