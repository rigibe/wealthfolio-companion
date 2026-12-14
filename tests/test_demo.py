"""The isolated ETF demo (#37, spec #36): env-gated ``demo-init`` preconfigures Companion through the
existing vault/config paths and seeds Wealthfolio through its REST API, restart-safe and without ever
recreating an activity the user removed after completion. All Wealthfolio traffic goes to the fake."""

import json
import re
import shutil
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brokersync import config as config_mod
from brokersync import demo, meta_keys
from brokersync.acquisition import Pass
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


# ── look-through at the demo seam (P1): seeded fund -> issuer -> acquisition label ───────────────

def _seeded_fund(predicate, tmp_path):
    """The demo fund its seeded name selects, with the issuer Companion's snapshot reads off that
    name - the same detection the X-Ray page runs on the seeded position."""
    fund = next(f for f in demo.FUNDS if predicate(f.name))
    depot = Depot(positions=[{"id": fund.isin, "isin": fund.isin, "name": fund.name,
                              "currency": "EUR", "value": D(100)}])
    issuer = FundSnapshot(State(tmp_path), depot).facts(fund.isin).issuer
    return fund, issuer


def _ishares_pass(rows, isin):
    """Fabricated iShares transport (the test_acquisition.py pattern): the library's holdings
    component from (name, ticker, isin, weight) rows, plus its screener index answer."""
    import httpx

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


def test_the_seeded_ishares_swap_fund_is_labelled_swap(tmp_path):
    # IE00BMTX1Y45 is seeded by name as the iShares swap ETF; a fabricated iShares list dominated
    # by the swap index line must come back marked "swap" for exactly that ISIN.
    fund, issuer = _seeded_fund(lambda name: "Swap" in name, tmp_path)
    assert fund.isin == "IE00BMTX1Y45" and issuer == "iShares"
    rows = [("S&P 500 TOTAL RETURN INDEX 500", "SPTR", None, 99.94418),
            ("APPLE", "AAPL", "US0378331005", 4.378), ("APPLE", "AAPL", "US0378331005", -4.378),
            ("MICROSOFT", "MSFT", "US5949181045", 2.0), ("MICROSOFT", "MSFT", "US5949181045", -2.0),
            ("CASH USD", "USD", None, 0.05582)]
    passed = _ishares_pass(rows, fund.isin)
    try:
        result = passed.fetch(fund.isin, by=issuer)
    finally:
        passed.close()
    assert result.source == "iShares" and result.note == "swap"
    assert result.constituents[0].key == "SPTR:"


def _invesco_pass(pages):
    """Fabricated Invesco transport (test_acquisition.py pattern): {kind: (status, rows)} by the
    last path segment (index/fund); records which kinds were asked."""
    import httpx

    asked = []

    def answer(request):
        kind = request.url.path.rsplit("/", 1)[-1]
        asked.append(kind)
        status, rows = pages.get(kind, (404, None))
        return httpx.Response(status, json={"holdings": rows or []})

    return Pass(transport=httpx.MockTransport(answer)), asked


def test_the_seeded_invesco_fund_prefers_its_index_list_and_marks_the_fallback(tmp_path):
    # IE00B3YCGJ38 is seeded by name as the Invesco fund: its index list is the exposure (no note,
    # fund list never asked); only when the index list is missing does the marked fund-list
    # fallback ("fund_holdings") answer.
    fund, issuer = _seeded_fund(lambda name: name.startswith("Invesco"), tmp_path)
    assert fund.isin == "IE00B3YCGJ38" and issuer == "Invesco"
    index_rows = [{"name": n, "isin": "", "weight": w}
                  for n, w in (("Alpha", 40), ("Beta", 20), ("Gamma", 15), ("Delta", 10),
                               ("Epsilon", 5), ("Zeta", 5))]
    fund_rows = [{"name": n, "isin": "", "weight": w}
                 for n, w in (("Basket A", 50), ("Basket B", 20), ("Basket C", 15), ("Basket D", 10),
                              ("Basket E", 5))]

    passed, asked = _invesco_pass({"index": (200, index_rows), "fund": (200, fund_rows)})
    try:
        preferred = passed.fetch(fund.isin, by=issuer)
    finally:
        passed.close()
    assert asked == ["index"] and preferred.source == "Invesco" and preferred.note == ""
    assert preferred.constituents[0].name == "Alpha"

    passed, asked = _invesco_pass({"index": (404, None), "fund": (200, fund_rows)})
    try:
        fallback = passed.fetch(fund.isin, by=issuer)
    finally:
        passed.close()
    assert asked == ["index", "fund"] and fallback.note == "fund_holdings"
    assert fallback.constituents[0].name == "Basket A"


def test_expected_payloads_are_25_stable_demo_activities():
    payloads = demo.expected_payloads(Accounts(cash="cash-id", portfolio="depot-id"))
    assert len(payloads) == 25
    assert all("[SYNC demo:" in p["comment"] for p in payloads)
    cash_legs = [p for p in payloads if "asset" not in p]
    assert cash_legs and all(p["asset"]["symbol"] in SPEC_ISINS for p in payloads if "asset" in p)
    assert {p["activityType"] for p in payloads} >= {"DEPOSIT", "BUY", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT"}
    assert demo.expected_payloads(Accounts(cash="cash-id", portfolio="depot-id")) == payloads  # stable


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


def _logged_in_client(tmp_path, wf):
    """The Companion UI as the running demo exposes it: TestClient on the fake Wealthfolio transport,
    logged in through the normal /login with the demo UI password."""
    from brokersync.web.app import create_app

    app = create_app(tmp_path, wealthfolio=lambda url, pw: WealthfolioClient(url, pw, transport=wf.transport()),
                     run_in_thread=False)
    client = TestClient(app, base_url="http://sync.local:8090")
    page = client.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text)
    data = {"password": demo.UI_PASSWORD, **({"csrf": token.group(1)} if token else {})}
    r = client.post("/login", data=data, follow_redirects=False)
    assert r.headers["location"] == "/"
    return client


def test_the_demo_ui_password_logs_in_through_the_normal_login(tmp_path, wf):
    init(tmp_path, wf)
    client = _logged_in_client(tmp_path, wf)
    assert client.get("/", follow_redirects=False).status_code == 200


def test_the_broker_page_lists_the_demo_accounts_read_from_wealthfolio(tmp_path, wf):
    # P2's seam, at unit level (demo_smoke.sh asserts the same page against the running stack):
    # /brokers/<key> renders Wealthfolio's accounts via Companion's configured URL and stored
    # password (wf_accounts). With the demo accounts seeded the options name them; a Wealthfolio
    # password changed inside Wealthfolio (vault stale) leaves the list empty - the page proves
    # reachability through the configured credentials, it does not fake it.
    init(tmp_path, wf)
    page = _logged_in_client(tmp_path, wf).get("/brokers/dkb")
    assert page.status_code == 200
    assert "Demo Cash" in page.text and "Demo Depot" in page.text

    wf.password = "Changed-Inside-Wealthfolio-7"  # Companion's stored password no longer matches
    stale = _logged_in_client(tmp_path, wf).get("/brokers/dkb")
    assert "Demo Depot" not in stale.text


# ── restart / interruption / user changes ─────────────────────────────────────

def test_a_second_init_creates_nothing(tmp_path, wf):
    init(tmp_path, wf)
    created, accounts = len(wf.created), len(wf.accounts)
    init(tmp_path, wf)
    assert len(wf.created) == created and len(wf.activities) == 25 and len(wf.accounts) == accounts


def test_seeding_sets_the_base_currency_once_and_a_completed_demo_keeps_the_users_choice(tmp_path, wf):
    # A fresh Wealthfolio has baseCurrency "" and refuses every portfolio recalculation without one
    # ("base currency is empty"), leaving GET /holdings at 503 HOLDINGS_PENDING for ever - so first
    # seeding sets EUR (the demo currency), and only then. A completed demo is never touched again:
    # a base currency the user chose there afterwards stays theirs.
    wf.settings["baseCurrency"] = ""
    init(tmp_path, wf)
    assert wf.settings["baseCurrency"] == "EUR"
    assert wf.settings_updates == [{"baseCurrency": "EUR"}]

    init(tmp_path, wf)  # marker present: verifies only, updates nothing
    assert wf.settings_updates == [{"baseCurrency": "EUR"}]

    wf.settings["baseCurrency"] = "USD"
    init(tmp_path, wf)
    assert wf.settings["baseCurrency"] == "USD" and wf.settings_updates == [{"baseCurrency": "EUR"}]


def test_seeding_with_the_base_currency_already_eur_updates_nothing(tmp_path, wf):
    wf.settings["baseCurrency"] = "EUR"
    init(tmp_path, wf)
    assert len(wf.activities) == 25
    assert wf.settings_updates == []


def test_an_interrupted_init_resumes_without_duplicates(tmp_path, wf):
    client = WealthfolioClient(demo.DEMO_URL, demo.WF_PASSWORD, transport=wf.transport())
    cash = client.create_account(demo.account_payloads()[0])
    depot = client.create_account(demo.account_payloads()[1])
    planted = demo.expected_payloads(Accounts(cash=cash.id, portfolio=depot.id))[:10]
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


def test_a_planted_leg_with_wrong_amount_blocks_the_completion_marker(tmp_path, wf):
    # P3: same [SYNC demo:] reference, account, type and comment as the expected leg, but a wrong
    # amount. Counts and (account, type, comment) keys still match - only the content differs - so
    # verification must fail and no completion marker may be written.
    client = WealthfolioClient(demo.DEMO_URL, demo.WF_PASSWORD, transport=wf.transport())
    cash = client.create_account(demo.account_payloads()[0])
    depot = client.create_account(demo.account_payloads()[1])
    planted = demo.expected_payloads(Accounts(cash=cash.id, portfolio=depot.id))[:10]
    for payload in planted:
        client.create_activity(payload)
    wrong_leg = dict(demo.expected_payloads(Accounts(cash=cash.id, portfolio=depot.id))[10], amount="999.99")
    client.create_activity(wrong_leg)

    with pytest.raises(demo.DemoError):
        init(tmp_path, wf)
    assert State(tmp_path).meta(meta_keys.DEMO()) is None  # no marker on a content mismatch


def test_an_amount_altered_after_completion_fails_the_next_init(tmp_path, wf):
    init(tmp_path, wf)
    assert State(tmp_path).meta(meta_keys.DEMO())
    tampered = next(a for a in wf.activities if a["activityType"] == "BUY")
    tampered["amount"] = "1.00"  # same ref/account/type/comment, wrong content

    with pytest.raises(demo.DemoError, match="altered|missing or altered"):
        init(tmp_path, wf)


def test_a_wealthfolio_password_changed_in_wealthfolio_is_named_with_the_remedy(tmp_path, wf):
    # P4: the user changed the Wealthfolio password inside Wealthfolio; the vault still holds the
    # demo one. demo-init must say so and name the fix instead of a bare auth failure.
    init(tmp_path, wf)
    created = len(wf.created)
    wf.password = "Changed-Inside-Wealthfolio-7"

    with pytest.raises(demo.DemoError, match=r"changed inside Wealthfolio") as exc:
        init(tmp_path, wf)
    message = str(exc.value)
    assert "Companion settings" in message and "reset" in message
    assert len(wf.created) == created  # nothing booked against the stale password


def test_a_saved_production_default_url_is_refused_before_any_write(tmp_path, wf):
    # P5(i): http://localhost:8080 is the production default, not "unset" - a data folder whose
    # saved config carries it is a foreign (production-shaped) config and must be refused.
    config_mod.save(tmp_path, config_mod.Config())  # wealthfolio_url == http://localhost:8080
    calls: list = []
    with pytest.raises(demo.DemoError, match="not the demo address"):
        demo.init_demo(tmp_path, make_wf=make_wf(wf, calls), environ={"COMPANION_DEMO": "1"})
    assert calls == [] and wf.created == [] and wf.created_accounts == []


def test_the_demo_url_with_a_trailing_slash_is_accepted(tmp_path, wf):
    config_mod.save(tmp_path, config_mod.Config(wealthfolio_url=demo.DEMO_URL + "/"))
    init(tmp_path, wf)
    assert len(wf.activities) == 25
    assert config_mod.load(tmp_path).wealthfolio_url == demo.DEMO_URL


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
    # P5(iii): only demo-init reads COMPANION_DEMO (grep: demo.py/cli help) - the long-running
    # companion service does not carry the flag.
    assert text.count('COMPANION_DEMO: "1"') == 1
    assert (ROOT / "scripts" / "demo_setup.sh").exists()
    assert (ROOT / "scripts" / "demo_smoke.sh").exists()
    assert demo.WF_PASSWORD in (ROOT / "scripts" / "demo_setup.sh").read_text()
    assert "chmod 644" not in (ROOT / "scripts" / "demo_setup.sh").read_text()  # S1: never loosen a key


def _run_demo_setup(demo_dir, extra_env):
    import os
    import subprocess

    env = {**os.environ, **extra_env}
    return subprocess.run(["bash", str(ROOT / "scripts" / "demo_setup.sh"), str(demo_dir)],
                          capture_output=True, text=True, env=env, timeout=60, check=False)


_NEEDS_SHELL = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("openssl") is None,
    reason="demo_setup.sh needs bash and openssl")


@_NEEDS_SHELL
def test_demo_setup_refuses_a_mutable_companion_image(tmp_path):
    # P5(ii): a COMPANION_IMAGE from the environment must be digest-pinned (@sha256:); a mutable
    # tag is refused before anything is written to .env.
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    key = demo_dir / "companion.key"
    key.write_text("preexisting-key-material-0123456789ab\n")
    key.chmod(0o600)

    result = _run_demo_setup(demo_dir, {"COMPANION_IMAGE": "companion:ci"})
    assert result.returncode != 0
    assert "@sha256:" in result.stderr
    assert "COMPANION_IMAGE=" not in (demo_dir / ".env").read_text()


@_NEEDS_SHELL
def test_demo_setup_tightens_a_preexisting_key_to_600(tmp_path):
    # S1: a kept companion.key is tightened to 600 (never loosened, never replaced).
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    key = demo_dir / "companion.key"
    content = "preexisting-key-material-0123456789ab\n"
    key.write_text(content)
    key.chmod(0o644)

    _run_demo_setup(demo_dir, {"COMPANION_IMAGE": "companion:ci"})  # dies later, at the image check
    assert key.read_text() == content
    assert key.stat().st_mode & 0o777 == 0o600


@_NEEDS_SHELL
def test_demo_setup_creates_the_key_at_600_from_the_start(tmp_path):
    # S1: a fresh companion.key is created 600 (umask subshell) and a failed chown must not
    # loosen it - the run then fails loudly with the key still at 600.
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()

    _run_demo_setup(demo_dir, {"COMPANION_IMAGE": "companion:ci"})
    key = demo_dir / "companion.key"
    assert key.exists()
    assert key.stat().st_mode & 0o777 == 0o600


def test_no_live_network_is_used():
    # Every client in this file is built on the fake transport; the default factory is never
    # exercised with a real address here. Guard the seam instead: demo builds its client only
    # through make_wf/connect with the demo URL, it never opens httpx itself.
    import inspect

    source = Path(inspect.getfile(demo)).read_text()
    assert "httpx" not in source
    assert Accounts  # the booking model the seeder feeds (kept import-light on purpose)
