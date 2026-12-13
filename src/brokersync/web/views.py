"""How the pages show dates, times, amounts and unknown bookings (#73).

Every date and time on a page is German time (``TZ``) in German format: ``TT.MM.JJJJ`` for a day,
``TT.MM.JJJJ HH:MM`` for a moment. Wealthfolio and the state store UTC; a value without a time
zone is UTC too.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..model import when
from .i18n import N_, translate

# Times are shown in German time; the container usually runs in UTC.
TZ = ZoneInfo(os.environ.get("COMPANION_TZ", "Europe/Berlin"))


def _parse(value) -> datetime | date | None:
    if not value:
        return None
    if isinstance(value, datetime | date):
        return value
    text = str(value).strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        return when(text)
    except ValueError:
        return None


# The day's format per UI language (#115): German, or ISO for English (unambiguous, unlike 03/04).
DAY = {"de": "%d.%m.%Y", "en": "%Y-%m-%d"}


def _day_format(lang: str) -> str:
    return DAY.get(lang, DAY["de"])


def _local(moment: datetime) -> datetime:
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(TZ)


def local_time(value, seconds: bool = False, lang: str = "de") -> str:
    """A moment in German time: 03.03.2026 11:00 (with ``seconds``: 11:00:01; English: 2026-03-03 11:00)."""
    parsed = _parse(value)
    if parsed is None:
        return str(value or "")
    if not isinstance(parsed, datetime):
        return parsed.strftime(_day_format(lang))
    return _local(parsed).strftime(_day_format(lang) + (" %H:%M:%S" if seconds else " %H:%M"))


def local_day(value, lang: str = "de") -> str:
    """The day of a date or moment in German time: 03.03.2026 (English: 2026-03-03)."""
    parsed = _parse(value)
    if parsed is None:
        return str(value or "")
    if isinstance(parsed, datetime):
        parsed = _local(parsed)
    return parsed.strftime(_day_format(lang))


def utc_iso(value) -> str:
    """The machine-readable form for ``<time datetime>``: ISO 8601 in UTC."""
    parsed = _parse(value)
    if isinstance(parsed, datetime):
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    return parsed.isoformat() if parsed else ""


def money(value, lang: str = "de") -> str:
    """German number format: 1.234,56 (English: 1,234.56) - anything that isn't a finite number is shown as
    it is (#106). For a finite number the German branch is the formatting the core unknown-booking
    module's ``_money_de`` also applies (always German there); core must not import this web layer, so
    both are stated and pinned side by side in tests."""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return str(value)
    if not number.is_finite():
        return str(value)
    english = f"{number:,.2f}"
    return english if lang == "en" else english.replace(",", "X").replace(".", ",").replace("X", ".")


# How old the last run may be before the overview turns yellow: the timer runs daily.
STALE_DAYS = 2


def broker_light(last: dict | None, reconcile: dict | None, unknown: int, gaps: int, enabled: bool,
                 now: datetime | None = None, lang: str = "de",
                 limited_until: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    """The overview's traffic light for a broker and the reasons behind it (#83), each with where it leads:
    "login", "unknown", "check" or "" (nothing to open). The reasons are in ``lang`` (#87).

    red: the last run failed or needs a login; yellow: something to look at (deviations, unknown or missing
    bookings, failed activities, a rate limit - ``limited_until``, no run for a while); green: nothing to do;
    grey: never fetched.
    """
    if not last:
        return "grey", [(translate("Noch nie abgerufen", lang), "")]
    status = last.get("status")
    if status == "needs_auth":
        return "red", [(translate("Anmeldung nötig", lang), "login")]
    if status == "error":
        if last.get("failed"):
            return "red", [(translate("Letzter Abruf fehlgeschlagen ({n} Buchungen)", lang, n=last["failed"]), "")]
        return "red", [(translate("Letzter Abruf fehlgeschlagen", lang), "")]
    reasons: list[tuple[str, str]] = []
    deviations = (reconcile or {}).get("deviations") or []
    if deviations:
        n = len(deviations)
        reasons.append((translate("{n} Abweichung zu Wealthfolio" if n == 1 else "{n} Abweichungen zu Wealthfolio",
                                  lang, n=n), "check"))
    if unknown:
        reasons.append((translate("{n} unbekannte Buchung" if unknown == 1 else "{n} unbekannte Buchungen", lang,
                                  n=unknown), "unknown"))
    if gaps:
        reasons.append((translate("{n} fehlt in Wealthfolio", lang, n=gaps), "check"))
    if status == "aborted":
        reasons.append((translate("Letzter Abruf abgebrochen", lang), ""))
    if status == "limited":  # the broker limited the requests (#149): scheduled runs wait until then
        reasons.append((translate("Abruflimit beim Anbieter - nächster Versuch ab {time}", lang,
                                  time=local_time(limited_until, lang=lang)) if limited_until
                        else translate("Abruflimit beim Anbieter", lang), ""))
    started = _parse(last.get("started_at"))
    if enabled and isinstance(started, datetime) and status != "running":
        age = (now or datetime.now(UTC)) - (started if started.tzinfo else started.replace(tzinfo=UTC))
        if age.days >= STALE_DAYS:
            reasons.append((translate("Seit {n} Tagen kein Abruf", lang, n=age.days), ""))
    return ("yellow" if reasons else "green"), reasons


# The traffic light's words, shown on the overview, the broker page and *Dienste* - one table (keys
# translated where shown, like STATUS_LABEL in context.py).
LIGHT_LABEL = {"green": N_("alles in Ordnung"), "yellow": N_("bitte ansehen"),
               "red": N_("Handlungsbedarf"), "grey": N_("noch kein Abruf")}


def broker_reason_href(key: str, target: str) -> str:
    """Where a broker reason is handled: the login flow, *Unbekannt* or *Prüfung*; "" when nothing
    opens - the overview then links to the broker's card, the broker page shows the reason plainly."""
    return {"login": f"/brokers/{key}/login?run=1", "unknown": "/unknown",
            "check": f"/check#broker-{key}"}.get(target, "")


# Where an unknown booking is reported (#86): a new issue, pre-filled; the user reviews and sends it.
REPORT_URL = "https://github.com/rigibe/wealthfolio-companion/issues/new"


def report_url(event: dict, broker_label: str, version: str) -> str:
    """A GitHub "new issue" link for an unknown booking: its type, day and masked payload (IBANs and long
    numbers are masked when stored, ``State.add_unknown``). Nothing is sent before the user submits it."""
    payload = json.dumps(event.get("payload") or {}, indent=1, ensure_ascii=False)[:3000]
    body = (f"**Unbekannte Buchung**\n\n- Broker: {broker_label}\n- Typ: `{event.get('raw_type', '')}`\n"
            f"- Datum: {local_day(event.get('occurred_at'))}\n- Version: {version}\n\n"
            "Rohdaten (IBANs und lange Nummern sind geschwärzt - bitte vor dem Absenden prüfen):\n\n"
            f"```json\n{payload}\n```\n")
    query = urlencode({"title": f"Unbekannte Buchung: {broker_label} {event.get('raw_type', '')}",
                       "body": body, "labels": "unknown-event"})
    return f"{REPORT_URL}?{query}"


STAGES = {"a": N_("Alpha"), "b": N_("Beta"), "rc": N_("Release Candidate")}


def stage(version: str) -> str:
    """The pre-release stage of a PEP 440 version (``0.1.0a1`` → "Alpha"), "" for a release - shown next to it."""
    m = re.search(r"\d(a|b|rc)\d+$", version)
    return STAGES[m.group(1)] if m else ""
