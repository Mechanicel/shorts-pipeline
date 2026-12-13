"""Stil v4.1 „Countdown bis 2027“ (Auftrag 30.11.2026)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from shorts import sample_data, styles, upload
from shorts.config import Settings, load_channels
from shorts.countdown import (V41_SYSTEM, apply_countdown, compose_title, days_left, description_v41, slot_for,
                              validate_v41)
from shorts.db import Database, Status
from shorts.merkliste import MerklisteScript, layout, layout_problems
from shorts.ytsync import RescheduleError, countdown_mismatch, reschedule

NOW = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)


def test_zaehlung_aus_berliner_datum() -> None:
    assert days_left(slot_for(date(2026, 12, 1))) == 31
    assert days_left(slot_for(date(2026, 12, 3))) == 29
    assert days_left(slot_for(date(2026, 12, 31))) == 1
    assert days_left("2026-12-01T23:30:00Z") == 30           # 00:30 Berlin am 02.12. → 30
    assert slot_for(date(2026, 12, 1)) == "2026-12-01T13:00:00Z"   # 14:00 Berlin (Winterzeit)


def test_titel_und_zahl_folgen_dem_termin() -> None:
    s = apply_countdown({"title": "Mütterrente III – mehr Rente für Kinder vor 1992"}, slot_for(date(2026, 12, 3)))
    assert s["title"] == "Noch 29 Tage bis 2027: Mütterrente III – mehr Rente für Kinder vor 1992"
    moved = apply_countdown(s, slot_for(date(2026, 12, 5)))
    assert moved["title"].startswith("Noch 27 Tage") and moved["title_core"] == s["title_core"]
    assert compose_title("X", 1) == "Noch 1 Tag bis 2027: X"


def test_prompt_und_pruefung() -> None:
    assert "NEVER say the number" in V41_SYSTEM and "WITHOUT the series prefix" in V41_SYSTEM
    ok = MerklisteScript.model_validate(sample_data.SAMPLE_V41)
    assert validate_v41(ok) == []
    spoken = MerklisteScript.model_validate({**sample_data.SAMPLE_V41, "narration": "Du zahlst bald kein Rückporto "
                                             "mehr. Noch 31 Tage bis 2027, hier alles auf einen Blick für dich."})
    assert any("nicht gesprochen" in p for p in validate_v41(spoken))
    prefixed = MerklisteScript.model_validate({**sample_data.SAMPLE_V41, "title": "Noch 31 Tage bis 2027: X"})
    assert any("Präfix" in p for p in validate_v41(prefixed))


def test_safe_zone_mit_kleinem_badge() -> None:
    """Seit 14.12.2026: Countdown-Zahl nur als kleines Badge – 4 Punkte passen, die Safe Zone begrenzt trotzdem."""
    four = {**sample_data.SAMPLE_V4}
    assert layout_problems(four) == []
    blocks, problems = layout({**four, "countdown": 29})
    assert problems == [] and blocks[0].kind == "badge" and blocks[0].data["text"] == "NOCH 29 TAGE BIS 2027"
    six = {**four, "countdown": 29, "items": [dict(four["items"][0], note="eine lange Notiz für zwei Zeilen hier")] * 6}
    assert layout_problems(six)                                # zu viel für die Safe Zone


def test_beschreibung_mit_quellen_und_hinweis() -> None:
    s = {**sample_data.SAMPLE_V41, "date_label": "AB 1. JANUAR 2027", "sources": ["https://b.de/2"]}
    d = description_v41(s, "https://a.de/1", "Foto: Pixabay x")
    assert "Quellen:\nhttps://a.de/1\nhttps://b.de/2" in d and "Stichtag: AB 1. JANUAR 2027" in d
    assert "Keine Rechtsberatung" in d


def test_countdown_nie_automatisch() -> None:
    assert "v4.1" in styles.creatable_keys() and "v4.1" not in styles.auto_keys()


def _episode(db: Database, day: date, uploaded: bool = False) -> int:
    tid = db.add_topic("de", f"https://amt.de/{day}", "Countdown-Recherche", "Folge")
    script = apply_countdown({**sample_data.SAMPLE_V41, "style": "v4.1-countdown"}, slot_for(day))
    script["rendered_countdown"] = script["countdown"]
    db.update_fields(tid, style_pick="v4.1", publish_at=slot_for(day))
    db.transition(tid, Status.SKRIPT, script_json=json.dumps(script), style="v4.1-countdown")
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4", audio_path="/tmp/a.wav")
    db.transition(tid, Status.FREIGEGEBEN)
    if uploaded:
        db.transition(tid, Status.HOCHGELADEN, youtube_id="CD1")
        db.update_fields(tid, yt_visibility="privat")
    return tid


def test_hochgeladene_folge_nicht_still_verschieben() -> None:
    db = Database(":memory:")
    tid = _episode(db, date(2026, 12, 2), uploaded=True)
    assert countdown_mismatch(db.get(tid), slot_for(date(2026, 12, 2))) is None
    assert "Noch 30 Tage" in countdown_mismatch(db.get(tid), slot_for(date(2026, 12, 4)))
    with pytest.raises(RescheduleError, match="neu hochgeladen"):
        reschedule(db, object(), tid, slot_for(date(2026, 12, 4)), now=NOW)


@pytest.fixture
def quiet() -> Settings:
    return replace(Settings(), telegram_bot_token=None, telegram_chat_id=None)


def test_upload_nutzt_festen_termin_playlist_und_reserve(monkeypatch, quiet) -> None:
    db = Database(":memory:")
    blocker = db.add_topic("de", "https://x.de/rente", "Q", "Rentenreform")      # wie #4070: gleiche Minute
    db.transition(blocker, Status.SKRIPT, script_json=json.dumps(sample_data.SAMPLE_V4))
    db.transition(blocker, Status.VIDEO, video_path="/tmp/y.mp4")
    db.transition(blocker, Status.FREIGEGEBEN)
    db.transition(blocker, Status.HOCHGELADEN, youtube_id="OLD", publish_at=slot_for(date(2026, 12, 1)))
    db.update_fields(blocker, yt_visibility="privat")
    tid = _episode(db, date(2026, 12, 1))
    calls = []
    from shorts import ytsync
    monkeypatch.setattr(upload, "youtube_client", lambda ch: "YT")
    monkeypatch.setattr(upload, "upload_video", lambda yt, path, body: calls.append(("up", path, body)) or "NEW")
    monkeypatch.setattr(upload, "notify", lambda s, text: calls.append(("notify", text)))
    monkeypatch.setattr(ytsync, "add_to_series_playlist", lambda db_, yt, ch, vid: calls.append(("pl", vid)))
    monkeypatch.setattr(ytsync, "unschedule", lambda db_, yt, t: calls.append(("res", t)))
    upload.run_uploads(quiet, db, load_channels()["de"], now=NOW, sleep=lambda s: None)
    up = [c for c in calls if c[0] == "up"][0]
    assert up[2]["snippet"]["title"].startswith("Noch 31 Tage bis 2027: ")
    assert up[2]["status"]["publishAt"] == "2026-12-01T13:00:00Z" and up[1] == "/tmp/x.mp4"   # Zahl passt
    assert ("pl", "NEW") in calls and ("res", blocker) in calls
    assert "Reserve" in [c for c in calls if c[0] == "notify"][0][1]


def test_vorbeier_countdown_termin_wird_nicht_irgendwann_hochgeladen(monkeypatch, quiet) -> None:
    db = Database(":memory:")
    tid = _episode(db, date(2026, 12, 1))
    monkeypatch.setattr(upload, "youtube_client", lambda ch: "YT")
    monkeypatch.setattr(upload, "upload_video", lambda *a: pytest.fail("darf nicht hochladen"))
    monkeypatch.setattr(upload, "notify", lambda s, text: None)
    upload.run_uploads(quiet, db, load_channels()["de"], now=datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc),
                       sleep=lambda s: None)
    assert db.get(tid).status == Status.FREIGEGEBEN
