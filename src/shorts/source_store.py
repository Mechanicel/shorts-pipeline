"""Quellen je Kanal: im Webinterface bearbeitbar (app_settings `sources_<kanal>`), Startbestand aus channels.yaml.

Jede Quelle kann auf Stile beschränkt werden (`styles`, leer = alle). Themen einer Quelle bekommen dann nur diese
Stile – z. B. Monatsübersichten nur als v3-Merkliste.
"""
from __future__ import annotations

import re
from dataclasses import asdict
from typing import Any

from .config import ChannelConfig, SourceConfig
from .db import Database

TYPES = {"rss": "RSS-Feed", "html": "Webseite"}  # Webseite: Artikel-Links per Link-Muster (Regex) erkennen


def _key(channel: str) -> str:
    return f"sources_{channel}"


def load_sources(db: Database, channel: ChannelConfig) -> list[SourceConfig]:
    """Gespeicherte Quellen; solange im Web nichts gespeichert wurde, die aus channels.yaml."""
    stored = db.get_setting(_key(channel.key))
    if not stored:
        return list(channel.sources)
    return [SourceConfig(**{**s, "styles": tuple(s.get("styles") or ())}) for s in stored]


def validate(sources: list[dict[str, Any]], style_keys: list[str]) -> list[str]:
    problems, names = [], set()
    for s in sources:
        name = s.get("name", "")
        label = f"„{name}“" if name else "Neue Quelle"
        if not name:
            problems.append("Jede Quelle braucht einen Namen.")
        elif name in names:
            problems.append(f"{label}: Name doppelt vergeben.")
        names.add(name)
        if s.get("type") not in TYPES:
            problems.append(f"{label}: Typ muss RSS oder Webseite sein.")
        if not re.match(r"^https?://[^\s/]+", s.get("url", "")):
            problems.append(f"{label}: Adresse muss mit http:// oder https:// beginnen.")
        if s.get("type") == "html":
            if not s.get("link_pattern"):
                problems.append(f"{label}: Webseiten brauchen ein Link-Muster (welche Links sind Artikel).")
            else:
                try:
                    re.compile(s["link_pattern"])
                except re.error as exc:
                    problems.append(f"{label}: Link-Muster ungültig ({exc}).")
        if not 1 <= int(s.get("max_items") or 0) <= 50:
            problems.append(f"{label}: Einträge pro Abruf 1–50.")
        if bad := [k for k in s.get("styles", []) if k not in style_keys]:
            problems.append(f"{label}: unbekannter Stil {', '.join(bad)}.")
    if not any(s.get("enabled") for s in sources):
        problems.append("Mindestens eine Quelle muss aktiv sein.")
    return problems


def save_sources(db: Database, channel: str, sources: list[dict[str, Any]], style_keys: list[str]) -> list[str]:
    problems = validate(sources, style_keys)
    if not problems:
        db.set_setting(_key(channel), [{**s, "styles": list(s.get("styles") or [])} for s in sources])
    return problems


def as_dicts(sources: list[SourceConfig]) -> list[dict[str, Any]]:
    return [{**asdict(s), "styles": list(s.styles)} for s in sources]


def allowed_styles(db: Database, channel: ChannelConfig, source_name: str, candidates: list[str]) -> list[str]:
    """Welche der Kandidaten-Stile die Quelle eines Themas erlaubt (unbekannte Quelle = keine Einschränkung)."""
    for s in load_sources(db, channel):
        if s.name == source_name and s.styles:
            return [k for k in candidates if k in s.styles]
    return list(candidates)


def source_stats(db: Database, channel: str, days: int = 30) -> dict[str, dict[str, int]]:
    """Je Quelle: neue Themen und daraus entstandene Videos der letzten N Tage (Entscheidungshilfe)."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = db._conn.execute(
        "SELECT source_name, COUNT(*), SUM(CASE WHEN video_path IS NOT NULL OR status IN "
        "('video','wartet_auf_freigabe','freigegeben','hochgeladen','paket_gesendet') THEN 1 ELSE 0 END) "
        "FROM topics WHERE channel=? AND created_at >= ? GROUP BY source_name", (channel, since))
    return {r[0]: {"topics": r[1], "videos": r[2] or 0} for r in rows}
