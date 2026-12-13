"""Reserve-Autopilot, Reserve-Warnung, Vorrat-Ziel und Countdown-Teaser (Auftrag 06.12.2026)."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from shorts import sample_data
from shorts.config import load_channels
from shorts.countdown import apply_countdown, apply_teaser, slot_for, teaser_text
from shorts.db import Database, Status
from shorts.deadline import planned_stock, stock_summary
from shorts.merkliste import cta_problems, layout
from shorts.reserve import autopilot_slot, reserve_candidates, reserve_warning, today_covered
from shorts.upload import build_metadata

NOON = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)  # 12:00 Berlin


def _db() -> Database:
    return Database(":memory:")


def _add(db, url, status, **fields) -> int:
    tid = db.add_topic("de", url, "Test", url)
    db.update_fields(tid, status=status, script_json=json.dumps({"title": url, "items": []}), **fields)
    return tid


# ------------------------------------------------------------------ Teaser
def test_teaser_text_und_letzter_tag() -> None:
    assert teaser_text(25) == "Morgen: noch 24 Tage – folgen, damit du nichts verpasst"
    assert teaser_text(2) == "Morgen: noch 1 Tag – folgen, damit du nichts verpasst"
    assert teaser_text(1) == ""


def test_teaser_abgeschaltet() -> None:
    """Auftrag 13.12.2026: Teaser raus – auch mit Folge am nächsten Tag bleibt er leer."""
    db = _db()
    today = _add(db, "a", Status.SKRIPT, style_pick="v4.1", publish_at=slot_for(date(2026, 12, 7)))
    _add(db, "b", Status.NEU, style_pick="v4.1", publish_at=slot_for(date(2026, 12, 8)))
    script = apply_countdown({"title": "X"}, slot_for(date(2026, 12, 7)))
    assert apply_teaser(script, db.planned_topics("de"), today, slot_for(date(2026, 12, 7)))["teaser"] == ""


def test_teaser_nur_mit_folge_am_naechsten_tag(monkeypatch) -> None:
    import shorts.countdown as cd
    monkeypatch.setattr(cd, "TEASER_ENABLED", True)
    db = _db()
    today = _add(db, "a", Status.SKRIPT, style_pick="v4.1", publish_at=slot_for(date(2026, 12, 7)))
    script = apply_countdown({"title": "X"}, slot_for(date(2026, 12, 7)))
    assert apply_teaser(script, db.planned_topics("de"), today, slot_for(date(2026, 12, 7)))["teaser"] == ""
    nxt = _add(db, "b", Status.NEU, style_pick="v4.1", publish_at=slot_for(date(2026, 12, 8)))
    s = apply_teaser(script, db.planned_topics("de"), today, slot_for(date(2026, 12, 7)))
    assert s["teaser"] == "Morgen: noch 24 Tage – folgen, damit du nichts verpasst" and s["teaser_next_id"] == nxt
    db.update_fields(nxt, status=Status.FEHLER)  # kaputte Folge zählt nicht als „morgen geplant“
    assert apply_teaser(script, db.planned_topics("de"), today, slot_for(date(2026, 12, 7)))["teaser"] == ""


def test_teaser_ersetzt_cta_ohne_hoehe_zu_aendern() -> None:
    base = {**sample_data.SAMPLE_V41, "countdown": 25}
    with_teaser = {**base, "teaser": teaser_text(25)}
    h = {b.kind: b for b in layout(with_teaser)[0]}["cta"].h
    end = {b.kind: b for b in layout({**with_teaser, "_teaser_phase": True})[0]}["cta"]
    assert end.h == h and " ".join(end.data["lines"]).startswith("Morgen: noch 24 Tage")


def test_cta_angehoerigen_winkel() -> None:
    assert cta_problems("Schick das deiner Mutter.") == []
    assert cta_problems("Schick das deinem Vater, wenn er Tabletten nimmt.") == []
    assert cta_problems("Schick das deinen Eltern.") == []
    assert cta_problems("Schick das deiner Mutter und folge uns.")
    assert cta_problems("Teile das mit deiner Mutter.")


# ------------------------------------------------------------------ Reserve
def test_reserve_kandidaten_und_warnung() -> None:
    db = _db()
    up = _add(db, "up", Status.HOCHGELADEN, youtube_id="Y1", yt_visibility="privat")
    fg = _add(db, "fg", Status.FREIGEGEBEN, reserve="1")
    _add(db, "cd", Status.FREIGEGEBEN, style_pick="v4.1")                       # Countdown: nie Reserve
    _add(db, "plan", Status.HOCHGELADEN, youtube_id="Y2", yt_visibility="privat",
         publish_at="2026-12-09T13:00:00Z")                                     # hat Termin
    _add(db, "pub", Status.HOCHGELADEN, youtube_id="Y3", yt_visibility="öffentlich")
    cands = reserve_candidates(db, "de", NOON)
    assert [t.id for t in cands] == [fg, up]   # markierte Reserve zuerst
    assert reserve_warning(cands) is None
    assert "1 von mindestens 2" in reserve_warning(cands[:1])


def test_reserve_ohne_vergangene_frist() -> None:
    db = _db()
    tid = _add(db, "frist", Status.FREIGEGEBEN)
    db.update_fields(tid, script_json=json.dumps({"title": "x", "date_label": "BIS 30. NOVEMBER 2026"}))
    assert reserve_candidates(db, "de", NOON) == []


def test_heute_abgedeckt() -> None:
    db = _db()
    assert today_covered(db, "de", NOON) is None
    tid = _add(db, "pub", Status.HOCHGELADEN, youtube_id="Y", yt_visibility="öffentlich",
               yt_published_at="2026-12-06T09:00:00Z")
    assert today_covered(db, "de", NOON).id == tid
    db2 = _db()
    t2 = _add(db2, "plan", Status.HOCHGELADEN, youtube_id="Y", yt_visibility="privat",
              publish_at="2026-12-06T16:00:00Z")
    assert today_covered(db2, "de", NOON).id == t2


def test_autopilot_termin() -> None:
    berlin = lambda h, m=0: datetime(2026, 12, 6, h - 1, m, tzinfo=timezone.utc)  # noqa: E731 (Winterzeit)
    assert autopilot_slot(berlin(12)).hour == 14
    assert autopilot_slot(berlin(13, 45)).hour == 15        # 14:00 zu knapp → nächste volle Stunde
    assert autopilot_slot(berlin(15, 30)).hour == 16
    assert autopilot_slot(berlin(16, 30)).hour == 17
    assert autopilot_slot(berlin(16, 50)) is None           # 17:00 zu knapp, später nicht mehr


def test_reserve_upload_privat_ohne_termin() -> None:
    db = _db()
    tid = _add(db, "r", Status.FREIGEGEBEN, reserve="1")
    body = build_metadata(db.get(tid), load_channels()["de"], None, private=True)
    assert body["status"]["privacyStatus"] == "private" and "publishAt" not in body["status"]
    assert build_metadata(db.get(tid), load_channels()["de"], None)["status"]["privacyStatus"] == "public"


def test_vorrat_ziel_zehn_tage() -> None:
    stock = planned_stock(["2026-12-07T13:00:00Z", "2026-12-08T13:00:00Z"], NOON)
    assert "2 von 10 Tagen am Stück" in stock_summary(stock)
