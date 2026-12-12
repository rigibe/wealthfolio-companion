import json
from decimal import Decimal

import httpx
import pytest
from ucits_etf_issuer_holdings.errors import FundNotFound
from ucits_etf_issuer_holdings.http import Response
from ucits_etf_issuer_holdings.testing import recorded_transport

from brokersync import lookthrough
from brokersync.lookthrough import Sources
from brokersync.ucits_source import convert, holdings, invesco_holdings


def _recorded_answer(recorded, request):
    response = recorded.request(request.method, str(request.url.copy_with(query=None)),
                                params=dict(request.url.params),
                                json=json.loads(request.content) if request.content else None)
    return httpx.Response(response.status, content=response.content, headers={"content-type": response.content_type})


def test_recorded_amundi_fetch_through_guarded_transport(monkeypatch):
    recorded = recorded_transport()
    requests = []

    def answer(request):
        requests.append(str(request.url))
        return _recorded_answer(recorded, request)

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    sources = Sources(transport=httpx.MockTransport(answer))
    try:
        lines, source = lookthrough.fetch(sources, "LU1681043599", by="Amundi")
        assert source == "Amundi"
        assert sources.note == "fund_holdings"
        assert lines[0] == lookthrough.Constituent("NL0000235190", "AIRBUS SE PARIS",
                                                    Decimal("0.077928885834"),
                                                    "FR", "Industrials", "EUR")
        assert requests
    finally:
        sources.close()


def test_recorded_amundi_update_saves_holdings_and_metadata(tmp_path, monkeypatch):
    from brokersync.state import State

    recorded = recorded_transport()

    def answer(request):
        if request.url.host == "www.finanzfluss.de":
            return httpx.Response(404)
        return _recorded_answer(recorded, request)

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    state = State(tmp_path)
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Amundi ETF", "isin": "LU1681043599"}])
    sources = Sources(transport=httpx.MockTransport(answer))
    try:
        result = lookthrough.update(state, depot, sources, force=True)
        assert result.fetched == 1
        assert result.errors == []
        assert state.funds()["fund"]["constituents"][0] == [
            "NL0000235190", "AIRBUS SE PARIS", "0.077928885834", "FR", "Industrials", "EUR"]
        status = lookthrough.status(state, "fund")
        assert (status["status"], status["source"], status["note"], status["lines"]) == (
            "ok", "Amundi", "fund_holdings", 20)
    finally:
        sources.close()


def test_recorded_vanguard_data_converts_percent_without_rescaling():
    from ucits_etf_issuer_holdings import HoldingsClient

    with HoldingsClient(transport=recorded_transport()) as client:
        lines = convert(client.get("IE00BK5BQT80", issuer="vanguard"))
    assert lines[0].name == "NVIDIA Corp"
    assert lines[0].weight == Decimal("0.050056")
    assert lines[0].country == "US"
    assert sum(line.weight for line in lines) < Decimal("0.5")  # intentionally trimmed recording


def test_incomplete_recording_cannot_replace_saved_holdings():
    with pytest.raises(lookthrough.SourceError):
        holdings("IE00BK5BQT80", "vanguard", transport=recorded_transport())


def test_incomplete_recorded_update_keeps_saved_holdings(tmp_path, monkeypatch):
    from brokersync.state import State

    recorded = recorded_transport()

    def answer(request):
        if request.url.host == "www.finanzfluss.de":
            return httpx.Response(404)
        return _recorded_answer(recorded, request)

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    state.set_fund("fund", "Vanguard ETF", original)
    lookthrough.set_status(state, "fund", status="ok", source="Vanguard", note="previous")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Vanguard ETF", "isin": "IE00BK5BQT80"}])
    sources = Sources(transport=httpx.MockTransport(answer))
    try:
        result = lookthrough.update(state, depot, sources, force=True)
        assert result.fetched == 0 and len(result.errors) == 1
        assert state.funds()["fund"]["constituents"] == original
        status = lookthrough.status(state, "fund")
        assert (status["status"], status["source"], status["note"]) == ("error", "Vanguard", "previous")
    finally:
        sources.close()


@pytest.mark.parametrize("code,expected", [(404, "Keine Positionsliste"), (503, "HTTP 503")])
def test_update_distinguishes_not_found_from_acquisition_failure(tmp_path, monkeypatch, code, expected):
    from brokersync.state import State

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    state.set_fund("fund", "Amundi ETF", original)
    lookthrough.set_status(state, "fund", status="ok", source="Amundi", note="fund_holdings")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Amundi ETF", "isin": "LU1681043599"}])
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(code)))
    try:
        result = lookthrough.update(state, depot, sources, force=True)
        assert result.fetched == 0 and len(result.errors) == 1
        status = lookthrough.status(state, "fund")
        assert expected in status["error"]
        assert (status["status"], status["source"], status["note"]) == ("error", "Amundi", "fund_holdings")
        assert state.funds()["fund"]["constituents"] == original
    finally:
        sources.close()


def test_update_429_prevents_any_further_requests_in_pass(tmp_path, monkeypatch):
    from brokersync.state import State

    requests = []

    def answer(request):
        requests.append(str(request.url))
        return httpx.Response(429)

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    state = State(tmp_path)
    depot = lookthrough.Depot(positions=[
        {"id": "one", "name": "Amundi ETF", "isin": "LU1681043599"},
        {"id": "two", "name": "Vanguard ETF", "isin": "IE00BK5BQT80"},
    ])
    sources = Sources(transport=httpx.MockTransport(answer))
    try:
        result = lookthrough.update(state, depot, sources, force=True)
        assert len(requests) == 1
        assert result.fetched == 0 and len(result.errors) == 2
        assert "429" in lookthrough.status(state, "one")["error"]
        # The library currently translates the blocked subsequent lookup into not-found.
        assert "Keine Positionsliste" in lookthrough.status(state, "two")["error"]
    finally:
        sources.close()


def test_issuer_failure_does_not_change_broker_result(tmp_path, monkeypatch):
    from .fakes import FakeWealthfolio
    from .test_sync import setup

    monkeypatch.setattr(lookthrough, "PAUSE", 0)
    wf = FakeWealthfolio()
    syncer, _ = setup(tmp_path, wf)
    calls = []

    def answer(request):
        calls.append(str(request.url))
        return httpx.Response(503)

    syncer._fund_sources = lambda: Sources(transport=httpx.MockTransport(answer))
    [result] = syncer.run()
    assert (result.status, result.created, result.failed, result.unknown) == ("ok", 3, 0, 1)
    assert calls
    assert lookthrough.last_pass(syncer.state)["failed"] == 1


def test_transport_rejects_redirect_to_untrusted_host():
    from brokersync.ucits_source import SafeTransport

    def answer(request):
        return httpx.Response(302, headers={"location": "https://evil.example/holdings"})

    sources = Sources(transport=httpx.MockTransport(answer))
    with pytest.raises(lookthrough.SourceError):
        SafeTransport(sources).request("GET", "https://www.ishares.com/test")
    sources.close()


def test_fund_lookup_uses_library(monkeypatch):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda isin, issuer, **kw: expected)
    assert lookthrough.fetch(sources, "LU0274211480", by="Xtrackers") == (expected, "Xtrackers")
    sources.close()


def test_transport_rejects_oversized_response(monkeypatch):
    from brokersync.ucits_source import SafeTransport

    monkeypatch.setattr(lookthrough, "ISHARES_MAX_BYTES", 4)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"12345")))
    with pytest.raises(lookthrough.SourceError):
        SafeTransport(sources).request("GET", "https://www.ishares.com/test")
    sources.close()


def test_invesco_refusal_is_an_error_and_not_an_unknown_fund():
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(406)))
    with pytest.raises(lookthrough.SourceError, match="406"):
        lookthrough.fetch(sources, "IE000716YHJ7", by="Invesco")
    sources.close()


def test_recorded_holdings_cover_all_six_issuers():
    from ucits_etf_issuer_holdings import HoldingsClient
    from ucits_etf_issuer_holdings.testing import RECORDED_ISINS

    with HoldingsClient(transport=recorded_transport()) as client:
        funds = [client.get(isin) for isin in RECORDED_ISINS]
    assert {fund.issuer for fund in funds} == {"ishares", "vanguard", "xtrackers", "amundi", "spdr", "invesco"}
    for fund in funds:
        lines = convert(fund)
        assert lines
        assert all(line.name and line.weight.is_finite() for line in lines)


@pytest.mark.parametrize("issuer,isin", [
    ("Xtrackers", "LU0274211480"),
    ("SPDR", "IE00B5M1WJ87"),
    ("Vanguard", "IE00BK5BQT80"),
    ("Amundi", "LU1681043599"),
    ("Invesco", "IE000716YHJ7"),
])
def test_library_reads_supported_issuer(monkeypatch, issuer, isin):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda isin, issuer, **kw: expected)
    monkeypatch.setattr("brokersync.ucits_source.invesco_holdings", lambda isin, **kw: (expected, "index"))
    assert lookthrough.fetch(sources, isin, by=issuer) == (expected, issuer)
    if issuer == "Amundi":
        assert sources.note == "fund_holdings"
    if issuer == "Invesco":  # an index list is the exposure, not a basket: no fund_holdings note
        assert sources.note == ""
    sources.close()


def test_failed_fetch_preserves_saved_fund(tmp_path, monkeypatch):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    state.set_fund("fund", "Xtrackers ETF", original)
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Xtrackers ETF", "isin": "LU0274211480"}])
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda *a, **k: (_ for _ in ()).throw(
        lookthrough.SourceError("unavailable")))
    result = lookthrough.update(state, depot, sources, force=True)
    assert result.errors
    assert state.funds()["fund"]["constituents"] == original
    sources.close()


def test_ishares_uses_library(monkeypatch):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda isin, issuer, **kw: expected)
    assert lookthrough.fetch(sources, "IE00B4L5Y983", by="iShares") == (expected, "iShares")
    sources.close()


@pytest.mark.parametrize("issuer,isin", [
    ("iShares", "IE00B4L5Y983"), ("Xtrackers", "LU0274211480"), ("SPDR", "IE00B5M1WJ87"),
    ("Vanguard", "IE00BK5BQT80"), ("Amundi", "LU1681043599"), ("Invesco", "IE000716YHJ7"),
])
def test_library_is_the_only_automatic_holdings_source(monkeypatch, issuer, isin):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: pytest.fail("legacy source was contacted")))
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda *a, **k: expected)
    monkeypatch.setattr("brokersync.ucits_source.invesco_holdings", lambda *a, **k: (expected, "index"))
    assert lookthrough.fetch(sources, isin, by=issuer) == (expected, issuer)
    sources.close()


def test_unsupported_issuer_does_not_fetch_legacy_source():
    sources = Sources(transport=httpx.MockTransport(lambda request: pytest.fail("legacy source was contacted")))
    with pytest.raises(lookthrough.NoSource):
        lookthrough.fetch(sources, "IE00BMC38736", by="VanEck")
    sources.close()


def test_rate_limit_stops_following_library_requests():
    from brokersync.ucits_source import SafeTransport

    calls = []

    def answer(request):
        calls.append(request.url)
        return httpx.Response(429)

    sources = Sources(transport=httpx.MockTransport(answer))
    transport = SafeTransport(sources)
    for _ in range(2):
        with pytest.raises(lookthrough.SourceError, match="429"):
            transport.request("GET", "https://www.ishares.com/test")
    assert len(calls) == 1
    sources.close()


def _rows(*pairs):
    return [{"name": name, "isin": "", "weight": weight} for name, weight in pairs]


INDEX_ROWS = _rows(("Alpha", 40), ("Beta", 20), ("Gamma", 15), ("Delta", 10), ("Epsilon", 5), ("Zeta", 5))
FUND_ROWS = _rows(("Basket A", 50), ("Basket B", 20), ("Basket C", 15), ("Basket D", 10), ("Basket E", 5))


def _invesco_transport(pages):
    """A transport answering the Invesco kinds from `pages` ({kind: (status, rows)}); records the kinds asked."""
    calls = []

    class Transport:
        def request(self, method, url, **kw):
            kind = url.rsplit("/", 1)[-1]
            calls.append(kind)
            status, rows = pages.get(kind, (404, None))
            body = json.dumps({"effectiveDate": "2026-01-01", "holdings": rows or []}).encode()
            return Response(status, body, "application/json", url)

    return Transport(), calls


def test_invesco_prefers_index_list_and_scales_percent():
    transport, calls = _invesco_transport({"index": (200, INDEX_ROWS), "fund": (200, FUND_ROWS)})
    lines, kind = invesco_holdings("IE00B3YCGJ38", transport=transport)
    assert kind == "index"
    assert calls == ["index"]  # the fund list is not even asked when the index list answers
    assert lines[0].name == "Alpha"
    assert lines[0].weight == Decimal("0.4")
    assert sum(line.weight for line in lines) == Decimal("0.95")


def test_invesco_falls_back_to_fund_list_when_index_is_missing():
    transport, calls = _invesco_transport({"index": (404, None), "fund": (200, FUND_ROWS)})
    lines, kind = invesco_holdings("IE00B3YCGJ38", transport=transport)
    assert kind == "fund"
    assert calls == ["index", "fund"]
    assert lines[0].name == "Basket A"


def test_invesco_falls_back_when_index_list_is_incomplete():
    transport, _ = _invesco_transport({"index": (200, _rows(("Only", 5))), "fund": (200, FUND_ROWS)})
    lines, kind = invesco_holdings("IE00B3YCGJ38", transport=transport)
    assert kind == "fund"
    assert lines[0].name == "Basket A"


def test_invesco_drops_zero_weight_rows():
    transport, _ = _invesco_transport({"index": (404, None),
                                       "fund": (200, [*FUND_ROWS, {"name": "Empty", "weight": 0}])})
    lines, _ = invesco_holdings("IE00B3YCGJ38", transport=transport)
    assert [line.name for line in lines] == [row["name"] for row in FUND_ROWS]


def test_invesco_unlisted_when_neither_list_answers():
    transport, _ = _invesco_transport({})
    with pytest.raises(FundNotFound):
        invesco_holdings("IE00B3YCGJ38", transport=transport)


def test_invesco_recorded_fund_list_is_the_fallback():
    # the library's recording holds only holdings/fund (trimmed to 20 rows): index 404s there, the
    # fund list is parsed as the fallback and then rejected as incomplete, like every other issuer
    with pytest.raises(lookthrough.SourceError, match="20 Zeilen"):
        holdings("IE000716YHJ7", "invesco", transport=recorded_transport())


def test_fetch_invesco_index_list_carries_no_basket_note(monkeypatch):
    def answer(request):
        rows = INDEX_ROWS if request.url.path.endswith("/index") else FUND_ROWS
        return httpx.Response(200, json={"holdings": rows})

    sources = Sources(transport=httpx.MockTransport(answer))
    lines, source = lookthrough.fetch(sources, "IE00B3YCGJ38", by="Invesco")
    assert source == "Invesco"
    assert lines[0].name == "Alpha"
    assert sources.note == ""
    sources.close()


def test_fetch_invesco_fund_fallback_is_marked_as_fund_holdings():
    def answer(request):
        if request.url.path.endswith("/index"):
            return httpx.Response(404)
        return httpx.Response(200, json={"holdings": FUND_ROWS})

    sources = Sources(transport=httpx.MockTransport(answer))
    lines, _ = lookthrough.fetch(sources, "IE00B3YCGJ38", by="Invesco")
    assert lines[0].name == "Basket A"
    assert sources.note == "fund_holdings"
    sources.close()


def test_upload_remains_even_with_old_saved_url(tmp_path):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    state.set_fund("fund", "iShares ETF", original)
    lookthrough.set_status(state, "fund", status="upload", source="Upload", url="https://old.example/")
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "iShares ETF", "isin": "IE00B4L5Y983"}])
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    lookthrough.update(state, depot, sources, force=True)
    assert state.funds()["fund"]["constituents"] == original
    assert lookthrough.status(state, "fund")["status"] == "upload"
    sources.close()
