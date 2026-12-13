"""Abgleich YouTube → Datenbank. YouTube gewinnt immer.

Primär: Data API `videos.list(part=status,snippet)` mit dem OAuth-Token des Kanals (1 Einheit je 50 Videos,
Scope `youtube` nötig – `youtube.upload` darf nicht lesen). Daraus:
  status.privacyStatus → yt_visibility (öffentlich | privat | nicht gelistet)
  status.publishAt     → publish_at   (nur geplante private Videos; öffentlich → None, zählt nie als Termin)
  snippet.publishedAt  → yt_published_at (nur bei öffentlichen Videos = echter Veröffentlichungszeitpunkt)
  nicht in der Antwort → gelöscht (vorher von außen gegengeprüft, damit ein falsches Konto nichts „löscht“)
Weicht der Termin von der DB ab (in Studio geändert), wird das markiert (yt_publish_prev, yt_publish_changed_at).

Fallback, wenn die API nicht geht (Token ohne Scope, Netzwerk, Kontingent): Prüfung von außen (oEmbed + Watch-Seite,
publiccheck.check_video). Die liefert Sichtbarkeit und bei öffentlichen Videos das Datum, aber keinen Termin.

Läuft stündlich im Web-Dienst, vor jeder Slot-Planung, nach jedem Upload und täglich als `check-public`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from .config import ChannelConfig
from .db import Database, Status, Topic
from .publiccheck import DELETED, PRIVATE, PUBLIC, check_video

log = logging.getLogger(__name__)

MANAGE_SCOPES = ("https://www.googleapis.com/auth/youtube", "https://www.googleapis.com/auth/youtube.force-ssl")
UNLISTED = "nicht gelistet"
PRIVACY = {"public": PUBLIC, "private": PRIVATE, "unlisted": UNLISTED}
STUDIO_TOLERANCE = timedelta(minutes=10)  # Veröffentlichung „pünktlich“, wenn sie so nah am Termin liegt
STUDIO_MARK_DAYS = 3                      # so lange zeigt die UI „in Studio geändert“
OWN_CHANGE_GRACE = timedelta(minutes=15)  # YouTube liefert nach videos.update kurz noch den alten Termin


class MissingScope(RuntimeError):
    pass


@dataclass(frozen=True)
class YtState:
    video_id: str
    visibility: str                 # öffentlich | privat | nicht gelistet | gelöscht | unklar (…)
    publish_at: str | None = None   # geplanter Termin laut YouTube (UTC-ISO)
    published_at: str | None = None  # Veröffentlichung laut YouTube (nur öffentlich)
    publish_known: bool = True      # False = Quelle kennt keinen Termin (Prüfung von außen) → DB-Wert behalten


@dataclass
class SyncResult:
    source: str                     # api | extern | -
    checked: int = 0
    changes: list[str] = field(default_factory=list)    # „#3475 öffentlich (vorher privat)“
    studio: list[int] = field(default_factory=list)     # Themen mit in Studio geändertem Termin
    findings: list[str] = field(default_factory=list)   # Auffälligkeiten (Termin vorbei, privat ohne Termin …)
    lines: list[str] = field(default_factory=list)      # eine Zeile je Video fürs Job-Log
    error: str | None = None        # warum die API nicht ging (nur bei source=extern)

    def summary(self) -> str:
        src = "YouTube-API" if self.source == "api" else "Prüfung von außen"
        text = f"{self.checked} Videos abgeglichen ({src})"
        if self.changes:
            text += f", {len(self.changes)} geändert"
        if self.studio:
            text += f", {len(self.studio)}× Termin in Studio geändert"
        return text


# ------------------------------------------------------------------ Hilfen
def norm_iso(value: str | None) -> str | None:
    """'2026-12-07T16:00:00.000Z' / '+01:00' → '2026-12-07T16:00:00Z' (Format der DB)."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dt(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def parse_item(item: dict) -> YtState:
    status, snippet = item.get("status", {}), item.get("snippet", {})
    if status.get("uploadStatus") in ("deleted", "rejected", "failed"):
        return YtState(item["id"], DELETED)
    vis = PRIVACY.get(status.get("privacyStatus", ""), f"unklar ({status.get('privacyStatus')})")
    if vis == PUBLIC:
        return YtState(item["id"], vis, None, norm_iso(snippet.get("publishedAt")))
    return YtState(item["id"], vis, norm_iso(status.get("publishAt")), None)


def chunks(items: list[str], n: int = 50) -> Iterable[list[str]]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def fetch_states(youtube, ids: list[str]) -> dict[str, YtState]:
    """videos.list für alle IDs (je 50 ein Aufruf). Fehlende IDs fehlen auch im Ergebnis."""
    out: dict[str, YtState] = {}
    for part in chunks(ids):
        resp = youtube.videos().list(part="status,snippet", id=",".join(part), maxResults=50).execute()
        for item in resp.get("items", []):
            out[item["id"]] = parse_item(item)
    return out


def manage_client(channel: ChannelConfig):
    """YouTube-Client mit Lese-/Verwaltungsrecht. Ohne Scope `youtube` → MissingScope (dann Fallback)."""
    from google.oauth2.credentials import Credentials

    from .upload import youtube_client

    path = channel.youtube_token
    if not path.exists():
        raise MissingScope(f"Token-Datei fehlt: {path.name}")
    scopes = Credentials.from_authorized_user_file(str(path)).scopes or []
    if not any(s in scopes for s in MANAGE_SCOPES):
        raise MissingScope("Token ohne Recht zum Lesen/Ändern (Scope youtube) – auth_youtube.py neu ausführen")
    return youtube_client(channel)


def external_state(video_id: str, checker=check_video) -> YtState:
    v = checker(video_id)
    return YtState(video_id, v.label, None, v.publish_date if v.label == PUBLIC else None, publish_known=False)


def studio_marked(topic: Topic, now: datetime) -> bool:
    """„in Studio geändert“ anzeigen? Nur die ersten STUDIO_MARK_DAYS Tage nach der erkannten Änderung."""
    at = _dt(topic.yt_publish_changed_at)
    return bool(at and now - at <= timedelta(days=STUDIO_MARK_DAYS))


# ------------------------------------------------------------------ DB anwenden
def apply_state(db: Database, topic: Topic, st: YtState, now: datetime) -> tuple[list[str], bool]:
    """Ein Video abgleichen. Liefert (Änderungen als Text, Termin in Studio geändert?)."""
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    fields: dict = {"yt_visibility": st.visibility, "yt_checked_at": now_iso}
    changes, studio = [], False
    if st.visibility != topic.yt_visibility:
        changes.append(f"{st.visibility} (vorher {topic.yt_visibility or 'ungeprüft'})")

    if st.visibility == DELETED:
        if not topic.yt_deleted_at:
            fields["yt_deleted_at"] = now_iso
    elif st.visibility.startswith("unklar"):
        pass  # nichts überschreiben
    else:
        if topic.yt_deleted_at:  # wieder aufgetaucht
            fields["yt_deleted_at"] = None
        if st.visibility == PUBLIC:
            published = st.published_at or topic.yt_published_at
            if published and published != topic.yt_published_at:
                fields["yt_published_at"] = published
            planned = _dt(topic.publish_at)
            pub = _dt(published)
            # Vor dem Termin (oder deutlich daneben) veröffentlicht → in Studio geändert
            if planned and pub and abs(pub - planned) > STUDIO_TOLERANCE:
                studio = True
            new_publish = None  # öffentlich = kein Termin mehr, belegt keinen Slot
        else:
            new_publish = st.publish_at if st.publish_known else topic.publish_at
            own = _dt(topic.yt_publish_set_at)
            if own and now - own < OWN_CHANGE_GRACE and new_publish != topic.publish_at:
                log.info("#%s: YouTube meldet noch %s, eigener Termin %s ist frisch – behalten",
                         topic.id, new_publish, topic.publish_at)
                new_publish = topic.publish_at  # veralteter Lesestand nach eigener Änderung
            if st.publish_known and topic.publish_at and new_publish and new_publish != topic.publish_at:
                studio = True
        if new_publish != topic.publish_at:
            fields["publish_at"] = new_publish
            if new_publish:
                changes.append(f"Termin {new_publish} (vorher {topic.publish_at or 'keiner'})")
        if studio:
            fields["yt_publish_prev"] = topic.publish_at
            fields["yt_publish_changed_at"] = now_iso
    db.update_fields(topic.id, touch=False, **fields)
    db.log_visibility(topic.id, st.visibility, now_iso)
    return changes, studio


def sync_channel(db: Database, channel: ChannelConfig, *, client=None, client_factory: Callable = manage_client,
                 checker=check_video, now: datetime | None = None) -> SyncResult:
    """Alle hochgeladenen Videos des Kanals mit YouTube abgleichen. Fehler einzelner Videos stoppen nichts."""
    now = now or datetime.now(timezone.utc)
    topics = [t for t in db.by_status(Status.HOCHGELADEN, channel.key) if t.youtube_id]
    if not topics:
        res = SyncResult("-")
        _remember(db, channel.key, res, now)
        return res
    ids = list(dict.fromkeys(t.youtube_id for t in topics))
    states: dict[str, YtState] = {}
    try:
        yt = client or client_factory(channel)
        states = fetch_states(yt, ids)
        res = SyncResult("api")
        for t in topics:  # fehlt in der API-Antwort → von außen gegenprüfen, bevor es als gelöscht gilt
            if t.youtube_id not in states:
                if t.yt_visibility == DELETED:
                    states[t.youtube_id] = YtState(t.youtube_id, DELETED)
                    continue
                ext = _safe_external(t.youtube_id, checker)
                if ext and ext.visibility == PRIVATE:
                    res.findings.append(f"#{t.id} privat, aber für das Token unsichtbar (anderes Konto?)")
                    states[t.youtube_id] = ext
                elif ext:
                    states[t.youtube_id] = ext
    except Exception as exc:  # Scope fehlt, Netzwerk, Kontingent … → Prüfung von außen
        reason = str(exc) if isinstance(exc, MissingScope) else type(exc).__name__
        from .upload import http_error_reason
        r, status = http_error_reason(exc) if hasattr(exc, "resp") else ("", 0)
        if r:
            reason = f"{type(exc).__name__} {status} {r}"
        log.warning("YouTube-API-Abgleich nicht möglich (%s) – Prüfung von außen", reason)
        res = SyncResult("extern", error=reason)
        for t in topics:
            if t.yt_visibility == DELETED:  # bekannte Löschungen nicht stündlich neu abfragen
                continue
            if (ext := _safe_external(t.youtube_id, checker)) is not None:
                states[t.youtube_id] = ext

    for t in topics:
        st = states.get(t.youtube_id)
        if st is None:
            continue
        res.checked += 1
        changes, studio = apply_state(db, t, st, now)
        title = (t.script or {}).get("title", t.title)
        for c in changes:
            res.changes.append(f"#{t.id} {c}")
        if studio:
            res.studio.append(t.id)
        when = st.publish_at if (st.publish_known and st.visibility != PUBLIC) else t.publish_at
        if st.visibility == PRIVATE and st.publish_known and not st.publish_at:
            res.findings.append(f"#{t.id} privat ohne Termin")
        elif st.visibility not in (PUBLIC, DELETED) and when and _dt(when) <= now:
            res.findings.append(f"#{t.id} Termin vorbei, aber nicht öffentlich")
        elif st.visibility == DELETED and t.yt_visibility != DELETED:
            res.findings.append(f"#{t.id} neu gelöscht")
        if st.visibility not in (PUBLIC, DELETED) and (why := countdown_mismatch(t, when)):
            res.findings.append(f"#{t.id} Countdown: {why} (Termin in Studio geändert?)")
        info = st.published_at if st.visibility == PUBLIC else (f"Termin {when}" if when else "ohne Termin")
        res.lines.append(f"#{t.id:<5} {t.youtube_id}  {st.visibility:<14} {info or ''}  {title[:70]}"
                         + ("  (in Studio geändert)" if studio else ""))
    _remember(db, channel.key, res, now)
    return res


def _safe_external(video_id: str, checker) -> YtState | None:
    try:
        return external_state(video_id, checker)
    except Exception as exc:
        log.warning("Prüfung von außen für %s fehlgeschlagen: %s", video_id, type(exc).__name__)
        return None


def _remember(db: Database, channel: str, res: SyncResult, now: datetime) -> None:
    db.set_setting(f"ytsync_{channel}", {"at": now.isoformat(timespec="seconds"), "source": res.source,
                                         "error": res.error, "checked": res.checked, "changes": len(res.changes),
                                         "summary": res.summary()})


def last_sync(db: Database, channel: str) -> dict | None:
    return db.get_setting(f"ytsync_{channel}")


def safe_sync(db: Database, channel: ChannelConfig, **kw) -> SyncResult | None:
    """Für Upload/Planung/Zeitplan: ein fehlgeschlagener Abgleich darf nichts anderes stoppen."""
    try:
        res = sync_channel(db, channel, **kw)
        log.info("YouTube-Abgleich: %s", res.summary())
    except Exception:
        log.exception("YouTube-Abgleich fehlgeschlagen")
        return None
    if "client" not in kw:  # Tests mit Fake-Client posten nichts
        try:  # Frage-Kommentar automatisch, sobald ein Video öffentlich ist (Auftrag 13.12.2026)
            from .comments import post_extra_comments, post_question_comments
            from .config import Settings
            for line in post_question_comments(db, Settings(), channel) + post_extra_comments(db, Settings(), channel):
                log.info("Kommentare: %s", line)
        except Exception:
            log.exception("Frage-Kommentare fehlgeschlagen")
    return res


# ------------------------------------------------------------------ Termin ändern (videos.update)
WRITABLE_STATUS = ("privacyStatus", "publishAt", "embeddable", "license", "publicStatsViewable",
                   "selfDeclaredMadeForKids", "containsSyntheticMedia")


class RescheduleError(ValueError):
    pass


def check_new_slot(db: Database, topic: Topic, publish_at: str, now: datetime) -> None:
    """Termin muss in der Zukunft liegen (≥ 15 min) und darf keine Minute mit einem anderen Video teilen."""
    when = _dt(publish_at)
    if when < now + timedelta(minutes=15):
        raise RescheduleError("Termin muss mindestens 15 Minuten in der Zukunft liegen")
    minute = when.strftime("%Y-%m-%dT%H:%M")
    for other in db.planned_topics(topic.channel):
        if other.id != topic.id and other.publish_at and other.publish_at[:16] == minute:
            raise RescheduleError(f"#{other.id} hat schon denselben Termin")


def countdown_mismatch(topic: Topic, publish_at: str | None) -> str | None:
    """Countdown-Folge: passt die Zahl im (schon hochgeladenen) Video noch zum Termin?"""
    s = topic.script or {}
    if s.get("style") != "v4.1-countdown" or not publish_at or s.get("countdown") is None:
        return None
    from .countdown import days_left
    n = days_left(publish_at)
    if n != s["countdown"]:
        return f"Video zeigt „Noch {s['countdown']} Tage“, der Termin ergibt {n}"
    return None


def reschedule(db: Database, youtube, topic_id: int, publish_at: str, now: datetime | None = None,
               allow_countdown_mismatch: bool = False, skip_slot_check: bool = False) -> str:
    """Termin eines hochgeladenen, privaten Videos per API ändern; YouTube-Antwort → DB. Liefert den neuen Termin.
    Öffentliche Videos werden nie angefasst. Kosten: videos.list 1 + videos.update 50 Einheiten."""
    now = now or datetime.now(timezone.utc)
    topic = db.get(topic_id)
    if topic.status != Status.HOCHGELADEN or not topic.youtube_id:
        raise RescheduleError(f"#{topic_id} ist nicht hochgeladen")
    if not skip_slot_check:  # beim Tauschen prüft planning.check_swap beide Termine vorher
        check_new_slot(db, topic, publish_at, now)
    if (why := countdown_mismatch(topic, publish_at)) and not allow_countdown_mismatch:
        raise RescheduleError(f"#{topic_id}: {why} – hochgeladenes Video müsste neu gerendert und neu hochgeladen "
                              "werden. Nicht automatisch; bewusst mit --force verschieben oder neu erzeugen.")
    resp = youtube.videos().list(part="status", id=topic.youtube_id).execute()
    if not resp.get("items"):
        raise RescheduleError(f"#{topic_id}: Video {topic.youtube_id} nicht gefunden")
    status = resp["items"][0]["status"]
    if norm_iso(status.get("publishAt")) == norm_iso(publish_at) and status.get("privacyStatus") == "private":
        db.update_fields(topic_id, publish_at=norm_iso(publish_at), yt_publish_prev=None, yt_publish_changed_at=None)
        return norm_iso(publish_at)  # steht schon so bei YouTube – kein Update nötig
    if status.get("privacyStatus") != "private":
        raise RescheduleError(f"#{topic_id} ist {status.get('privacyStatus')} – nur private Videos lassen sich planen")
    body_status = {k: v for k, v in status.items() if k in WRITABLE_STATUS}
    body_status.update(privacyStatus="private", publishAt=publish_at)  # status wird komplett ersetzt → alles mitsenden
    out = youtube.videos().update(part="status", body={"id": topic.youtube_id, "status": body_status}).execute()
    confirmed = norm_iso(out.get("status", {}).get("publishAt"))
    if confirmed != norm_iso(publish_at):
        raise RescheduleError(f"#{topic_id}: YouTube bestätigt {confirmed} statt {publish_at}")
    # eigene Änderung: kein „in Studio geändert“, alte Markierung entfällt
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    db.update_fields(topic_id, publish_at=confirmed, yt_visibility=PRIVATE, yt_publish_prev=None,
                     yt_publish_changed_at=None, yt_checked_at=now_iso, yt_publish_set_at=now_iso)
    log.info("#%s: Termin %s → %s", topic_id, topic.publish_at, confirmed)
    return confirmed


def verify_publish_at(youtube, video_id: str, expected: str, tries: int = 8, wait: float = 10,
                      sleep=None) -> str | None:
    """Gegenprobe per videos.list; YouTube ist nach einem Update kurz inkonsistent → mehrmals mit Pause lesen.
    Liefert den zuletzt gelesenen Termin (== expected bei Erfolg)."""
    import time
    sleep = sleep or time.sleep
    seen = None
    for attempt in range(tries):
        resp = youtube.videos().list(part="status", id=video_id).execute()
        items = resp.get("items", [])
        seen = norm_iso(items[0]["status"].get("publishAt")) if items else None
        if seen == norm_iso(expected):
            return seen
        if attempt < tries - 1:
            sleep(wait)
    return seen


def unschedule(db: Database, youtube, topic_id: int) -> None:
    """Termin eines privaten Videos entfernen (bleibt privat, „Reserve“). Öffentliche Videos nie anfassen."""
    topic = db.get(topic_id)
    resp = youtube.videos().list(part="status", id=topic.youtube_id).execute()
    if not resp.get("items"):
        raise RescheduleError(f"#{topic_id}: Video {topic.youtube_id} nicht gefunden")
    status = resp["items"][0]["status"]
    if status.get("privacyStatus") != "private":
        raise RescheduleError(f"#{topic_id} ist {status.get('privacyStatus')} – nur private Videos")
    body_status = {k: v for k, v in status.items() if k in WRITABLE_STATUS and k != "publishAt"}
    body_status["privacyStatus"] = "private"
    youtube.videos().update(part="status", body={"id": topic.youtube_id, "status": body_status}).execute()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    note = ((topic.note + "\n") if topic.note else "") + f"Reserve: Termin {topic.publish_at} entfernt ({now_iso})"
    db.update_fields(topic_id, publish_at=None, yt_publish_prev=topic.publish_at, yt_publish_set_at=now_iso,
                     yt_publish_changed_at=None, note=note)
    log.info("#%s: Termin %s entfernt (Reserve)", topic_id, topic.publish_at)


def add_to_series_playlist(db: Database, youtube, channel: str, video_id: str, sleep=None) -> str:
    """Playlist „Countdown 2027“ bei Bedarf anlegen (50 Einheiten, einmalig) und das Video anhängen (50)."""
    import time

    from .countdown import PLAYLIST_DESCRIPTION, PLAYLIST_TITLE
    sleep = sleep or time.sleep
    key = f"playlist_countdown_{channel}"
    playlist_id = db.get_setting(key)
    if not playlist_id:
        resp = youtube.playlists().insert(part="snippet,status", body={
            "snippet": {"title": PLAYLIST_TITLE, "description": PLAYLIST_DESCRIPTION, "defaultLanguage": "de"},
            "status": {"privacyStatus": "public"}}).execute()
        playlist_id = resp["id"]
        db.set_setting(key, playlist_id)
        log.info("Playlist „%s“ angelegt: %s", PLAYLIST_TITLE, playlist_id)
    body = {"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
    for attempt in range(1, 5):  # frisch angelegte Playlist: YouTube meldet anfangs 409 SERVICE_UNAVAILABLE
        try:
            youtube.playlistItems().insert(part="snippet", body=body).execute()
            return playlist_id
        except Exception as exc:
            from .upload import http_error_reason
            reason, status = http_error_reason(exc) if hasattr(exc, "resp") else ("", 0)
            if attempt == 4 or not (status in (409, 429) or status >= 500):
                raise
            log.warning("Playlist-Eintrag Versuch %d: %s %s – neuer Versuch", attempt, status, reason)
            sleep(5 * attempt)
    return playlist_id


def swap(db: Database, youtube, a_id: int, b_id: int, now: datetime | None = None) -> tuple[str, str]:
    """Termine zweier geplanter Videos tauschen (↑/↓). Hochgeladene per API, freigegebene nur in der DB.
    Prüfungen vorher mit planning.check_swap. Liefert die neuen Termine (a, b)."""
    from .planning import apply_local
    now = now or datetime.now(timezone.utc)
    a, b = db.get(a_id), db.get(b_id)
    new_a, new_b = b.publish_at, a.publish_at
    for t, new in ((a, new_a), (b, new_b)):
        if t.status == Status.HOCHGELADEN and t.youtube_id:
            reschedule(db, youtube, t.id, new, now=now, skip_slot_check=True)
        else:
            apply_local(db, t, _dt(new))
    return new_a, new_b
