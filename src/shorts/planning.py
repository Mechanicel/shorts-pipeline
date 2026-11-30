"""Planung je Video (Webinterface „Videos → Geplant“, Freigabe) und Verwerfen.

- Termin frei wählbar (Datum + Uhrzeit, Europe/Berlin). Pflicht: in der Zukunft (≥ 15 min), keine zwei Videos in
  derselben Minute. Warnungen (erlaubt): außerhalb des Fensters (Standard 10–17 Uhr), zweites Video am selben Tag,
  Countdown-Zahl ändert sich, Frist zu knapp.
- Freigegeben, noch nicht hochgeladen → Termin nur in der DB (gilt beim Upload). Schon hochgeladen (privat) →
  publishAt per API (CLI `reschedule`/`swap`, damit es als Job mit Log läuft). Öffentliche Videos: nie.
- Verwerfen: Status „verworfen“, Termin frei, Thema gesperrt (zählt als behandelt für die Dubletten-Prüfung),
  kein Hard-Delete. Privat auf YouTube → nur nach Bestätigung löschen (videos.delete). Öffentlich → nie löschen.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .db import Database, Status, Topic
from .deadline import BERLIN, LEAD_DAYS, deadline_of

MIN_FUTURE = timedelta(minutes=15)
DISCARD_REASONS = {"passt_nicht": "Thema passt nicht", "duplikat": "Duplikat", "schlecht": "schlecht",
                   "": "ohne Grund"}
OPERATOR_DISCARD = "Verworfen (Betreiber)"


@dataclass
class Check:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def parse_local(value: str) -> datetime:
    """'2026-12-07T14:30' (datetime-local, Berlin) → aware datetime in UTC."""
    local = datetime.strptime(value.strip().replace(" ", "T")[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=BERLIN)
    return local.astimezone(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_value(iso: str | None) -> str:
    """UTC-ISO → Wert für <input type=datetime-local> in Berliner Zeit."""
    if not iso:
        return ""
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(BERLIN).strftime("%Y-%m-%dT%H:%M")


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def check_target(db: Database, topic: Topic, when: datetime, plan: dict, now: datetime,
                 ignore: set[int] | None = None) -> Check:
    """Prüft einen Wunschtermin. ignore: Themen, die gleichzeitig verschoben werden (Tauschen)."""
    c = Check()
    ignore = (ignore or set()) | {topic.id}
    if topic.status == Status.HOCHGELADEN and topic.yt_visibility == "öffentlich":
        c.errors.append("Schon öffentlich – der Termin lässt sich nicht mehr ändern")
        return c
    if topic.status not in (Status.FREIGEGEBEN, Status.HOCHGELADEN):
        c.errors.append("Termine gibt es erst nach der Freigabe")
        return c
    if when < now + MIN_FUTURE:
        c.errors.append("Der Termin muss mindestens 15 Minuten in der Zukunft liegen")
    minute = to_iso(when)[:16]
    day = when.astimezone(BERLIN).date()
    for other in db.planned_topics(topic.channel):
        if other.id in ignore or not other.publish_at:
            continue
        if other.publish_at[:16] == minute:
            c.errors.append(f"#{other.id} hat schon genau diesen Termin")
        elif _dt(other.publish_at).astimezone(BERLIN).date() == day:
            c.warnings.append(f"Am selben Tag ist schon #{other.id} geplant")
    hm = when.astimezone(BERLIN).strftime("%H:%M")
    if not plan["window_from"] <= hm <= plan["window_to"]:
        c.warnings.append(f"{hm} liegt außerhalb des Fensters {plan['window_from']}–{plan['window_to']}")
    if dl := deadline_of(topic.script, now.astimezone(BERLIN).date()):
        if day > dl.latest_publish_day:
            c.warnings.append(f"{dl.kind} {dl.day:%d.%m.} – weniger als {LEAD_DAYS} Tage Vorlauf")
    s = topic.script or {}
    if s.get("style") == "v4.1-countdown":
        from .countdown import days_left
        n = days_left(to_iso(when))
        if n != s.get("rendered_countdown", s.get("countdown")):
            if topic.status == Status.HOCHGELADEN:
                c.errors.append(f"Countdown-Folge zeigt „Noch {s.get('countdown')} Tage“, der Termin ergäbe {n} – "
                                "hochgeladene Folge müsste neu gerendert und neu hochgeladen werden")
            else:
                c.warnings.append(f"Countdown-Zahl wird {n} – Titel und Video werden beim Upload neu gerendert")
    return c


def apply_local(db: Database, topic: Topic, when: datetime) -> None:
    """Freigegeben, noch nicht hochgeladen: Termin in der DB (gilt beim Upload). Countdown: Zahl/Titel nachziehen."""
    iso = to_iso(when)
    fields: dict = {"publish_at": iso}
    s = topic.script or {}
    if s.get("style") == "v4.1-countdown":
        from .countdown import apply_countdown
        fields["script_json"] = json.dumps(apply_countdown(s, iso), ensure_ascii=False, indent=2)
    db.update_fields(topic.id, **fields)


def planned_list(db: Database, channel: str, now: datetime) -> list[Topic]:
    """Alle künftigen Termine (hochgeladen-privat und freigegeben mit Termin), aufsteigend."""
    return db.planned_topics(channel, after=to_iso(now))


def neighbour(db: Database, topic_id: int, direction: str, now: datetime) -> Topic | None:
    """Vorheriger („up“) bzw. nächster („down“) Termin für ↑/↓."""
    topic = db.get(topic_id)
    items = planned_list(db, topic.channel, now)
    ids = [t.id for t in items]
    if topic_id not in ids:
        return None
    i = ids.index(topic_id) + (-1 if direction == "up" else 1)
    return items[i] if 0 <= i < len(items) else None


def check_swap(db: Database, a: Topic, b: Topic, plan: dict, now: datetime) -> Check:
    c = Check()
    if not (a.publish_at and b.publish_at):
        c.errors.append("Beide Videos brauchen einen Termin")
        return c
    for x, target in ((a, b.publish_at), (b, a.publish_at)):
        r = check_target(db, x, _dt(target), plan, now, ignore={a.id, b.id})
        c.errors += [f"#{x.id}: {e}" for e in r.errors]
        c.warnings += [f"#{x.id}: {w}" for w in r.warnings if "außerhalb" not in w]
    return c


def needs_api(topic: Topic) -> bool:
    return topic.status == Status.HOCHGELADEN and bool(topic.youtube_id)


# ------------------------------------------------------------------ Verwerfen
@dataclass(frozen=True)
class DiscardPlan:
    allowed: bool
    youtube_delete: bool      # privat auf YouTube → nach Bestätigung löschen
    reason: str               # warum nicht erlaubt


def discard_plan(topic: Topic) -> DiscardPlan:
    if topic.status in (Status.VERWORFEN, Status.ABGELEHNT):
        return DiscardPlan(False, False, "schon verworfen bzw. abgelehnt")
    if topic.status == Status.HOCHGELADEN:
        if topic.yt_visibility == "öffentlich":
            return DiscardPlan(False, False, "öffentlich – wird nie automatisch gelöscht, bitte in Studio entscheiden")
        if topic.yt_visibility == "gelöscht":
            return DiscardPlan(True, False, "")
        return DiscardPlan(True, bool(topic.youtube_id), "")
    if topic.status in (Status.SKRIPT, Status.PAKET):
        return DiscardPlan(False, False, "gerade in Arbeit bzw. Paket gesendet")
    return DiscardPlan(True, False, "")


def discard(db: Database, topic_id: int, reason_key: str, youtube=None, confirmed_id: str = "") -> Topic:
    """Verwirft ein Thema/Video. Privat hochgeladen: youtube (Client) + confirmed_id == youtube_id nötig."""
    topic = db.get(topic_id)
    plan = discard_plan(topic)
    if not plan.allowed:
        raise ValueError(f"#{topic_id}: {plan.reason}")
    reason = DISCARD_REASONS.get(reason_key, reason_key or "ohne Grund")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    extra: dict = {}
    if plan.youtube_delete:
        if youtube is None or confirmed_id != topic.youtube_id:
            raise ValueError(f"#{topic_id}: Löschen auf YouTube nicht bestätigt (Titel und ID prüfen)")
        resp = youtube.videos().list(part="status", id=topic.youtube_id).execute()
        items = resp.get("items", [])
        if items and items[0]["status"].get("privacyStatus") == "public":  # letzte Sicherung: nie öffentlich löschen
            db.update_fields(topic_id, touch=False, yt_visibility="öffentlich")
            raise ValueError(f"#{topic_id} ist inzwischen öffentlich – nicht gelöscht")
        if items:
            youtube.videos().delete(id=topic.youtube_id).execute()
        extra = {"yt_visibility": "gelöscht", "yt_deleted_at": now_iso}
    note = ((topic.note + "\n") if topic.note else "") + f"{OPERATOR_DISCARD}: {reason} ({now_iso})"
    return db.transition(topic_id, Status.VERWORFEN, publish_at=None, note=note, **extra)
