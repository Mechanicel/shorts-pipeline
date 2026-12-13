"""Zeitplan (im Webinterface änderbar, in SQLite gespeichert) + APScheduler im Web-Dienst."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from ..config import ChannelConfig
from ..db import Database
from ..upload import BERLIN, parse_slot

log = logging.getLogger(__name__)

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_LABELS = dict(zip(DAYS, ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]))
CHECK_TIME = "12:00"  # täglich: Abgleich + Vorrats-Prüfung + Analytics (Job „check-public“)
REPLIES_EVENING = "19:00"  # zweite Sammelnachricht Antwort-Entwürfe (die erste kommt mit check-public 12:00)
SYNC_MINUTE = 7      # stündlicher YouTube-Abgleich (im Web-Prozess, ohne Eintrag unter Jobs)
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# Planung (seit 30.11.2026): ein Video pro Tag zur Standard-Uhrzeit, Termine je Video frei wählbar.
# Vorschläge liegen im Fenster 10–17 Uhr; außerhalb wird gewarnt, aber erlaubt.
DEFAULT_PLAN = {"time": "14:00", "window_from": "10:00", "window_to": "17:00", "days": list(DAYS),
                # Langvideo (Auftrag 13.12.2026, Studio: Spitze 17–19 Uhr, So 16–20 Uhr): Standard So 15:30, Ausweich Di/Do
                "longform_day": "sun", "longform_time": "15:30", "longform_alt": ["tue", "thu"]}


def longform_taken(data_dir) -> set[str]:
    """Belegte Langvideo-Termine ('JJJJ-MM-TT HH:MM' Berlin) aus data/longform/*/upload.json."""
    import json
    from datetime import datetime
    from pathlib import Path
    out = set()
    for f in Path(data_dir, "longform").glob("*/upload.json"):
        try:
            iso = json.loads(f.read_text()).get("publish_at")
        except ValueError:
            continue
        if iso:
            out.add(datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(BERLIN).strftime("%Y-%m-%d %H:%M"))
    return out


def next_longform_slots(plan: dict[str, Any], now, taken: set[str] | None = None, n: int = 3) -> list:
    """Nächste Langvideo-Termine (Berlin, ≥ 2 h Vorlauf): erst der Standardtag, dann die Ausweichtage."""
    from datetime import datetime, timedelta
    hh, mm = (int(x) for x in plan.get("longform_time", "15:30").split(":"))
    days = [plan.get("longform_day", "sun")] + [d for d in plan.get("longform_alt", []) if d != plan.get("longform_day")]
    local = now.astimezone(BERLIN)
    out = []
    for day in days:
        for k in range(0, 15):
            cand = (local + timedelta(days=k)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if DAYS[cand.weekday()] != day or cand < local + timedelta(hours=2):
                continue
            if taken and cand.strftime("%Y-%m-%d %H:%M") in taken:
                continue
            out.append(cand)
            break
    return sorted(out)[:n] if out else []


def plan_slots(plan: dict[str, Any]) -> list[str]:
    """Planung → Wochenslots im alten Format ('Mon 14:00'), damit Upload/Timeline unverändert bleiben."""
    names = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}
    return [f"{names[d]} {plan['time']}" for d in DAYS if d in plan["days"]]


def default_schedule(channel: ChannelConfig) -> dict[str, Any]:
    # Entspricht den bisherigen systemd-Timern, aber AUS, bis diese deaktiviert sind (sonst doppelte Läufe)
    plan = dict(DEFAULT_PLAN, days=list(DEFAULT_PLAN["days"]))
    return {
        "pipeline": {"enabled": False, "days": ["sun"], "time": "06:00", "limit": channel.max_videos_per_run},
        "upload": {"enabled": False, "time": "09:30"},
        "plan": plan,
        "publish_slots": plan_slots(plan),
    }


def load_schedule(db: Database, channel: ChannelConfig) -> dict[str, Any]:
    stored = db.get_setting(f"schedule_{channel.key}")
    sched = default_schedule(channel)
    if stored:
        for k in ("pipeline", "upload", "plan"):
            sched[k].update(stored.get(k, {}))
    sched["publish_slots"] = plan_slots(sched["plan"])  # feste Wochenslots gibt es nicht mehr
    return sched


def outside_window(local_hm: str, plan: dict[str, Any]) -> bool:
    """'HH:MM' außerhalb des Planungsfensters?"""
    return not plan["window_from"] <= local_hm <= plan["window_to"]


def validate_schedule(s: dict[str, Any]) -> list[str]:
    problems = []
    p, u = s["pipeline"], s["upload"]
    if not p["days"] or any(d not in DAYS for d in p["days"]):
        problems.append("Videos erstellen: mindestens einen Wochentag wählen.")
    for name, t in (("Videos erstellen", p["time"]), ("Upload", u["time"])):
        if not _TIME.match(t or ""):
            problems.append(f"{name}: Uhrzeit im Format HH:MM angeben.")
    if not 1 <= int(p["limit"]) <= 20:
        problems.append("Videos pro Lauf: 1–20.")
    plan = s["plan"]
    for name, t in (("Standard-Uhrzeit", plan["time"]), ("Fenster von", plan["window_from"]),
                    ("Fenster bis", plan["window_to"])):
        if not _TIME.match(t or ""):
            problems.append(f"Veröffentlichung: {name} im Format HH:MM angeben.")
    if not plan["days"] or any(d not in DAYS for d in plan["days"]):
        problems.append("Veröffentlichung: mindestens einen Wochentag wählen.")
    if plan.get("longform_day") not in DAYS or any(d not in DAYS for d in plan.get("longform_alt", [])):
        problems.append("Langvideo: Wochentag ungültig.")
    if not _TIME.match(plan.get("longform_time") or ""):
        problems.append("Langvideo: Uhrzeit im Format HH:MM angeben.")
    if not problems and plan["window_from"] >= plan["window_to"]:
        problems.append("Veröffentlichung: Fenster „von“ muss vor „bis“ liegen.")
    s["publish_slots"] = plan_slots(plan)
    for slot in s["publish_slots"]:
        try:
            parse_slot(slot)
        except Exception:
            problems.append(f"Termin '{slot}' ungültig.")
    return problems


def save_schedule(db: Database, channel: ChannelConfig, s: dict[str, Any]) -> list[str]:
    problems = validate_schedule(s)
    if not problems:
        db.set_setting(f"schedule_{channel.key}", s)
    return problems


def trigger_for(days: list[str], time: str) -> CronTrigger:
    h, m = time.split(":")
    return CronTrigger(day_of_week=",".join(days), hour=int(h), minute=int(m), timezone=BERLIN)


class Scheduler:
    """Plant pipeline/upload gemäß gespeichertem Zeitplan; startet sie über den JobRunner."""

    def __init__(self, db_factory: Callable[[], Database], channel: ChannelConfig,
                 launch: Callable[[str, list[str], str], Any]) -> None:
        self._db_factory, self._channel, self._launch = db_factory, channel, launch
        self._sched = BackgroundScheduler(timezone=BERLIN)

    def start(self) -> None:
        self._sched.start()
        self.apply()

    def shutdown(self) -> None:
        self._sched.shutdown(wait=False)

    def apply(self) -> None:
        """Jobs nach (geändertem) Zeitplan neu anlegen."""
        s = load_schedule(self._db_factory(), self._channel)
        self._sched.remove_all_jobs()
        ch = self._channel.key
        if s["pipeline"]["enabled"]:
            self._sched.add_job(self._launch, trigger_for(s["pipeline"]["days"], s["pipeline"]["time"]),
                                args=["pipeline", ["pipeline", "--channel", ch, "--limit", str(s["pipeline"]["limit"])],
                                      "zeitplan"], id="pipeline", misfire_grace_time=3600, coalesce=True)
        if s["upload"]["enabled"]:
            self._sched.add_job(self._launch, trigger_for(DAYS, s["upload"]["time"]),
                                args=["upload", ["upload", "--channel", ch, "--scheduled"], "zeitplan"],
                                id="upload", misfire_grace_time=3600, coalesce=True)
        # Sichtbarkeit täglich abgleichen – nur lesend, daher unabhängig vom Zeitplan-Schalter
        self._sched.add_job(self._launch, trigger_for(DAYS, CHECK_TIME),
                            args=["check-public", ["check-public", "--channel", ch], "zeitplan"],
                            id="check-public", misfire_grace_time=3600, coalesce=True)
        # Antwort-Entwürfe: 12:00 läuft mit check-public, 19:00 eigener Lauf (Auftrag 13.12.2026)
        self._sched.add_job(self._launch, trigger_for(DAYS, REPLIES_EVENING),
                            args=["comments", ["comments", "replies", "--channel", ch], "zeitplan"],
                            id="comments-replies", misfire_grace_time=3600, coalesce=True)
        # Stündlich YouTube → DB (Status, Termine aus Studio) – leise, Ergebnis in app_settings ytsync_<kanal>
        self._sched.add_job(self._sync, CronTrigger(minute=SYNC_MINUTE, timezone=BERLIN), id="yt-sync",
                            misfire_grace_time=1800, coalesce=True, max_instances=1)
        log.info("Zeitplan angewendet: %s", self.next_runs())

    def _sync(self) -> None:
        from ..ytsync import safe_sync
        db = self._db_factory()
        try:
            safe_sync(db, self._channel)
        finally:
            db.close()

    def next_runs(self) -> dict[str, str]:
        """Nächste Läufe (deutscher Wochentag); leer, solange der Scheduler nicht läuft."""
        out = {}
        for j in self._sched.get_jobs():
            nrt = getattr(j, "next_run_time", None)  # erst nach start() gesetzt
            if nrt:
                local = nrt.astimezone(BERLIN)
                out[j.id] = f"{DAY_LABELS[DAYS[local.weekday()]]} {local:%d.%m. %H:%M}"
        return out
