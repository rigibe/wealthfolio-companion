"""The isolated ETF demo (#37, spec #36): ``wealthfolio-companion demo-init``.

Env-gated (``COMPANION_DEMO=1``, set only by ``deploy/demo/docker-compose.yml``'s demo-init service):
preconfigures Companion with the documented public demo passwords through the existing locked
vault/config paths - a UI password hash already present is never overwritten - and seeds a fabricated
portfolio of seven ETFs into Wealthfolio through its REST API, booked by ``mapping.to_activities``
under the broker key ``demo`` (stable ``[SYNC demo:<id>]`` references, Wealthfolio's own duplicate
fingerprint plus a search before every create).

Restart-safe: seeding finishes what an interrupted init left behind and writes the completion marker
(``meta_keys.DEMO``) only after every expected activity is verified present. With the marker present
a missing activity is never recreated - deleting one may be the user's decision; init then exits
non-zero and names the demo-only reset. Nothing here configures a broker, and production first-password
setup is untouched: without the flag this module refuses to run at all.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import config as config_mod
from . import crypto, mapping, meta_keys, security
from .mapping import Accounts
from .model import Kind, Transaction
from .state import State, now
from .vault import Vault, hash_password
from .wealthfolio import DuplicateActivity, WealthfolioClient, WealthfolioError, connect

BROKER = "demo"
ENV_FLAG = "COMPANION_DEMO"
DEMO_URL = "http://wealthfolio:8088"
# Public demo-only passwords, documented in docs/DEMO.md. Both pass vault.password_problem's rules
# (>= 12 chars, not weak_password - asserted in tests/test_demo.py); they protect fabricated data
# on loopback only and are never defaults anywhere outside the demo Compose file.
UI_PASSWORD = "Companion-Demo-18443!"  # noqa: S105 - public demo-only password, documented in docs/DEMO.md
WF_PASSWORD = "Wealthfolio-Demo-18088!"  # noqa: S105 - public demo-only password; keep scripts/demo_setup.sh in step

RESET_HINT = ("nothing was recreated. To start the demo over, reset only the demo "
              "(docker compose -p wealthfolio-companion-demo down -v), never production data")


class DemoError(Exception):
    """demo-init cannot run or cannot finish safely; its message is shown to the operator."""


@dataclass(frozen=True)
class Fund:
    isin: str
    name: str
    shares: Decimal
    unit_price: Decimal
    day: date


FUNDS = (
    Fund("IE00B6YX5C33", "SPDR S&P 500 UCITS ETF (Dist)", Decimal("12"), Decimal("512.40"), date(2024, 1, 3)),
    Fund("IE00B3YCGJ38", "Invesco S&P 500 UCITS ETF Acc", Decimal("10"), Decimal("498.75"), date(2024, 1, 10)),
    Fund("IE00BMTX1Y45", "iShares S&P 500 Swap UCITS ETF", Decimal("8"), Decimal("612.30"), date(2024, 1, 17)),
    Fund("IE00BDBRDM35", "iShares Core Global Aggregate Bond EUR Hedged UCITS ETF",
         Decimal("20"), Decimal("96.40"), date(2024, 1, 24)),
    Fund("IE00BJ0KDQ92", "Xtrackers MSCI World UCITS ETF 1C", Decimal("15"), Decimal("58.20"), date(2024, 1, 31)),
    Fund("IE000BI8OT95", "Amundi Core MSCI World UCITS ETF", Decimal("12"), Decimal("32.85"), date(2024, 2, 7)),
    Fund("IE00BK5BQT80", "Vanguard FTSE All-World UCITS ETF Acc", Decimal("9"), Decimal("118.60"),
         date(2024, 2, 14)),
)

_ACCOUNT_SPECS = (("Demo Cash", "CASH"), ("Demo Depot", "SECURITIES"))
_REF = re.compile(r"\[SYNC demo:([^\]]+)\]")


def account_payloads() -> list[dict]:
    """Wealthfolio ``NewAccount`` payloads: ``POST /accounts`` on 3.13.1 requires name, accountType,
    currency, isDefault and isActive (``trackingMode`` defaults to NOT_SET; TRANSACTIONS books from
    activities, which is how the demo depot is filled)."""
    return [{"name": name, "accountType": account_type, "currency": "EUR", "isDefault": False,
             "isActive": True, "trackingMode": "TRANSACTIONS"} for name, account_type in _ACCOUNT_SPECS]


def _at(day: date, hour: int = 10, minute: int = 15) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def transactions() -> list[Transaction]:
    """The fabricated history: one deposit covering every buy, the seven buys, one SPDR dividend."""
    fee = Decimal("1.00")
    buys = []
    for fund in FUNDS:
        gross = fund.shares * fund.unit_price
        buys.append(Transaction(
            id=f"buy-{fund.isin}-{fund.day.isoformat()}", kind=Kind.BUY, datetime=_at(fund.day),
            currency="EUR", net=gross + fee, isin=fund.isin, name=fund.name, shares=fund.shares,
            gross=gross, fee=fee, label="Buy"))
    deposit = Transaction(
        id="demo-deposit-2024-01-02", kind=Kind.DEPOSIT, datetime=_at(date(2024, 1, 2), 9),
        currency="EUR", net=sum((b.net for b in buys), Decimal("5000")), label="Deposit",
        text="Demo starting balance")
    spdr = FUNDS[0]
    dividend = Transaction(
        id=f"div-{spdr.isin}-2024-04-15", kind=Kind.DIVIDEND, datetime=_at(date(2024, 4, 15), 11),
        currency="EUR", net=Decimal("16.65"), isin=spdr.isin, name=spdr.name, shares=spdr.shares,
        gross=Decimal("22.20"), tax=Decimal("5.55"), label="Dividend")
    return [deposit, *buys, dividend]


def expected_payloads(cash_id: str, portfolio_id: str) -> list[dict]:
    """Every activity the demo books, in booking order (25: 1 deposit, 7 buys x 3 legs, 1 dividend x 3)."""
    accounts = Accounts(cash=cash_id, portfolio=portfolio_id)
    payloads: list[dict] = []
    for tx in transactions():
        payloads.extend(mapping.to_activities(tx, BROKER, accounts))
    return payloads


def _ref_of(comment: str | None) -> str | None:
    match = _REF.search(comment or "")
    return match.group(1) if match else None


def _expected_counts(payloads: list[dict]) -> Counter:
    counts: Counter = Counter()
    for payload in payloads:
        ref = _ref_of(payload.get("comment"))
        if ref:
            counts[ref] += 1
    return counts


def _found_counts(activities: list[dict]) -> Counter:
    counts: Counter = Counter()
    for activity in activities:
        ref = _ref_of(activity.get("comment"))
        if ref:
            counts[ref] += 1
    return counts


def _search(wf, cash_id: str, portfolio_id: str) -> list[dict]:
    days = [tx.datetime.date() for tx in transactions()]
    return wf.search_activities([cash_id, portfolio_id], min(days) - timedelta(days=1),
                                max(days) + timedelta(days=1))


def _key(payload: dict) -> tuple:
    return (payload.get("accountId"), payload.get("activityType"), payload.get("comment"))


def _present_keys(activities: list[dict]) -> set[tuple]:
    return {(a.get("accountId"), a.get("activityType"), a.get("comment")) for a in activities}


def _verify(payloads: list[dict], activities: list[dict]) -> list[str]:
    """Transaction ids whose demo activities are not exactly the expected legs."""
    expected, found = _expected_counts(payloads), _found_counts(activities)
    present = _present_keys(activities)
    wrong = [tx_id for tx_id, n in expected.items() if found.get(tx_id, 0) != n]
    wrong += [tx_id for tx_id in found if tx_id not in expected]
    wrong += [ref for p in payloads if _key(p) not in present and (ref := _ref_of(p.get("comment")))]
    return sorted(set(wrong))


def _ensure_credentials(directory: Path, url: str) -> str:
    """UI hash and Wealthfolio password only if absent (a user's own choice wins), the demo address
    only if unset-or-default. Returns the Wealthfolio password to connect with."""
    vault = Vault(directory)

    def change(d: dict) -> None:
        if not d.get("ui_password_hash"):
            d["ui_password_hash"] = hash_password(UI_PASSWORD)
            d.pop("setup_code", None)
        if not d.get("wealthfolio_password"):
            d["wealthfolio_password"] = WF_PASSWORD

    vault.update(change)
    if url != DEMO_URL:
        def set_url(cfg: config_mod.Config) -> None:
            cfg.wealthfolio_url, cfg.wealthfolio_fingerprint = DEMO_URL, ""

        config_mod.update(directory, set_url)
    return vault.load().get("wealthfolio_password") or WF_PASSWORD


def _resolve_accounts(wf, payloads: list[dict]) -> tuple[str, str]:
    """The demo cash/portfolio ids: an existing account of the exact demo name/type/currency wins,
    a missing one is created; a demo-named account of another shape is refused, never duplicated."""
    accounts = wf.list_accounts()
    ids = []
    for spec in payloads:
        named = [a for a in accounts if a.name == spec["name"]]
        if len(named) > 1:
            raise DemoError(f"several Wealthfolio accounts are named {spec['name']!r}; "
                            "demo-init will not guess which is the demo account")
        if named and (named[0].account_type != spec["accountType"] or named[0].currency != spec["currency"]):
            raise DemoError(f"an account named {spec['name']!r} exists but is not a EUR "
                            f"{spec['accountType']} account; demo-init creates nothing")
        ids.append(named[0].id if named else wf.create_account(spec).id)
    return ids[0], ids[1]


def _seed(wf, payloads: list[dict], cash_id: str, portfolio_id: str) -> None:
    present = _present_keys(_search(wf, cash_id, portfolio_id))
    for payload in payloads:
        if _key(payload) in present:
            continue
        result = wf.create_activity(payload)
        if isinstance(result, DuplicateActivity):
            present.add(_key(payload))
            continue
        present.add(_key(payload))


def _verify_marked(wf, marker: dict) -> None:
    cash_id, portfolio_id = str(marker.get("cash") or ""), str(marker.get("portfolio") or "")
    known = {a.id for a in wf.list_accounts()}
    missing_accounts = [i for i in (cash_id, portfolio_id) if i not in known]
    if missing_accounts:
        raise DemoError("a demo account from the completed demo no longer exists in Wealthfolio; "
                        f"{RESET_HINT}")
    wrong = _verify(expected_payloads(cash_id, portfolio_id), _search(wf, cash_id, portfolio_id))
    if wrong:
        raise DemoError("demo activities are missing or altered since the demo was completed "
                        f"({', '.join(wrong)}); {RESET_HINT}")


def _wait_ready(wf, attempts: int = 60, delay: float = 2.0) -> None:
    """Wealthfolio may still be starting when demo-init runs: wait for it to accept connections
    (only unreachable errors retry - a rejected password or a refused request fails at once)."""
    for attempt in range(attempts):
        try:
            wf.list_accounts()
            return
        except WealthfolioError as e:
            if "not reachable" not in str(e) or attempt == attempts - 1:
                raise
            time.sleep(delay)


def _default_make(url: str, password: str | None):
    return WealthfolioClient(url, password)


def init_demo(directory: Path | str, *, make_wf: Callable | None = None,
              environ: Mapping[str, str] | None = None, ready_attempts: int = 60,
              ready_delay: float = 2.0) -> None:
    """Run demo-init on ``directory``; raises DemoError (the CLI turns it into exit 1, nothing half-done
    is mistaken for a working demo). ``make_wf(url, password)`` builds the Wealthfolio client."""
    env = os.environ if environ is None else environ
    if env.get(ENV_FLAG) != "1":
        raise DemoError(f"demo-init refuses to run without {ENV_FLAG}=1: it exists only in the demo "
                        "Compose file (deploy/demo), never in a production installation")
    d = Path(directory)
    try:
        security.migrate(d)
        cfg = config_mod.load(d)
        url = (cfg.wealthfolio_url or "").rstrip("/")
        if url not in ("", DEMO_URL, config_mod.Config().wealthfolio_url):
            raise DemoError(f"the configured Wealthfolio address {url!r} is not the demo address "
                            f"({DEMO_URL}); demo-init refuses before writing anything to Wealthfolio - "
                            f"{RESET_HINT}")
        state = State(d)
        try:
            marker_raw = state.meta(meta_keys.DEMO())
            password = _ensure_credentials(d, url)
            wf = connect(make_wf or _default_make, DEMO_URL, password)
            with closing(wf):
                _wait_ready(wf, ready_attempts, ready_delay)
                if marker_raw:
                    _verify_marked(wf, json.loads(marker_raw))
                    return
                cash_id, portfolio_id = _resolve_accounts(wf, account_payloads())
                payloads = expected_payloads(cash_id, portfolio_id)
                _seed(wf, payloads, cash_id, portfolio_id)
                wrong = _verify(payloads, _search(wf, cash_id, portfolio_id))
                if wrong:
                    raise DemoError("the demo portfolio could not be verified after seeding "
                                    f"({', '.join(wrong)}); no completion marker was written - "
                                    "rerunning demo-init resumes the seeding")
                state.set_meta(meta_keys.DEMO(), json.dumps(
                    {"cash": cash_id, "portfolio": portfolio_id, "activities": len(payloads),
                     "at": now()}))
        finally:
            state.close()
    except DemoError:
        raise
    except crypto.Locked as e:
        raise DemoError(f"the demo data is locked ({e}); demo-init needs it unlocked - "
                        "the demo has no master passphrase, start it fresh") from e
    except (WealthfolioError, ValueError) as e:
        raise DemoError(f"demo-init failed: {e}") from e
