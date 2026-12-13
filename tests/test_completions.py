"""Unknown bookings completed on *Unbekannt* (waldonso2/wealthfolio-importer-addon#132) and splits (#133)."""

from decimal import Decimal as D

import pytest

from brokersync import unknown_booking
from brokersync.state import State

from .fakes import FakeWealthfolio
from .helpers import first_password
from .test_sync import setup
from .test_web import csrf, make

ISIN = "IE00B4L5Y983"
UNKNOWN_ID = "TEST-20260105-4"  # the fake broker's unknown event on the day of test_sync.ANCHOR

# The kind matrix itself is tested at the unknown-booking module's entries (test_unknown_booking.py);
# what stays here is the wiring: HTTP form/exchange, storage and the sync booking a completion once.


def test_a_completed_unknown_booking_is_booked_once_and_leaves_the_list(tmp_path):
    wf = FakeWealthfolio()
    syncer, _ = setup(tmp_path, wf)
    syncer.run()
    state = State(tmp_path)
    assert [e["tx_id"] for e in state.unknown_events("fake")] == [UNKNOWN_ID]
    state.add_completion("fake", UNKNOWN_ID, {"kind": "buy", "isin": ISIN, "day": "2026-01-05", "shares": "0.2",
                                              "amount": "23.20"})
    [r] = syncer.run()
    assert r.created == 1 and r.unknown == 0
    mine = [a for a in wf.activities if f"[SYNC fake:{UNKNOWN_ID}]" in a["comment"]]
    assert [a["activityType"] for a in mine] == ["TRANSFER_OUT", "TRANSFER_IN", "BUY"]
    assert state.unknown_events("fake") == []
    syncer.run()
    assert len([a for a in wf.activities if f"[SYNC fake:{UNKNOWN_ID}]" in a["comment"]]) == 3


def test_a_garbage_stored_completion_is_reported_per_transaction_and_never_stops_the_run(tmp_path):
    # A half-valid stored completion (written before the kind matrix existed, or hand-edited) must not
    # abort the broker's run: the good completion books, the bad one is reported as failed and skipped -
    # never booked with defaulted numbers, never silently discarded (it stays stored for the user to fix
    # or withdraw on *Unbekannt*).
    wf = FakeWealthfolio()
    syncer, notifier = setup(tmp_path, wf)
    syncer.run()
    state = State(tmp_path)
    state.add_completion("fake", UNKNOWN_ID, {"kind": "buy", "isin": ISIN, "day": "2026-01-05", "shares": "0.2",
                                              "amount": "23.20"})
    state.add_completion("fake", "ev-bad", {"kind": "buy", "isin": ISIN, "day": "2026-01-05"})  # no shares/amount
    [r] = syncer.run()
    assert r.created == 1 and r.failed == 1 and r.status == "error"
    assert any("ev-bad" in m and "shares" in m for m in r.messages)
    mine = [a for a in wf.activities if f"[SYNC fake:{UNKNOWN_ID}]" in a["comment"]]
    assert [a["activityType"] for a in mine] == ["TRANSFER_OUT", "TRANSFER_IN", "BUY"]
    assert not [a for a in wf.activities if "[SYNC fake:ev-bad]" in a["comment"]]
    assert state.unknown_events("fake") == []  # the good completion booked and left the list
    assert ("fake", "ev-bad") in state.completions()  # kept, not silently dropped: the user resolves it
    assert any("nicht übernommen" in title for title, _, _ in notifier.sent)


def test_the_form_checks_and_saves_and_withdraws(tmp_path):
    client, wf, _ = make(tmp_path)
    first_password(client)
    State(tmp_path).add_unknown("fake", "ev-9", "SSP_CORPORATE_ACTION_NO_CASH", "2026-04-20T08:00:00+00:00",
                                {"eventType": "SSP_CORPORATE_ACTION_NO_CASH", "subtitle": "Reverse Split"})
    page = client.get("/unknown").text
    assert "Vervollständigen und buchen" in page
    token = csrf(client, "/unknown")
    base = {"csrf": token, "broker": "fake", "tx_id": "ev-9", "kind": "split"}
    r = client.post("/unknown/complete", data={**base, "isin": "IE00B4L5Y984", "ratio": "0,1"})
    assert "Keine gültige ISIN" in r.text and not State(tmp_path).completions()
    r = client.post("/unknown/complete", data={**base, "isin": ISIN})
    assert "Verhältnis: bitte angeben" in r.text
    r = client.post("/unknown/complete", data={**base, "isin": ISIN, "ratio": "0,1"})
    assert "der nächste Abruf bucht es" in r.text
    assert State(tmp_path).completions() == {("fake", "ev-9"): {
        "kind": "split", "isin": ISIN, "day": "2026-04-20T08:00:00+00:00", "currency": "EUR", "name": "",
        "ratio": "0.1"}}
    assert "Vorgemerkt als Split / Reverse Split" in client.get("/unknown").text
    client.post("/unknown/complete", data={**base, "action": "delete"})
    assert not State(tmp_path).completions()
    r = client.post("/unknown/complete", data={**base, "tx_id": "nope", "isin": ISIN, "ratio": "1"})
    assert "nicht mehr offen" in r.text


def test_an_amount_of_zero_is_allowed_and_an_unknown_booking_can_be_ignored(tmp_path):
    client, wf, _ = make(tmp_path)
    first_password(client)
    State(tmp_path).add_unknown("fake", "ev-5", "X", "2026-04-20T08:00:00+00:00", {"eventType": "X"})
    token = csrf(client, "/unknown")
    base = {"csrf": token, "broker": "fake", "tx_id": "ev-5", "isin": ISIN, "kind": "in", "shares": "3"}
    assert "Stückzahl und Verhältnis" in client.post("/unknown/complete", data={**base, "shares": "0",
                                                                                  "amount": "0"}).text
    assert "bucht es" in client.post("/unknown/complete", data={**base, "amount": "0"}).text
    assert State(tmp_path).completions()[("fake", "ev-5")]["amount"] == "0"
    r = client.post("/unknown/complete", data={**base, "action": "ignore"})
    assert "Ignoriert" in r.text
    state = State(tmp_path)
    assert state.unknown_events("fake") == [] and not state.completions()
    assert state.synced("fake")["ev-5"][0] == "ignored"


# ── the proposed exchange of two ISINs (Trade Republic's reverse split into a new instrument) ──────────────────
PROPOSAL = unknown_booking.make_exchange_proposal(
    unknown_booking.ProposalLeg(tx_id="o1", isin=ISIN, name="Brent Alt", shares="25000"),
    unknown_booking.ProposalLeg(tx_id="n1", isin="IE00B4L5Y984", name="Brent Neu", shares="25")).to_payload()


class _Holdings:
    def __init__(self, rows):
        self.rows = rows

    def holdings(self, _account):
        return self.rows


def _holding(qty, basis, ccy="EUR", **inst):
    return {"holdingType": "security", "quantity": qty, "localCurrency": ccy, "costBasis": {"local": basis},
            "instrument": {"id": "a1", "symbol": ISIN, **inst}}


def test_the_cost_basis_of_the_removed_shares_comes_from_the_holding():
    from brokersync import swap

    def basis(rows, ids=frozenset(), name="", shares="10000"):
        return swap.cost_basis(_Holdings(rows), "p", set(ids), ISIN, name, D(shares))

    assert basis([_holding("25000", "1000")]) == (D("400.00"), "EUR")  # symbol is the ISIN
    assert basis([_holding("5", "10", symbol="X")], {"a1"}, shares="5") == (D("10.00"), "EUR")  # by asset id
    assert basis([_holding("25000", "1000", symbol="3SOS", name="Brent Alt")], name="Brent Alt")[0] == D("400.00")
    for rows, why in (([_holding("100", "1000")], "held"), ([_holding("25000", "0")], "basis"), ([], "position"),
                      ([_holding("5", "1", symbol="X", name="A"), _holding("5", "1", symbol="Y", name="A")],
                       "position")):
        with pytest.raises(swap.SwapError, match=why):
            basis(rows, name="A" if why == "position" else "", shares="5" if why == "position" else "25000")


def test_a_missing_position_names_what_the_account_holds():
    from brokersync import swap

    rows = [_holding("5", "1", symbol="3SOS", name="Anderes"), {**_holding("5", "1"), "isClosed": True}]
    with pytest.raises(swap.SwapError) as e:
        swap.cost_basis(_Holdings(rows[:1]), "p", set(), ISIN, "Brent", D("5"))
    assert "Anderes (3SOS)" in e.value.detail and "0 matches" in e.value.detail


def test_the_name_may_differ_in_case_and_be_part_of_the_other():
    from brokersync import swap

    row = _holding("25000", "1000", symbol="3SOS", name="WisdomTree Brent Crude 3x Short USD (Acc) ETP")
    assert swap.cost_basis(_Holdings([row]), "p", set(), ISIN, "brent crude 3x short usd (acc)",
                           D("5000"))[0] == D("200.00")
    with pytest.raises(swap.SwapError):  # a short name never matches
        swap.cost_basis(_Holdings([row]), "p", set(), ISIN, "Brent", D("5000"))


def test_a_symbol_typed_by_the_user_finds_the_position():
    from brokersync import swap

    row = _holding("25000", "1000", symbol="3BRS", name="Ganz anderer Name")
    assert swap.cost_basis(_Holdings([row]), "p", set(), ISIN, "Brent Crude 3x Short USD (Acc)", D("5000"),
                           "3brs")[0] == D("200.00")
    with pytest.raises(swap.SwapError):
        swap.cost_basis(_Holdings([row]), "p", set(), ISIN, "Brent Crude 3x Short USD (Acc)", D("5000"))


def test_assets_are_found_by_their_own_isin():
    from brokersync import swap

    class WF:
        def list_assets(self):
            return [{"id": "a9", "instrumentSymbol": "3SOS", "metadata": {"identifiers": {"isin": ISIN}}},
                    {"id": "a8", "instrumentSymbol": "OTHER"}]

    assert swap.asset_ids(WF(), {"asset_id": "a1"}, ISIN) == {"a1", "a9"}


def test_confirming_the_exchange_stores_both_legs_with_the_cost_basis(tmp_path, monkeypatch):
    from brokersync import config as config_mod
    from brokersync import swap

    client, _, _ = make(tmp_path)
    first_password(client)
    config_mod.update(tmp_path, lambda c: c.brokers.__setitem__("fake", config_mod.BrokerConfig(
        enabled=True, cash_account_id="acc-cash", portfolio_account_id="acc-depot")))
    state = State(tmp_path)
    for tx_id in ("o1", "n1"):
        state.add_unknown("fake", tx_id, "SSP_CORPORATE_ACTION_NO_CASH", "2026-03-02T07:00:00+00:00",
                          {"eventType": "SSP_CORPORATE_ACTION_NO_CASH", "proposal": PROPOSAL})
    page = client.get("/unknown").text
    assert "Tausch buchen" in page and 'name="symbol"' in page
    monkeypatch.setattr(swap, "positions", lambda *a: [("3BRS", "Brent Crude")])
    assert '<option value="3BRS">Brent Crude (3BRS)</option>' in client.get("/unknown").text
    token = csrf(client, "/unknown")
    monkeypatch.setattr(swap, "asset_ids", lambda *a: set())
    monkeypatch.setattr(swap, "cost_basis", lambda *a, **k: (_ for _ in ()).throw(swap.SwapError("position")))
    r = client.post("/unknown/swap", data={"csrf": token, "broker": "fake", "tx_id": "o1"})
    assert "nicht zu finden" in r.text and not State(tmp_path).completions()
    monkeypatch.setattr(swap, "cost_basis", lambda *a, **k: (D("500.00"), "EUR"))
    r = client.post("/unknown/swap", data={"csrf": token, "broker": "fake", "tx_id": "n1"})
    assert "bucht den Tausch" in r.text
    done = State(tmp_path).completions()
    assert {k: (v["kind"], v["isin"], v["shares"], v["amount"]) for k, v in done.items()} == {
        ("fake", "o1"): ("swap_out", ISIN, "25000", "500.00"),
        ("fake", "n1"): ("swap_in", "IE00B4L5Y984", "25", "500.00")}
    assert "Vorgemerkt als Tausch: alte Position raus" in client.get("/unknown").text
    r = client.post("/unknown/swap", data={"csrf": token, "broker": "fake", "tx_id": "nope"})
    assert "nicht mehr offen" in r.text


def test_the_positions_to_pick_from_are_the_open_securities(tmp_path):
    from brokersync import swap

    rows = [_holding("5", "1", symbol="B", name="Beta"), _holding("5", "1", symbol="A", name="alpha"),
            {**_holding("5", "1", symbol="C", name="Closed"), "isClosed": True},
            {"holdingType": "CASH", "instrument": {"symbol": "$CASH-EUR", "name": "Cash"}}]
    assert swap.positions(_Holdings(rows), "p") == [("A", "alpha"), ("B", "Beta")]
