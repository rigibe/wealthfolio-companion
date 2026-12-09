from decimal import Decimal

import httpx
import pytest
from ucits_etf_issuer_holdings.testing import recorded_transport

from brokersync import lookthrough
from brokersync.lookthrough import Sources
from brokersync.ucits_source import convert, holdings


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


def test_fund_lookup_uses_library_if_existing_source_finds_nothing(monkeypatch):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr(sources, "xtrackers", lambda isin: None)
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
    sources.invesco = lambda isin: None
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


@pytest.mark.parametrize("issuer,method,isin", [
    ("Xtrackers", "xtrackers", "LU0274211480"),
    ("SPDR", "spdr", "IE00B5M1WJ87"),
    ("Vanguard", "vanguard", "IE00BK5BQT80"),
    ("Amundi", "amundi", "LU1681043599"),
    ("Invesco", "invesco", "IE000716YHJ7"),
])
def test_fallback_when_issuer_has_no_result(monkeypatch, issuer, method, isin):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr(sources, method, lambda isin: None)
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda isin, issuer, **kw: expected)
    assert lookthrough.fetch(sources, isin, by=issuer) == (expected, issuer)
    if issuer in {"Amundi", "Invesco"}:
        assert sources.note == "fund_holdings"
    sources.close()


def test_failed_fallback_preserves_saved_fund(tmp_path, monkeypatch):
    from brokersync.state import State

    state = State(tmp_path)
    original = [["EXAMPLE", "Example", "0.9", "US", "", ""]]
    state.set_fund("fund", "Xtrackers ETF", original)
    depot = lookthrough.Depot(positions=[{"id": "fund", "name": "Xtrackers ETF", "isin": "LU0274211480"}])
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr(sources, "xtrackers", lambda isin: None)
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda *a, **k: (_ for _ in ()).throw(
        lookthrough.SourceError("unavailable")))
    result = lookthrough.update(state, depot, sources, force=True)
    assert result.errors
    assert state.funds()["fund"]["constituents"] == original
    sources.close()


def test_ishares_uses_library_when_finder_cannot_identify_fund(monkeypatch):
    expected = (lookthrough.Constituent("A", "Example", Decimal("0.9"), "US", "", ""),)
    sources = Sources(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    monkeypatch.setattr(sources, "ishares_product", lambda *a, **k: None)
    monkeypatch.setattr("brokersync.ucits_source.holdings", lambda isin, issuer, **kw: expected)
    assert lookthrough.fetch(sources, "IE00B4L5Y983", by="iShares") == (expected, "iShares")
    sources.close()
