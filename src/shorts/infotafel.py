"""Stil v4 „Infotafel 55+“ (ersetzt v2 und v3 seit 30.11.2026).

Basis ist die v3-Merkliste (eine Tafel, 3–6 Punkte, Loop), aber:
- 12–13 s statt 8–12 s (mehr Lesezeit; Publikum v. a. 55+),
- Hook-Regel: der erste Satz spricht mit „du“ an UND nennt Alter, Status oder Geld
  („Bist du über 63 …“, „Du zahlst ab 2027 …“); bis zu 3 Neuversuche mit Ablehnungsgrund, danach „Braucht dich“,
- nur echte Änderungen mit Datum (kein reiner Ratgeber),
- Abo-Haken als A/B-Test: A = „Schick das jemandem, der …“ (vom Modell), B = „Was sich ab <Monat> noch ändert,
  kommt <Wochentag> – Kanal abonnieren“. B nur, wenn ein passendes Folgevideo wirklich eingeplant ist; entschieden
  wird beim Upload (erst dann steht der eigene Termin fest), dann wird die Tafel mit B neu gerendert.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .deadline import BERLIN, deadline_of
from .merkliste import V3_SYSTEM, MerklisteScript, layout_problems, validate_v3
from .script import hook_of

STYLE_V4 = "v4-infotafel"
MIN_SECONDS_V4, MAX_SECONDS_V4 = 12.0, 13.0
MAX_RETRIES_V4 = 3
FOLLOWUP_MAX_DAYS = 7  # „kommt Mittwoch“ ist nur innerhalb einer Woche eindeutig

MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]
WOCHENTAGE_LANG = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]

# ------------------------------------------------------------------ Hook-Regel
_AGE = re.compile(r"\b(über|ab|unter|bis|mit|vor)\s+\d{2}\b|\b\d{2}\s*(jahre|jährig\w*|\+)|\bjahrgang\b|\bgeboren\b"
                  r"|\bsenior\w*|\bruhestand\b|\brentenalter\b|\bälter\b", re.IGNORECASE)
_STATUS = re.compile(
    r"\b(rentner\w*|rente\w*|pension\w*|beamt\w*|arbeitnehmer\w*|angestellt\w*|selbst(st)?ändig\w*|minijob\w*"
    r"|mieter\w*|vermieter\w*|eigentümer\w*|hausbesitzer\w*|eltern|großeltern|oma|opa|witwe\w*|witwer|erb\w*"
    r"|pflege\w*|kassenpatient\w*|privatpatient\w*|patient\w*|versichert\w*|krankenkass\w*|kasse|autofahrer\w*"
    r"|kund\w*|verbraucher\w*|sparer\w*|steuerzahler\w*|schwerbehindert\w*|alleinstehend\w*|verheiratet\w*"
    r"|ehepaar\w*|kontoinhaber\w*|bankkund\w*|arbeitslos\w*|bürgergeld\w*|grundsicherung\w*)\b", re.IGNORECASE)
_MONEY = re.compile(
    r"€|\beuro\b|\bcent\b|\bgeld\w*|\bzahl\w*|\bkost\w*|\bspar\w*|\bbekomm\w*|\berstatt\w*|\bsteuer\w*|\bbeitr\w*"
    r"|\bzuschuss\w*|\bzuschläg\w*|\bteur\w*|\bbillig\w*|\bgebühr\w*|\bprozent\b|%|\bverlier\w*|\blohn\w*"
    r"|\bgehalt\w*|\bzuzahl\w*|\bprämie\w*|\bbonus\b|\bzurück\b|\bmehr\s+netto\b", re.IGNORECASE)

HOOK_RULE_HINT = ("Erster Satz nennt weder Alter, Status noch Geld (z. B. 'Bist du über 63 …', 'Du zahlst ab 2027 …', "
                  "'Als Rentner bekommst du …').")


def hook_target(narration: str) -> str | None:
    """Welche Zielgruppen-Angabe der Hook macht: 'Alter' | 'Status' | 'Geld' | None."""
    hook = hook_of(narration)
    for name, rx in (("Alter", _AGE), ("Status", _STATUS), ("Geld", _MONEY)):
        if rx.search(hook):
            return name
    return None


def v4_hook_problems(narration: str) -> list[str]:
    return [] if hook_target(narration) else [HOOK_RULE_HINT]


def validate_v4(s: MerklisteScript) -> list[str]:
    """v3-Prüfungen (Längen, du, kein Datum vorn, Layout, CTA) + v4-Hook-Regel."""
    if s.discard or not s.list_possible:
        return []
    return validate_v3(s) + v4_hook_problems(s.narration)


def _sub(text: str, old: str, new: str) -> str:
    if old not in text:  # v3-Prompt geändert → v4 bewusst nachziehen statt still falsch
        raise RuntimeError(f"V4-Prompt: Stelle nicht gefunden: {old[:50]}")
    return text.replace(old, new)


V4_SYSTEM = V3_SYSTEM
V4_SYSTEM = _sub(V4_SYSTEM, "(audience: ordinary people in {locale})",
                 "(audience: mostly people aged 55+ in {locale} – pensioners, people close to retirement, their "
                 "families)")
V4_SYSTEM = _sub(V4_SYSTEM, "2. Discard the topic (discard=true) if",
                 "2. Discard the topic (discard=true) if the source contains no real change with a date (a new rule, "
                 "amount, fee, deadline or court ruling with an effective date or deadline) – pure advice, tips, "
                 "product tests and explanations of unchanged rules are discarded with discard_reason starting "
                 "\"Keine Änderung mit Datum\". Also discard")
V4_SYSTEM = _sub(V4_SYSTEM, 'talks to the viewer as "du", names a concrete gain/loss or opens a curiosity gap,',
                 'talks to the viewer as "du" AND names the viewer\'s age, status or money right away – e.g. "Bist du '
                 'über 63?", "Du zahlst ab 2027 mehr.", "Als Rentner bekommst du mehr Geld.", "Deine Krankenkasse '
                 'wird teurer." –')


def script_json_v4(s: MerklisteScript) -> dict:
    data = s.model_dump()
    data["style"] = STYLE_V4
    data["hook_target"] = hook_target(s.narration)
    return data


# ------------------------------------------------------------------ Abo-Haken A/B
@dataclass(frozen=True)
class CtaChoice:
    variant: str                  # "A" | "B"
    text: str                     # CTA auf der Tafel
    b_possible: bool              # gab es ein passendes Folgevideo?
    followup_id: int | None = None


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def find_followup(planned: list, topic_id: int, slot_iso: str):
    """Nächstes eingeplantes Video nach diesem Termin (≤ 7 Tage) mit einem Stichtag – darauf verweist B."""
    slot = _dt(slot_iso)
    for t in sorted(planned, key=lambda x: x.publish_at or ""):
        if t.id == topic_id or not t.publish_at:
            continue
        when = _dt(t.publish_at)
        if when <= slot:
            continue
        if when - slot > timedelta(days=FOLLOWUP_MAX_DAYS):
            break
        dl = deadline_of(t.script, slot.astimezone(BERLIN).date())
        if dl and dl.kind == "Stichtag" and dl.day >= slot.astimezone(BERLIN).date():
            return t
    return None


def cta_b_text(followup) -> str:
    when = _dt(followup.publish_at).astimezone(BERLIN)
    dl = deadline_of(followup.script, when.date())
    return f"Was sich ab {MONATE[dl.day.month - 1]} noch ändert, kommt {WOCHENTAGE_LANG[when.weekday()]} – Kanal abonnieren"


def choose_cta(script: dict, planned: list, topic_id: int, slot_iso: str, counts: dict[str, int]) -> CtaChoice:
    """B nur mit echtem Folgevideo; dann abwechselnd (die seltener genutzte Variante unter den B-fähigen Videos),
    damit beide Gruppen vergleichbar groß sind. Passt B nicht auf die Tafel → A."""
    a = CtaChoice("A", script.get("cta", ""), False)
    followup = find_followup(planned, topic_id, slot_iso)
    if followup is None:
        return a
    b_text = cta_b_text(followup)
    if layout_problems({**script, "cta": b_text}):
        return CtaChoice("A", a.text, False)
    if counts.get("B", 0) > counts.get("A", 0):
        return CtaChoice("A", a.text, True, followup.id)
    return CtaChoice("B", b_text, True, followup.id)
