"""Unknown booking module: describing payloads, validating completions (form and exchange) and converting
them to transactions, table-driven over the full kind matrix (#22, ticket 4)."""

from decimal import Decimal as D

import pytest

from brokersync import unknown_booking as ub
from brokersync.mapping import Accounts, to_activities
from brokersync.model import Kind

ISIN = "IE00B4L5Y983"
DAY = "2026-01-05T10:00:00+00:00"
ACCOUNTS = Accounts("acc-cash", "acc-depot")


# ── describing an unknown payload ─────────────────────────────────────────────
@pytest.mark.parametrize(("payload", "expected"), [
    ({"eventType": "SPINOFF", "title": "Beispiel AG", "subtitle": "Abspaltung", "status": "EXECUTED",
      "betrag": "-12.5 EUR"},
     ub.Description(amount="-12,50 EUR", security="", shares="", text="Beispiel AG · Abspaltung · EXECUTED",
                    isin_hint="")),
    ({"type": "SECURITY_TRANSFER", "isin": "IE00TEST0001", "quantity": "3", "betrag": "0 EUR",
      "hinweis": "ohne Gegenstück"},
     ub.Description(amount="0,00 EUR", security="IE00TEST0001", shares="3", text="ohne Gegenstück",
                    isin_hint="IE00TEST0001")),
    ({"Umsatzart": "Umtausch", "Bezeichnung": "Test Fonds", "ISIN": "DE000TEST001", "Nominal / Stück": "10",
      "Ausmachender Betrag": "1.234,56"},
     ub.Description(amount="1.234,56", security="Test Fonds · DE000TEST001", shares="10", text="",
                    isin_hint="DE000TEST001")),
    ({"betrag": "7.10 EUR", "buchungstext": "Ertrag Fonds"},
     ub.Description(amount="7,10 EUR", security="", shares="", text="Ertrag Fonds", isin_hint="")),
    ({"isin": "AA0000000000", "ISIN": "BB0000000000"},
     ub.Description(amount="", security="AA0000000000 · BB0000000000", shares="", text="",
                    isin_hint="AA0000000000")),
    (None, ub.Description(amount="", security="", shares="", text="", isin_hint="")),
])
def test_describe_a_payload(payload, expected):
    assert ub.describe(payload) == expected


# ── completing via the form: conversion per kind ──────────────────────────────
def _form(**overrides):
    values = {"kind": "buy", "isin": ISIN, "name": "Test Fonds", "shares": "2", "amount": "23.20",
              "fee": "1", "tax": "0.50", "ratio": ""}
    return {**values, **overrides}


@pytest.mark.parametrize(("kind", "overrides", "tx_kind", "net", "gross", "activities"), [
    ("buy", {}, Kind.BUY, "23.20", "21.70", ["TRANSFER_OUT", "TRANSFER_IN", "BUY"]),
    ("sell", {"kind": "sell"}, Kind.SELL, "23.20", "24.70", ["SELL", "TRANSFER_OUT", "TRANSFER_IN"]),
    ("in", {"kind": "in", "fee": "9", "tax": "9"}, Kind.BUY, "23.20", "23.20",
     ["DEPOSIT", "TRANSFER_OUT", "TRANSFER_IN", "BUY"]),
    ("out", {"kind": "out", "amount": "999", "fee": "5"}, Kind.SELL, "0", "0", ["SELL"]),
    ("split", {"kind": "split", "ratio": "0,1"}, Kind.SPLIT, "0", None, ["SPLIT"]),
])
def test_complete_form_books_every_kind(kind, overrides, tx_kind, net, gross, activities):
    done = ub.complete_form("ev-1", DAY, _form(**overrides))
    tx = done.transaction
    assert tx.id == "ev-1"  # the booking's own stable identity
    assert tx.kind == tx_kind and tx.isin == ISIN and tx.name == "Test Fonds" and tx.currency == "EUR"
    assert (tx.net, tx.gross) == (D(net), D(gross) if gross is not None else None)
    if kind == "split":
        assert tx.ratio == D("0.1")
    if kind == "in":
        assert tx.external_cash and (tx.fee, tx.tax) == (D(0), D(0))  # stray fee/tax accepted, then dropped
    if kind == "buy":
        assert (tx.fee, tx.tax) == (D("1"), D("0.50"))
        assert done.data == {"kind": "buy", "isin": ISIN, "day": DAY, "currency": "EUR", "name": "Test Fonds",
                             "shares": "2", "amount": "23.20", "fee": "1", "tax": "0.50"}
    acts = to_activities(tx, "tr", ACCOUNTS)
    assert [a["activityType"] for a in acts] == activities
    assert all(a["comment"].endswith("[SYNC tr:ev-1]") for a in acts)


def test_a_split_is_one_activity_with_its_ratio_on_the_depot():
    tx = ub.to_transaction("ev-1", {"kind": "split", "isin": ISIN, "ratio": "0.1",
                                    "day": "2026-04-20T08:00:00+00:00", "name": "Brent 3x Short"})
    [a] = to_activities(tx, "tr", ACCOUNTS)
    assert (a["accountId"], a["activityType"], a["amount"], a["quantity"]) == ("acc-depot", "SPLIT", "0.1", "0")
    assert a["asset"]["symbol"] == ISIN and a["comment"].endswith("[SYNC tr:ev-1]")
    assert a["activityDate"].startswith("2026-04-20")


# ── completing via the form: required fields, positivity, formats ─────────────
@pytest.mark.parametrize(("overrides", "field", "code"), [
    ({"kind": ""}, "kind", "invalid_kind"),
    ({"kind": "swap_out"}, "kind", "invalid_kind"),  # swap kinds are not form kinds
    ({"kind": "bogus"}, "kind", "invalid_kind"),
    ({"shares": ""}, "shares", "missing"),
    ({"amount": ""}, "amount", "missing"),
    ({"kind": "in", "amount": ""}, "amount", "missing"),
    ({"kind": "out", "shares": ""}, "shares", "missing"),
    ({"kind": "split", "ratio": ""}, "ratio", "missing"),
    ({"shares": "0"}, "shares", "not_positive"),
    ({"kind": "out", "shares": "0"}, "shares", "not_positive"),
    ({"kind": "split", "ratio": "0"}, "ratio", "not_positive"),
    ({"amount": "-1"}, "amount", "invalid_number"),
    ({"shares": "abc"}, "shares", "invalid_number"),
    ({"fee": "-1"}, "fee", "invalid_number"),  # optional fields are still checked when typed
    ({"amount": "99999999999999"}, "amount", "invalid_number"),
    ({"shares": "1" * 41}, "shares", "too_long"),
    ({"isin": "IE00B4L5Y984"}, "isin", "invalid_isin"),
    ({"isin": "short"}, "isin", "invalid_isin"),
    ({"name": "x" * 201}, "name", "too_long"),
    ({"name": "a\x01b"}, "name", "control"),
])
def test_complete_form_rejects(overrides, field, code):
    with pytest.raises(ub.Rejected) as e:
        ub.complete_form("ev-1", DAY, _form(**overrides))
    assert (e.value.field, e.value.code) == (field, code)


@pytest.mark.parametrize("kind", ["buy", "sell", "in"])
def test_an_amount_of_zero_is_allowed(kind):
    done = ub.complete_form("ev-1", DAY, _form(kind=kind, amount="0", fee="", tax=""))
    assert done.data["amount"] == "0" and done.transaction.net == D(0)


def test_complete_form_cleans_the_isin_and_falls_back_to_it_as_name():
    done = ub.complete_form("ev-1", DAY, _form(isin=" ie00b4l5y983 ", name=""))
    assert done.data["isin"] == ISIN and done.data["name"] == ""  # stored as typed, cleaned
    assert done.transaction.name == ISIN  # conversion falls back to the ISIN


# ── converting a stored completion: the same matrix, nothing defaulted ────────
def _stored(**overrides):
    data = {"kind": "buy", "isin": ISIN, "day": "2026-01-05", "shares": "2", "amount": "23.20"}
    return {**data, **overrides}


def test_to_transaction_defaults_currency_and_name_like_the_stored_dicts_before():
    tx = ub.to_transaction("ev-2", _stored())
    assert (tx.currency, tx.name, tx.net, tx.gross, tx.fee, tx.tax) == ("EUR", ISIN, D("23.20"), D("23.20"), D(0), D(0))
    tx = ub.to_transaction("ev-2", _stored(currency="USD", name="Fonds"))
    assert (tx.currency, tx.name) == ("USD", "Fonds")


@pytest.mark.parametrize(("overrides", "field", "code"), [
    ({"kind": ""}, "kind", "invalid_kind"),
    ({"kind": "bogus"}, "kind", "invalid_kind"),
    ({"shares": None}, "shares", "missing"),
    ({"amount": None}, "amount", "missing"),
    ({"kind": "in", "amount": None}, "amount", "missing"),
    ({"kind": "out", "shares": None}, "shares", "missing"),
    ({"kind": "split", "ratio": None}, "ratio", "missing"),
    ({"kind": "split", "ratio": "0"}, "ratio", "not_positive"),
    ({"shares": "0"}, "shares", "not_positive"),
    ({"kind": "swap_out", "amount": "0"}, "amount", "not_positive"),  # a swap carries a basis > 0
    ({"kind": "swap_in", "shares": "0"}, "shares", "not_positive"),
    ({"kind": "swap_out", "amount": None}, "amount", "missing"),
    ({"isin": ""}, "isin", "missing"),
    ({"day": ""}, "day", "missing"),
    ({"fee": "-1"}, "fee", "invalid_number"),
    ({"shares": "abc"}, "shares", "invalid_number"),
])
def test_to_transaction_validates_instead_of_defaulting(overrides, field, code):
    data = {k: v for k, v in _stored(**overrides).items() if v is not None}
    with pytest.raises(ub.Rejected) as e:
        ub.to_transaction("ev-2", data)
    assert (e.value.field, e.value.code) == (field, code)


def test_to_transaction_amount_zero_and_swap_legs():
    assert ub.to_transaction("ev-2", _stored(amount="0")).net == D(0)
    out = ub.to_transaction("o1", {"kind": "swap_out", "isin": ISIN, "day": DAY, "shares": "25000",
                                   "amount": "500.00", "currency": "EUR"})
    new = ub.to_transaction("n1", {"kind": "swap_in", "isin": "GB00BBBBBBB1", "day": DAY, "shares": "25",
                                   "amount": "500.00", "currency": "EUR"})
    assert (out.kind, out.net, out.gross) == (Kind.SECURITY_OUT, D("500.00"), D("500.00"))
    assert new.kind == Kind.SECURITY_IN


# ── the web form helpers state the same bounds (core must not import web) ─────
# unknown_booking mirrors web.inputs/views semantics with Rejected codes instead of labelled German
# texts (see the cross-referencing comments there and in web/inputs.py); these cases pin both sides
# to the same cleaned values and rejections so the two statements cannot drift apart.
def test_the_form_bounds_agree_with_the_web_inputs():
    from brokersync.web import inputs, views

    assert inputs.isin(" ie00b4l5y983 ") == ub.complete_form("ev-1", DAY, _form(isin=" ie00b4l5y983 ")).data["isin"]
    with pytest.raises(inputs.Invalid):
        inputs.isin("IE00B4L5Y984")
    with pytest.raises(ub.Rejected):
        ub.complete_form("ev-1", DAY, _form(isin="IE00B4L5Y984"))
    assert inputs.decimal("2,5", "x", minimum=D(0)) == D("2.5")
    assert ub.complete_form("ev-1", DAY, _form(shares="2,5")).transaction.shares == D("2.5")
    for bad in ("-1", "abc", "99999999999999", "1" * 41):
        with pytest.raises(inputs.Invalid):
            inputs.decimal(bad, "x", minimum=D(0))
        with pytest.raises(ub.Rejected):
            ub.complete_form("ev-1", DAY, _form(shares=bad))
    assert inputs.text(" Test Fonds ", "x", max_len=200) == "Test Fonds"
    assert ub.complete_form("ev-1", DAY, _form(name=" Test Fonds ")).data["name"] == "Test Fonds"
    for bad in ("x" * 201, "a\x01b"):
        with pytest.raises(inputs.Invalid):
            inputs.text(bad, "x", max_len=200)
        with pytest.raises(ub.Rejected):
            ub.complete_form("ev-1", DAY, _form(name=bad))
    # German money formatting: both sides render a finite number alike, and pass a non-number through.
    assert views.money("1234.5") == "1.234,50" == ub.describe({"betrag": "1234.5 EUR"}).amount[:-4]
    assert views.money("n/a") == ub.describe({"betrag": "n/a EUR"}).amount[:-4] == "n/a"


# ── exchange proposals: internal shape, validated with cost-basis facts ───────
def _proposal(out_shares="25000", in_shares="25", out_isin=ISIN, in_isin="GB00BBBBBBB1", out_name="Brent Alt",
              in_name="Brent Neu"):
    return ub.ExchangeProposal(
        ub.ProposalLeg(tx_id="o1", isin=out_isin, name=out_name, shares=out_shares),
        ub.ProposalLeg(tx_id="n1", isin=in_isin, name=in_name, shares=in_shares))


DAYS = {"o1": "2026-03-02T07:00:00+00:00", "n1": "2026-03-02T07:00:00+00:00"}


def test_a_proposal_round_trips_through_its_payload_blob():
    proposal = _proposal()
    assert ub.parse_proposal({"proposal": proposal.to_payload()}) == proposal
    assert ub.parse_proposal(None) is None and ub.parse_proposal({}) is None
    assert ub.parse_proposal({"proposal": "x"}) is None
    assert ub.parse_proposal({"proposal": {"out": {"tx_id": "o1"}}}) is None


def test_complete_exchange_carries_the_cost_basis_to_both_legs():
    done = ub.complete_exchange(_proposal(), DAYS, amount=D("500.00"), currency="USD")
    out, new = done
    assert out.data == {"kind": "swap_out", "isin": ISIN, "day": DAYS["o1"], "currency": "USD",
                        "name": "Brent Alt", "shares": "25000", "amount": "500.00"}
    assert new.data == {"kind": "swap_in", "isin": "GB00BBBBBBB1", "day": DAYS["n1"], "currency": "USD",
                        "name": "Brent Neu", "shares": "25", "amount": "500.00"}
    assert (out.transaction.id, out.transaction.kind, out.transaction.currency) == ("o1", Kind.SECURITY_OUT, "USD")
    assert (new.transaction.id, new.transaction.kind) == ("n1", Kind.SECURITY_IN)
    (a,) = to_activities(out.transaction, "tr", Accounts("c", "p"))
    (b,) = to_activities(new.transaction, "tr", Accounts("c", "p"))
    assert (a["activityType"], a["accountId"], a["quantity"], a["unitPrice"]) == ("TRANSFER_OUT", "p", "25000", "0.02")
    assert (b["activityType"], b["quantity"], b["unitPrice"]) == ("TRANSFER_IN", "25", "20")
    assert a["metadata"] == b["metadata"] == '{"flow":{"is_external":true}}'
    assert "sourceGroupId" not in a and (b["activityDate"] > a["activityDate"])
    assert a["comment"].endswith("[SYNC tr:o1]") and b["comment"].endswith("[SYNC tr:n1]")


def test_complete_exchange_defaults_a_blank_currency_to_eur_and_truncates_names():
    out, _ = ub.complete_exchange(_proposal(out_name="x" * 250), DAYS, amount=D("1.00"), currency=" ")
    assert out.data["currency"] == "EUR" and out.data["name"] == "x" * 200


@pytest.mark.parametrize(("proposal", "days", "amount", "field", "code"), [
    (_proposal(out_shares="0"), DAYS, D("500.00"), "shares", "not_positive"),
    (_proposal(in_shares="abc"), DAYS, D("500.00"), "shares", "invalid_number"),
    (_proposal(), DAYS, D("0"), "amount", "not_positive"),
    (_proposal(), DAYS, D("-5"), "amount", "invalid_number"),
    (_proposal(out_isin=""), DAYS, D("500.00"), "isin", "missing"),
    (_proposal(), {"o1": DAYS["o1"]}, D("500.00"), "day", "missing"),
])
def test_complete_exchange_validates_both_legs(proposal, days, amount, field, code):
    with pytest.raises(ub.Rejected) as e:
        ub.complete_exchange(proposal, days, amount=amount, currency="EUR")
    assert (e.value.field, e.value.code) == (field, code)
