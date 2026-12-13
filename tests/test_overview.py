"""The overview (#31, spec #28): the start page summarises what needs attention and links to the
pages that own the action - no switches, fetches or logins of its own - and *Services* is the
central control for everything that writes or publishes into Wealthfolio."""

import json
import re

from brokersync import config as config_mod
from brokersync import meta_keys, updates
from brokersync.state import State
from brokersync.vault import Vault

from .fakes import FakeWealthfolio
from .helpers import first_password
from .test_safe_mode import make as make_with_broker
from .test_sync import setup as sync_setup
from .test_web import csrf, make


def test_first_setup_on_the_overview_is_tailored_and_marks_the_optional_parts(tmp_path):
    client, _, _ = make(tmp_path)
    first_password(client)
    page = client.get("/").text
    assert "<h1>Übersicht</h1>" in page
    # The missing prerequisites, each linking to the page that fixes it.
    assert "Einrichtung: 0 von 3 erledigt" in page
    assert 'href="/setup/wealthfolio">Wealthfolio verbinden</a>' in page
    assert 'href="/brokers">Ersten Broker einrichten</a>' in page
    assert 'href="/notifications">Benachrichtigungen einrichten (für TAN-Anfragen und Fehler)</a>' in page
    # The optional steps are named optional, on services too - nothing obliges enabling everything. The
    # certificate step is never done by construction, so the overview never presents it as outstanding
    # (it stays on the broker page's checklist, with its hide control); the card links there instead.
    assert '<span class="status off">optional</span>' in page
    assert "Optional: Master-Passphrase setzen" in page
    assert "Optional: dem Zertifikat der Oberfläche vertrauen" not in page
    assert 'href="/broker">Einrichtung auf der Seite Broker ansehen</a>' in page
    assert client.get("/").text.count("optional") >= 3
    # Cold depot: positions are being read - never a fabricated "0 without a list".
    assert "Die Positionen werden gerade gelesen." in page
    assert "ohne Positionsliste" not in page and "0 Fonds" not in page
    # No controls of its own: switches and service/run forms stay on their owner pages.
    assert 'role="switch"' not in page
    assert 'action="/services/' not in page and 'action="/run"' not in page

    # Once Wealthfolio is connected, the guidance narrows to what is still missing per service:
    # Logos (optional) still needs its key, linked to the token field of its own page.
    Vault(tmp_path).update(lambda d: d.__setitem__("wealthfolio_checked", True))
    page = client.get("/").text
    assert 'href="/setup/wealthfolio">Wealthfolio verbinden</a>' not in page
    assert 'href="/services/logos#token">Erst unten einen logo.dev-Schlüssel eintragen.</a>' in page
    assert "optional" in page.split("Logos")[1].split("</tr>")[0]


def test_the_overview_shows_no_setup_card_once_every_completable_step_is_done(tmp_path, monkeypatch):
    # #28 review: with Wealthfolio connected, a broker set up, notifications named and a passphrase set,
    # only the never-done optional certificate step could remain - the overview must not list it forever
    # beside a "3 von 3 erledigt" counter (or beside "no action needed"). The broker page keeps the full
    # checklist, hide control included, unchanged.
    from types import SimpleNamespace

    from brokersync.web.routes import overview as overview_route

    client, _, _ = make_with_broker(tmp_path, safe=False)
    # Only _checklist's view of the passphrase: the real one would lock the UI (no cached key in tests).
    monkeypatch.setattr(overview_route, "crypto", SimpleNamespace(passphrase_enabled=lambda _dir: True))
    config_mod.update(tmp_path, lambda c: (setattr(c, "ntfy_topic", "topic"),
                                           setattr(c, "services", {"sync": True})))
    page = client.get("/").text
    assert "Einrichtung:" not in page and "von 3 erledigt" not in page
    assert "Optional: dem Zertifikat der Oberfläche vertrauen" not in page
    assert "Gerade kein Handlungsbedarf" in page
    assert 'href="/broker"' in page  # onward to the page that owns the broker/checklist details
    dashboard = client.get("/broker").text
    assert "Optional: dem Zertifikat der Oberfläche vertrauen" in dashboard
    assert "Einrichtung: 3 von 3 erledigt" in dashboard and 'action="/checklist/hide"' in dashboard


def test_a_failing_broker_is_prioritised_with_links_to_where_it_is_fixed(tmp_path):
    client, _, _ = make_with_broker(tmp_path, safe=False)
    state = State(tmp_path)
    state.finish_run(state.start_run("fake"), "needs_auth")
    page = client.get("/").text
    # A red broker first, its reason linking to the existing login flow - the overview starts nothing.
    assert "Braucht deine Aufmerksamkeit" in page
    assert '<a href="/brokers/fake/login?run=1">Anmeldung nötig</a>' in page
    assert page.index("Anmeldung nötig") < page.index(">Broker</h2>")  # above the compact broker table
    assert client.app.inner.state.ctx.pending == {}

    # An unknown booking turns the light yellow and links to *Unbekannt*.
    state.finish_run(state.start_run("fake"), "ok", created=1)
    state.add_unknown("fake", "x1", "ODD", "2026-01-02", {"eventType": "ODD"})
    page = client.get("/").text
    assert '<a href="/unknown">1 unbekannte Buchung</a>' in page

    # A clean run joins the compact normal state, with the light explained beside the broker.
    state.resolve_unknown("fake", "x1")
    page = client.get("/").text
    assert 'href="/unknown">1 unbekannte Buchung</a>' not in page
    assert "Testbroker" in page and "alles in Ordnung" in page


def test_notices_link_to_their_owner_pages(tmp_path):
    client, _, _ = make(tmp_path)
    first_password(client)
    State(tmp_path).set_meta(meta_keys.UPDATE(), json.dumps(
        {"version": "99.0.0", "product": updates.PRODUCT,
         "checked": "2026-01-02T00:00:00+00:00"}))
    State(tmp_path).set_meta(meta_keys.RETIRED_NOTICE("dummy"), json.dumps(
        {"label": "Dummy (Test)", "activities": 2, "search": "[SYNC dummy:"}))
    config_mod.update(tmp_path, lambda c: setattr(c, "services", {"sync": False}))
    page = client.get("/").text
    assert "Update verfügbar: Version 99.0.0" in page and 'href="/updates"' in page
    assert "Dummy (Test)" in page and 'href="/broker"' in page
    assert "Broker-Sync ist ausgeschaltet: kein Broker wird abgerufen." in page
    assert '<a href="/services">Auf der Seite Dienste einschalten</a>' in page


def test_the_services_page_is_the_central_control_and_the_only_switch_page(tmp_path):
    client, _, _ = make(tmp_path)
    first_password(client)
    config_mod.update(tmp_path, lambda c: setattr(c, "services", {}))
    page = client.get("/services").text
    assert "<h1>Dienste</h1>" in page
    assert "Zentrale Steuerung für alles, was in dein Wealthfolio schreibt oder veröffentlicht." in page
    assert page.count('role="switch"') == 6  # every service, as before
    for key in ("sync", "taxonomies", "isin", "logos", "spending", "xray"):
        assert f'href="/services/{key}"' in page or f'action="/services/{key}"' in page, key
    assert 'action="/services/sync"' in client.get("/services/sync").text  # its page still exists

    token = csrf(client, "/services")
    Vault(tmp_path).update(lambda d: d.__setitem__("wealthfolio_checked", True))
    r = client.post("/services/isin", data={"csrf": token}, follow_redirects=False)
    assert r.headers["location"] == "/services"  # back to the services list, not the overview
    assert "ISIN ergänzen ist eingeschaltet." in client.get("/services").text
    r = client.post("/services/isin", data={"csrf": token, "back": "page"}, follow_redirects=False)
    assert r.headers["location"] == "/services/isin"  # back=page semantics preserved
    r = client.post("/services/nope", data={"csrf": token}, follow_redirects=False)
    assert r.headers["location"] == "/services" and "Unbekannter Dienst" in client.get("/services").text


def test_bookmarks_and_existing_routes_still_work(tmp_path):
    client, _, _ = make(tmp_path)
    first_password(client)
    for path in ("/services/sync", "/services/taxonomies", "/services/isin", "/services/logos",
                 "/services/spending", "/services/xray", "/broker", "/check", "/unknown",
                 "/lookthrough", "/lookthrough?top=25", "/lookthrough?settings", "/services/logos#token"):
        assert client.get(path).status_code == 200, path
    assert client.get("/logos", follow_redirects=False).headers["location"] == "/services/logos"


def test_missing_fund_lists_are_summarised_only_once_the_depot_is_read(tmp_path):
    from fastapi.testclient import TestClient

    from brokersync.web.app import create_app

    from .fake_broker import FakeBroker

    wf = FakeWealthfolio()
    syncer, _ = sync_setup(tmp_path, wf)
    syncer.run()
    app = create_app(tmp_path, wealthfolio=syncer._wealthfolio, adapters={"fake": FakeBroker},
                     run_in_thread=False)
    client = TestClient(app, base_url="http://sync.local:8090")
    first_password(client)
    # Cold cache: a reading state, no count of missing lists.
    page = client.get("/").text
    assert "Die Positionen werden gerade gelesen." in page and "ohne Positionsliste" not in page

    client.get("/lookthrough")  # reads the depot (inline in tests), as the X-Ray page does
    page = client.get("/").text
    assert "Die Positionen werden gerade gelesen." not in page
    assert "ohne Positionsliste" in page and 'href="/lookthrough"' in page


def test_depot_error_empty_depot_and_addon_failure_show_without_raw_error_text(tmp_path):
    client, _, _ = make_with_broker(tmp_path, safe=False)
    ctx = client.app.inner.state.ctx
    ctx.depot_at = 1.0
    ctx.depot_error = "Wealthfolio down, account DE89370400440532013000"
    page = client.get("/").text
    assert "Die Positionen konnten nicht gelesen werden." in page
    assert "DE89370400440532013000" not in page  # never the raw error on the overview

    ctx.depot_error = None
    ctx.depot.positions = []
    page = client.get("/").text
    assert "Kein ETF im gelesenen Depot gefunden." in page

    State(tmp_path).set_meta(meta_keys.XRAY_ADDON_STATUS(), json.dumps(
        {"ok": False, "error": "failed for DE89370400440532013000"}))
    config_mod.update(tmp_path, lambda c: c.set_service("xray", True))
    page = client.get("/").text
    assert 'href="/services/xray"' in page and "Fehler:" in page
    assert "DE89370400440532013000" not in page


def test_one_broken_broker_read_does_not_break_the_overview(tmp_path, monkeypatch):
    from brokersync.web.routes import overview

    client, _, _ = make_with_broker(tmp_path, safe=False)

    def broken(*_args):
        raise RuntimeError("state read failed")

    monkeypatch.setattr(overview, "_brokers", broken)
    page = client.get("/").text
    assert "<h1>Übersicht</h1>" in page
    assert "Der Broker-Status konnte nicht gelesen werden." in page
    assert ">Dienste</h2>" in page or ">Dienste</h1>" in page or "Broker-Sync" in page  # the rest still renders


def test_first_password_and_login_land_on_the_overview(tmp_path):
    client, _, _ = make(tmp_path)
    r = first_password(client, follow_redirects=False)
    assert r.headers["location"] == "/"
    page = client.get("/").text
    assert "Passwort gespeichert. Die Übersicht zeigt, was noch einzurichten ist." in page or \
        "Einrichtung: 0 von 3 erledigt" in page
    client.post("/logout", data={"csrf": csrf(client, "/")})
    r = client.post("/login", data={"password": "Kiefer-Ozelot-9182"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_navigation_has_overview_first_and_current_follows_the_page(tmp_path):
    client, _, _ = make(tmp_path)
    first_password(client)
    page = client.get("/").text
    nav = re.search(r'<nav class="main" aria-label="Hauptmenü">(.*?)</nav>', page, re.S).group(1)
    assert re.findall(r'<a href="([^"]+)"', nav) == ["/", "/services", "/broker", "/lookthrough", "/settings"]
    assert nav.split('href="/"')[1][:40].count('aria-current="page"') == 1  # on the overview itself
    assert "home" not in nav  # the icon is an svg path, the label carries the name
    assert ">Übersicht</span>" in nav and ">Dienste</span>" in nav

    page = client.get("/services/logos").text
    nav = page.split('<nav class="main"')[1].split("</nav>")[0]
    assert 'aria-current="page"' in nav.split('href="/services"')[1][:40]  # service pages sit under Dienste
    assert 'aria-current="page"' not in nav.split('href="/"')[1][:40]

    page = client.get("/broker").text
    nav = page.split('<nav class="main"')[1].split("</nav>")[0]
    assert 'aria-current="page"' in nav.split('href="/broker"')[1][:60]


def test_the_overview_in_english(tmp_path):
    client, _, token = make_with_broker(tmp_path, safe=False)
    client.post("/appearance", data={"csrf": token, "theme": "system", "language": "en"})
    page = client.get("/").text
    assert "<h1>Overview</h1>" in page or ">Overview</span>" in page
    for word in ("Übersicht", "Dienste", "Einstellungen", "Handlungsbedarf", "noch einzurichten"):
        assert word not in page, word
    assert ">Services</span>" in page and ">Brokers</span>" in page
    services = client.get("/services").text
    assert "Central control for everything that writes or publishes into your Wealthfolio." in services
