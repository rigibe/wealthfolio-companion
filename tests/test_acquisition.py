import json
from decimal import Decimal

import httpx
import pytest

from brokersync import acquisition, lookthrough
from brokersync.acquisition import Pass
from brokersync.fund_snapshot import FundSnapshot
from brokersync.xray import Constituent


def _rows(*pairs):
    return [{"name": name, "isin": "", "weight": weight} for name, weight in pairs]


INDEX_ROWS = _rows(("Alpha", 40), ("Beta", 20), ("Gamma", 15), ("Delta", 10), ("Epsilon", 5), ("Zeta", 5))
FUND_ROWS = _rows(("Basket A", 50), ("Basket B", 20), ("Basket C", 15), ("Basket D", 10), ("Basket E", 5))


def _invesco_pass(pages):
    """A pass whose transport answers the Invesco kinds from `pages` ({kind: (status, rows)})."""
    asked = []

    def answer(request):
        kind = request.url.path.rsplit("/", 1)[-1]
        asked.append(kind)
        status, rows = pages.get(kind, (404, None))
        return httpx.Response(status, json={"holdings": rows or []})

    return Pass(transport=httpx.MockTransport(answer)), asked


def test_fetch_invesco_prefers_the_index_list_and_never_asks_for_the_fund_list():
    # ADR-0001: index constituents are the exposure; the fund list is only a fallback.
    # A library bump that routes Invesco through holdings/fund must fail this test.
    passed, asked = _invesco_pass({"index": (200, INDEX_ROWS), "fund": (200, FUND_ROWS)})
    try:
        result = passed.fetch("IE00B3YCGJ38", by="Invesco")
    finally:
        passed.close()
    assert asked == ["index"]  # the fund list is not even asked when the index list answers
    assert result.source == "Invesco"
    assert result.note == ""
    assert result.constituents[0].name == "Alpha"
    assert result.constituents[0].weight == Decimal("0.4")
    assert sum(c.weight for c in result.constituents) == Decimal("0.95")
    assert result.ter is None and result.fund_country is None


def test_fetch_invesco_falls_back_to_the_fund_list_marked_as_basket_when_index_is_missing():
    passed, asked = _invesco_pass({"index": (404, None), "fund": (200, FUND_ROWS)})
    try:
        result = passed.fetch("IE00B3YCGJ38", by="Invesco")
    finally:
        passed.close()
    assert asked == ["index", "fund"]
    assert result.note == "fund_holdings"
    assert result.constituents[0].name == "Basket A"


def test_fetch_invesco_falls_back_when_the_index_list_is_incomplete():
    passed, asked = _invesco_pass({"index": (200, _rows(("Only", 5))), "fund": (200, FUND_ROWS)})
    try:
        result = passed.fetch("IE00B3YCGJ38", by="Invesco")
    finally:
        passed.close()
    assert asked == ["index", "fund"]
    assert result.note == "fund_holdings"
    assert result.constituents[0].name == "Basket A"


def test_fetch_invesco_drops_zero_weight_rows_and_reports_no_source_when_neither_answers():
    passed, _ = _invesco_pass({"index": (404, None),
                               "fund": (200, [*FUND_ROWS, {"name": "Empty", "weight": 0}])})
    try:
        result = passed.fetch("IE00B3YCGJ38", by="Invesco")
        assert [c.name for c in result.constituents] == [row["name"] for row in FUND_ROWS]
    finally:
        passed.close()
    passed, _ = _invesco_pass({})
    try:
        with pytest.raises(acquisition.NoSource):
            passed.fetch("IE00B3YCGJ38", by="Invesco")
    finally:
        passed.close()


def _ishares_pass(rows, isin="IE00BMTX1Y45"):
    """A pass whose transport answers the library's iShares screener index and holdings component
    from fabricated (name, ticker, isin, weight) rows, in the library's recorded column shape."""
    def column(i):
        return {"value": [row[i] for row in rows]}

    def answer(request):
        if "get-product-data" in request.url.path:
            points = {"issueName": column(0), "holdingPercent": column(3), "isin": column(2),
                      "ticker": column(1), "countryOfRisk": {"value": ["United States"] * len(rows)},
                      "sectorName": {"value": ["Information Technology"] * len(rows)},
                      "marketCurrencyCode": {"value": ["USD"] * len(rows)},
                      "assetClass": {"value": ["Equity"] * len(rows)}, "asOfDate": {"value": "20261210"}}
            node = points
            for key in ("dataPointsByNameMap", "all", "containersByNameMap", "holdings", "componentsByNameMap"):
                node = {key: node}
            return httpx.Response(200, json=node)
        return httpx.Response(200, json={"123456": {"isin": isin, "portfolioId": 123456,
                                                    "fundName": "Example Swap"}})

    return Pass(transport=httpx.MockTransport(answer))


# A swap-index line dominating the list: the SPTR line at ~100 %, the basket equities twice each
# (long holding and offsetting swap leg, netting to ~0) and a cash line - ADR 0001's evidence.
SWAP_ROWS = [("S&P 500 TOTAL RETURN INDEX 500", "SPTR", None, 99.94418),
             ("APPLE", "AAPL", "US0378331005", 4.378), ("APPLE", "AAPL", "US0378331005", -4.378),
             ("MICROSOFT", "MSFT", "US5949181045", 2.0), ("MICROSOFT", "MSFT", "US5949181045", -2.0),
             ("CASH USD", "USD", None, 0.05582)]


def test_fetch_ishares_swap_list_is_marked_swap_when_the_swap_index_line_dominates():
    # Predicate, stated: a constituent is a swap-index line when its ticker is SPTR (key SPTR or
    # SPTR:<exchange>) or its name contains TOTAL RETURN INDEX, and it dominates when its weight
    # is more than half the fund. The rows themselves are kept unchanged (the basket pairs net out
    # in the weight computation); only the note marks the list as a basket.
    passed = _ishares_pass(SWAP_ROWS)
    try:
        result = passed.fetch("IE00BMTX1Y45", by="iShares")
    finally:
        passed.close()
    assert result.source == "iShares"
    assert result.note == "swap"
    assert result.constituents[0].name == "S&P 500 TOTAL RETURN INDEX 500"
    assert result.constituents[0].key == "SPTR:"
    assert result.constituents[0].weight == Decimal("0.9994418")
    assert len(result.constituents) == len(SWAP_ROWS)


def test_fetch_ishares_physical_list_carries_no_swap_note():
    rows = [(f"EXAMPLE {n}", f"T{n}", None, 20.0) for n in range(5)]
    passed = _ishares_pass(rows, isin="IE00B4L5Y983")
    try:
        result = passed.fetch("IE00B4L5Y983", by="iShares")
    finally:
        passed.close()
    assert result.note == ""


def test_fetch_ishares_swap_note_needs_a_dominant_swap_index_line_not_just_a_large_line():
    # A large ordinary line is not a swap-index line, and a small swap-index line does not dominate.
    big = [("BIG CORP", "BIG", None, 60.0)] + [(f"EXAMPLE {n}", f"T{n}", None, 10.0) for n in range(4)]
    passed = _ishares_pass(big, isin="IE00B4L5Y983")
    try:
        assert passed.fetch("IE00B4L5Y983", by="iShares").note == ""
    finally:
        passed.close()
    small_swap = [("S&P 500 TOTAL RETURN INDEX 500", "SPTR", None, 10.0)] + \
                 [(f"EXAMPLE {n}", f"T{n}", None, 22.5) for n in range(4)]
    passed = _ishares_pass(small_swap, isin="IE00B4L5Y983")
    try:
        assert passed.fetch("IE00B4L5Y983", by="iShares").note == ""
    finally:
        passed.close()


def test_fetch_ishares_swap_note_recognises_a_total_return_index_name_without_the_sptr_ticker():
    # ADR 0001's evidence names the line by ticker *and* name ("SPTR", "S&P 500 TOTAL RETURN INDEX 500");
    # the name arm exists because the library may not supply a ticker for it - then its key is the
    # upper-cased name, never SPTR. A total-return index is not a security a physical fund holds, so a
    # dominant line named so is the swap index just the same.
    rows = [("S&P 500 TOTAL RETURN INDEX 500", "", None, 99.0)] + \
           [(f"EXAMPLE {n}", f"T{n}", None, 0.25) for n in range(4)]
    passed = _ishares_pass(rows, isin="IE00BMTX1Y45")
    try:
        assert passed.fetch("IE00BMTX1Y45", by="iShares").note == "swap"
    finally:
        passed.close()


def test_fetch_ishares_swap_note_needs_dominance_also_for_a_total_return_index_name():
    # The guard is dominance (> half the stated weight), by either arm: a total-return-index-named line
    # that does not dominate marks nothing.
    rows = [("S&P 500 TOTAL RETURN INDEX 500", "", None, 10.0)] + \
           [(f"EXAMPLE {n}", f"T{n}", None, 22.5) for n in range(4)]
    passed = _ishares_pass(rows, isin="IE00B4L5Y983")
    try:
        assert passed.fetch("IE00B4L5Y983", by="iShares").note == ""
    finally:
        passed.close()


def test_rate_limit_ends_the_pass_and_further_requests_are_refused_without_issuing():
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(429)

    passed = Pass(transport=httpx.MockTransport(answer))
    try:
        with pytest.raises(acquisition.SourceError, match="429"):
            passed.fetch("LU1681043599", by="Amundi")
        # A following library lookup is refused without issuing a request (and, as before, reads
        # as not-found at the fetch entry because the blocked lookup never started).
        with pytest.raises(acquisition.NoSource):
            passed.fetch("IE00BK5BQT80", by="Vanguard")
        # A direct fetch is refused with the 429 text itself, likewise without issuing.
        with pytest.raises(acquisition.SourceError, match="429"):
            passed.finanzfluss("IE00B4L5Y983")
        assert len(asked) == 1
    finally:
        passed.close()


def test_fetch_refuses_a_redirect_to_an_untrusted_host():
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/holdings"})

    passed = Pass(transport=httpx.MockTransport(answer))
    try:
        with pytest.raises(acquisition.SourceError):
            passed.fetch("LU1681043599", by="Amundi")
        assert asked and all("evil.example" not in url for url in asked)
    finally:
        passed.close()


def test_library_path_keeps_its_own_larger_response_cap(monkeypatch):
    # The library path's cap (50 MiB today) is adapter detail inside the single transport: a body
    # over it is refused on that path even though the direct cap was not touched.
    monkeypatch.setattr(acquisition, "LIBRARY_MAX_BYTES", 4)
    passed = Pass(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"12345")))
    try:
        with pytest.raises(acquisition.SourceError, match="zu groß"):
            passed.fetch("LU1681043599", by="Amundi")
    finally:
        passed.close()


def test_fetch_ishares_returns_the_finder_ter_and_single_country_read_once_a_pass(monkeypatch):
    # A fund in the shipped list: its TER and single country are read from the German screener
    # once a pass and returned with the fetch; "Weitere" (no single country) gives none.
    monkeypatch.setattr(acquisition, "KNOWN", {"IE00BZCQB185": "280510", "IE00B4L5Y983": "251882"})
    asked = []

    def answer(request):
        asked.append(str(request.url))
        if "get-product-data" in request.url.path:
            rows = [(f"EXAMPLE {n}", f"T{n}", None, 20.0) for n in range(5)]
            points = {"issueName": {"value": [r[0] for r in rows]},
                      "holdingPercent": {"value": [r[3] for r in rows]},
                      "isin": {"value": [r[2] for r in rows]}, "ticker": {"value": [r[1] for r in rows]},
                      "countryOfRisk": {"value": ["India"] * 5}, "sectorName": {"value": ["IT"] * 5},
                      "marketCurrencyCode": {"value": ["USD"] * 5}, "assetClass": {"value": ["Equity"] * 5},
                      "asOfDate": {"value": "20261210"}}
            node = points
            for key in ("dataPointsByNameMap", "all", "containersByNameMap", "holdings", "componentsByNameMap"):
                node = {key: node}
            return httpx.Response(200, json=node)
        # One answer serves both the library's iShares index and the companion's finder read
        # (the same screener URL): the rows carry isin, portfolioId, TER and aladdinCountry.
        return httpx.Response(200, json={
            "280510": {"isin": "IE00BZCQB185", "portfolioId": 280510, "fundName": "Example India",
                       "productPageUrl": "/de/produkte/280510/x", "aladdinCountry": "Indien",
                       "ter": {"r": 0.07}, "seriesBaseCurrencyCode": "USD"},
            "251882": {"isin": "IE00B4L5Y983", "portfolioId": 251882, "fundName": "Example World",
                       "productPageUrl": "/de/produkte/251882/y", "aladdinCountry": "Weitere",
                       "ter": {"r": 0.2}, "seriesBaseCurrencyCode": "USD"}})

    passed = Pass(transport=httpx.MockTransport(answer))
    try:
        india = passed.fetch("IE00BZCQB185", by="iShares")
        world = passed.fetch("IE00B4L5Y983", by="iShares")
    finally:
        passed.close()
    assert india.ter == Decimal("0.0007") and india.fund_country == "Indien"
    assert world.ter == Decimal("0.002") and world.fund_country is None
    # The screener answered the library's index lookup once per fetch, and the companion's own
    # finder read (identical URL) exactly once for the pass.
    assert sum("blk-product-screener-server" in url for url in asked) == 3


def test_direct_path_keeps_its_own_response_cap(monkeypatch):
    # The direct path's cap (20 MiB today), likewise preserved per path.
    monkeypatch.setattr(acquisition, "MAX_BYTES", 4)
    passed = Pass(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"12345")))
    try:
        with pytest.raises(acquisition.SourceError, match="größer als"):
            passed.finanzfluss("IE00B4L5Y983")
    finally:
        passed.close()


# ── recorded library answers, through the guarded transport ──────────────────


def _recorded_answer(recorded, request):
    response = recorded.request(request.method, str(request.url.copy_with(query=None)),
                                params=dict(request.url.params),
                                json=json.loads(request.content) if request.content else None)
    return httpx.Response(response.status, content=response.content, headers={"content-type": response.content_type})


def _recorded_pass(finanzfluss_404=False):
    from ucits_etf_issuer_holdings.testing import recorded_transport

    recorded = recorded_transport()

    def answer(request):
        if finanzfluss_404 and request.url.host == "www.finanzfluss.de":
            return httpx.Response(404)
        return _recorded_answer(recorded, request)

    return Pass(transport=httpx.MockTransport(answer))


def test_recorded_amundi_fetch_through_guarded_transport():
    passed = _recorded_pass()
    try:
        result = passed.fetch("LU1681043599", by="Amundi")
    finally:
        passed.close()
    assert result.source == "Amundi"
    assert result.note == "fund_holdings"
    assert result.constituents[0] == Constituent("NL0000235190", "AIRBUS SE PARIS",
                                                  Decimal("0.077928885834"), "FR", "Industrials", "EUR")
    assert result.ter is None and result.fund_country is None


@pytest.mark.parametrize("issuer,isin,note", [
    ("Xtrackers", "LU0274211480", ""), ("SPDR", "IE00B5M1WJ87", ""), ("Amundi", "LU1681043599", "fund_holdings"),
])
def test_fetch_supported_issuers_through_recorded_transport(issuer, isin, note):
    passed = _recorded_pass()
    try:
        result = passed.fetch(isin, by=issuer)
    finally:
        passed.close()
    assert result.source == issuer and result.note == note
    assert result.constituents and all(c.name and c.weight.is_finite() for c in result.constituents)


@pytest.mark.parametrize("issuer,isin,match", [
    ("Vanguard", "IE00BK5BQT80", "25 Zeilen, 29 %"),  # trimmed recording; also proves percent -> share
    ("iShares", "IE00B4L5Y983", "20 Zeilen, 35 %"),
    ("Invesco", "IE000716YHJ7", "20 Zeilen"),  # only holdings/fund is recorded: the fallback, incomplete
])
def test_fetch_recorded_trimmed_lists_fail_the_completeness_gate(issuer, isin, match):
    passed = _recorded_pass()
    try:
        with pytest.raises(acquisition.SourceError, match=match):
            passed.fetch(isin, by=issuer)
    finally:
        passed.close()


def test_unsupported_issuer_does_not_fetch_anything():
    passed = Pass(transport=httpx.MockTransport(lambda request: pytest.fail("a source was contacted")))
    try:
        with pytest.raises(acquisition.NoSource):
            passed.fetch("IE00BMC38736", by="VanEck")
    finally:
        passed.close()


def test_invesco_refusal_is_an_error_and_not_an_unknown_fund():
    passed = Pass(transport=httpx.MockTransport(lambda request: httpx.Response(406)))
    try:
        with pytest.raises(acquisition.SourceError, match="406"):
            passed.fetch("IE000716YHJ7", by="Invesco")
    finally:
        passed.close()


# ── the pass (lookthrough.update) over a fetch ───────────────────────────────


def test_recorded_amundi_update_saves_holdings_and_metadata(tmp_path):
    from brokersync.state import State

    state = State(tmp_path)
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Amundi ETF", "isin": "LU1681043599"}])
    passed = _recorded_pass(finanzfluss_404=True)
    try:
        result = lookthrough.update(state, depot, passed, force=True)
        assert result.fetched == 1
        assert result.errors == []
        assert state.funds()["fund"]["constituents"][0] == [
            "NL0000235190", "AIRBUS SE PARIS", "0.077928885834", "FR", "Industrials", "EUR"]
        fact = FundSnapshot(state, depot).facts("fund")
        assert (fact.status, fact.source, fact.note, len(fact.constituents)) == (
            "ok", "Amundi", "fund_holdings", 20)
    finally:
        passed.close()


def test_incomplete_recorded_update_keeps_saved_holdings(tmp_path, seed_fund):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    seed_fund(state, "fund", "Vanguard ETF", original, status="ok", issuer="Vanguard", note="previous")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Vanguard ETF", "isin": "IE00BK5BQT80"}])
    passed = _recorded_pass(finanzfluss_404=True)
    try:
        result = lookthrough.update(state, depot, passed, force=True)
    finally:
        passed.close()
    assert result.fetched == 0 and len(result.errors) == 1
    assert state.funds()["fund"]["constituents"] == original
    fact = FundSnapshot(state, depot).facts("fund")
    assert (fact.status, fact.source, fact.note) == ("error", "Vanguard", "previous")


@pytest.mark.parametrize("code,expected", [(404, "Keine Positionsliste"), (503, "HTTP 503")])
def test_update_distinguishes_not_found_from_acquisition_failure(tmp_path, seed_fund, code, expected):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    seed_fund(state, "fund", "Amundi ETF", original, status="ok", issuer="Amundi", note="fund_holdings")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Amundi ETF", "isin": "LU1681043599"}])
    passed = Pass(transport=httpx.MockTransport(lambda request: httpx.Response(code)))
    try:
        result = lookthrough.update(state, depot, passed, force=True)
    finally:
        passed.close()
    assert result.fetched == 0 and len(result.errors) == 1
    fact = FundSnapshot(state, depot).facts("fund")
    assert expected in fact.last_error
    assert (fact.status, fact.source, fact.note) == ("error", "Amundi", "fund_holdings")
    assert state.funds()["fund"]["constituents"] == original


def test_update_429_prevents_any_further_requests_in_pass(tmp_path):
    from brokersync.state import State

    requests = []

    def answer(request):
        requests.append(str(request.url))
        return httpx.Response(429)

    state = State(tmp_path)
    depot = lookthrough.Depot(positions=[
        {"id": "one", "name": "Amundi ETF", "isin": "LU1681043599"},
        {"id": "two", "name": "Vanguard ETF", "isin": "IE00BK5BQT80"},
    ])
    passed = Pass(transport=httpx.MockTransport(answer))
    try:
        result = lookthrough.update(state, depot, passed, force=True)
    finally:
        passed.close()
    assert len(requests) == 1
    assert result.fetched == 0 and len(result.errors) == 2
    assert "429" in FundSnapshot(state, depot).facts("one").last_error
    # The library translates the blocked subsequent lookup into not-found, as before.
    assert "Keine Positionsliste" in FundSnapshot(state, depot).facts("two").last_error


def test_issuer_failure_does_not_change_broker_result(tmp_path):
    from .fakes import FakeWealthfolio
    from .test_sync import setup

    wf = FakeWealthfolio()
    syncer, _ = setup(tmp_path, wf)
    calls = []

    def answer(request):
        calls.append(str(request.url))
        return httpx.Response(503)

    syncer._fund_sources = lambda: Pass(transport=httpx.MockTransport(answer))
    [result] = syncer.run()
    assert (result.status, result.created, result.failed, result.unknown) == ("ok", 3, 0, 1)
    assert calls
    assert lookthrough.last_pass(syncer.state)["failed"] == 1


def test_upload_remains_even_with_old_saved_url(tmp_path, seed_fund):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    seed_fund(state, "fund", "iShares ETF", original, status="upload", issuer="Upload",
              url="https://old.example/")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "iShares ETF", "isin": "IE00B4L5Y983"}])
    passed = Pass(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    try:
        lookthrough.update(state, depot, passed, force=True)
    finally:
        passed.close()
    assert state.funds()["fund"]["constituents"] == original
    assert FundSnapshot(state, depot).facts("fund").status == "upload"
