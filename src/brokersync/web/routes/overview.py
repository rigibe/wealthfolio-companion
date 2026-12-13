"""The daily pages: the overview (``/``, what needs attention, linking to the pages that own each action),
the broker page (a traffic light per broker), "Jetzt abrufen", settings index, unknown bookings."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import (
    __version__,
    container,
    crypto,
    fund_snapshot,
    meta_keys,
    redact,
    retired,
    swap,
    unknown_booking,
    updates,
)
from ... import config as config_mod
from ...sync import AlreadyRunning, is_running
from ...wealthfolio import WealthfolioError
from .. import inputs, views
from ..context import AppContext, Ctx, language, redirect, tr
from ..i18n import N_, translate

log = logging.getLogger(__name__)
router = APIRouter()

TIMER = "wealthfolio-companion-run.timer"


def _brokers_safe(ctx: AppContext, c: config_mod.Config, secrets_: dict):
    """(shown brokers, brokers for the checklist, unavailable): one broker's broken read must not break
    the overview - it shows as unavailable there, the broker page itself stays the error page."""
    try:
        brokers = _brokers(ctx, c, secrets_)
        return brokers, brokers, False
    except Exception:
        log.exception("overview: broker status could not be read")
        stored = [b for b in secrets_.get("brokers", {}).values() if isinstance(b, dict)]
        fallback = [{"has_credentials": bool(b.get("credentials"))} for b in stored] or \
                   [{"has_credentials": False}]
        return [], fallback, True


def _broker_attention(brokers: list[dict]) -> list[dict]:
    """A red or yellow broker's reasons, red first, each linking where it is handled (the dashboard's
    targets: the login flow, *Unbekannt*, *Prüfung* - or the broker's card on the broker page)."""
    items = []
    for b in brokers:
        if b["light"] not in ("red", "yellow"):
            continue
        for text, target in b["reasons"]:
            href = views.broker_reason_href(b["key"], target) or f"/broker#broker-{b['key']}"
            items.append({"label": b["label"], "text": text, "href": href, "light": b["light"]})
    items.sort(key=lambda i: i["light"] != "red")  # stable: red reasons before yellow ones
    return items


def _service_rows(request: Request, ctx: AppContext, c: config_mod.Config) -> list[dict]:
    """Every service's on/off for the overview's compact table, with what it still needs (``missing``):
    shown where a service is on, waiting to switch on, or lacks something of its own - the general
    "connect Wealthfolio first" is the checklist's step, not repeated on every row."""
    from .services import SERVICES, missing

    pending = request.session.get("enable_service")
    rows = []
    for key, name, _text in SERVICES:
        lacking = missing(ctx, key, c)
        shown = lacking if c.service(key) or pending == key or \
            (lacking and lacking[1] != "/setup/wealthfolio") else None
        rows.append({"key": key, "name": name, "on": c.service(key), "optional": key != "sync",
                     "missing": shown, "pending": pending == key})
    return rows


def _funds_overview(ctx: AppContext, c: config_mod.Config) -> dict:
    """The funds' list state as the already-read depot has it - never a Wealthfolio read of its own,
    never findings: cold cache or a failed read stays a reading/error state, not a count of zero."""
    if not ctx.depot_at:
        return {"state": "reading"}
    if ctx.depot_error:
        return {"state": "error"}
    try:
        facts = fund_snapshot.FundSnapshot(ctx.state, ctx.depot).all()
    except Exception:
        log.exception("overview: fund facts could not be read")
        return {"state": "error"}
    etfs = [f for f in facts if f.is_etf]
    pending = [f for f in etfs if not f.has_list]
    lang = c.ui_language
    return {"state": "ready", "etfs": len(etfs), "with_list": len(etfs) - len(pending),
            "pending": len(pending),
            "pending_text": translate("Ein Fonds ohne Positionsliste", lang) if len(pending) == 1 else
            translate("{n} Fonds ohne Positionsliste", lang, n=len(pending)) if pending else None,
            "summary": translate("{with_list} von {total} Fonds mit Positionsliste", lang,
                                 with_list=len(etfs) - len(pending), total=len(etfs)) if etfs else None}


@router.get("/", response_class=HTMLResponse)
def overview_page(request: Request, ctx: Ctx):
    """The start page (#31): first-setup steps still missing, then what needs attention (broker lights,
    services lacking their prerequisites, missing fund lists, update and retired notices), then the
    brokers, services and funds compactly. Everything actionable links to its owning page; nothing is
    switched, fetched or logged in from here, and no Wealthfolio read happens for this page."""
    c = ctx.cfg()
    secrets_ = ctx.vault.load()
    brokers, checklist_brokers, unavailable = _brokers_safe(ctx, c, secrets_)
    configured = [b for b in brokers if b["config"].enabled or b["has_credentials"]]
    rows = _service_rows(request, ctx, c)
    funds = _funds_overview(ctx, c)
    checklist = _checklist(ctx, c, secrets_, checklist_brokers)
    xray_status = json.loads(ctx.state.meta(meta_keys.XRAY_ADDON_STATUS()) or "{}")
    update = updates.available(ctx.state, __version__)
    retired_notices = retired.notices(ctx.state)
    sync_off = not c.service("sync")
    wf_attention = not _wf_done(secrets_) and checklist is None
    broker_attention = _broker_attention(configured)
    # The overview never presents the never-done optional certificate step as outstanding (the broker
    # page keeps the full checklist, with the hide control); its card below also only shows while a
    # required step is still missing, so no counter can contradict "nothing needs attention".
    overview_checklist = [item for item in checklist if not item.get("never_done")] \
        if checklist is not None else None
    needs_attention = bool(unavailable or wf_attention or update or retired_notices or sync_off
                           or broker_attention
                           or [r for r in rows if r["pending"] or (r["on"] and r["missing"])]
                           or (funds.get("pending") or 0)
                           or (c.service("xray") and xray_status and not xray_status.get("ok")))
    return ctx.render(request, "overview.html", brokers=configured, brokers_unavailable=unavailable,
                      broker_attention=broker_attention, services=rows, funds=funds,
                      checklist=overview_checklist, sync_off=sync_off, update=update,
                      retired_notices=retired_notices, wf_attention=wf_attention,
                      xray_status=xray_status, xray_on=c.service("xray"),
                      needs_attention=needs_attention)


@router.get("/broker", response_class=HTMLResponse)
def dashboard(request: Request, ctx: Ctx):
    # A run whose process died stays at 'running' in the database; close it
    # unless a sync (here or the timer's) really is in progress.
    if not ctx.running.is_set():
        ctx.syncer.cleanup()
    busy = ctx.running.is_set() or is_running(ctx.data_dir)
    c = ctx.cfg()
    secrets_ = ctx.vault.load()
    brokers = _brokers(ctx, c, secrets_)
    progress = json.loads(ctx.state.meta(meta_keys.PROGRESS()) or "{}") if busy else {}
    return ctx.render(request, "dashboard.html", brokers=brokers,
                      wf_missing=not (c.wealthfolio_url and _wf_done(secrets_)), running=busy,
                      job=ctx.job if ctx.running.is_set() else N_("Abruf"), progress=progress,
                      refresh=busy and not request.query_params.get("still"),
                      next_run=_next_timer_run(), runs=ctx.state.runs(limit=20),
                      retired_notices=retired.notices(ctx.state), safe_mode=c.safe_mode,
                      update=updates.available(ctx.state, __version__), releases=updates.RELEASES,
                      container=container.active(),
                      checklist=_checklist(ctx, c, secrets_, brokers), sync_off=not c.service("sync"))


def _checklist(ctx: AppContext, c: config_mod.Config, secrets_: dict, brokers: list[dict]) -> list[dict] | None:
    """What a new setup still lacks (#110), until all of it is done and the list hidden; None then."""
    if ctx.state.flag(meta_keys.CHECKLIST_HIDDEN()):
        return None
    return [
        {"text": N_("Wealthfolio verbinden"), "href": "/setup/wealthfolio", "done": _wf_done(secrets_)},
        {"text": N_("Ersten Broker einrichten"), "href": "/brokers",
         "done": any(b["has_credentials"] for b in brokers)},
        {"text": N_("Benachrichtigungen einrichten (für TAN-Anfragen und Fehler)"), "href": "/notifications",
         "done": bool(c.ntfy_topic)},
        {"text": N_("Optional: Master-Passphrase setzen"), "href": "/security", "optional": True,
         "done": crypto.passphrase_enabled(ctx.data_dir)},
        {"text": N_("Optional: dem Zertifikat der Oberfläche vertrauen"), "href": "/security", "optional": True,
         "done": False, "never_done": True},
    ]


@router.post("/checklist/hide")
def checklist_hide(request: Request, ctx: Ctx):
    ctx.state.set_flag(meta_keys.CHECKLIST_HIDDEN())
    return redirect(request, "/broker")


def _brokers(ctx: AppContext, c: config_mod.Config, secrets_: dict) -> list[dict]:
    brokers = []
    lang = c.ui_language
    for key, adapter in ctx.adapters.items():
        b = c.brokers.get(key, config_mod.BrokerConfig())
        last = ctx.state.last_run(key)
        reconcile = ctx.state.reconcile(key)
        unknown = len(ctx.state.unknown_events(key))
        gaps = sum(1 for g in ctx.state.gaps(key) if g["kind"] in ("missing", "partial", "orphan"))
        balances = ctx.state.balances(key)
        # The overview shows no amounts, only whether the broker's balance matches Wealthfolio (#83).
        cash_off = [d for d in (reconcile or {}).get("deviations", []) if d.get("kind") == "cash"]
        saldo = None if not balances or reconcile is None else ("off" if cash_off else "ok")
        light, reasons = views.broker_light(asdict(last) if last else None, reconcile, unknown, gaps, b.enabled,
                                            lang=lang, limited_until=ctx.state.meta(meta_keys.RATE_LIMIT(key)))
        brokers.append({
            "key": key,
            "label": adapter.label,
            "savings_label": adapter.savings_label,
            "config": b,
            "has_credentials": bool(secrets_.get("brokers", {}).get(key, {}).get("credentials")),
            "last": last,
            "saldo": saldo,
            "reconcile": reconcile,
            "unknown": unknown,
            "gaps": gaps,
            "light": light,
            "reasons": reasons,
        })
    return brokers


@router.post("/retired/dismiss")
def retired_dismiss(request: Request, ctx: Ctx, broker: str = Form(...)):
    retired.dismiss(ctx.state, broker)
    return redirect(request, "/broker")


@router.post("/run")
def run_now(request: Request, ctx: Ctx, broker: str = Form("")):
    if ctx.running.is_set():
        return redirect(request, "/broker", tr(request, "Ein Abruf läuft bereits."), "warn")
    c = ctx.cfg()
    if not c.service("sync"):
        return redirect(request, "/broker",
                        tr(request, "Broker-Sync ist ausgeschaltet - auf der Seite Dienste einschalten."), "warn")
    if broker:
        if broker not in ctx.adapters:
            return redirect(request, "/broker", tr(request, "Unbekannter Broker."), "error")
        if ctx.needs_login(broker, c):
            from .broker_login import start_login  # this POST starts the login itself (#99)

            return start_login(request, ctx, broker, True)
        return start_run(request, ctx, [broker])
    # "Alle abrufen": the brokers that need a login first are logged in one after the other (#85), then all
    # are fetched in one run.
    keys = [k for k in c.brokers
            if k in ctx.adapters and ctx.vault.broker(k).get("credentials")]  # "Automatisch abrufen" is the timer's
    if not keys:
        return redirect(request, "/broker", tr(request, "Kein Broker zum Abrufen: Es sind noch keine Zugangsdaten "
                                                        "gespeichert."), "warn")
    login = [k for k in keys if ctx.needs_login(k, c)]
    if login:
        request.session["run_queue"] = {"todo": login, "run": keys, "login": list(login)}
        from .broker_login import start_login

        return start_login(request, ctx, login[0], True)
    return start_run(request, ctx, keys)


def start_run(request: Request, ctx: AppContext, only: list[str] | None) -> RedirectResponse:
    """Start a run from the UI (``manual``: the safe mode fetches only so), with the PINs typed at the logins."""
    pins = {k: ctx.pins.pop(k) for k in list(ctx.pins) if only is None or k in only}

    def work(lang: str) -> tuple[str, str] | None:
        try:
            ctx.syncer.run(only, manual=True, pins=pins)
        except AlreadyRunning:
            log.info("sync skipped: already running (timer)")
            # Not "finished": nothing was fetched, because another run (the schedule, a fund pass) holds the lock.
            return (translate("Es läuft schon ein anderer Abruf (der Zeitplan). Nichts wurde abgerufen - "
                              "bitte in ein paar Minuten noch einmal.", lang), "warn")
        finally:
            pins.clear()
        return None

    return start_job(request, ctx, N_("Abruf"), work, "/broker",
                     started=N_("Abruf gestartet. Die Seite aktualisiert sich, bis er fertig ist."),
                     done=N_("Abruf beendet."))


def start_job(request: Request, ctx: AppContext, name: str, work: Callable[[str], tuple[str, str] | None], url: str,
              *, started: str = N_("{job} läuft im Hintergrund. Das Ergebnis erscheint hier, sobald es fertig ist."),
              done: str = "") -> RedirectResponse:
    """A long action in the background (#104): a fetch, *Neu aufsetzen*, logos, the account check - one at a time.
    ``work(lang)`` returns its message (text, level), which the next page shows."""
    busy = launch(ctx, name, work, language(request))
    if busy:
        text = (tr(request, "Ein Abruf läuft bereits.") if busy == N_("Abruf") else
                tr(request, "Gerade läuft noch: {job}. Bitte danach noch einmal.", job=tr(request, busy)))
        return redirect(request, url, text, "warn")
    if ctx.run_in_thread:
        return redirect(request, url, tr(request, started, job=tr(request, name)))
    if ctx.job_result is None and done:
        return redirect(request, url, tr(request, done))
    return redirect(request, url)


def launch(ctx: AppContext, name: str, work: Callable[[str], tuple[str, str] | None], lang: str) -> str:
    """Start ``work`` (in a thread, unless the app runs jobs inline - tests); the job going on instead, if any."""
    with ctx.start_lock:  # check and set as one: two quick clicks start one job
        if ctx.running.is_set():
            return ctx.job
        ctx.running.set()  # before the thread starts, so the next page view already shows it
        ctx.job = name

    def body() -> None:
        try:
            try:
                result = work(lang)
            except Exception:
                log.exception("%s failed", name)
                result = (translate("{job} ist fehlgeschlagen - siehe Protokoll.", lang, job=translate(name, lang)),
                          "error")
            if result:
                ctx.job_result = {"text": redact.redact(result[0]), "level": result[1]}
        finally:  # whatever goes wrong above: the next job must not wait for this one for ever
            ctx.running.clear()

    if ctx.run_in_thread:
        threading.Thread(target=body, daemon=True).start()
    else:
        body()
    return ""


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, ctx: Ctx):
    return ctx.render(request, "settings.html")


@router.get("/unknown", response_class=HTMLResponse)
def unknown_page(request: Request, ctx: Ctx):
    events = ctx.state.unknown_events()
    return ctx.render(request, "unknown.html", events=events,
                      completions={f"{b}:{t}": c for (b, t), c in ctx.state.completions().items()},
                      kinds=unknown_booking.COMPLETION_KINDS, held=_held_positions(ctx, events))


def _held_positions(ctx: AppContext, events: list[dict]) -> dict[str, list[tuple[str, str]]]:
    """For each broker with an exchange proposal: what its securities account holds, to pick the old position
    from. Empty when Wealthfolio does not answer (the page then offers a field to type the symbol)."""
    brokers = {e["broker"] for e in events if unknown_booking.parse_proposal(e["payload"] or {})}
    if not brokers:
        return {}
    c, out = ctx.cfg(), {}
    for key in brokers:
        b = c.brokers.get(key)
        if b is None or not b.portfolio_account_id:
            continue
        try:
            with ctx.wf_client(c) as wf:
                out[key] = swap.positions(wf, b.portfolio_account_id)
        except WealthfolioError:
            continue
    return out


# The unknown-booking module's verdicts as this page's texts (field labels are UI text keys).
_FIELD_LABELS = {"shares": N_("Stückzahl"), "amount": N_("Betrag"), "fee": N_("Gebühr"), "tax": N_("Steuer"),
                 "ratio": N_("Verhältnis"), "name": N_("Name"), "isin": N_("ISIN")}


def _completion_error(request: Request, e: unknown_booking.Rejected) -> str:
    """The flash text for a completion the unknown-booking module rejected, in the page's language."""
    label = _FIELD_LABELS.get(e.field, e.field)
    if e.code == "invalid_kind":
        message = inputs.Invalid(N_("Bitte wählen, was die Buchung ist."))
    elif e.code == "invalid_isin":
        message = inputs.Invalid(N_("Keine gültige ISIN (12 Zeichen, Prüfziffer)."))
    elif e.code == "not_positive":  # shares and a split's ratio - and an exchange's cost basis - must be > 0
        message = inputs.Invalid(N_("Stückzahl und Verhältnis müssen größer 0 sein."))
    elif e.code == "missing":
        message = inputs.Invalid("{label}: bitte angeben.", label=label)
    elif e.code == "too_long":
        message = inputs.Invalid("{label}: höchstens {max_len} Zeichen.", label=label, max_len=e.max_len)
    elif e.code == "control":
        message = inputs.Invalid("{label}: enthält Steuerzeichen.", label=label)
    else:  # invalid_number (and anything else of a numeric field): as the number checks answered before
        message = inputs.Invalid("{label}: bitte als Zahl angeben.", label=label)
    return message.text(language(request))


@router.post("/unknown/complete")
async def unknown_complete(request: Request, ctx: Ctx):
    """An unknown booking the user completed (#132): the next run books it under the booking's own id."""
    form = await request.form()
    broker, tx_id = str(form.get("broker", "")), str(form.get("tx_id", ""))
    event = next((e for e in ctx.state.unknown_events(broker) if e["tx_id"] == tx_id), None) if broker else None
    if event is None:
        return redirect(request, "/unknown", tr(request, "Diese Buchung ist nicht mehr offen."), "error")
    if form.get("action") == "delete":
        ctx.state.delete_completion(broker, tx_id)
        return redirect(request, "/unknown", tr(request, "Zurückgenommen."))
    if form.get("action") == "ignore":  # never booked, never listed again (as *Ignorieren* on Prüfung)
        ctx.state.delete_completion(broker, tx_id)
        ctx.state.ignore(broker, [tx_id])
        ctx.state.resolve_unknown(broker, tx_id)
        ctx.event(request, "unknown_ignore", broker=broker, detail=event["raw_type"])
        return redirect(request, "/unknown",
                        tr(request, "Ignoriert - die Buchung wird nicht mehr angezeigt und nie gebucht."))
    try:
        done = unknown_booking.complete_form(tx_id, event["occurred_at"],
                                             {f: str(form.get(f) or "") for f in
                                              ("kind", "isin", "name", "shares", "amount", "fee", "tax", "ratio")})
    except unknown_booking.Rejected as e:
        return redirect(request, "/unknown", _completion_error(request, e), "error")
    ctx.state.add_completion(broker, tx_id, done.data)
    return redirect(request, "/unknown", tr(request, "Gespeichert - der nächste Abruf bucht es."))


@router.post("/unknown/swap")
async def unknown_swap(request: Request, ctx: Ctx):
    """Confirm the proposed exchange of two ISINs (Trade Republic's reverse split into a new instrument): the
    cost basis comes from Wealthfolio's position, both legs are stored as completions and booked by the next run."""
    form = await request.form()
    broker, tx_id = str(form.get("broker", "")), str(form.get("tx_id", ""))
    events = {e["tx_id"]: e for e in ctx.state.unknown_events(broker)} if broker else {}
    proposal = unknown_booking.parse_proposal((events.get(tx_id) or {}).get("payload"))
    legs = [events.get(leg.tx_id) for leg in proposal.legs()] if proposal else [None]
    if not proposal or None in legs:
        return redirect(request, "/unknown", tr(request, "Diese Buchung ist nicht mehr offen."), "error")
    c = ctx.cfg()
    b = c.brokers.get(broker)
    try:
        if b is None or not b.portfolio_account_id:
            raise swap.SwapError("account")
        out = proposal.outgoing
        shares = Decimal(out.shares)
        with ctx.wf_client(c) as wf:
            known = ctx.state.assets(broker).get(out.isin) or {}
            ids = swap.asset_ids(wf, known, out.isin)
            typed = inputs.symbol(str(form["symbol"])) if str(form.get("symbol") or "").strip() else ""
            amount, currency = swap.cost_basis(wf, b.portfolio_account_id, ids, out.isin, out.name, shares,
                                               typed)
        # The cost-basis facts enter the completion as values; storage stays the route's.
        completions = unknown_booking.complete_exchange(
            proposal, {leg.tx_id: events[leg.tx_id]["occurred_at"] for leg in proposal.legs()},
            amount=amount, currency=currency)
    except unknown_booking.Rejected as e:
        return redirect(request, "/unknown", _completion_error(request, e), "error")
    except (swap.SwapError, WealthfolioError, InvalidOperation, inputs.Invalid) as e:
        if isinstance(e, inputs.Invalid):
            return redirect(request, "/unknown", e.text(language(request)), "error")
        why = {"held": N_("Wealthfolio hält von der alten Position weniger Stücke als entfernt wurden."),
               "basis": N_("Wealthfolio kennt für die alte Position keinen Einstandswert."),
               "position": N_("Die alte Position ist in Wealthfolio nicht zu finden."),
               "account": N_("Das Depotkonto des Brokers ist nicht eingestellt.")}.get(str(e))
        shown = tr(request, why) if why else str(e)
        return redirect(request, "/unknown", f"{shown} {getattr(e, 'detail', '')}".strip(), "error")
    for completion in completions:
        ctx.state.add_completion(broker, completion.transaction.id, completion.data)
    return redirect(request, "/unknown", tr(request, "Gespeichert - der nächste Abruf bucht den Tausch."))


def _wf_done(secrets_: dict) -> bool:
    return bool(secrets_.get("wealthfolio_checked"))


_TIMER_CACHE: list = [0.0, None]


def _next_timer_run() -> str | None:
    """Next run of the systemd timer, if it is installed; asked at most once a minute (#104)."""
    if time.monotonic() - _TIMER_CACHE[0] > 60:
        _TIMER_CACHE[:] = [time.monotonic(), _ask_timer()]
    return _TIMER_CACHE[1]


def _ask_timer() -> str | None:
    try:
        out = subprocess.run(["systemctl", "show", TIMER, "-p", "NextElapseUSecRealtime", "--value"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out or out == "n/a":
        return None
    # "Fri 2026-10-09 06:12:00 CEST" - already local time of the host.
    parts = out.split()
    try:
        return datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y %H:%M")
    except (IndexError, ValueError):
        return out
