import json
from decimal import Decimal

import httpx
import pytest
from ucits_etf_issuer_holdings.testing import recorded_transport

from brokersync import lookthrough
from brokersync.lookthrough import Sources
from brokersync.ucits_source import convert, holdings


def test_recorded_amundi_fetch_through_guarded_transport(monkeypatch):
    recorded = recorded_transport()
    requests = []

    def answer(request):
        requests.append(str(request.url))
        response = recorded.request(request.method, str(request.url.copy_with(query=None)),
                                    params=dict(request.url.params),
                                    json=json.loads(request.content) if request.content else None)
        return httpx.Response(response.status, content=response.content,
                              headers={"content-type": response.content_type})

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
        response = recorded.request(request.method, str(request.url.copy_with(query=None)),
                                    params=dict(request.url.params),
                                    json=json.loads(request.content) if request.content else None)
        return httpx.Response(response.status, content=response.content,
                              headers={"content-type": response.content_type})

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
    assert lookthrough.fetch(sources, isin, by=issuer) == (expected, issuer)
    if issuer in {"Amundi", "Invesco"}:
        assert sources.note == "fund_holdings"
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
