"""SQLite-Persistenz mit expliziter Status-Maschine.

neu → skript → video → wartet_auf_freigabe → freigegeben → hochgeladen
(manueller Modus: freigegeben → paket_gesendet → hochgeladen, bestätigt per Telegram-Button)
Nebenwege: verworfen (Claude unsicher/irrelevant), abgelehnt (von dir), fehler (technisch, retrybar).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)


class Status(StrEnum):
    NEU = "neu"
    SKRIPT = "skript"
    VIDEO = "video"
    WARTET = "wartet_auf_freigabe"
    FREIGEGEBEN = "freigegeben"
    PAKET = "paket_gesendet"
    HOCHGELADEN = "hochgeladen"
    ABGELEHNT = "abgelehnt"
    VERWORFEN = "verworfen"
    FEHLER = "fehler"


ALLOWED: dict[Status, set[Status]] = {
    Status.NEU: {Status.SKRIPT, Status.VERWORFEN, Status.FEHLER},
    Status.SKRIPT: {Status.VIDEO, Status.FEHLER},
    # VERWORFEN zusätzlich per „Verwerfen“ (Betreiber, Webinterface): Vorrat, Fehler, geplante (private) Videos
    Status.VIDEO: {Status.WARTET, Status.FREIGEGEBEN, Status.ABGELEHNT, Status.FEHLER, Status.VERWORFEN},
    Status.WARTET: {Status.FREIGEGEBEN, Status.ABGELEHNT, Status.VERWORFEN},
    Status.FREIGEGEBEN: {Status.HOCHGELADEN, Status.PAKET, Status.FEHLER, Status.WARTET,  # WARTET = zurücknehmen
                         Status.VERWORFEN},
    Status.PAKET: {Status.HOCHGELADEN},
    Status.FEHLER: {Status.NEU, Status.SKRIPT, Status.VIDEO, Status.FREIGEGEBEN, Status.VERWORFEN},  # Retry
    Status.HOCHGELADEN: {Status.VERWORFEN},  # nur privat/gelöscht (planning.discard_plan), nie öffentlich
    Status.ABGELEHNT: {Status.NEU},  # nur per CLI 'regenerate': neues Skript + Video
    Status.VERWORFEN: set(),
}


class TransitionError(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel       TEXT NOT NULL,
    url           TEXT NOT NULL,
    source_name   TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    published_at  TEXT,
    source_text   TEXT,
    status        TEXT NOT NULL DEFAULT 'neu',
    prev_status   TEXT,
    script_json   TEXT,
    audio_path    TEXT,
    video_path    TEXT,
    note          TEXT,
    telegram_message_id INTEGER,
    publish_at    TEXT,
    youtube_id    TEXT,
    background_credit TEXT,
    cost_json     TEXT,
    yt_visibility TEXT,              -- öffentlich | privat | gelöscht (von außen geprüft)
    yt_checked_at TEXT,
    yt_published_at TEXT,            -- tatsächlicher Veröffentlichungszeitpunkt laut YouTube
    triage        TEXT,              -- Ergebnis der Vorauswahl (Begründung), NULL = noch nicht geprüft
    triage_score  TEXT,              -- Priorität 1–5 aus der Vorauswahl (höher = zuerst ans Skript-Modell)
    style         TEXT,              -- Gestaltung: v2-hook-frame0 | v3-merkliste
    yt_viewed_rate TEXT,             -- „Angesehen vs. weggewischt“ in % (von Hand aus Studio, API liefert ihn nicht)
    yt_views_72h  TEXT,              -- Aufrufe der ersten 72 h laut Analytics API
    video_seconds TEXT,              -- Länge des fertigen Videos
    yt_deleted_at TEXT,              -- wann die Löschung zuerst erkannt wurde (check-public)
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE(channel, url)
);
CREATE INDEX IF NOT EXISTS idx_topics_status ON topics(channel, status);
CREATE TABLE IF NOT EXISTS yt_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    topic_id INTEGER,
    video_id TEXT NOT NULL,
    comment_id TEXT NOT NULL UNIQUE,
    author TEXT,
    text TEXT,
    draft TEXT,
    status TEXT NOT NULL,             -- entwurf | gesendet | verworfen | uebersprungen | fehler
    cost_usd REAL DEFAULT 0,
    telegram_message_id INTEGER,
    reply_id TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS app_settings (
    key      TEXT PRIMARY KEY,
    value    TEXT NOT NULL          -- JSON
);
CREATE TABLE IF NOT EXISTS job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,      -- pipeline | upload | check-public | ...
    args        TEXT NOT NULL,      -- JSON-Liste der CLI-Argumente
    trigger     TEXT NOT NULL,      -- web | zeitplan
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    returncode  INTEGER,
    log_path    TEXT,
    result_status  TEXT,            -- ok | warn | error
    result_summary TEXT
);
CREATE TABLE IF NOT EXISTS yt_visibility_log (
    topic_id   INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    visibility TEXT NOT NULL        -- nur Wechsel werden protokolliert
);
CREATE TABLE IF NOT EXISTS upload_counts (
    day      TEXT PRIMARY KEY,      -- Datum in America/Los_Angeles (YouTube-Reset)
    count    INTEGER NOT NULL DEFAULT 0   -- nur zur Info; maßgeblich sind Googles Fehlermeldungen
);
CREATE TABLE IF NOT EXISTS quota_usage (
    day      TEXT NOT NULL,      -- Datum in America/Los_Angeles (YouTube-Quota-Reset)
    units    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(day)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Topic:
    id: int
    channel: str
    url: str
    source_name: str
    title: str
    summary: str | None
    published_at: str | None
    source_text: str | None
    status: Status
    prev_status: str | None
    script_json: str | None
    audio_path: str | None
    video_path: str | None
    note: str | None
    telegram_message_id: int | None
    publish_at: str | None
    youtube_id: str | None
    background_credit: str | None
    cost_json: str | None
    yt_visibility: str | None
    yt_checked_at: str | None
    yt_published_at: str | None
    triage: str | None
    triage_score: str | None
    style: str | None
    yt_viewed_rate: str | None
    yt_views_72h: str | None
    video_seconds: str | None
    yt_deleted_at: str | None
    created_at: str
    updated_at: str
    style_pick: str | None = None  # von Hand gewählter Stil (v2/v3); None = automatisch nach STYLE_MODE
    yt_publish_prev: str | None = None        # Termin vor der letzten Änderung in YouTube Studio
    yt_publish_changed_at: str | None = None  # wann der Abgleich die Studio-Änderung erkannt hat
    yt_publish_set_at: str | None = None      # wann die Pipeline selbst den Termin per API gesetzt hat
    cta_variant: str | None = None            # v4 Abo-Haken: A | B (beim Upload gewählt)
    cta_text: str | None = None
    cta_b_possible: str | None = None         # "1" = es gab ein passendes Folgevideo (fairer A/B-Vergleich)
    cta_followup_id: str | None = None        # Folgevideo, auf das B verweist
    sources_json: str | None = None           # weitere Quell-URLs (Countdown: amtliche Quellen der Recherche)
    reserve: str | None = None                # "1" = Reserve-Video: privat ohne Termin hochladen, Autopilot (reserve.py)
    score: str | None = None                  # Themen-Score 0–100 (scoring.py), vorhergesagt vor dem Skript
    score_json: str | None = None             # Einzelwerte + Abzüge + Begründung
    cta_kind: str | None = None               # letzte Tafel: "frage" | "teilen" (A/B ab 14.12.2026)
    pin_comment: str | None = None            # Frage, die nach Veröffentlichung als erster Kommentar gepostet wird
    pin_comment_id: str | None = None         # YouTube-ID des geposteten Kommentars
    pin_posted_at: str | None = None

    @property
    def script(self) -> dict[str, Any] | None:
        return json.loads(self.script_json) if self.script_json else None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Topic":
        d = dict(row)
        d["status"] = Status(d["status"])
        # Unbekannte Spalten ignorieren: Ein Dienst mit älterem Code (bot/web) darf nicht abstürzen, wenn ein
        # neuerer Prozess schon eine Spalte ergänzt hat (so am 25.11. passiert: Bot-Fehler „yt_deleted_at“).
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Fehlende Spalten bei bestehenden Datenbanken ergänzen (nur additive Änderungen)."""
        wanted = {"topics": ("background_credit", "cost_json", "yt_visibility", "yt_checked_at", "yt_published_at",
                             "triage", "triage_score", "style", "yt_viewed_rate", "yt_views_72h",
                             "video_seconds", "yt_deleted_at", "style_pick", "yt_publish_prev",
                             "yt_publish_changed_at", "yt_publish_set_at", "cta_variant", "cta_text",
                             "cta_b_possible", "cta_followup_id", "sources_json", "reserve", "score", "score_json",
                             "cta_kind", "pin_comment", "pin_comment_id", "pin_posted_at"),
                  "job_runs": ("result_status", "result_summary"),
                  "yt_replies": ("edit_prompt_id",)}
        # Alte Einheiten-Zählung (1.600 je Upload) einmalig in Upload-Anzahl übernehmen
        if not self._conn.execute("SELECT 1 FROM upload_counts LIMIT 1").fetchone():
            self._conn.execute("INSERT OR IGNORE INTO upload_counts(day, count) "
                               "SELECT day, units / 1600 FROM quota_usage WHERE units >= 1600")
        for table, columns in wanted.items():
            cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            for col in columns:
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    # --- Topics -------------------------------------------------------------
    def add_topic(self, channel: str, url: str, source_name: str, title: str,
                  summary: str | None = None, published_at: str | None = None) -> int | None:
        """Legt ein Thema an. Gibt None zurück, wenn die URL für den Kanal schon bekannt ist."""
        now = _now()
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO topics(channel,url,source_name,title,summary,published_at,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (channel, url, source_name, title, summary, published_at, Status.NEU, now, now),
        )
        return cur.lastrowid if cur.rowcount else None

    def get(self, topic_id: int) -> Topic:
        row = self._conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        if row is None:
            raise KeyError(topic_id)
        return Topic.from_row(row)

    def by_status(self, status: Status, channel: str | None = None, limit: int | None = None) -> list[Topic]:
        sql = "SELECT * FROM topics WHERE status=?"
        args: list[Any] = [status]
        if channel:
            sql += " AND channel=?"
            args.append(channel)
        sql += " ORDER BY COALESCE(published_at, created_at) DESC, id DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(limit)
        return [Topic.from_row(r) for r in self._conn.execute(sql, args)]

    def update_fields(self, topic_id: int, touch: bool = True, **fields: Any) -> None:
        """touch=False: updated_at bleibt (z. B. YouTube-Abgleich – sonst zählen Kosten/Dubletten ewig mit)."""
        if not fields:
            return
        if touch:
            fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._conn.execute(f"UPDATE topics SET {cols} WHERE id=?", (*fields.values(), topic_id))

    def transition(self, topic_id: int, new: Status, **fields: Any) -> Topic:
        """Statuswechsel mit Prüfung der erlaubten Übergänge (atomar)."""
        with self.tx():
            topic = self.get(topic_id)
            if new not in ALLOWED[topic.status]:
                raise TransitionError(f"Thema {topic_id}: {topic.status} → {new} nicht erlaubt")
            self.update_fields(topic_id, status=new, prev_status=topic.status, **fields)
        log.info("Thema %s: %s → %s", topic_id, topic.status, new)
        return self.get(topic_id)

    def regenerate(self, topic_id: int, style_pick: str | None = None) -> Topic:
        """Thema mit frischem Skript/Video neu einreihen; Quelltext bleibt, Artefakte werden geleert.
        style_pick: 'v2'/'v3' erzwingt den Stil beim nächsten Lauf, None = automatisch."""
        return self.transition(topic_id, Status.NEU, script_json=None, audio_path=None, video_path=None,
                               note=None, telegram_message_id=None, publish_at=None,
                               background_credit=None, style_pick=style_pick)

    def add_cost(self, topic_id: int, part: str, usd: float | None) -> None:
        """Kosten (USD) je Teil aufsummieren; bleibt auch bei regenerate erhalten (echte Ausgaben)."""
        from .costs import add_part
        with self.tx():
            row = self._conn.execute("SELECT cost_json FROM topics WHERE id=?", (topic_id,)).fetchone()
            self.update_fields(topic_id, cost_json=add_part(row[0], part, usd))

    # Belegt einen Termin: noch nicht öffentlich, nicht gelöscht, nicht verworfen/abgelehnt. Öffentliche Videos zählen
    # nie als Termin – auch wenn publish_at noch einen alten Wert hat (z. B. in Studio vorgezogen, vor dem Abgleich).
    _PLANNED = ("publish_at IS NOT NULL AND COALESCE(yt_visibility,'') NOT IN ('gelöscht','öffentlich') "
                "AND status NOT IN ('verworfen','abgelehnt')")

    def taken_publish_slots(self, channel: str) -> set[str]:
        """Vergebene Termine (UTC-ISO)."""
        rows = self._conn.execute(f"SELECT publish_at FROM topics WHERE channel=? AND {self._PLANNED}", (channel,))
        return {r[0] for r in rows}

    def planned_topics(self, channel: str, after: str | None = None) -> list[Topic]:
        """Videos mit Termin (hochgeladen-privat oder freigegeben mit Wunschtermin), aufsteigend."""
        sql = f"SELECT * FROM topics WHERE channel=? AND {self._PLANNED}"
        args: list[Any] = [channel]
        if after:
            sql += " AND publish_at > ?"
            args.append(after)
        return [Topic.from_row(r) for r in self._conn.execute(sql + " ORDER BY publish_at, id", args)]

    def style_counts(self, channel: str, days: int = 30) -> dict[str, int]:
        """Wie viele Themen der letzten N Tage welchen Stil bekamen (für STYLE_MODE=alternate)."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self._conn.execute(
            "SELECT style, COUNT(*) FROM topics WHERE channel=? AND style IS NOT NULL AND created_at >= ? "
            "AND status NOT IN ('neu', 'verworfen') GROUP BY style", (channel, since))
        return {r[0]: r[1] for r in rows}

    def cta_counts(self, channel: str) -> dict[str, int]:
        """Wie oft A/B unter den Videos gewählt wurde, bei denen B möglich war (Ausgleich für den A/B-Test)."""
        rows = self._conn.execute("SELECT cta_variant, COUNT(*) FROM topics WHERE channel=? AND cta_b_possible='1' "
                                  "GROUP BY cta_variant", (channel,))
        return {r[0]: r[1] for r in rows if r[0]}

    def planned_publish_times(self, channel: str) -> list[str]:
        """Termine hochgeladener, noch nicht öffentlicher Videos (für die Vorrats-Prüfung)."""
        rows = self._conn.execute(f"SELECT publish_at FROM topics WHERE channel=? AND status=? AND {self._PLANNED}",
                                  (channel, Status.HOCHGELADEN))
        return [r[0] for r in rows]

    def counts(self, channel: str | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) FROM topics"
        args: tuple[Any, ...] = ()
        if channel:
            sql += " WHERE channel=?"
            args = (channel,)
        sql += " GROUP BY status"
        return {r[0]: r[1] for r in self._conn.execute(sql, args)}

    def purge_channel(self, channel: str) -> int:
        """Löscht alle Themen eines Kanals – nur für die separate Dry-Run-Datenbank gedacht."""
        return self._conn.execute("DELETE FROM topics WHERE channel=?", (channel,)).rowcount

    # --- Einstellungen (Webinterface) --------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self._conn.execute("INSERT INTO app_settings(key,value) VALUES(?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def delete_setting(self, key: str) -> None:
        self._conn.execute("DELETE FROM app_settings WHERE key=?", (key,))

    # --- Job-Verlauf ---------------------------------------------------------
    def start_job(self, kind: str, args: list[str], trigger: str, log_path: str) -> int:
        cur = self._conn.execute(
            "INSERT INTO job_runs(kind,args,trigger,started_at,log_path) VALUES(?,?,?,?,?)",
            (kind, json.dumps(args), trigger, _now(), log_path))
        return int(cur.lastrowid)

    def abort_orphan_jobs(self) -> int:
        """Jobs ohne Ende (Web-Dienst während des Laufs neu gestartet → Prozess beendet) als abgebrochen markieren."""
        cur = self._conn.execute(
            "UPDATE job_runs SET finished_at=?, returncode=-1, result_status='error', "
            "result_summary='Abgebrochen: Web-Dienst wurde während des Laufs neu gestartet' WHERE finished_at IS NULL",
            (_now(),))
        return cur.rowcount

    def finish_job(self, job_id: int, returncode: int, result_status: str | None = None,
                   result_summary: str | None = None) -> None:
        self._conn.execute("UPDATE job_runs SET finished_at=?, returncode=?, result_status=?, result_summary=? "
                           "WHERE id=?", (_now(), returncode, result_status, result_summary, job_id))

    def recent_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    JOB_FILTERS = {"fehler": "(result_status='error' OR (finished_at IS NOT NULL AND result_status IS NULL "
                              "AND returncode != 0))",
                   "warnungen": "result_status='warn'"}

    def jobs_page(self, flt: str = "", page: int = 1, per_page: int = 25) -> tuple[list[dict[str, Any]], int]:
        """Job-Protokoll mit Filter (alle | fehler | warnungen) und Seitenumbruch. Liefert (Zeilen, Gesamtzahl)."""
        where = f"WHERE {self.JOB_FILTERS[flt]}" if flt in self.JOB_FILTERS else ""
        total = self._conn.execute(f"SELECT COUNT(*) FROM job_runs {where}").fetchone()[0]
        rows = self._conn.execute(f"SELECT * FROM job_runs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                  (per_page, max(page - 1, 0) * per_page))
        return [dict(r) for r in rows], total

    def job_problems_since(self, iso: str) -> int:
        """Fehlgeschlagene Jobs, die NACH iso geendet haben (Badge in der Navigation)."""
        return self._conn.execute(f"SELECT COUNT(*) FROM job_runs WHERE finished_at > ? AND "
                                  f"{self.JOB_FILTERS['fehler']}", (iso,)).fetchone()[0]

    def log_visibility(self, topic_id: int, visibility: str, checked_at: str) -> bool:
        """Protokolliert die Sichtbarkeit, wenn sie sich geändert hat. True = Wechsel."""
        last = self._conn.execute("SELECT visibility FROM yt_visibility_log WHERE topic_id=? ORDER BY checked_at "
                                  "DESC, rowid DESC LIMIT 1", (topic_id,)).fetchone()
        if last and last[0] == visibility:
            return False
        self._conn.execute("INSERT INTO yt_visibility_log(topic_id, checked_at, visibility) VALUES (?,?,?)",
                           (topic_id, checked_at, visibility))
        return True

    def visibility_history(self, topic_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT checked_at, visibility FROM yt_visibility_log WHERE topic_id=? "
                                  "ORDER BY checked_at, rowid", (topic_id,))
        return [dict(r) for r in rows]

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM job_runs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    COVERED = (Status.SKRIPT, Status.VIDEO, Status.WARTET, Status.FREIGEGEBEN, Status.PAKET, Status.HOCHGELADEN)

    COVERED_DAYS = 60  # kein Thema, das in den letzten 60 Tagen schon behandelt wurde (Auftrag 30.11.2026)

    def covered_topics(self, channel: str, days: int = COVERED_DAYS) -> list[Topic]:
        """Themen der letzten N Tage (nach Anlage), die als behandelt gelten (Dubletten-Prüfung): mit fertigem
        Skript und nicht gelöscht – plus vom Betreiber verworfene Themen (gesperrt, auch ohne Skript)."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        marks = ",".join("?" * len(self.COVERED))
        rows = self._conn.execute(
            f"SELECT * FROM topics WHERE channel=? AND created_at >= ? AND ("
            f"(status IN ({marks}) AND script_json IS NOT NULL AND COALESCE(yt_visibility,'') != 'gelöscht') "
            "OR (status='verworfen' AND note LIKE '%Verworfen (Betreiber)%')) ORDER BY id",
            (channel, since, *self.COVERED))
        return [Topic.from_row(r) for r in rows]

    def recent_topics(self, statuses: list[Status], limit: int = 30, channel: str | None = None) -> list[Topic]:
        marks = ",".join("?" * len(statuses))
        where, params = (" AND channel=?", (channel,)) if channel else ("", ())
        rows = self._conn.execute(
            f"SELECT * FROM topics WHERE status IN ({marks}){where} ORDER BY updated_at DESC, id DESC LIMIT ?",
            (*statuses, *params, limit))
        return [Topic.from_row(r) for r in rows]

    def costs_since(self, iso: str, channel: str | None = None) -> float:
        from .costs import total
        where, params = (" AND channel=?", (channel,)) if channel else ("", ())
        rows = self._conn.execute("SELECT cost_json FROM topics WHERE cost_json IS NOT NULL AND updated_at >= ?"
                                  + where, (iso, *params))
        return sum(total(r[0]) for r in rows)

    # --- Quota --------------------------------------------------------------
    def uploads_on(self, day: str) -> int:
        row = self._conn.execute("SELECT count FROM upload_counts WHERE day=?", (day,)).fetchone()
        return int(row[0]) if row else 0

    def count_upload(self, day: str) -> None:
        self._conn.execute("INSERT INTO upload_counts(day,count) VALUES(?,1) "
                           "ON CONFLICT(day) DO UPDATE SET count=count+1", (day,))
