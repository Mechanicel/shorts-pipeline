"""Aufbereitung der Daten für die einzelnen Seiten (Heute, Freigabe, Videos, Statistik, Jobs).

Bewusst ohne FastAPI-Abhängigkeiten, damit die Logik (Reiter, Sortierung, Klartext-Fehler, Diagramm) testbar ist.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape

from .. import styles as _styles
from ..db import Database, Status, Topic
from ..upload import BERLIN, WOCHENTAGE, upcoming_free_slots

# Anzeigenamen und Farben kommen aus dem Stil-Register (shorts/styles)
STYLE_SHORT = {s.db_value: s.key for s in _styles.registry().values()}   # "v3-merkliste" → "v3"
STYLE_LONG = {s.db_value: s.label for s in _styles.registry().values()}  # "v3-merkliste" → "v3 · Merkliste"
STYLE_COLORS = {s.key: s.color for s in _styles.registry().values()}    # "v3" → Diagrammfarbe


# ------------------------------------------------------------------ Datum
def parse_iso(iso: str | None) -> datetime | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_dt(iso: str | None, with_time: bool = True) -> str:
    """Ein Format überall: 'Mo 23.11., 17:00'."""
    dt = parse_iso(iso)
    if not dt:
        return "–"
    local = dt.astimezone(BERLIN)
    day = f"{WOCHENTAGE[local.weekday()]} {local:%d.%m.}"
    return f"{day}, {local:%H:%M}" if with_time else day


def fmt_rel(iso: str | None, now: datetime | None = None) -> str:
    """Relative Angabe als Zusatz: 'heute', 'morgen', 'in 2 Tagen', 'vor 3 Tagen'."""
    dt = parse_iso(iso)
    if not dt:
        return ""
    now = now or datetime.now(timezone.utc)
    days = (dt.astimezone(BERLIN).date() - now.astimezone(BERLIN).date()).days
    if days == 0:
        return "heute"
    if days == 1:
        return "morgen"
    if days == -1:
        return "gestern"
    return f"in {days} Tagen" if days > 0 else f"vor {-days} Tagen"


def style_key(topic: Topic) -> str:
    return _styles.of_topic(topic).db_value


# ------------------------------------------------------------------ Status (eine Quelle für alle Badges)
def video_state(topic: Topic, now: datetime) -> str:
    """Einheitlicher Anzeige-Status eines Themas/Videos."""
    if topic.yt_visibility == "gelöscht":
        return "gelöscht"
    if topic.status == Status.HOCHGELADEN:
        if topic.yt_visibility == "öffentlich":
            return "öffentlich"
        when = parse_iso(topic.publish_at)
        if topic.yt_visibility is None and when and when <= now:  # noch nie abgeglichen, Termin vorbei
            return "öffentlich"
        if topic.yt_visibility in ("privat", "nicht gelistet") and not when:
            return "privat"   # ohne Termin (in Studio zurückgenommen)
        return "geplant"
    return {Status.NEU: "neu", Status.SKRIPT: "in Arbeit", Status.VIDEO: "wartet", Status.WARTET: "wartet",
            Status.FREIGEGEBEN: "freigegeben", Status.PAKET: "Paket gesendet", Status.ABGELEHNT: "abgelehnt",
            Status.VERWORFEN: "verworfen", Status.FEHLER: "Fehler"}.get(topic.status, str(topic.status))


# ------------------------------------------------------------------ Fehler in Klartext
_ERRORS = [
    (r"Erster Satz spricht nicht mit 'du' an", "Der erste Satz spricht den Zuschauer nicht direkt an."),
    (r"Erster Satz hat (\d+) Wörter", r"Der erste Satz ist zu lang (\1 Wörter, erlaubt sind 8)."),
    (r"Erster Satz beginnt mit einer Datums", "Der erste Satz beginnt mit einem Datum statt mit dem Nutzen."),
    (r"Zweiter Satz beginnt mit Behörde", "Der zweite Satz beginnt mit der Behörde statt mit der Änderung."),
    (r"Sprechtext hat (\d+) Wörter, erlaubt sind? (\d+)–(\d+)", r"Der Sprechtext hat \1 Wörter, erlaubt sind \2–\3."),
    (r"Tafel um (\d+) px zu hoch", r"Die Merkliste passt nicht auf den Bildschirm (\1 px zu hoch)."),
    (r"Videodatei fehlt", "Die Videodatei fehlt auf dem Server."),
    (r"Sprechtext zu lang für v3", "Der Sprechtext ist für eine Merkliste zu lang."),
    (r"quotaExceeded|uploadLimitExceeded", "YouTube hat das Tageskontingent erreicht."),
    (r"HTTPStatusError.*404", "Die Quelle ist nicht mehr erreichbar (404)."),
    (r"(Timeout|TimeoutError|ReadTimeout|APITimeoutError)", "Zeitüberschreitung bei einem externen Dienst."),
    (r"(ConnectError|APIConnectionError)", "Keine Verbindung zu einem externen Dienst."),
    (r"refusal|abgelehnt \(refusal\)", "Claude hat die Anfrage abgelehnt."),
]
_STAGE = re.compile(r"^#\d+\s+(Skript|Render|Upload)\b", re.IGNORECASE)


@dataclass
class PlainError:
    text: str
    detail: str


def humanize_error(note: str | None) -> PlainError:
    """'#6 Skript: RuntimeError: Skript ungültig: Erster Satz …' → 'Skript abgelehnt: Der erste Satz …'."""
    raw = (note or "").strip()
    stage = (m.group(1).capitalize() if (m := _STAGE.match(raw)) else
             "Upload" if raw.startswith("Upload") else "")
    prefix = {"Skript": "Skript abgelehnt", "Render": "Video konnte nicht erzeugt werden",
              "Upload": "Upload fehlgeschlagen"}.get(stage, "Fehler")
    for pattern, text in _ERRORS:
        if m := re.search(pattern, raw):
            return PlainError(f"{prefix}: {m.expand(text)}", raw)
    short = re.sub(r"^#\d+\s+\w+:\s*", "", raw)
    short = re.sub(r"^[A-Za-z]+(Error|Exception):\s*", "", short)
    return PlainError(f"{prefix}: {short[:160]}" if short else prefix, raw)


# ------------------------------------------------------------------ Heute
@dataclass
class TimelineRow:
    slot: str
    when: str
    rel: str
    topic: Topic | None
    style: str = ""
    state: str = "frei"
    is_next: bool = False
    studio: bool = False      # Termin in YouTube Studio geändert (kurz markiert)


def timeline(db: Database, channel: str, slots: list[str], now: datetime, n: int = 7) -> list[TimelineRow]:
    """Die nächsten n Termine: geplante Videos (Termin aus YouTube, auch außerhalb des Wochenplans) und freie
    Plätze aus dem Wochenplan. Öffentliche und gelöschte Videos erscheinen hier nie."""
    from ..ytsync import studio_marked
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    planned = db.planned_topics(channel, after=now_iso)
    taken = {t.publish_at for t in planned}
    free = upcoming_free_slots(slots, taken, now, n) if slots else []
    entries: list[tuple[str, Topic | None]] = [(t.publish_at, t) for t in planned] + [(f, None) for f in free]
    entries.sort(key=lambda e: (e[0], e[1] is None))
    rows = []
    for slot, t in entries[:n]:
        rows.append(TimelineRow(slot, fmt_dt(slot), fmt_rel(slot, now), t,
                                STYLE_SHORT.get(style_key(t), "") if t else "",
                                video_state(t, now) if t else "frei", studio=bool(t and studio_marked(t, now))))
    if rows:
        rows[0].is_next = True
    return rows


@dataclass
class Attention:
    kind: str                 # fehler | frist | vorrat | sperre | stil
    text: str
    detail: str = ""
    topic_id: int | None = None
    title: str = ""
    topic: Topic | None = None  # für Aktionen (Verwerfen-Dialog)


def old_style_videos(db: Database, channel: str, kept: set[int]) -> list[Topic]:
    """Videos im alten Stil v2 im Vorrat (noch nicht öffentlich) – Betreiber entscheidet: behalten/neu/verwerfen."""
    out = []
    for status in (Status.VIDEO, Status.WARTET, Status.FREIGEGEBEN, Status.HOCHGELADEN):
        for t in db.by_status(status, channel):
            if style_key(t) == "v2-hook-frame0" and t.id not in kept and t.yt_visibility not in ("öffentlich",
                                                                                                 "gelöscht"):
                out.append(t)
    return out


def needs_attention(failed: list[Topic], deadline_warnings: list[tuple[Topic, str]], stock_text: str | None,
                    block_text: str | None, old_style: list[Topic] | None = None) -> list[Attention]:
    out = []
    for t in old_style or []:
        out.append(Attention("stil", "Alter Stil v2 im Vorrat – behalten, neu als v4 erzeugen oder verwerfen",
                             topic_id=t.id, title=(t.script or {}).get("title", t.title), topic=t))
    for t in failed:
        e = humanize_error(t.note)
        out.append(Attention("fehler", e.text, e.detail, t.id, (t.script or {}).get("title", t.title), t))
    for t, warning in deadline_warnings:
        out.append(Attention("frist", warning, topic_id=t.id, title=(t.script or {}).get("title", t.title)))
    if stock_text:
        out.append(Attention("vorrat", stock_text))
    if block_text:
        out.append(Attention("sperre", block_text))
    return out


def views_last_days(db: Database, days: int = 7, today: datetime | None = None, channel: str | None = None) -> int | None:
    """Aufrufe der letzten N Tage aus den täglichen Gesamtständen (yt_stats): aktueller Stand minus Stand vor N
    Tagen je Video. None, wenn noch keine Analytics-Daten vorliegen."""
    from ..analytics import ensure_schema
    ensure_schema(db)
    today = today or datetime.now(timezone.utc)
    cutoff = (today - timedelta(days=days)).date().isoformat()
    where, params = (" WHERE topic_id IN (SELECT id FROM topics WHERE channel=?)", (channel,)) if channel else ("", ())
    rows = db._conn.execute(f"SELECT topic_id, day, views FROM yt_stats{where} ORDER BY topic_id, day",
                            params).fetchall()
    if not rows:
        return None
    latest: dict[int, int] = {}
    before: dict[int, int] = {}
    for tid, day, views in rows:
        latest[tid] = views or 0
        if day <= cutoff:
            before[tid] = views or 0
    return sum(v - before.get(tid, 0) for tid, v in latest.items())


# ------------------------------------------------------------------ Videos
TABS = {"geplant": "Geplant", "themen": "Themen", "oeffentlich": "Veröffentlicht", "abgelehnt": "Abgelehnt/Verworfen",
        "geloescht": "Gelöscht"}


@dataclass
class VideoRow:
    topic: Topic
    date_label: str
    date_sort: str
    state: str
    style: str
    views: int | None = None
    avg_pct: float | None = None
    viewed_rate: str | None = None
    extra: dict = field(default_factory=dict)


def video_rows(db: Database, channel: str, tab: str, now: datetime, stats: dict[int, dict]) -> list[VideoRow]:
    """Ein Reiter der Videos-Seite. Geplant aufsteigend nach Termin (Reserve ohne Termin am Ende), sonst absteigend."""
    rows: list[VideoRow] = []
    if tab == "themen":
        return topic_rows(db, channel)
    if tab in ("geplant", "oeffentlich", "geloescht"):
        topics = db.by_status(Status.HOCHGELADEN, channel) + db.by_status(Status.PAKET, channel)
        if tab == "geplant":  # freigegeben mit Termin (noch nicht hochgeladen) gehört in den Sendeplan
            topics += [t for t in db.by_status(Status.FREIGEGEBEN, channel) if t.publish_at]
    else:
        topics = db.by_status(Status.ABGELEHNT, channel) + [
            t for t in db.by_status(Status.VERWORFEN, channel) if t.script_json]
    for t in topics:
        state = video_state(t, now)
        if tab == "geplant" and state not in ("geplant", "Paket gesendet", "privat", "freigegeben"):
            continue
        if tab == "oeffentlich" and state != "öffentlich":
            continue
        if tab == "geloescht" and state != "gelöscht":
            continue
        if state == "gelöscht":  # nie „geplant …“ bei gelöschten Videos
            label = f"gelöscht (erkannt {fmt_dt(t.yt_deleted_at, False)})" if t.yt_deleted_at else "gelöscht"
            sort = t.yt_deleted_at or t.updated_at
        elif state == "öffentlich":
            sort = t.yt_published_at or t.publish_at or t.updated_at
            label = fmt_dt(sort)
        elif tab in ("geplant",):
            sort = t.publish_at or "9999"  # Reserve (privat ohne Termin) ans Ende
            label = fmt_dt(t.publish_at) if t.publish_at else "Reserve, ohne Termin"
        else:
            sort = t.updated_at
            label = fmt_dt(sort)
        st = stats.get(t.id, {})
        rows.append(VideoRow(t, label, sort or "", state, STYLE_SHORT.get(style_key(t), "v1"),
                             st.get("views"), st.get("avg_view_pct"), t.yt_viewed_rate))
    rows.sort(key=lambda r: r.date_sort, reverse=(tab != "geplant"))
    if tab in ("geplant", "oeffentlich"):
        mark_duplicates(db, channel, rows)
    return rows


def mark_duplicates(db: Database, channel: str, rows: list[VideoRow]) -> None:
    """Gleiches Thema schon behandelt (öffentlich oder geplant)? → extra['dup'] = [IDs]. KI-frei (Inhaltswörter)."""
    from ..triage import similar_scripts
    pool = [(t.id, t.script or {}) for t in db.covered_topics(channel) if t.script_json]
    for r in rows:
        if r.topic.script_json:
            others = [(i, sc) for i, sc in pool if i != r.topic.id]
            r.extra["dup"] = similar_scripts(r.topic.script or {}, others)


@dataclass
class TopicRow:
    topic: Topic
    score: int | None
    reason: str
    date_label: str
    style: str = ""
    extra: dict = field(default_factory=dict)


def topic_rows(db: Database, channel: str) -> list[TopicRow]:
    """Offene Themen (Status neu) mit Vorauswahl-Score, höchste Priorität zuerst."""
    out = []
    for t in db.by_status(Status.NEU, channel):
        triage = t.triage or ""
        if triage and not triage.startswith("ok"):
            continue
        try:
            score = int(t.triage_score) if t.triage_score else None
        except ValueError:
            score = None
        from ..scoring import short_values
        topic_score = int(t.score) if (t.score or "").isdigit() else None
        out.append(TopicRow(t, score, triage[3:].strip() if triage.startswith("ok") else "noch nicht eingeschätzt",
                            fmt_dt(t.published_at, False) if t.published_at else "ohne Datum",
                            "v4.1" if t.style_pick == "v4.1" else "",
                            {"topic_score": topic_score, "values": short_values(t)}))
    out.sort(key=lambda r: r.topic.published_at or "", reverse=True)  # innerhalb gleicher Priorität neueste zuerst
    out.sort(key=lambda r: -(r.score or 0))
    # Themen-Score 0–100 (seit 13.12.2026) entscheidet; Themen ohne Score dahinter nach Vorauswahl-Priorität
    out.sort(key=lambda r: -(r.extra["topic_score"] if r.extra["topic_score"] is not None else -1))
    return out


def tab_counts(db: Database, channel: str, now: datetime) -> dict[str, int]:
    return {tab: len(video_rows(db, channel, tab, now, {})) for tab in TABS}


# ------------------------------------------------------------------ Statistik
def parse_rate(value: str) -> float | None:
    """'47,5 %' → 47.5; leer → None; ungültig → ValueError."""
    v = (value or "").strip().replace(",", ".").rstrip("%").strip()
    if not v:
        return None
    f = float(v)
    if not 0 <= f <= 100:
        raise ValueError(value)
    return f


def scatter_svg(points: list[tuple[datetime, float, str, str]], width: int = 880, height: int = 280) -> str:
    """Punkte (Datum, Prozent, Stil, Titel) → SVG. Serverseitig, ohne Bibliothek."""
    pad_l, pad_r, pad_t, pad_b = 44, 16, 16, 32
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Angesehen vs. weggewischt pro Video" '
             f'class="chart" preserveAspectRatio="xMidYMid meet">']
    for pct in (0, 25, 50, 75, 100):  # leises Raster mit Beschriftung
        y = pad_t + h - h * pct / 100
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" class="grid"/>')
        parts.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" class="axis" text-anchor="end">{pct} %</text>')
    if not points:
        parts.append(f'<text x="{width / 2}" y="{height / 2}" class="axis" text-anchor="middle">'
                     'Noch keine Werte eingetragen</text></svg>')
        return "".join(parts)
    xs = [p[0] for p in points]
    x0, x1 = min(xs), max(xs)
    span = max((x1 - x0).total_seconds(), 86400)
    days = sorted({p[0].astimezone(BERLIN).date() for p in points})
    for d in days[:: max(1, len(days) // 6)]:
        x = pad_l + w * ((datetime(d.year, d.month, d.day, 12, tzinfo=BERLIN) - x0).total_seconds() / span)
        x = min(max(x, pad_l), pad_l + w)
        parts.append(f'<text x="{x:.1f}" y="{height - 10}" class="axis" text-anchor="middle">{d:%d.%m.}</text>')
    for when, pct, style, title in points:
        x = pad_l + w * ((when - x0).total_seconds() / span) if span else pad_l + w / 2
        y = pad_t + h - h * pct / 100
        color = STYLE_COLORS.get(style, "#94a3b8")
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="6" fill="{color}" stroke="#fff" stroke-width="2">'
                     f'<title>{escape(title)} · {pct:.0f} % · {style}</title></circle>')
    parts.append("</svg>")
    return "".join(parts)
