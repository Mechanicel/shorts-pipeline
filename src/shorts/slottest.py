"""Test Shorts-Uhrzeit 14:00 gegen 16:00 (Auftrag 13.12.2026, Studio: Zuschauer-Spitze 17–19 Uhr).

Ab 16.12.2026 wechselt der Tagesslot (Countdown, Reserve-Autopilot) tageweise: 16:00, 14:00, 16:00, … (siehe
countdown.episode_time). Der 11:00-Slot bleibt. Ausgewertet wird nach der tatsächlichen Veröffentlichungszeit
(yt_published_at, Berlin): angesehen vs. weggewischt, Aufrufe nach 72 h, Kommentare. Ab VERDICT_AT Videos mit
72-h-Wert kommt einmal ein kurzes Fazit per Telegram.
"""
from __future__ import annotations

from datetime import datetime

from .analytics import group_summary
from .countdown import SLOT_TEST_START
from .db import Database, Status
from .deadline import BERLIN

GROUPS = {14: "14:00", 16: "16:00"}
VERDICT_AT = 10


def slot_hour(topic) -> int | None:
    """Stunde der Veröffentlichung (Berlin), nur 14/16 Uhr ab Teststart; sonst None."""
    if not topic.yt_published_at:
        return None
    local = datetime.fromisoformat(topic.yt_published_at.replace("Z", "+00:00")).astimezone(BERLIN)
    if local.date() < SLOT_TEST_START or local.hour not in GROUPS or local.minute > 10:
        return None
    return local.hour


def comparison(db: Database, channel: str, stats: dict[int, dict]) -> list[dict]:
    groups: dict[int, list] = {h: [] for h in GROUPS}
    for t in db.by_status(Status.HOCHGELADEN, channel):
        if t.yt_visibility == "öffentlich" and (h := slot_hour(t)) is not None:
            groups[h].append(t)
    out = []
    for h, topics in groups.items():
        g = group_summary(topics, stats)
        views = sum((stats.get(t.id, {}).get("views") or 0) for t in topics)
        comments = sum((stats.get(t.id, {}).get("comments") or 0) for t in topics)
        g["comments_per_1000"] = comments / views * 1000 if views else None
        out.append({"variant": GROUPS[h], **g})
    return out


def verdict_text(rows: list[dict]) -> str:
    def fmt(v, unit=""):
        return "–" if v is None else (f"{v:.0f}{unit}" if unit != "k" else f"{v:.1f}".replace(".", ","))
    lines = ["⏰ Slot-Test 14:00 vs. 16:00 – Fazit nach 10 Videos"]
    for r in rows:
        lines.append(f"{r['variant']}: {r['videos']} Videos · angesehen {fmt(r['avg_rate'], ' %')} · Aufrufe 72 h "
                     f"{fmt(r['avg_72h'])} · Kommentare/1.000 {fmt(r['comments_per_1000'], 'k')}")
    a, b = rows
    if a["avg_72h"] and b["avg_72h"]:
        better = a if a["avg_72h"] > b["avg_72h"] else b
        diff = abs(a["avg_72h"] - b["avg_72h"]) / min(a["avg_72h"], b["avg_72h"]) * 100
        lines.append(f"Mehr Aufrufe nach 72 h: {better['variant']} (+{diff:.0f} %). Bei so wenigen Videos nur ein "
                     "Hinweis, kein Beweis.")
    return "\n".join(lines)


def maybe_send_verdict(db: Database, settings, channel: str) -> bool:
    """Einmalig, sobald zusammen ≥ VERDICT_AT Test-Videos einen 72-h-Wert haben."""
    if db.get_setting(f"slottest_verdict_{channel}"):
        return False
    from .analytics import latest_stats
    from .notify import notify
    rows = comparison(db, channel, latest_stats(db))
    if sum(r["with_72h"] for r in rows) < VERDICT_AT:
        return False
    notify(settings, verdict_text(rows))
    db.set_setting(f"slottest_verdict_{channel}", datetime.now().isoformat(timespec="seconds"))
    return True
