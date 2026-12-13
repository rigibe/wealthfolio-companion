"""Unknown bookings, completed by the user (#132, #22): describing a payload, validating what the user
says it is, and converting the completion to the transaction the next run books.

One module owns all three, with the kind rules stated once in ``_KINDS``: the form path
(``complete_form``), the exchange path (``complete_exchange``, the two legs of an ISIN exchange whose cost
basis comes from Wealthfolio as plain amount/currency values) and the stored-dict path (``to_transaction``,
what the sync reads each run) enforce the same required fields and positivity - an amount may be 0, shares
and a split's ratio may not, and an exchange leg's amount (its cost basis) may not either. The currency
shortcut is decided here: form completions are EUR (payloads rarely name a currency), exchange legs take
the cost basis's currency, and a stored completion without one defaults to EUR.

Stays outside: storing completions (the route stores ``Completion.data``, byte-compatible with what was
stored before) and fetching the old position's cost basis (``swap``'s seam; its facts enter
``complete_exchange`` as values). A completion keeps the booking's own id, so a later adapter that learns
the type books the same transaction id and nothing is booked twice.

Design record (#22 ticket 4, design-it-twice): the chosen interface is the minimised one — ``describe``,
``complete_form``, ``complete_exchange`` and ``to_transaction`` over the one internal ``_KINDS`` table
(required/positive/converter per kind, currency rule inside), with the exchange-proposal shape internal
(``ExchangeProposal``/``ProposalLeg``, serialised only in ``to_payload``) and completions returned as
``Completion(data, transaction)`` values, both exchange legs validated atomically in one call.
Rejected: composable per-field validators and a builder (the caller would still implement the kind
matrix, and the form and exchange paths could drift apart again); a route-shaped facade over one event
row (it would couple this module to ``unknown_events()``'s row shape and mirror the route, with the
sync's static stored-completion path bolted on). From the facade design only its caller ergonomics were
kept: the ``Completion`` value and ``Description.isin_hint`` absorbing the template's ISIN prefill.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .assets import valid_isin
from .model import Kind, Transaction, when

BERLIN = ZoneInfo("Europe/Berlin")

# What the user can make of an unknown booking on *Unbekannt* (#132): a trade with the booking's money, a
# security delivered in or out without money, or a split.
COMPLETION_KINDS = ("buy", "sell", "in", "out", "split")
# Not in the form: the legs of a proposed exchange of ISINs (an adapter pairs the two events, ``swap``
# takes the cost basis from Wealthfolio) the user confirms with one click.
SWAP_KINDS = ("swap_out", "swap_in")

_NUMERIC_FIELDS = ("shares", "amount", "fee", "tax", "ratio")
_ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")
_MAX_FORM_NUMBER = Decimal("1e12")  # the web form's bound (``web/inputs.decimal``)


class Rejected(ValueError):
    """A completion that does not pass the kind rules: the *field* it failed on and a *code* - ``missing``,
    ``invalid_number``, ``not_positive``, ``invalid_kind``, ``invalid_isin``, ``invalid_day``, ``too_long`` or
    ``control``.
    The web route maps them to its texts; the sync surfaces them like the errors conversion raised before."""

    def __init__(self, field: str, code: str, *, max_len: int | None = None) -> None:
        super().__init__(f"{field}: {code}")
        self.field, self.code, self.max_len = field, code, max_len


@dataclass(frozen=True)
class _KindSpec:
    """One completion kind's rules: the numeric fields it needs, and which of them must be > 0 (the rest
    may be 0: free shares, a sale at 0). An exchange leg's amount is a cost basis and must be > 0."""

    required: tuple[str, ...]
    positive: tuple[str, ...]


_KINDS = {
    "buy": _KindSpec(("shares", "amount"), ("shares",)),
    "sell": _KindSpec(("shares", "amount"), ("shares",)),
    "in": _KindSpec(("shares", "amount"), ("shares",)),
    "out": _KindSpec(("shares",), ("shares",)),
    "split": _KindSpec(("ratio",), ("ratio",)),
    "swap_out": _KindSpec(("shares", "amount"), ("shares", "amount")),
    "swap_in": _KindSpec(("shares", "amount"), ("shares", "amount")),
}


@dataclass(frozen=True)
class Completion:
    """A validated completion: ``data`` is the stored dict form (what the route stores, unchanged) and
    ``transaction`` the transaction it converts to, under the booking's own id."""

    data: dict
    transaction: Transaction


# ── describing a payload ───────────────────────────────────────────────────────
# What the adapters put into an unknown booking's payload, by meaning. The payloads keep only what is
# needed to book by hand (`State.add_unknown` masks IBANs and long numbers); a new payload key that should
# show on *Unbekannt* goes into one of these lists.
_AMOUNT_KEYS = ("betrag", "Ausmachender Betrag", "kurswert")
_SECURITY_KEYS = ("Bezeichnung", "isin", "ISIN", "related_isin")
_SHARES_KEYS = ("stück", "quantity", "Nominal / Stück")
_TEXT_KEYS = ("title", "subtitle", "buchungstext", "verwendungszweck", "hinweis", "status")


@dataclass(frozen=True)
class Description:
    """An unknown payload as display fields, plus ``isin_hint``: the ISIN the form pre-fills from."""

    amount: str = ""
    security: str = ""
    shares: str = ""
    text: str = ""
    isin_hint: str = ""


def _money_de(number: Decimal) -> str:
    """German number format: 1.234,56 (the ``describe_unknown`` texts were always German).

    The same formatting ``web.views.money`` applies for German, for a finite ``Decimal`` already in
    hand; the web helper additionally passes non-numbers and non-finite values through untouched and
    speaks English, so it stays the page's own. Core must not import web — keep the two formats in
    step (pinned side by side in ``tests/test_unknown_booking.py``)."""
    return f"{number:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _display_amount(text) -> str:
    """'-12.5 EUR' -> '-12,50 EUR'; anything that isn't a number stays as it is."""
    parts = str(text).split()
    try:
        number = _money_de(Decimal(parts[0].replace(",", ".") if parts[0].count(",") == 1 and "." not in parts[0]
                                   else parts[0]))
    except (InvalidOperation, IndexError):
        return str(text)
    return " ".join([number, *parts[1:]])


def _payload_values(payload: Mapping, keys: tuple[str, ...]) -> list[str]:
    return [str(payload[k]) for k in keys if payload.get(k) not in (None, "")]


def describe(payload: Mapping | None) -> Description:
    """The fields of an unknown booking someone needs to enter it by hand: amount, security, shares, text."""
    payload = payload or {}
    amount = _payload_values(payload, _AMOUNT_KEYS)
    return Description(
        amount=_display_amount(amount[0]) if amount else "",
        security=" · ".join(dict.fromkeys(_payload_values(payload, _SECURITY_KEYS))),
        shares=(_payload_values(payload, _SHARES_KEYS) or [""])[0],
        text=" · ".join(dict.fromkeys(_payload_values(payload, _TEXT_KEYS))),
        isin_hint=str(payload.get("isin") or payload.get("ISIN") or ""),
    )


# ── exchange proposals (shape internal to this module) ─────────────────────────
@dataclass(frozen=True)
class ProposalLeg:
    """One side of an exchange proposal: the booking it stands for, its security and shares (as reported)."""

    tx_id: str
    isin: str
    name: str
    shares: str


@dataclass(frozen=True)
class ExchangeProposal:
    """A paired old-out/new-in suggestion for two unknowns that are one exchange of a position into another
    security. Serialised into the unknown payloads by :meth:`to_payload` (the only place the stored shape
    is spelled); :func:`parse_proposal` reads it back, including payloads stored before this module."""

    outgoing: ProposalLeg
    incoming: ProposalLeg

    def to_payload(self) -> dict:
        def leg(done: ProposalLeg) -> dict:
            return {"tx_id": done.tx_id, "isin": done.isin, "name": done.name, "shares": done.shares}

        return {"out": leg(self.outgoing), "in": leg(self.incoming)}

    def legs(self) -> tuple[ProposalLeg, ProposalLeg]:
        return (self.outgoing, self.incoming)


def _proposal_leg(raw) -> ProposalLeg | None:
    if not isinstance(raw, Mapping):
        return None
    values = {}
    for field in ("tx_id", "isin", "name", "shares"):
        if field not in raw:
            return None
        values[field] = str(raw[field])
    if not values["tx_id"] or not values["isin"] or not values["shares"]:
        return None
    return ProposalLeg(**values)


def parse_proposal(payload: Mapping | None) -> ExchangeProposal | None:
    """The exchange proposal inside an unknown payload, or None when it carries none (or a malformed one)."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get("proposal")
    if not isinstance(raw, Mapping):
        return None
    outgoing, incoming = _proposal_leg(raw.get("out")), _proposal_leg(raw.get("in"))
    if outgoing is None or incoming is None:
        return None
    return ExchangeProposal(outgoing=outgoing, incoming=incoming)


# ── numbers ────────────────────────────────────────────────────────────────────
def _number(field: str, raw, *, form: bool = False) -> Decimal:
    """A numeric field as typed/stored: finite and >= 0. Form values may use a comma and are bounded like
    the web form's numbers were; stored values are checked the same way minus the bound.

    Form semantics mirror ``web.inputs.decimal(minimum=0)`` (40 characters, comma or point, finite,
    at most 1e12) but report ``Rejected`` codes instead of the web layer's labelled German texts, and
    a control character fails the number parse here rather than the text check there — the route maps
    both to the same "als Zahl angeben" text, so nothing user-visible differs. Core must not import
    web; keep the bounds in step (pinned side by side in ``tests/test_unknown_booking.py``)."""
    text = str(raw).strip()
    if form and len(text) > 40:
        raise Rejected(field, "too_long", max_len=40)
    try:
        number = Decimal(text.replace(",", ".") if form else text)
    except InvalidOperation:
        raise Rejected(field, "invalid_number") from None
    if not number.is_finite() or number < 0 or (form and abs(number) > _MAX_FORM_NUMBER):
        raise Rejected(field, "invalid_number")
    return number


def _check_rules(kind: str, values: dict[str, Decimal]) -> None:
    """Required fields present and positive fields > 0, per the one kind table."""
    spec = _KINDS[kind]
    for field in spec.required:
        if field not in values:
            raise Rejected(field, "missing")
    for field in spec.positive:
        if values[field] <= 0:
            raise Rejected(field, "not_positive")


def _parse_present(stored: Mapping) -> dict[str, Decimal]:
    """Every numeric field a stored completion carries, parsed (stray fields of a kind are parsed too -
    they were typed numbers once - and ignored by its conversion)."""
    values = {}
    for field in _NUMERIC_FIELDS:
        raw = stored.get(field)
        if raw not in (None, ""):
            values[field] = _number(field, raw)
    return values


# ── conversion ─────────────────────────────────────────────────────────────────
def _transaction(tx_id: str, kind: str, stored: Mapping, values: dict[str, Decimal]) -> Transaction:
    day = when(stored["day"]).astimezone(BERLIN).date()  # the booking's German day (#108)
    at = datetime(day.year, day.month, day.day, 12, tzinfo=BERLIN).astimezone(UTC)
    isin = str(stored.get("isin") or "")
    base = Transaction(id=tx_id, kind=Kind.BUY, datetime=at, net=Decimal(0),
                       currency=str(stored.get("currency") or "").strip() or "EUR", isin=isin,
                       name=str(stored.get("name") or isin), label=str(stored.get("label") or ""))
    amount, fee, tax = values.get("amount", Decimal(0)), values.get("fee", Decimal(0)), values.get("tax", Decimal(0))
    if kind == "split":
        return replace(base, kind=Kind.SPLIT, ratio=values["ratio"])
    if kind in SWAP_KINDS:  # the cost basis travels with the shares: amount = the old position's cost basis
        leg = Kind.SECURITY_OUT if kind == "swap_out" else Kind.SECURITY_IN
        return replace(base, kind=leg, net=amount, shares=values["shares"], gross=amount)
    if kind == "buy":
        return replace(base, kind=Kind.BUY, net=amount, shares=values["shares"], gross=amount - fee - tax,
                       fee=fee, tax=tax)
    if kind == "sell":
        return replace(base, kind=Kind.SELL, net=amount, shares=values["shares"], gross=amount + fee + tax,
                       fee=fee, tax=tax)
    if kind == "in":  # delivered in without money from this account: like an opening position
        return replace(base, net=amount, shares=values["shares"], gross=amount, external_cash=True)
    # "out": delivered out without money, booked as a sale at 0 (as a write-off)
    return replace(base, kind=Kind.SELL, shares=values["shares"], gross=Decimal(0))


def to_transaction(tx_id: str, stored: Mapping) -> Transaction:
    """A stored completion (``State.completions``) converted to its transaction, under the booking's own
    id: a later adapter that learns the type produces the same id, so it is never booked twice. The kind
    rules are enforced here too - a half-valid stored completion raises :class:`Rejected` instead of being
    booked with defaulted numbers, as conversion used to."""
    kind = str(stored.get("kind") or "")
    if kind not in _KINDS:
        raise Rejected("kind", "invalid_kind")
    if not str(stored.get("isin") or "").strip():
        raise Rejected("isin", "missing")
    if stored.get("day") in (None, ""):
        raise Rejected("day", "missing")
    values = _parse_present(stored)
    _check_rules(kind, values)
    try:
        return _transaction(tx_id, kind, stored, values)
    except (ValueError, TypeError) as e:  # an unparseable day and the like
        raise Rejected("day", "invalid_day") from e


def _completion(tx_id: str, data: dict) -> Completion:
    return Completion(data=data, transaction=to_transaction(tx_id, data))


# ── the form path ──────────────────────────────────────────────────────────────
# _clean_isin/_clean_name mirror web.inputs.isin/text (strip; 500/200 characters; no control
# characters; ISIN shape + check digit) with Rejected codes in place of the web forms' labelled
# German texts. Core must not import web, and the web helpers' error type carries field labels and
# translations this module does not own - so the semantics are stated twice and pinned side by side
# in tests/test_unknown_booking.py; change a bound here only together with web.inputs.
def _clean_isin(raw) -> str:
    text = str(raw or "").strip()
    if len(text) > 500:
        raise Rejected("isin", "too_long", max_len=500)
    if any(ord(c) < 32 for c in text):
        raise Rejected("isin", "control")
    text = text.replace(" ", "").upper()
    if not _ISIN.match(text) or not valid_isin(text):
        raise Rejected("isin", "invalid_isin")
    return text


def _clean_name(raw) -> str:
    text = str(raw or "").strip()
    if len(text) > 200:
        raise Rejected("name", "too_long", max_len=200)
    if any(ord(c) < 32 for c in text):
        raise Rejected("name", "control")
    return text


def complete_form(tx_id: str, occurred_at, values: Mapping) -> Completion:
    """What the user entered for an unknown booking, validated (kind, ISIN, name and numbers as the form
    rules require, then the kind matrix) and converted. ``occurred_at`` is the booking's own day - the
    date is the booking's, not the user's to enter. The currency shortcut lives here: always EUR."""
    kind = str(values.get("kind") or "")
    if kind not in COMPLETION_KINDS:
        raise Rejected("kind", "invalid_kind")
    # shortcut: always EUR - unknown payloads rarely name a currency; a field for it once a broker needs one.
    data: dict = {"kind": kind, "isin": _clean_isin(values.get("isin")), "day": occurred_at, "currency": "EUR",
                  "name": _clean_name(values.get("name"))}
    parsed: dict[str, Decimal] = {}
    for field in _NUMERIC_FIELDS:  # as typed, in the form's order - a typed field is stored, kind or not
        raw = str(values.get(field) or "").strip()
        if raw:
            parsed[field] = _number(field, raw, form=True)
            data[field] = str(parsed[field])
        elif field in _KINDS[kind].required:
            raise Rejected(field, "missing")
    _check_rules(kind, parsed)  # shares and ratio must be positive; an amount of 0 is fine
    return _completion(tx_id, data)


# ── the exchange path ──────────────────────────────────────────────────────────
def complete_exchange(proposal: ExchangeProposal, days: Mapping, *, amount, currency) -> tuple[Completion, Completion]:
    """Both legs of a confirmed exchange, validated against the swap kinds' rules with the cost-basis
    facts (``amount``, ``currency`` - fetched from Wealthfolio outside, handed in as values) and
    converted. ``days`` maps each leg's booking id to its day. Either both completions validate or
    neither is returned."""
    try:
        basis = Decimal(str(amount))
    except InvalidOperation:
        raise Rejected("amount", "invalid_number") from None
    if not basis.is_finite() or basis < 0:
        raise Rejected("amount", "invalid_number")
    if basis == 0:
        raise Rejected("amount", "not_positive")
    ccy = str(currency or "").strip() or "EUR"
    done = []
    for leg, kind in ((proposal.outgoing, "swap_out"), (proposal.incoming, "swap_in")):
        if not leg.isin.strip():
            raise Rejected("isin", "missing")
        day = days.get(leg.tx_id) if isinstance(days, Mapping) else None
        if day in (None, ""):
            raise Rejected("day", "missing")
        data = {"kind": kind, "isin": leg.isin, "day": day, "currency": ccy,
                "name": leg.name[:200], "shares": leg.shares, "amount": str(basis)}
        done.append(_completion(leg.tx_id, data))  # the swap rules (shares > 0, amount > 0) via the table
    return done[0], done[1]
