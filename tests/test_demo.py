"""The isolated ETF demo (#37, spec #36): env-gated ``demo-init`` preconfigures Companion through the
existing vault/config paths and seeds Wealthfolio through its REST API, restart-safe and without ever
recreating an activity the user removed after completion. All Wealthfolio traffic goes to the fake."""

import json
import re
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brokersync import config as config_mod
from brokersync import demo, meta_keys
from brokersync.assets import valid_isin
from brokersync.fund_snapshot import FundSnapshot
from brokersync.lookthrough import Depot
from brokersync.mapping import Accounts
from brokersync.state import State
from brokersync.vault import Vault, verify_password, weak_password
from brokersync.wealthfolio import WealthfolioClient

from .fakes import PASSWORD as WF_FAKE_PASSWORD
from .fakes import FakeWealthfolio

ROOT = Path(__file__).resolve().parent.parent

SPEC_ISINS = {"IE00B6YX5C33", "IE00B3YCGJ38", "IE00BMTX1Y45", "IE00BDBRDM35",
              "IE00BJ0KDQ92", "IE000BI8OT95", "IE00BK5BQT80"}
EXPECTED_ISSUERS = {"IE00B6YX5C33": "SPDR", "IE00B3YCGJ38": "Invesco", "IE00BMTX1Y45": "iShares",
                    "IE00BDBRDM35": "iShares", "IE00BJ0KDQ92": "Xtrackers", "IE000BI8OT95": "Amundi",
                    "IE00BK5BQT80": "Vanguard"}


def make_wf(wf: FakeWealthfolio, calls: list | None = None):
    def factory(url, password):
        if calls is not None:
            calls.append((url, password))
        return WealthfolioClient(url, password or WF_FAKE_PASSWORD, transport=wf.transport())

    return factory


@pytest.fixture
def wf():
    return FakeWealthfolio(password=demo.WF_PASSWORD)


def init(tmp_path, wf, calls=None, **env):
    environ = {"COMPANION_DEMO": "1", **env}
    return demo.init_demo(tmp_path, make_wf=make_wf(wf, calls), environ=environ)


# ── the fabricated data itself ────────────────────────────────────────────────

def test_both_demo_passwords_are_long_and_not_common():
    for password in (demo.UI_PASSWORD, demo.WF_PASSWORD):
        assert len(password) >= 12
        assert not weak_password(password)
    assert demo.UI_PASSWORD != demo.WF_PASSWORD


def test_the_seven_isins_are_the_spec_ones_valid_and_mapped_to_issuers(tmp_path):
    txs = demo.transactions()
    buys = [t for t in txs if t.kind.value == "BUY"]
    assert {t.isin for t in buys} == SPEC_ISINS and len(buys) == 7
    assert all(valid_isin(isin) for isin in SPEC_ISINS)
    dividend = [t for t in txs if t.kind.value == "DIVIDEND"]
    assert len(dividend) == 1 and dividend[0].isin == "IE00B6YX5C33"  # the distributing SPDR
    assert sum(1 for t in txs if t.kind.value == "DEPOSIT") == 1

    depot = Depot(positions=[{"id": t.isin, "isin": t.isin, "name": t.name, "currency": "EUR",
                              "value": D(100)} for t in buys])
    snapshot = FundSnapshot(State(tmp_path), depot)
    for isin, issuer in EXPECTED_ISSUERS.items():
        fact = snapshot.facts(isin)
        assert fact.issuer == issuer and fact.is_fund and fact.is_etf
        # No list was fetched: the supported issuer's missing reason is shown, never invented.
        assert fact.missing_reason and isin in fact.missing_reason


def test_expected_payloads_are_25_stable_demo_activities():
    payloads = demo.expected_payloads("cash-id", "depot-id")
    assert len(payloads) == 25
    assert all("[SYNC demo:" in p["comment"] for p in payloads)
    cash_legs = [p for p in payloads if "asset" not in p]
    assert cash_legs and all(p["asset"]["symbol"] in SPEC_ISINS for p in payloads if "asset" in p)
    assert {p["activityType"] for p in payloads} >= {"DEPOSIT", "BUY", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT"}
    assert demo.expected_payloads("cash-id", "depot-id") == payloads  # stable ids and amounts


# ── fresh init ────────────────────────────────────────────────────────────────

def test_fresh_init_sets_credentials_and_seeds_seven_positions(tmp_path, wf):
    calls: list = []
    init(tmp_path, wf, calls)

    vault = Vault(tmp_path).load()
    assert verify_password(demo.UI_PASSWORD, vault.get("ui_password_hash"))
    assert "setup_code" not in vault
    assert vault.get("wealthfolio_password") == demo.WF_PASSWORD
    assert config_mod.load(tmp_path).wealthfolio_url == demo.DEMO_URL
    assert calls and calls[0] == (demo.DEMO_URL, demo.WF_PASSWORD)

    accounts = {a["name"]: a for a in wf.accounts if a["name"].startswith("Demo ")}
    assert accounts["Demo Cash"]["accountType"] == "CASH" and accounts["Demo Cash"]["currency"] == "EUR"
    assert accounts["Demo Depot"]["accountType"] == "SECURITIES"
    assert len(wf.activities) == 25
    assert all("[SYNC demo:" in a["comment"] for a in wf.activities)

    client = WealthfolioClient(demo.DEMO_URL, demo.WF_PASSWORD, transport=wf.transport())
    holdings = client.holdings(accounts["Demo Depot"]["id"])
    securities = [h for h in holdings if h["holdingType"] == "security"]
    assert {h["instrument"]["symbol"] for h in securities} == SPEC_ISINS
    assert len(securities) == 7

    marker = State(tmp_path).meta(meta_keys.DEMO())
    assert marker and json.loads(marker)["cash"] == accounts["Demo Cash"]["id"]


def test_the_demo_ui_password_logs_in_through_the_normal_login(tmp_path, wf):
    init(tmp_path, wf)
    from brokersync.web.app import create_app

    app = create_app(tmp_path, wealthfolio=lambda url, pw: WealthfolioClient(url, pw, transport=wf.transport()),
                     run_in_thread=False)
    client = TestClient(app, base_url="http://sync.local:8090")
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    page = client.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text)
    data = {"password": demo.UI_PASSWORD, **({"csrf": token.group(1)} if token else {})}
    r = client.post("/login", data=data, follow_redirects=False)
    assert r.headers["location"] == "/"
    assert client.get("/", follow_redirects=False).status_code == 200


# ── restart / interruption / user changes ─────────────────────────────────────

def test_a_second_init_creates_nothing(tmp_path, wf):
    init(tmp_path, wf)
    created, accounts = len(wf.created), len(wf.accounts)
    init(tmp_path, wf)
    assert len(wf.created) == created and len(wf.activities) == 25 and len(wf.accounts) == accounts


def test_an_interrupted_init_resumes_without_duplicates(tmp_path, wf):
    client = WealthfolioClient(demo.DEMO_URL, demo.WF_PASSWORD, transport=wf.transport())
    cash = client.create_account(demo.account_payloads()[0])
    depot = client.create_account(demo.account_payloads()[1])
    planted = demo.expected_payloads(cash.id, depot.id)[:10]
    for payload in planted:
        client.create_activity(payload)
    assert State(tmp_path).meta(meta_keys.DEMO()) is None  # interrupted: no marker yet

    init(tmp_path, wf)
    assert len(wf.activities) == 25
    assert State(tmp_path).meta(meta_keys.DEMO())


def test_a_ui_password_the_user_chose_is_preserved(tmp_path, wf):
    from brokersync.vault import hash_password

    Vault(tmp_path).update(lambda d: d.__setitem__("ui_password_hash", hash_password("My-Own-Demo-Password-9")))
    init(tmp_path, wf)
    stored = Vault(tmp_path).load()["ui_password_hash"]
    assert verify_password("My-Own-Demo-Password-9", stored)
    assert not verify_password(demo.UI_PASSWORD, stored)
    assert len(wf.activities) == 25


def test_a_missing_activity_after_completion_is_never_recreated(tmp_path, wf):
    init(tmp_path, wf)
    gone = wf.activities.pop(3)
    created = len(wf.created)
    with pytest.raises(demo.DemoError, match=r"down -v"):
        init(tmp_path, wf)
    assert len(wf.created) == created and len(wf.activities) == 24 and gone not in wf.activities


def test_a_foreign_wealthfolio_url_is_refused_before_any_write(tmp_path, wf):
    config_mod.save(tmp_path, config_mod.Config(wealthfolio_url="https://wealthfolio.example:9999"))
    calls: list = []
    environ = {"COMPANION_DEMO": "1"}
    with pytest.raises(demo.DemoError, match="not the demo address"):
        demo.init_demo(tmp_path, make_wf=make_wf(wf, calls), environ=environ)
    assert calls == [] and wf.created == [] and wf.created_accounts == []
    assert not Vault(tmp_path).load().get("ui_password_hash")


def test_without_the_demo_flag_init_refuses_and_changes_nothing(tmp_path, wf):
    calls: list = []
    with pytest.raises(demo.DemoError, match="COMPANION_DEMO"):
        demo.init_demo(tmp_path, make_wf=make_wf(wf, calls), environ={})
    assert calls == [] and wf.created == [] and not Vault(tmp_path).load().get("ui_password_hash")
    with pytest.raises(demo.DemoError, match="COMPANION_DEMO"):
        demo.init_demo(tmp_path, make_wf=make_wf(wf, calls), environ={"COMPANION_DEMO": "0"})


def test_the_cli_demo_init_exits_nonzero_without_the_flag(tmp_path, monkeypatch, capsys):
    from brokersync.cli import main

    monkeypatch.setenv("COMPANION_DATA", str(tmp_path))
    monkeypatch.delenv("COMPANION_DEMO", raising=False)
    assert main(["demo-init"]) == 1
    assert "COMPANION_DEMO" in capsys.readouterr().err


def test_init_waits_for_wealthfolio_to_accept_connections(tmp_path, wf):
    import httpx

    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise httpx.ConnectError("connection refused", request=request)
        return wf.handle(request)

    def factory(url, password):
        return WealthfolioClient(url, password, transport=httpx.MockTransport(flaky))

    demo.init_demo(tmp_path, make_wf=factory, environ={"COMPANION_DEMO": "1"}, ready_delay=0)
    assert len(wf.activities) == 25


def test_create_account_posts_and_reads_back(wf):
    client = WealthfolioClient(demo.DEMO_URL, demo.WF_PASSWORD, transport=wf.transport())
    account = client.create_account({"name": "Probe", "accountType": "CASH", "currency": "EUR",
                                     "isDefault": False, "isActive": True, "trackingMode": "TRANSACTIONS"})
    assert account.name == "Probe" and account.id
    assert account in client.list_accounts()
    with pytest.raises(Exception, match="Probe2|rejected|HTTP 400"):
        client.create_account({"name": "Probe2"})  # the server requires type/currency/default/active


# ── compose and scripts ───────────────────────────────────────────────────────

def test_the_demo_compose_is_localhost_only_and_pinned():
    text = (ROOT / "deploy" / "demo" / "docker-compose.yml").read_text()
    assert "name: wealthfolio-companion-demo" in text
    for host_port in ("18443:8443", "18090:8090", "18088:8088"):
        assert f"127.0.0.1:{host_port}" in text
    assert not re.search(r'"(?:18443|18090|18088|8443|8090|8088):', text)
    assert "latest" not in text
    assert text.count("${COMPANION_IMAGE:?") == 2  # companion and demo-init, never a default
    assert re.search(r"wealthfolio/wealthfolio:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", text)
    assert text.count('COMPANION_DEMO: "1"') == 2
    assert (ROOT / "scripts" / "demo_setup.sh").exists()
    assert (ROOT / "scripts" / "demo_smoke.sh").exists()
    assert demo.WF_PASSWORD in (ROOT / "scripts" / "demo_setup.sh").read_text()


def test_no_live_network_is_used():
    # Every client in this file is built on the fake transport; the default factory is never
    # exercised with a real address here. Guard the seam instead: demo builds its client only
    # through make_wf/connect with the demo URL, it never opens httpx itself.
    import inspect

    source = Path(inspect.getfile(demo)).read_text()
    assert "httpx" not in source
    assert Accounts  # the booking model the seeder feeds (kept import-light on purpose)
