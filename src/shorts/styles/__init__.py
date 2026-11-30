"""Stil-Register: jede Gestaltung (v2 Hook-Tafel, v3 Merkliste, …) ist ein Modul mit derselben Schnittstelle.

Neuer Stil = neue Datei in diesem Paket (Unterklasse von `Style`) + ein Eintrag in `_REGISTRY` unten. Pipeline, Bot,
Upload, Web und CLI lesen nur aus dem Register. Welche Stile „Abwechselnd“ verwendet, steht je Kanal in den
Einstellungen (`styles_<kanal>` in app_settings); Standard bis zur ersten Änderung: STYLE_MODE aus .env.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..db import Database, Topic
    from ..pipeline import Pipeline


@dataclass
class Draft:
    """Ergebnis von Style.write. kind: ok (Skript fertig) | discard (Thema verwerfen) | unfit (passt nicht zum Stil)."""
    kind: str
    data: dict[str, Any] = field(default_factory=dict)   # Skript als dict (für Dubletten-Prüfung und script_json)
    warnings: list[str] = field(default_factory=list)    # Hinweise für die Freigabe
    reason: str = ""                                       # Verwerf- bzw. Unpassend-Grund


class Style:
    key = ""                 # kurz, für CLI/Web/Einstellungen: "v2"
    db_value = ""            # in topics.style und script_json["style"]: "v2-hook-frame0"
    label = ""               # Anzeige: "v2 · Hook-Tafel"
    color = "#94a3b8"        # Diagrammfarbe (Statistik)
    creatable = True         # False = nur noch für alte Videos (Anzeige/Statistik)
    auto = True              # False = nie in „Abwechselnd“, nur von Hand gewählt (z. B. Countdown-Folgen)
    always_possible = True   # False = kann „passt nicht“ melden (z. B. v3 ohne Liste) → Ersatzstil
    has_board = False        # Tafel-Bild board.png neben dem Video (Freigabe, Telegram)
    card_template = ""       # Jinja-Teilvorlage für die Freigabe-Karte (templates/styles/…)
    shows_word_count = True  # Wortzahl des Sprechtexts auf der Freigabe-Karte anzeigen
    description_hint = ""    # ein Satz für die Einstellungen: was macht den Stil aus

    def supported(self, writer: Any) -> bool:
        """Kann der Skript-Schreiber diesen Stil? (Test-/Dry-Run-Schreiber können weniger.)"""
        return True

    def write(self, pipe: "Pipeline", topic: "Topic", args: dict, text: str) -> Draft:
        raise NotImplementedError

    def render(self, pipe: "Pipeline", topic: "Topic", script: dict, out_dir: Path) -> Path:
        raise NotImplementedError

    def review_text(self, topic: "Topic", eur_per_usd: float) -> str:
        raise NotImplementedError

    def description(self, topic: "Topic", hashtags: list[str]) -> str:
        """YouTube-Beschreibung ohne Hashtags-Zeile am Ende (die hängt upload.build_metadata an)."""
        s = topic.script or {}
        credit = f"\n{topic.background_credit}" if topic.background_credit else ""
        return (f"{s.get('description', '')}\n\nQuelle: {topic.url}{credit}\n\n"
                "Alle Angaben ohne Gewähr, Stand bei Veröffentlichung.")

    def warning_badges(self, topic: "Topic") -> list[str]:
        """Stil-spezifische Faktencheck-Hinweise auf der Freigabe-Karte."""
        return []

    def unfit_note(self, reason: str) -> str:
        return f"{self.key} nicht möglich: {reason}"

    def prepare_upload(self, db: "Database", channel: Any, topic: "Topic", slot: str | None,
                       now: Any) -> tuple[str, dict]:
        """Kurz vor dem Upload (Termin steht fest): Videodatei und zusätzliche DB-Felder. Standard: unverändert."""
        return topic.video_path or "", {}

    def fixed_slot(self, topic: "Topic") -> str | None:
        """Termin, an den das Video gebunden ist (Countdown-Folge); None = normale Slot-Vergabe."""
        return None

    def after_upload(self, db: "Database", channel: Any, topic: "Topic", video_id: str, youtube: Any) -> list[str]:
        """Nach erfolgreichem Upload (z. B. Playlist). Liefert Hinweise für die Telegram-Meldung."""
        return []


class LegacyStyle(Style):
    """Erste Videos ohne gespeicherten Stil – nur Anzeige und Statistik."""
    key, db_value, label, color, creatable = "v1", "v1", "v1 · Start", "#94a3b8", False
    card_template = "styles/hook_tafel.html"  # gleiche Felder wie v2 (Sprechtext, Faktenkarten, Belege)

    def render(self, pipe, topic, script, out_dir):
        return registry()["v2"].render(pipe, topic, script, out_dir)

    def review_text(self, topic, eur_per_usd):
        return registry()["v2"].review_text(topic, eur_per_usd)

    def warning_badges(self, topic):
        return registry()["v2"].warning_badges(topic)


def _build() -> dict[str, Style]:
    from .hook_tafel import HookTafel
    from .countdown import Countdown
    from .infotafel import InfoTafel
    from .merkliste import Merkliste
    styles: list[Style] = [LegacyStyle(), HookTafel(), Merkliste(), InfoTafel(), Countdown()]  # neue hinten
    return {s.key: s for s in styles}


_REGISTRY: dict[str, Style] | None = None


def registry() -> dict[str, Style]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _build()
    return _REGISTRY


def get(key: str) -> Style:
    """Stil per Kurzname ("v3") oder DB-Wert ("v3-merkliste"); unbekannt → KeyError."""
    reg = registry()
    if key in reg:
        return reg[key]
    for s in reg.values():
        if s.db_value == key:
            return s
    raise KeyError(f"Unbekannter Stil '{key}'. Verfügbar: {', '.join(creatable_keys())}")


def creatable_keys() -> list[str]:
    return [k for k, s in registry().items() if s.creatable]


def of_topic(topic: "Topic") -> Style:
    """Stil eines Themas (Spalte style, sonst script_json, sonst v1)."""
    value = topic.style or (topic.script or {}).get("style") or "v1"
    try:
        return get(value)
    except KeyError:
        return registry()["v1"]


def of_script(script: dict | None) -> Style:
    try:
        return get((script or {}).get("style") or "v1")
    except KeyError:
        return registry()["v1"]


# ------------------------------------------------------------------ aktive Stile je Kanal (Einstellungen)
def auto_keys() -> list[str]:
    """Stile, die „Abwechselnd“ automatisch vergeben darf."""
    return [k for k in creatable_keys() if registry()[k].auto]


def default_active(style_mode: str) -> list[str]:
    mode = (style_mode or "alternate").lower()
    if mode in registry() and registry()[mode].creatable and registry()[mode].auto:
        return [mode]
    try:
        st = get(mode)
        return [st.key] if st.creatable and st.auto else auto_keys()
    except KeyError:
        return auto_keys()  # alternate


def active_keys(db: "Database", channel: str, style_mode: str) -> list[str]:
    stored = db.get_setting(f"styles_{channel}")
    keys = [k for k in (stored or []) if k in auto_keys()]
    return keys or default_active(style_mode)


def save_active(db: "Database", channel: str, keys: list[str]) -> list[str]:
    keys = [k for k in auto_keys() if k in keys]  # Reihenfolge wie im Register, nur gültige
    if not keys:
        return ["Mindestens einen Stil für „Abwechselnd“ auswählen."]
    db.set_setting(f"styles_{channel}", keys)
    return []
