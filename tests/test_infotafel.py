"""Stil v4 „Infotafel 55+“ (Auftrag 30.11.2026)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from shorts import sample_data, styles
from shorts.config import Settings, load_channels
from shorts.db import Database, Status
from shorts.infotafel import (HOOK_RULE_HINT, V4_SYSTEM, choose_cta, cta_b_text, find_followup, hook_target,
                              validate_v4)
from shorts.merkliste import MerklisteScript

NOW = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("narration,target", [
    ("Bist du über 63? Hier alles auf einen Blick.", "Alter"),
    ("Du zahlst ab 2027 mehr. Hier alles auf einen Blick.", "Geld"),
    ("Als Rentner bekommst du bald mehr. Hier alles.", "Status"),
    ("Deine Krankenkasse wird teurer. Hier alles.", "Status"),
    ("Das solltest du jetzt wissen. Hier alles.", None),
    ("Du musst bald etwas ändern. Hier alles.", None),
])
def test_hook_nennt_alter_status_oder_geld(narration, target) -> None:
    assert hook_target(narration) == target


def test_validate_v4_meldet_hook_regel_und_v3_pruefungen() -> None:
    ok = MerklisteScript.model_validate(sample_data.SAMPLE_V4)
    assert validate_v4(ok) == []
    bad = MerklisteScript.model_validate({**sample_data.SAMPLE_V4,
                                          "narration": "Das solltest du wissen. Hier alles auf einen Blick, was "
                                                       "sich ab März für dich ändert, ganz kurz erklärt."})
    assert HOOK_RULE_HINT in validate_v4(bad)
    assert validate_v4(MerklisteScript.model_validate({**sample_data.SAMPLE_V4, "discard": True})) == []


def test_prompt_enthaelt_v4_regeln() -> None:
    assert "aged 55+" in V4_SYSTEM and "Keine Änderung mit Datum" in V4_SYSTEM and "Bist du über 63?" in V4_SYSTEM


def test_v4_ist_einziger_automatischer_stil() -> None:
    assert styles.creatable_keys() == ["v4", "v4.1"] and styles.auto_keys() == ["v4"]   # v4.1 nur von Hand
    db = Database(":memory:")
    db.set_setting("styles_de", ["v3"])                       # alte Einstellung → fällt auf v4
    assert styles.active_keys(db, "de", "alternate") == ["v4"]
    assert styles.get("v3").label and not styles.get("v3").creatable   # alte Videos bleiben anzeigbar


class _FakeWriter:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []


def test_drei_neuversuche_mit_ablehnungsgrund(monkeypatch) -> None:
    """Hook-Regel verletzt → bis zu 3 Neuversuche, der Grund geht jeweils ans Modell; danach Fehler."""
    from shorts.script import ClaudeScriptWriter
    bad = MerklisteScript.model_validate({**sample_data.SAMPLE_V4,
                                          "narration": "Das solltest du wissen. Hier alles auf einen Blick, was "
                                                       "sich ab März für dich ändert, ganz kurz erklärt."})
    good = MerklisteScript.model_validate(sample_data.SAMPLE_V4)
    w = ClaudeScriptWriter.__new__(ClaudeScriptWriter)
    w._channel, prompts = load_channels()["de"], []

    def call(user, output=None, system=None):
        prompts.append(user)
        return answers.pop(0)
    w._call = call
    answers = [bad, bad, bad, good]
    assert w.write_v4(headline="H", url="u", source_name="Q", text="T").narration == good.narration
    assert len(prompts) == 4 and all("Alter, Status noch Geld" in p for p in prompts[1:])
    answers, prompts[:] = [bad] * 4, []
    with pytest.raises(RuntimeError, match="nach 3 Neuversuchen.*Alter, Status noch Geld"):
        w.write_v4(headline="H", url="u", source_name="Q", text="T")
    assert len(prompts) == 4


# ------------------------------------------------------------------ Abo-Haken A/B
def _planned(db: Database, n: int, publish_at: str, date_label: str) -> int:
    tid = db.add_topic("de", f"https://bund.de/{n}", "Q", f"T{n}")
    script = {**sample_data.SAMPLE_V4, "date_label": date_label, "style": "v4-infotafel"}
    db.transition(tid, Status.SKRIPT, script_json=json.dumps(script))
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4")
    db.transition(tid, Status.FREIGEGEBEN)
    db.transition(tid, Status.HOCHGELADEN, youtube_id=f"Y{n}", publish_at=publish_at)
    db.update_fields(tid, yt_visibility="privat")
    return tid


def test_b_nur_mit_eingeplantem_folgevideo() -> None:
    db = Database(":memory:")
    script = sample_data.SAMPLE_V4
    assert choose_cta(script, db.planned_topics("de"), 99, "2026-12-01T13:00:00Z", {}).variant == "A"
    far = _planned(db, 1, "2026-12-10T13:00:00Z", "AB 1. JANUAR 2027")      # > 7 Tage → kein Verweis
    vague = _planned(db, 2, "2026-12-02T13:00:00Z", "2027")                  # kein Stichtag → kein Verweis
    assert find_followup(db.planned_topics("de"), 99, "2026-12-01T13:00:00Z") is None
    nxt = _planned(db, 3, "2026-12-03T13:00:00Z", "AB 1. JANUAR 2027")
    choice = choose_cta(script, db.planned_topics("de"), 99, "2026-12-01T13:00:00Z", {})
    assert (choice.variant, choice.followup_id, choice.b_possible) == ("B", nxt, True)
    assert choice.text == "Was sich ab Januar noch ändert, kommt Donnerstag – Kanal abonnieren"
    # Ausgleich: B schon öfter gewählt → diesmal A, aber als „B möglich“ markiert (fairer Vergleich)
    again = choose_cta(script, db.planned_topics("de"), 99, "2026-12-01T13:00:00Z", {"B": 2, "A": 1})
    assert (again.variant, again.b_possible) == ("A", True)
    assert far and vague


def test_upload_speichert_variante(monkeypatch) -> None:
    from shorts import upload
    db = Database(":memory:")
    tid = db.add_topic("de", "https://bund.de/new", "Q", "Neu")
    db.transition(tid, Status.SKRIPT, script_json=json.dumps({**sample_data.SAMPLE_V4, "style": "v4-infotafel"}),
                  style="v4-infotafel")
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4")
    db.transition(tid, Status.FREIGEGEBEN)
    sent = []
    monkeypatch.setattr(upload, "youtube_client", lambda ch: object())
    monkeypatch.setattr(upload, "upload_video", lambda yt, path, body: sent.append(path) or "VID")
    monkeypatch.setattr(upload, "notify", lambda s, text: None)
    quiet = replace(Settings(), telegram_bot_token=None, telegram_chat_id=None)
    ch = replace(load_channels()["de"], publish_slots=["Tue 14:00"])
    upload.run_uploads(quiet, db, ch, now=NOW, sleep=lambda s: None)
    t = db.get(tid)
    assert sent == ["/tmp/x.mp4"] and t.cta_variant == "A" and t.cta_b_possible == "0"
    assert t.cta_text.startswith("Schick das jemandem")
