"""The fund snapshot through its own interface: per-position facts over a supplied depot, and recording
that round-trips through the unchanged stored format (funds table + ``fund:<id>`` meta JSON)."""

import json
from decimal import Decimal as D

from brokersync import acquisition, meta_keys
from brokersync.acquisition import ListNote
from brokersync.fund_snapshot import FundSnapshot, ListOrigin
from brokersync.lookthrough import Depot
from brokersync.state import State
from brokersync.xray import Constituent

LINES = [["US0378331005", "APPLE INC", "0.05", "US", "IT", "USD"],
         ["~X", "Example Corp", "0.01", "DE", "Industrials", "EUR"]]


def _depot():
    return Depot(positions=[
        {"id": "world", "isin": "IE00B4L5Y983", "name": "iShares Core MSCI World UCITS ETF", "currency": "EUR",
         "value": D(1000)},
        {"id": "ubs", "isin": "LU0000000000", "name": "UBS Example UCITS ETF", "currency": "EUR", "value": D(50)},
        {"id": "vanguard", "isin": "IE00BK5BQT80", "name": "Vanguard All-World", "currency": "EUR", "value": D(40)},
        {"id": "unknown", "isin": "", "name": "Example MSCI World UCITS ETF", "currency": "EUR", "value": D(10)},
        {"id": "sap", "isin": "DE0007164600", "name": "SAP SE", "currency": "EUR", "value": D(20)}])


def _raw(state, asset_id):
    return json.loads(state.meta(meta_keys.FUND(asset_id)) or "{}")


# ── facts over a supplied depot ──────────────────────────────────────────────

def test_facts_answer_issuer_fundness_ter_and_breakdowns_for_a_listed_fund(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares", note="swap",
              issuer_breakdown=[["US", "0.7"], ["DE", "0.3"]],
              finanzfluss_regions=[["FR", "1"]], finanzfluss_sectors=[["IT", "1"]],
              fallback_used=["regions"], ter="0.002", ter_source="iShares")
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.issuer == "iShares" and fact.is_fund and fact.has_list
    assert fact.status == "ok" and fact.source == "iShares" and fact.list_origin is ListOrigin.ISSUER
    assert fact.note == "swap" and fact.missing_reason is None
    assert fact.constituents == (Constituent("US0378331005", "APPLE INC", D("0.05"), "US", "IT", "USD"),
                                 Constituent("~X", "Example Corp", D("0.01"), "DE", "Industrials", "EUR"))
    assert fact.constituent_rows == tuple(tuple(line) for line in LINES)  # rows as stored, byte for byte
    assert fact.fetched_at and fact.listed_name == "World"
    assert fact.issuer_breakdown == (("US", "0.7"), ("DE", "0.3"))
    assert fact.finanzfluss_regions == (("FR", D(1)),) and fact.finanzfluss_sectors == (("IT", D(1)),)
    assert fact.fallback_used == ("regions",)
    assert (fact.ter, fact.ter_source) == (D("0.002"), "iShares") and fact.manual_ter is None


def test_the_note_keeps_its_stored_sentinels_at_the_snapshot_edge(tmp_path, seed_fund):
    # Acquisition produces the closed ListNote set, stored as its plain value; at the snapshot edge the
    # stored spellings keep their meanings exactly: "" is a recorded plain list (ListNote.PLAIN),
    # a missing note is None (never recorded - the addon emits null for it), and any other stored
    # string passes through untouched, as merge semantics always have.
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares", note="")
    seed_fund(state, "ubs", "UBS", LINES, status="upload", issuer="Upload")  # no note recorded
    seed_fund(state, "vanguard", "VW", LINES, status="ok", issuer="Vanguard", note="previous")
    snap = FundSnapshot(state, _depot())
    assert snap.facts("world").note is ListNote.PLAIN and snap.facts("world").note == ""
    assert snap.facts("ubs").note is None
    assert snap.facts("vanguard").note == "previous"
    # And recording a fetch stores the enum's plain value, byte for byte as before.
    snap.record_fetch("world", _fetched(note=ListNote.SWAP))
    assert _raw(state, "world")["note"] == "swap"


def test_the_manual_ter_wins_and_clearing_it_brings_the_issuers_back(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares", ter="0.002",
              ter_source="iShares", manual_ter="0.001")
    snap = FundSnapshot(state, _depot())
    fact = snap.facts("world")
    assert (fact.ter, fact.ter_source, fact.manual_ter) == (D("0.001"), "manual", D("0.001"))
    snap.set_manual_ter("world", None)
    fact = FundSnapshot(state, _depot()).facts("world")
    assert (fact.ter, fact.ter_source) == (D("0.002"), "iShares") and _raw(state, "world")["ter_manual"] == ""


def test_a_stock_is_no_fund_and_has_no_missing_reason(tmp_path):
    fact = FundSnapshot(State(tmp_path), _depot()).facts("sap")
    assert not fact.is_fund and not fact.has_list and fact.issuer == "" and fact.missing_reason is None
    assert fact.ter is None and fact.ter_source == "" and fact.constituents == ()


def test_the_etf_and_weight_sum_derivations_answer_once_for_every_position(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares")  # 0.05 + 0.01 stated
    seed_fund(state, "ubs", "UBS", [], status="ok", issuer="UBS")  # a list, but no lines
    snap = FundSnapshot(state, _depot())
    listed, empty_list = snap.facts("world"), snap.facts("ubs")
    assert listed.is_etf and listed.weight_sum == D("0.06")
    assert empty_list.is_etf and empty_list.weight_sum == D(0)
    pending = snap.facts("vanguard")  # a fund by its issuer, without a list
    assert pending.is_etf and pending.weight_sum is None
    stock = snap.facts("sap")
    assert not stock.is_etf and stock.weight_sum is None


def test_issuer_recognition_from_name_and_fund_words(tmp_path):
    cases = [("State Street SPDR S&P 500 UCITS ETF", "SPDR"), ("Xtrackers NASDAQ 100 UCITS ETF 1C", "Xtrackers"),
             ("L&G Cyber Security UCITS ETF", "L&G"), ("Vanguard FTSE All-World High Dividend Yield", "Vanguard"),
             ("Lyxor Core MSCI World", "Amundi"), ("Allianz SE", ""), ("Mercedes-Benz Group AG", "")]
    state = State(tmp_path)
    for name, issuer in cases:
        depot = Depot(positions=[{"id": "p", "isin": "", "name": name, "currency": "EUR", "value": D(1)}])
        fact = FundSnapshot(state, depot).facts("p")
        assert fact.issuer == issuer
        assert fact.is_fund == bool(issuer or name not in ("Allianz SE", "Mercedes-Benz Group AG"))
    depot = Depot(positions=[{"id": "p", "isin": "", "name": "Unknown Issuer MSCI World UCITS ETF",
                              "currency": "EUR", "value": D(1)}])
    fact = FundSnapshot(state, depot).facts("p")
    assert fact.issuer == "" and fact.is_fund  # fund words alone make it a fund


def test_a_saved_page_tells_the_issuer_and_the_list_origin_of_a_legacy_dict(tmp_path):
    # An older stored dict: only url/status/at/error, as written before any fetcher existed.
    state = State(tmp_path)
    state.set_meta(meta_keys.FUND("world"), json.dumps(
        {"url": "https://www.ishares.com/uk/a/en/products/123456/x-etf", "status": "error",
         "error": "iShares: HTTP 403", "at": "2026-01-01T00:00:00+00:00"}))
    state.set_meta(meta_keys.FUND("ubs"), json.dumps(
        {"url": "https://fundcentres.lgim.com/srp/documents-id/00000000-0000-4000-8000-000000000000/F.csv"}))
    snap = FundSnapshot(state, _depot())
    world, ubs = snap.facts("world"), snap.facts("ubs")
    assert world.issuer == "iShares" and world.list_origin is ListOrigin.SAVED_PAGE and world.is_fund
    assert world.missing_reason == "iShares: HTTP 403" and world.checked_at == "2026-01-01T00:00:00+00:00"
    assert ubs.issuer == "L&G" and ubs.list_origin is ListOrigin.SAVED_PAGE


def test_an_upload_is_the_origin_but_never_the_issuer(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "ubs", "UBS Example", LINES, status="upload", issuer="Upload", url="")
    fact = FundSnapshot(state, _depot()).facts("ubs")
    assert fact.list_origin is ListOrigin.UPLOAD and fact.issuer == "UBS"  # the name, not "Upload"
    assert fact.has_list and fact.missing_reason is None


def test_the_missing_reason_is_the_recorded_error_or_why_no_fetch_exists(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "ubs", status="error", issuer="", error="UBS: HTTP 503")
    snap = FundSnapshot(state, _depot())
    assert snap.facts("ubs").missing_reason == "UBS: HTTP 503"  # the recorded failure wins
    assert snap.facts("vanguard").missing_reason == (
        "Vanguard: Keine Positionsliste für IE00BK5BQT80 gefunden. "
        "Lade sie unter „Einstellungen dieses ETFs“ hoch.")
    assert snap.facts("unknown").missing_reason == (
        "Der Anbieter dieses ETFs ist unbekannt - kein automatischer Abruf. "
        "Lade seine Positionsliste unter „Einstellungen dieses ETFs“ hoch.")
    seed_fund(state, "world", "World", LINES, status="error", error="kaputt")
    assert FundSnapshot(state, _depot()).facts("world").missing_reason is None  # it has a list


def test_the_missing_reason_uses_the_learned_isin_when_the_depot_has_none(tmp_path):
    depot = Depot(positions=[{"id": "vanguard", "isin": "", "name": "Vanguard All-World", "currency": "EUR",
                              "value": D(1)}])
    snap = FundSnapshot(State(tmp_path), depot, {"vanguard": "IE00BK5BQT80"})
    assert "IE00BK5BQT80" in snap.facts("vanguard").missing_reason


def test_a_stored_only_fund_answers_with_its_listed_name(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "sold", "World Portfolio", LINES, status="ok", issuer="iShares")
    fact = FundSnapshot(state, _depot()).facts("sold")  # not in the depot any more
    assert fact.name == "World Portfolio" and fact.listed_name == "World Portfolio"
    assert fact.issuer == "iShares" and fact.has_list and fact.is_fund


def test_holdings_join_and_the_any_funds_gate(tmp_path, seed_fund):
    state = State(tmp_path)
    snap = FundSnapshot(state, _depot())
    assert not snap.any_funds
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares")
    snap = FundSnapshot(state, _depot())
    assert snap.any_funds
    by_id = {h.id: h for h in snap.holdings()}
    assert by_id["world"].constituents[0].name == "APPLE INC"
    assert by_id["sap"].constituents[0].name == "SAP SE" and by_id["sap"].constituents[0].weight == D(1)


def test_snapshot_prepares_the_funds_for_exposure_once(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares",
              issuer_breakdown=[["DE", "1"]], finanzfluss_regions=[["FR", "1"]])
    prepared = FundSnapshot(state, _depot()).prepared()
    fund = prepared.fund("world")
    assert [line[3] for line in fund.lines] == ["", "", "DE"]  # the breakdown replaces every line's country
    assert fund.fallback_country == (("FR", D(1)),)


# ── recording: the stored format stays byte-compatible ───────────────────────

def _fetched(**kw):
    return acquisition.FetchResult(
        (Constituent("US0378331005", "APPLE INC", D("0.05"), "US", "IT", "USD"),), "iShares", **kw)


def test_recording_a_fetch_writes_the_rows_and_dict_of_today(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", status="error", error="alt", manual_ter="0.001")  # untouched keys survive
    snap = FundSnapshot(state, _depot())
    snap.record_fetch("world", _fetched(note="swap", ter=D("0.002"), fund_country="Indien"))
    assert state.funds()["world"]["name"] == "iShares Core MSCI World UCITS ETF"
    assert state.funds()["world"]["constituents"] == [["US0378331005", "APPLE INC", "0.05", "US", "IT", "USD"]]
    raw = _raw(state, "world")
    assert {k: raw[k] for k in ("status", "source", "error", "lines", "product", "note", "regions",
                                "ter", "ter_source", "ter_manual")} == {
        "status": "ok", "source": "iShares", "error": "", "lines": 1, "product": None, "note": "swap",
        "regions": [["Indien", "1"]], "ter": "0.002", "ter_source": "iShares", "ter_manual": "0.001"}
    assert raw["ter_at"] and raw["at"]
    fact = FundSnapshot(state, _depot()).facts("world")  # a fresh snapshot reads it back
    assert fact.issuer == "iShares" and fact.note == "swap"
    assert (fact.ter, fact.ter_source) == (D("0.001"), "manual")  # the manual TER recorded before still wins


def test_recording_a_fetch_without_ter_or_country_writes_no_ter_and_no_regions(tmp_path):
    state = State(tmp_path)
    FundSnapshot(state, _depot()).record_fetch("world", _fetched())
    raw = _raw(state, "world")
    assert "ter" not in raw and raw["regions"] == [] and raw["note"] == "" and raw["product"] is None


def test_recording_none_error_and_unknown_issuer(tmp_path):
    state = State(tmp_path)
    snap = FundSnapshot(state, _depot())
    snap.record_none("sap")
    assert _raw(state, "sap")["status"] == "none" and _raw(state, "sap")["source"] == ""
    snap.record_error("ubs", "UBS: HTTP 503")
    assert FundSnapshot(state, _depot()).facts("ubs").missing_reason == "UBS: HTTP 503"
    text = snap.record_unknown_issuer("vanguard")
    assert text.startswith("Vanguard: Keine Positionsliste für IE00BK5BQT80")
    assert _raw(state, "vanguard")["status"] == "error" and _raw(state, "vanguard")["error"] == text


def test_recording_an_upload_replaces_the_list_and_keeps_the_old_keys(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "ubs", "Alt", LINES, status="ok", issuer="UBS", note="previous", ter="0.004",
              ter_source="UBS")
    snap = FundSnapshot(state, _depot())
    snap.record_upload("ubs", (Constituent("~A", "A Corp", D("0.5"), "US", "IT", "USD"),))
    assert state.funds()["ubs"]["constituents"] == [["~A", "A Corp", "0.5", "US", "IT", "USD"]]
    raw = _raw(state, "ubs")
    assert (raw["status"], raw["source"], raw["url"], raw["error"], raw["lines"]) == (
        "upload", "Upload", "", "", 1)
    assert raw["note"] == "previous" and raw["ter"] == "0.004"  # merge semantics, as before
    fact = FundSnapshot(state, _depot()).facts("ubs")
    assert fact.list_origin is ListOrigin.UPLOAD and fact.issuer == "UBS"


def test_an_error_carries_its_own_moment_that_later_writes_do_not_move(tmp_path, seed_fund):
    # The list date (funds.at) and the failure are separate facts: a failed refresh keeps the old
    # list, error_at stamps the failure itself, and a later manual TER (which bumps the status' at)
    # must not move it - checked_at is only when the status was last recorded.
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares")
    snap = FundSnapshot(state, _depot())
    snap.record_error("world", "iShares: HTTP 503")
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.has_list and fact.fetched_at and fact.source == "iShares"  # the old list is retained
    assert fact.status == "error" and fact.last_error == "iShares: HTTP 503"
    assert fact.error_at and fact.error_at == _raw(state, "world")["error_at"]
    snap.set_manual_ter("world", D("0.001"))
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.error_at == _raw(state, "world")["error_at"] and fact.checked_at >= fact.error_at
    snap.record_fetch("world", _fetched())
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.error_at is None and _raw(state, "world")["error_at"] == ""  # a success clears it
    snap.record_error("world", "kaputt")
    snap.record_upload("world", (Constituent("~A", "A Corp", D("0.5"), "US", "IT", "EUR"),))
    assert FundSnapshot(state, _depot()).facts("world").error_at is None


def test_a_legacy_error_without_error_at_reads_as_no_separate_moment(tmp_path):
    state = State(tmp_path)
    state.set_meta(meta_keys.FUND("world"), json.dumps(
        {"status": "error", "error": "iShares: HTTP 403", "at": "2026-01-01T00:00:00+00:00"}))
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.error_at is None and fact.checked_at == "2026-01-01T00:00:00+00:00"  # no moment is invented


def test_recording_finanzfluss_never_over_an_issuers_ter_and_only_non_empty(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares", ter="0.002", ter_source="iShares")
    seed_fund(state, "ubs", status="upload")
    snap = FundSnapshot(state, _depot())
    page = {"ter": D("0.003"), "regions": [["US", "0.9"]], "sectors": []}
    assert snap.record_finanzfluss("world", page) is False
    raw = _raw(state, "world")
    assert (raw["ter"], raw["ter_source"]) == ("0.002", "iShares") and raw["ter_asked"]  # the issuer's stays
    assert raw["ff_regions"] == [["US", "0.9"]] and "ff_sectors" not in raw
    snap.record_finanzfluss("ubs", page)
    assert (FundSnapshot(state, _depot()).facts("ubs").ter,
            FundSnapshot(state, _depot()).facts("ubs").ter_source) == (D("0.003"), "Finanzfluss")
    assert snap.record_finanzfluss("ubs", {"ter": None, "regions": [], "sectors": []}) is True  # gave nothing
    assert FundSnapshot(state, _depot()).facts("ubs").finanzfluss_regions == (("US", D("0.9")),)  # kept


def test_recording_the_fallback_used(tmp_path, seed_fund):
    state = State(tmp_path)
    seed_fund(state, "world", "World", LINES, status="ok", issuer="iShares", fallback_used=["regions"])
    snap = FundSnapshot(state, _depot())
    assert snap.facts("world").fallback_used == ("regions",)
    snap.record_fallback_used("world", [])
    assert _raw(state, "world")["from_finanzfluss"] == []
    assert FundSnapshot(state, _depot()).facts("world").fallback_used == ()


def test_a_legacy_dict_with_every_key_still_reads_and_merges(tmp_path):
    # The full legacy shape, as older passes wrote it: every key a reader ever honoured.
    legacy = {"status": "ok", "source": "SPDR", "url": "https://www.ishares.com/old", "at": "2025-01-01T00:00:00+00:00",
              "error": "", "lines": 2, "product": None, "note": "fund_holdings",
              "regions": [["US", "1"]], "ter": "0.003", "ter_source": "SPDR", "ter_at": "2025-01-01T00:00:00+00:00",
              "ter_manual": "", "ter_asked": "2025-01-01T00:00:00+00:00",
              "ff_regions": [["DE", "1"]], "ff_sectors": [["IT", "1"]], "from_finanzfluss": ["regions"]}
    state = State(tmp_path)
    state.set_fund("world", "World", LINES)
    state.set_meta(meta_keys.FUND("world"), json.dumps(legacy))
    fact = FundSnapshot(state, _depot()).facts("world")
    assert fact.issuer == "SPDR" and fact.note == "fund_holdings"
    assert fact.issuer_breakdown == (("US", "1"),) and fact.ter == D("0.003")
    assert fact.finanzfluss_sectors == (("IT", D(1)),) and fact.fallback_used == ("regions",)
    FundSnapshot(state, _depot()).record_none("world")  # merging keeps the legacy keys it does not write
    raw = _raw(state, "world")
    assert raw["status"] == "none" and raw["source"] == "" and raw["ter"] == "0.003"
    assert raw["ff_regions"] == [["DE", "1"]]
