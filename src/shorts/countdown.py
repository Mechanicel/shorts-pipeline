"""Stil v4.1 „Countdown bis 2027“: tägliche Serie „Noch N Tage bis 2027“ (Start Di 01.12.2026 = 31).

- Jede Folge: eine Änderung zum 1.1.2027 (oder mit festem Datum 2027) bzw. eine Frist „bis 31.12. erledigen“,
  für Menschen ab 55. Themen werden vorab recherchiert und mit amtlicher Quelle angelegt (`countdown add`).
- Basis ist die v4-Tafel (12–13 s, Loop, Hook-Regel); oben ein fester Serienkopf mit der großen Zahl, alles in der
  Safe Zone (oben 8 %, rechts 140 px, unten 25 % frei).
- N = Tage vom Veröffentlichungstag (Europe/Berlin) bis 1.1.2027. Die Zahl steht nur im Bild, gesprochen wird sie nie.
  Ändert sich der Termin vor dem Upload, werden Zahl, Titel und Video neu gerendert; nach dem Upload wird gewarnt.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta

from .deadline import BERLIN
from .infotafel import V4_SYSTEM, _sub, v4_hook_problems
from .merkliste import MerklisteScript, cta_problems, layout_problems, narration_problems, text_limit_problems

STYLE_V41 = "v4.1-countdown"
TARGET = date(2027, 1, 1)
EPISODE_TIME = time(14, 0)
SERIES_FIRST, SERIES_LAST = date(2026, 12, 1), date(2026, 12, 31)
TITLE_PREFIX = "Noch {n} Tage bis 2027: "
PLAYLIST_TITLE = "Countdown 2027"
PLAYLIST_DESCRIPTION = ("Jeden Tag bis Silvester eine Änderung, die ab 2027 gilt – kurz, mit Quelle. "
                        "Keine Rechtsberatung.")
DISCLAIMER = "Keine Rechtsberatung. Alle Angaben ohne Gewähr, Stand bei Veröffentlichung."


def days_left(publish_iso: str) -> int:
    """Noch N Tage bis 2027, aus dem Veröffentlichungstag in Berlin (01.12. = 31, 31.12. = 1)."""
    day = datetime.fromisoformat(publish_iso.replace("Z", "+00:00")).astimezone(BERLIN).date()
    return (TARGET - day).days


SLOT_TEST_START = date(2026, 12, 16)  # Auftrag 13.12.2026: Countdown-/Tagesslot wechselt tageweise 16:00 / 14:00
SLOT_TEST_TIMES = (time(16, 0), time(14, 0))


def episode_time(day: date) -> time:
    """Uhrzeit des Tagesslots: vor dem Test 14:00, ab 16.12. abwechselnd 16:00 (Mi 16.), 14:00 (Do 17.), …"""
    if day < SLOT_TEST_START:
        return EPISODE_TIME
    return SLOT_TEST_TIMES[(day - SLOT_TEST_START).days % 2]


def slot_for(day: date) -> str:
    """Termin einer Folge (Berliner Zeit, Slot-Test beachtet) als UTC-ISO."""
    from .upload import to_utc_iso
    return to_utc_iso(datetime.combine(day, episode_time(day), tzinfo=BERLIN))


def compose_title(core: str, n: int) -> str:
    prefix = TITLE_PREFIX.format(n=n) if n != 1 else "Noch 1 Tag bis 2027: "
    return (prefix + core.strip())[:100]


def apply_countdown(script: dict, publish_iso: str) -> dict:
    """Zahl + Titel für einen Termin setzen (Kopie). title_core = Titel ohne Serienpräfix."""
    n = days_left(publish_iso)
    core = script.get("title_core") or script.get("title", "")
    return {**script, "countdown": n, "title_core": core, "title": compose_title(core, n),
            "countdown_date": datetime.fromisoformat(publish_iso.replace("Z", "+00:00")).astimezone(BERLIN)
            .date().isoformat()}


TEASER_TEXT = "Morgen: noch {n} Tage – folgen, damit du nichts verpasst"
TEASER_WORST = TEASER_TEXT.format(n=30)  # Layout-Prüfung: Teaser muss immer auf die Tafel passen


def teaser_text(n_today: int) -> str:
    """Teaser für die Folge von morgen (N-1). Am 31.12. (N=1) gibt es kein Morgen mehr."""
    nxt = n_today - 1
    if nxt < 1:
        return ""
    return TEASER_TEXT.format(n=nxt).replace("noch 1 Tage", "noch 1 Tag")


def episode_tomorrow(planned: list, topic_id: int, publish_iso: str):
    """Geplante Countdown-Folge am Tag nach publish_iso (Berlin) oder None. planned = db.planned_topics(channel)."""
    day = datetime.fromisoformat(publish_iso.replace("Z", "+00:00")).astimezone(BERLIN).date()
    for t in planned:
        if t.id == topic_id or t.style_pick != "v4.1" or t.status == "fehler" or not t.publish_at:
            continue
        if datetime.fromisoformat(t.publish_at.replace("Z", "+00:00")).astimezone(BERLIN).date() == day + timedelta(1):
            return t
    return None


TEASER_ENABLED = False  # Auftrag 13.12.2026: Teaser raus (27 % angesehen mit vs. 36 % ohne, weniger Abos)


def apply_teaser(script: dict, planned: list, topic_id: int, publish_iso: str | None) -> dict:
    """Teaser nur, wenn morgen eine Folge geplant ist (sonst leer). Ergebnis getrennt auswertbar (script['teaser']).
    Seit 13.12.2026 abgeschaltet (TEASER_ENABLED) – Funktion bleibt für die Auswertung alter Folgen."""
    if not TEASER_ENABLED:
        return {**script, "teaser": "", "teaser_next_id": None}
    nxt = episode_tomorrow(planned, topic_id, publish_iso) if publish_iso else None
    n = script.get("countdown")
    text = teaser_text(int(n)) if nxt is not None and n is not None else ""
    return {**script, "teaser": text, "teaser_next_id": nxt.id if nxt is not None else None}


V41_SYSTEM = _sub(V4_SYSTEM, "\nMetadata:\n", """
Series: this is one episode of the daily series "Noch N Tage bis 2027". The board shows the countdown number in a \
small badge – NEVER say the number or "noch … Tage" in the narration. Only use changes that take effect on \
1 January 2027 (or on a fixed date in 2027) or deadlines that must be met by 31 December 2026; otherwise discard \
with discard_reason starting "Kein Countdown-Thema". Keep it to 3–4 items so the board fits the safe zone.

Metadata:
""")
_TITLE_LINE = re.search(r"^- title: .*$", V41_SYSTEM, re.MULTILINE)
if _TITLE_LINE is None:  # v3-Prompt geändert → bewusst nachziehen
    raise RuntimeError("V41-Prompt: Titelzeile nicht gefunden")
V41_SYSTEM = V41_SYSTEM.replace(_TITLE_LINE.group(0), (
    "- title: \"<Thema> – <konkreter Nutzen>\" WITHOUT the series prefix (it is added automatically), max. 75 "
    "characters, official search term first, e.g. \"Mütterrente III – mehr Rente für Kinder vor 1992\". Promise "
    "nothing the board does not show."))
TITLE_CORE_MAX = 100 - len("Noch 31 Tage bis 2027: ")


def validate_v41(s: MerklisteScript) -> list[str]:
    """Wie v4, aber Layout mit Serienkopf in der Safe Zone und Titel ohne Präfix."""
    if s.discard or not s.list_possible:
        return []
    problems = text_limit_problems(s) + narration_problems(s.narration) + cta_problems(s.cta)
    problems += v4_hook_problems(s.narration)
    if len(s.title) > TITLE_CORE_MAX:
        problems.append(f"Titel hat {len(s.title)} Zeichen, max. {TITLE_CORE_MAX} (Präfix kommt dazu).")
    if s.title.lower().startswith("noch "):
        problems.append("Titel ohne 'Noch N Tage bis 2027' schreiben – das Präfix wird automatisch ergänzt.")
    if re.search(r"\bnoch\s+\d+\s+tag|tage?\s+bis\s+2027", s.narration, re.IGNORECASE):
        problems.append("Die Countdown-Zahl darf nicht gesprochen werden.")
    if not problems:
        problems += layout_problems({**s.model_dump(), "countdown": 31,
                                     **({"teaser": TEASER_WORST} if TEASER_ENABLED else {})})
    return problems


def script_json_v41(s: MerklisteScript, publish_iso: str | None, sources: list[str]) -> dict:
    from .infotafel import hook_target
    data = s.model_dump()
    data["style"] = STYLE_V41
    data["hook_target"] = hook_target(s.narration)
    data["title_core"] = s.title
    data["sources"] = sources
    return apply_countdown(data, publish_iso) if publish_iso else data


def description_v41(script: dict, primary_url: str, credit: str | None) -> str:
    from .merkliste import STATUS_EMOJI
    lines = [script.get("description", "").strip(), ""]
    if script.get("date_label"):
        lines.append(f"Stichtag: {script['date_label']}")
    for it in script.get("items", []):
        change = f"{it['old_value']} → {it['new_value']}" if it.get("old_value") else it.get("new_value", "")
        note = f" ({it['note']})" if it.get("note") else ""
        lines.append(f"{STATUS_EMOJI.get(it.get('status'), '•')} {it.get('label')}: {change}{note} – {it.get('status')}")
    sources = list(dict.fromkeys([primary_url] + list(script.get("sources") or [])))
    lines += ["", "Quellen:" if len(sources) > 1 else "Quelle:"] + sources
    if credit:
        lines.append(credit)
    lines += ["", f"Serie „{PLAYLIST_TITLE}“: jeden Tag um 14 Uhr eine Änderung für 2027.", DISCLAIMER]
    return "\n".join(lines)


def series_days(planned_dates: set[date], first: date = SERIES_FIRST, last: date = SERIES_LAST) -> list[date]:
    """Serientage ohne geplante Folge (für die Recherche-Planung)."""
    out, d = [], first
    while d <= last:
        if d not in planned_dates:
            out.append(d)
        d += timedelta(days=1)
    return out


def loads_sources(value: str | None) -> list[str]:
    try:
        return [u for u in json.loads(value or "[]") if isinstance(u, str)]
    except ValueError:
        return []
