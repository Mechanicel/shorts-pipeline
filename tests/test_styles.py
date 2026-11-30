"""Stil-Register: aktive Stile aus den Einstellungen, Abwechseln über beliebig viele Stile, neuer Stil per Register."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from shorts import sample_data, styles
from shorts.config import Settings, load_channels
from shorts.db import Database, Status
from shorts.pipeline import Pipeline, RunReport
from shorts.tts import EspeakTTS

pytestmark = pytest.mark.usefixtures("pre_v4_styles")  # Stil-Logik mit v2/v3 (siehe conftest)


class NoTriage:
    spent: list = []

    def screen(self, c, covered="(none)"):
        return {}


class EchoStyle(styles.Style):
    """Minimaler Test-Stil v9: so wenig braucht ein neuer Stil."""
    key, db_value, label, color = "v9", "v9-test", "v9 · Test", "#123456"

    def write(self, pipe, topic, args, text):
        return styles.Draft("ok", data={"title": topic.title, "narration": "Test."})


@pytest.fixture
def with_v9(monkeypatch):
    reg = dict(styles.registry())
    reg["v9"] = EchoStyle()
    monkeypatch.setattr(styles, "_REGISTRY", reg)
    yield


def _pipe(tmp_path, n=6):
    settings = replace(Settings(), data_dir=tmp_path, output_dir=tmp_path / "out", telegram_bot_token=None,
                       telegram_chat_id=None, style_mode="alternate")
    ch = replace(load_channels()["de"], max_videos_per_run=n, max_new_topics_per_run=n)
    db = Database(tmp_path / "p.sqlite3")
    today = datetime.now(timezone.utc).isoformat()
    ids = []
    for i in range(n):
        tid = db.add_topic("de", f"https://bund.de/{i}", "Q", f"Thema {i}", published_at=today)
        db.update_fields(tid, source_text=sample_data.SAMPLE_SOURCE_TEXT, triage="ok: x")
        ids.append(tid)
    from tests.test_merkliste import Writer
    return db, ids, Pipeline(settings, ch, db, writer=Writer(), tts=EspeakTTS(), triage=NoTriage())


def test_register_kennt_v1_v2_v3() -> None:
    assert styles.creatable_keys() == ["v2", "v3"]
    assert styles.get("v3-merkliste").key == "v3" and styles.get("v1").creatable is False
    with pytest.raises(KeyError):
        styles.get("v7")


def test_aktive_stile_aus_einstellungen(tmp_path) -> None:
    db = Database(tmp_path / "x.sqlite3")
    assert styles.active_keys(db, "de", "alternate") == ["v2", "v3"]
    assert styles.active_keys(db, "de", "v3") == ["v3"]  # STYLE_MODE als Standard bis zur ersten Änderung
    assert styles.save_active(db, "de", []) and styles.active_keys(db, "de", "alternate") == ["v2", "v3"]
    assert styles.save_active(db, "de", ["v3", "quatsch"]) == []
    assert styles.active_keys(db, "de", "alternate") == ["v3"]


def test_nur_ein_aktiver_stil(tmp_path) -> None:
    db, ids, pipe = _pipe(tmp_path, 3)
    styles.save_active(db, "de", ["v2"])
    pipe.step_script(RunReport())
    assert {db.get(i).style for i in ids} == {"v2-hook-frame0"}


def test_neuer_stil_nur_per_register(tmp_path, with_v9) -> None:
    db, ids, pipe = _pipe(tmp_path, 6)
    styles.save_active(db, "de", ["v2", "v3", "v9"])
    pipe.step_script(RunReport())
    got = sorted(db.get(i).style for i in ids)
    assert got == sorted(["v2-hook-frame0"] * 2 + ["v3-merkliste"] * 2 + ["v9-test"] * 2)  # gleich oft
    t = db.get(next(i for i in ids if db.get(i).style == "v9-test"))
    assert t.status == Status.SKRIPT and t.script["style"] == "v9-test"
    from shorts.web.views import STYLE_COLORS
    assert "v9" in styles.creatable_keys()


def test_ersatzstil_ist_ein_aktiver_immer_moeglicher(tmp_path, with_v9) -> None:
    from tests.test_merkliste import Writer
    db, ids, pipe = _pipe(tmp_path, 1)
    pipe.writer = Writer(list_possible=False)
    styles.save_active(db, "de", ["v3", "v9"])
    older = db.add_topic("de", "https://bund.de/alt", "Q", "Alt")  # v9 schon einmal da → v3 ist dran
    db.transition(older, Status.SKRIPT, script_json="{}", style="v9-test")
    db.transition(older, Status.VIDEO)  # nicht mehr im Skript-Status, sonst ist der Lauf schon voll
    pipe.step_script(RunReport())
    t = db.get(ids[0])
    assert pipe.writer.calls == ["v3"]  # v3 versucht, passt nicht → Ersatz ist der aktive v9, nicht v2
    assert t.style == "v9-test" and t.note.startswith("v3 nicht möglich")


def test_einstellungen_speichern_stile(tmp_path) -> None:
    from fastapi.testclient import TestClient
    from shorts.web.app import create_app
    from tests.test_web import PW
    settings = replace(Settings(), data_dir=tmp_path / "data", output_dir=tmp_path / "out",
                       telegram_bot_token=None, telegram_chat_id=None)
    settings.data_dir.mkdir()
    client = TestClient(create_app(settings, start_scheduler=False))
    client.post("/setup", data={"password": PW, "password2": PW})
    page = client.get("/einstellungen").text
    assert 'name="style_v2"' in page and 'name="style_v3"' in page
    form = {"pipeline_time": "06:00", "pipeline_limit": "3", "day_sun": "on", "upload_time": "09:30",
            "slot_day_0": "mon", "slot_time_0": "17:00", "styles_sent": "1"}
    r = client.post("/einstellungen", data=form)
    assert "Mindestens einen Stil" in r.text
    r = client.post("/einstellungen", data={**form, "style_v3": "on"})
    assert "Zeitplan gespeichert" in r.text
    assert styles.active_keys(Database(settings.db_path), "de", "alternate") == ["v3"]
    assert "Abwechselnd (v3)" in client.get("/").text
