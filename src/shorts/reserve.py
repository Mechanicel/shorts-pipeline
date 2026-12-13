"""Reserve und Reserve-Autopilot (Auftrag 06.12.2026: ein leerer Tag soll nicht mehr passieren).

- Reserve = freigegebene Videos ohne Termin, die zu jedem Tag passen: hochgeladen-privat ohne Termin (nur umplanen,
  kein Upload-Kontingent) oder freigegeben, aber noch nicht hochgeladen. Countdown-Folgen zählen nie (feste Zahl).
  Neue Reserve-Themen tragen `reserve='1'` (`reserve add`); sie werden beim Upload privat OHNE Termin hochgeladen.
- Autopilot (täglich mit check-public um 12:00): Ist heute nichts geplant und nichts erschienen, wird das erste
  Reserve-Video eingeplant – heute 14:00, sonst die nächste volle Stunde bis 17:00. Danach Telegram-Info.
- Mindestens RESERVE_MIN Reserve-Videos; darunter eine eigene Warnung.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from .deadline import BERLIN, deadline_of
from .db import Database, Status, Topic

log = logging.getLogger(__name__)

RESERVE_MIN = 2
AUTOPILOT_TIME = time(14, 0)
AUTOPILOT_LAST_HOUR = 17
MIN_LEAD = timedelta(minutes=20)  # Upload/Umplanen braucht etwas Vorlauf (YouTube: ≥ 15 min)
COUNTDOWN = ("v4.1-countdown",)


def _is_countdown(t: Topic) -> bool:
    return t.style in COUNTDOWN or t.style_pick == "v4.1" or (t.script or {}).get("style") in COUNTDOWN


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def reserve_candidates(db: Database, channel: str, now: datetime) -> list[Topic]:
    """Einsatzbereite Reserve, beste zuerst: als Reserve markiert, schon hochgeladen (kein Kontingent), älteste."""
    today = now.astimezone(BERLIN).date()
    out = []
    for t in db.by_status(Status.HOCHGELADEN, channel):
        if t.youtube_id and t.yt_visibility == "privat" and not t.publish_at and not _is_countdown(t):
            out.append(t)
    for t in db.by_status(Status.FREIGEGEBEN, channel):
        if not t.youtube_id and not t.publish_at and not _is_countdown(t):
            out.append(t)
    ok = []
    for t in out:
        dl = deadline_of(t.script, today)
        if dl and dl.day < today:  # Frist vorbei → passt nicht mehr als Lückenfüller
            continue
        ok.append(t)
    return sorted(ok, key=lambda t: (t.reserve != "1", t.status != Status.HOCHGELADEN, t.updated_at, t.id))


def reserve_warning(candidates: list[Topic], minimum: int = RESERVE_MIN) -> str | None:
    if len(candidates) >= minimum:
        return None
    ids = ", ".join(f"#{t.id}" for t in candidates) or "keins"
    return (f"🛟 Reserve knapp: {len(candidates)} von mindestens {minimum} freigegebenen Reserve-Videos ({ids}). "
            "Zeitlose 55+-Themen ohne Countdown-Zahl nachlegen (reserve add) und freigeben.")


def today_covered(db: Database, channel: str, now: datetime) -> Topic | None:
    """Erscheint heute (Berlin) schon etwas – geplant oder bereits öffentlich? Liefert das Video oder None."""
    today = now.astimezone(BERLIN).date()
    for t in db.planned_topics(channel):
        if t.publish_at and _dt(t.publish_at).astimezone(BERLIN).date() == today:
            return t
    for t in db.by_status(Status.HOCHGELADEN, channel):
        if t.yt_published_at and t.yt_visibility == "öffentlich" \
                and _dt(t.yt_published_at).astimezone(BERLIN).date() == today:
            return t
    return None


def autopilot_slot(now: datetime) -> datetime | None:
    """Heute 14:00, sonst die nächste volle Stunde bis 17:00 (Berlin); None, wenn heute nichts mehr geht."""
    from .countdown import episode_time
    local = now.astimezone(BERLIN)
    first = datetime.combine(local.date(), episode_time(local.date()), tzinfo=BERLIN)  # Slot-Test 14:00/16:00
    if first >= local + MIN_LEAD:
        return first
    earliest = local + MIN_LEAD
    hour = earliest.replace(minute=0, second=0, microsecond=0)
    if hour < earliest:  # auf die nächste volle Stunde aufrunden
        hour += timedelta(hours=1)
    if hour.date() == local.date() and hour.hour <= AUTOPILOT_LAST_HOUR:
        return hour
    return None


@dataclass
class AutopilotResult:
    acted: bool
    message: str
    ok: bool = True


def run_autopilot(settings, db: Database, channel, now: datetime) -> AutopilotResult:
    """Lücke heute → erstes Reserve-Video einplanen (umplanen per API bzw. hochladen mit Termin)."""
    from .notify import notify
    from .upload import to_utc_iso
    from .web.views import fmt_dt

    if covered := today_covered(db, channel.key, now):
        return AutopilotResult(False, f"Autopilot: heute erscheint schon #{covered.id}")
    slot_local = autopilot_slot(now)
    if slot_local is None:
        return AutopilotResult(False, "Autopilot: heute ist kein Termin bis 17:00 mehr möglich")
    candidates = reserve_candidates(db, channel.key, now)
    if not candidates:
        msg = (f"🛟 [{channel.key}] Heute ist nichts geplant und es gibt kein freigegebenes Reserve-Video – "
               "der Tag bleibt leer.")
        notify(settings, msg)
        return AutopilotResult(False, msg, ok=False)
    slot = to_utc_iso(slot_local)
    errors = []
    for t in candidates:
        title = (t.script or {}).get("title", t.title)
        try:
            if t.status == Status.HOCHGELADEN:
                from .ytsync import manage_client, reschedule, verify_publish_at
                yt = manage_client(channel)
                new = reschedule(db, yt, t.id, slot, now=now)
                seen = verify_publish_at(yt, t.youtube_id, new)
                if seen != new:
                    raise RuntimeError(f"Gegenprobe: YouTube meldet {seen} statt {new}")
            else:
                from .upload import run_uploads
                from .ytsync import safe_sync
                run_uploads(settings, db, channel, only=t.id, publish_at=slot, sync=safe_sync, now=now)
                if db.get(t.id).status != Status.HOCHGELADEN:
                    raise RuntimeError("Upload hat nicht geklappt (siehe Upload-Meldung)")
        except Exception as exc:
            log.exception("Autopilot #%s fehlgeschlagen", t.id)
            errors.append(f"#{t.id}: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        rest = len(candidates) - 1
        msg = (f"🛟 [{channel.key}] Reserve-Autopilot: Heute war nichts geplant. Es geht raus: #{t.id} „{title}“ "
               f"am {fmt_dt(slot)}. Reserve danach: {rest} {'Video' if rest == 1 else 'Videos'}.")
        if errors:
            msg += "\n⚠️ Vorher fehlgeschlagen: " + "; ".join(errors)
        notify(settings, msg)
        return AutopilotResult(True, msg)
    msg = f"🛟 [{channel.key}] Reserve-Autopilot fehlgeschlagen, heute erscheint nichts:\n" + "\n".join(errors)
    notify(settings, msg)
    return AutopilotResult(False, msg, ok=False)
