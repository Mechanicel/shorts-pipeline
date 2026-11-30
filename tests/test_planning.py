"""Planung 10–17 Uhr, Termine je Video, Tauschen, Verwerfen (Auftrag 30.11.2026)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shorts import sample_data
from shorts.config import Settings, load_channels
from shorts.countdown import apply_countdown, slot_for
from shorts.db import Database, Status
from shorts.planning import (apply_local, check_swap, check_target, discard, discard_plan, local_value, neighbour,
                             parse_local)
from shorts.upload import next_free_slot, upcoming_free_slots
from shorts.web.app import create_app
from shorts.web.schedule import DEFAULT_PLAN, plan_slots
from shorts.ytsync import swap

NOW = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)
PLAN = dict(DEFAULT_PLAN)


def _approved(db: Database, n: int, publish_at: str | None = None, script: dict | None = None) -> int:
    tid = db.add_topic("de", f"https://bund.de/{n}", "Q", f"T{n}")
    db.transition(tid, Status.SKRIPT, script_json=json.dumps(script or sample_data.SAMPLE_V4))
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4")
    db.transition(tid, Status.FREIGEGEBEN, publish_at=publish_at)
    return tid


def _uploaded(db: Database, n: int, publish_at: str | None, vis: str = "privat", script: dict | None = None) -> int:
    tid = _approved(db, n, script=script)
    db.transition(tid, Status.HOCHGELADEN, youtube_id=f"Y{n}", publish_at=publish_at)
    db.update_fields(tid, yt_visibility=vis)
    return tid


# ------------------------------------------------------------------ Slots / Zeitzone
def test_ein_video_pro_tag_auch_bei_eigener_uhrzeit() -> None:
    slots = plan_slots(PLAN)
    assert slots[0] == "Mon 14:00" and len(slots) == 7
    taken = {"2026-12-01T10:30:00Z"}                       # Di 11:30 (eigene Uhrzeit) belegt den ganzen Tag
    assert next_free_slot(slots, taken, NOW) == "2026-12-02T13:00:00Z"   # → Mi 14:00
    assert upcoming_free_slots(slots, set(), NOW, 2) == ["2026-12-01T13:00:00Z", "2026-12-02T13:00:00Z"]


def test_zeitzone_sommer_und_winter() -> None:
    summer = datetime(2027, 6, 30, 12, 0, tzinfo=timezone.utc)
    assert next_free_slot(plan_slots(PLAN), set(), summer) == "2027-07-01T12:00:00Z"   # 14:00 MESZ = 12:00 UTC
    assert parse_local("2027-03-28T14:30") == datetime(2027, 3, 28, 12, 30, tzinfo=timezone.utc)  # erster MESZ-Tag
    assert parse_local("2026-12-07T14:30") == datetime(2026, 12, 7, 13, 30, tzinfo=timezone.utc)
    assert local_value("2027-07-01T12:00:00Z") == "2027-07-01T14:00"


# ------------------------------------------------------------------ Termin prüfen
def test_termin_pruefungen() -> None:
    db = Database(":memory:")
    a = _approved(db, 1)
    _uploaded(db, 2, "2026-12-02T13:00:00Z")
    t = db.get(a)
    assert check_target(db, t, datetime(2026, 11, 30, 21, 5, tzinfo=timezone.utc), PLAN, NOW).errors   # < 15 min
    same = check_target(db, t, parse_local("2026-12-02T14:00"), PLAN, NOW)
    assert any("genau diesen Termin" in e for e in same.errors)
    day = check_target(db, t, parse_local("2026-12-02T11:00"), PLAN, NOW)
    assert day.ok and any("selben Tag" in w for w in day.warnings)
    late = check_target(db, t, parse_local("2026-12-03T19:30"), PLAN, NOW)
    assert late.ok and any("außerhalb des Fensters 10:00–17:00" in w for w in late.warnings)   # warnen, erlauben
    assert check_target(db, t, parse_local("2026-12-03T14:00"), PLAN, NOW).warnings == []


def test_oeffentlich_und_unfreigegeben_nicht_planbar() -> None:
    db = Database(":memory:")
    pub = _uploaded(db, 1, None, vis="öffentlich")
    assert check_target(db, db.get(pub), parse_local("2026-12-03T14:00"), PLAN, NOW).errors
    tid = db.add_topic("de", "https://bund.de/x", "Q", "X")
    assert check_target(db, db.get(tid), parse_local("2026-12-03T14:00"), PLAN, NOW).errors


def test_countdown_zahl_beim_verschieben() -> None:
    db = Database(":memory:")
    script = apply_countdown({**sample_data.SAMPLE_V41, "style": "v4.1-countdown"}, slot_for(date(2026, 12, 3)))
    script["rendered_countdown"] = script["countdown"]
    up = _uploaded(db, 1, slot_for(date(2026, 12, 3)), script=script)
    fr = _approved(db, 2, slot_for(date(2026, 12, 4)), script=script)
    moved_up = check_target(db, db.get(up), parse_local("2026-12-05T14:00"), PLAN, NOW)
    assert any("neu hochgeladen" in e for e in moved_up.errors)                 # hochgeladen: nicht still
    assert check_target(db, db.get(up), parse_local("2026-12-03T11:00"), PLAN, NOW).ok   # gleicher Tag = gleiche Zahl
    moved_fr = check_target(db, db.get(fr), parse_local("2026-12-06T14:00"), PLAN, NOW)
    assert moved_fr.ok and any("Countdown-Zahl wird 26" in w for w in moved_fr.warnings)
    apply_local(db, db.get(fr), parse_local("2026-12-06T14:00"))
    t = db.get(fr)
    assert t.publish_at == "2026-12-06T13:00:00Z" and t.script["title"].startswith("Noch 26 Tage")


# ------------------------------------------------------------------ Tauschen
class FakeYT:
    def __init__(self, status: dict[str, dict]) -> None:
        self.status, self.updates, self.deleted = status, [], []

    def videos(self):
        return self

    def list(self, part, id):
        self._req = ("list", id)
        return self

    def update(self, part, body):
        self._req = ("update", body)
        return self

    def delete(self, id):
        self._req = ("delete", id)
        return self

    def execute(self):
        kind, arg = self._req
        if kind == "list":
            return {"items": [{"id": arg, "status": dict(self.status[arg])}]} if arg in self.status else {"items": []}
        if kind == "update":
            self.updates.append(arg)
            self.status[arg["id"]].update(arg["status"])
            return {"id": arg["id"], "status": self.status[arg["id"]]}
        self.deleted.append(arg)
        return {}


def test_tauschen_hochgeladen_per_api_freigegeben_in_db() -> None:
    db = Database(":memory:")
    a = _uploaded(db, 1, "2026-12-02T13:00:00Z")
    b = _approved(db, 2, "2026-12-03T13:00:00Z")
    assert neighbour(db, a, "down", NOW).id == b and neighbour(db, a, "up", NOW) is None
    assert check_swap(db, db.get(a), db.get(b), PLAN, NOW).ok
    yt = FakeYT({"Y1": {"privacyStatus": "private", "publishAt": "2026-12-02T13:00:00Z", "license": "youtube"}})
    swap(db, yt, a, b, NOW)
    assert db.get(a).publish_at == "2026-12-03T13:00:00Z" and db.get(b).publish_at == "2026-12-02T13:00:00Z"
    assert yt.updates[0]["status"]["publishAt"] == "2026-12-03T13:00:00Z"
    assert yt.updates[0]["status"]["license"] == "youtube"              # kompletter status mitgeschickt


# ------------------------------------------------------------------ Verwerfen
def test_verwerfen_ohne_youtube_sperrt_thema_und_gibt_termin_frei() -> None:
    db = Database(":memory:")
    tid = _approved(db, 1, "2026-12-03T13:00:00Z")
    assert db.taken_publish_slots("de") == {"2026-12-03T13:00:00Z"}
    t = discard(db, tid, "duplikat")
    assert t.status == Status.VERWORFEN and t.publish_at is None and "Verworfen (Betreiber): Duplikat" in t.note
    assert db.taken_publish_slots("de") == set()
    assert tid in [c.id for c in db.covered_topics("de")]             # gesperrt: zählt als behandelt
    assert db.get(tid).script_json                                       # kein Hard-Delete


def test_verwerfen_privat_nur_mit_bestaetigung_oeffentlich_nie() -> None:
    db = Database(":memory:")
    priv = _uploaded(db, 1, "2026-12-03T13:00:00Z")
    pub = _uploaded(db, 2, None, vis="öffentlich")
    assert discard_plan(db.get(priv)).youtube_delete and not discard_plan(db.get(pub)).allowed
    with pytest.raises(ValueError, match="öffentlich"):
        discard(db, pub, "")
    yt = FakeYT({"Y1": {"privacyStatus": "private"}})
    with pytest.raises(ValueError, match="nicht bestätigt"):
        discard(db, priv, "", youtube=yt, confirmed_id="falsch")
    assert yt.deleted == []
    t = discard(db, priv, "schlecht", youtube=yt, confirmed_id="Y1")
    assert yt.deleted == ["Y1"] and t.status == Status.VERWORFEN and t.yt_visibility == "gelöscht"


def test_verwerfen_loescht_nicht_wenn_inzwischen_oeffentlich() -> None:
    db = Database(":memory:")
    priv = _uploaded(db, 1, "2026-12-01T13:00:00Z")
    yt = FakeYT({"Y1": {"privacyStatus": "public"}})                     # in Studio veröffentlicht, DB weiß es nicht
    with pytest.raises(ValueError, match="inzwischen öffentlich"):
        discard(db, priv, "", youtube=yt, confirmed_id="Y1")
    assert yt.deleted == [] and db.get(priv).status == Status.HOCHGELADEN


# ------------------------------------------------------------------ Webinterface
@pytest.fixture
def web(tmp_path: Path):
    settings = replace(Settings(), data_dir=tmp_path / "data", output_dir=tmp_path / "output",
                       telegram_bot_token=None, telegram_chat_id=None)
    settings.data_dir.mkdir()
    settings.output_dir.mkdir()
    client = TestClient(create_app(settings, start_scheduler=False))
    client.post("/setup", data={"password": "testpasswort123", "password2": "testpasswort123"})
    started = []
    client.app.state.runner.launch = lambda kind, args, trigger: started.append(args) or 1
    return Database(settings.db_path), client, started


def test_web_planen_tauschen_verwerfen(web) -> None:
    db, client, started = web
    future = datetime.now(timezone.utc).replace(microsecond=0)
    d1 = (future.astimezone().date().toordinal() + 3)
    day1, day2 = date.fromordinal(d1), date.fromordinal(d1 + 1)
    a = _approved(db, 1, slot_for(day1))
    b = _uploaded(db, 2, slot_for(day2))
    page = client.get("/videos?tab=geplant").text
    assert 'type="datetime-local"' in page and f"#{a}" in page and "Verwerfen" in page
    r = client.post(f"/topics/{a}/schedule", data={"at": f"{day1.isoformat()}T19:15"}, follow_redirects=True)
    assert "außerhalb des Fensters" in r.text and db.get(a).publish_at.endswith(":15:00Z")
    r = client.post(f"/topics/{a}/schedule", data={"at": "2020-01-01T14:00"}, follow_redirects=True)
    assert "Zukunft" in r.text
    r = client.post(f"/topics/{b}/schedule", data={"at": f"{day2.isoformat()}T11:00"}, follow_redirects=True)
    assert started[-1][:4] == ["reschedule", "--channel", "de", str(b)]          # hochgeladen → API-Job
    client.post(f"/topics/{a}/move", data={"direction": "down"})
    assert started[-1] == ["swap", str(a), str(b)]
    r = client.post(f"/topics/{b}/discard", data={"reason": "schlecht"}, follow_redirects=True)
    assert "nicht bestätigt" in r.text and db.get(b).status == Status.HOCHGELADEN
    client.post(f"/topics/{b}/discard", data={"reason": "schlecht", "confirm_id": "Y2"})
    assert started[-1] == ["discard", str(b), "--reason", "schlecht", "--confirm-id", "Y2"]
    r = client.post(f"/topics/{a}/discard", data={"reason": "passt_nicht"}, follow_redirects=True)
    assert "verworfen" in r.text and db.get(a).status == Status.VERWORFEN


def test_web_themenliste_mit_score(web) -> None:
    db, client, started = web
    hi = db.add_topic("de", "https://a.de/1", "DRV", "Rente steigt", published_at="2026-11-29")
    lo = db.add_topic("de", "https://a.de/2", "X", "App-Update", published_at="2026-11-30")
    db.update_fields(hi, triage="ok: betrifft Rentner", triage_score="5")
    db.update_fields(lo, triage="ok: kaum relevant", triage_score="1")
    page = client.get("/videos?tab=themen").text
    assert page.index("Rente steigt") < page.index("App-Update") and "betrifft Rentner" in page
    client.post("/actions/create-topics", data={f"topic_{hi}": "on"})
    assert started[-1] == ["pipeline", "--channel", "de", "--ids", str(hi), "--limit", "1"]
