
"""Quellen im Web bearbeitbar und je Stil einschränkbar."""
from __future__ import annotations

import pytest

from dataclasses import replace
from datetime import datetime, timezone

from shorts import sample_data, styles
from shorts.config import Settings, load_channels
from shorts.db import Database, Status
from shorts.pipeline import Pipeline, RunReport
from shorts.source_store import allowed_styles, as_dicts, load_sources, save_sources, validate

pytestmark = pytest.mark.usefixtures("pre_v4_styles")  # Stil-Logik mit v2/v3 (siehe conftest)
from shorts.tts import EspeakTTS

CH = load_channels()["de"]
KEYS = ["v2", "v3"]


def _src(**kw):
    return {"name": "Test", "type": "rss", "url": "https://example.org/feed.xml", "link_pattern": None,
            "max_items": 20, "enabled": True, "styles": [], **kw}


def test_startbestand_aus_yaml_dann_db(tmp_path) -> None:
    db = Database(tmp_path / "x.sqlite3")
    assert [s.name for s in load_sources(db, CH)] == [s.name for s in CH.sources]
    assert save_sources(db, "de", [_src(styles=["v3"])], KEYS) == []
    got = load_sources(db, CH)
    assert [(s.name, s.styles) for s in got] == [("Test", ("v3",))]
    assert as_dicts(got)[0]["styles"] == ["v3"]


def test_pruefungen() -> None:
    problems = validate([_src(name=""), _src(url="ftp://x"), _src(name="W", type="html"),
                         _src(name="R", type="html", link_pattern="(["), _src(name="M", max_items=0),
                         _src(name="S", styles=["v7"])], KEYS)
    text = " ".join(problems)
    for part in ("braucht einen Namen", "http://", "Link-Muster (welche", "Link-Muster ungültig", "1–50",
                 "unbekannter Stil v7"):
        assert part in text
    assert "Mindestens eine Quelle" in " ".join(validate([_src(enabled=False)], KEYS))
    assert "doppelt" in " ".join(validate([_src(), _src()], KEYS))


def test_sammeln_nutzt_gespeicherte_quellen(tmp_path, monkeypatch) -> None:
    from shorts import sources
    db = Database(tmp_path / "x.sqlite3")
    save_sources(db, "de", [_src(name="Eigene"), _src(name="Aus", enabled=False, url="https://aus.org/f")], KEYS)
    called = []
    monkeypatch.setattr(sources, "fetch_source", lambda src: called.append(src.name) or [])
    sources.collect_topics(db, CH)
    assert called == ["Eigene"]


def _pipe(tmp_path, writer=None):
    from tests.test_merkliste import Writer

    class NoTriage:
        spent: list = []

        def screen(self, c, covered="(none)"):
            return {}
    settings = replace(Settings(), data_dir=tmp_path, output_dir=tmp_path / "out", telegram_bot_token=None,
                       telegram_chat_id=None, style_mode="alternate")
    db = Database(tmp_path / "p.sqlite3")
    pipe = Pipeline(settings, replace(CH, max_videos_per_run=4, max_new_topics_per_run=4), db,
                    writer=writer or Writer(), tts=EspeakTTS(), triage=NoTriage())
    return db, pipe


def _topic(db, source, n=0) -> int:
    tid = db.add_topic("de", f"https://bund.de/{source}/{n}", source, f"Thema {n}",
                       published_at=datetime.now(timezone.utc).isoformat())
    db.update_fields(tid, source_text=sample_data.SAMPLE_SOURCE_TEXT, triage="ok: x")
    return tid


def test_quelle_bestimmt_stil(tmp_path) -> None:
    db, pipe = _pipe(tmp_path)
    save_sources(db, "de", [_src(name="Nur3", styles=["v3"]), _src(name="Nur2", styles=["v2"], url="https://b.org/f")],
                 KEYS)
    assert allowed_styles(db, CH, "Nur3", KEYS) == ["v3"] and allowed_styles(db, CH, "Unbekannt", KEYS) == KEYS
    a, b, c = _topic(db, "Nur3", 1), _topic(db, "Nur3", 2), _topic(db, "Nur2", 3)
    pipe.step_script(RunReport())
    assert [db.get(i).style for i in (a, b, c)] == ["v3-merkliste", "v3-merkliste", "v2-hook-frame0"]


def test_v3_lauf_nimmt_nur_themen_aus_v3_quellen(tmp_path) -> None:
    db, pipe = _pipe(tmp_path)
    save_sources(db, "de", [_src(name="Nur2", styles=["v2"])], KEYS)
    tid = _topic(db, "Nur2")
    pipe.style_pick = "v3"
    report = RunReport()
    pipe.step_script(report)
    assert db.get(tid).status == Status.NEU and pipe.writer.calls == []  # nichts bezahlt
    assert report.result()[1].startswith("Kein Video: keine offenen Themen")


def test_einziger_stil_der_quelle_passt_nicht(tmp_path) -> None:
    from tests.test_merkliste import Writer
    db, pipe = _pipe(tmp_path, Writer(list_possible=False))
    save_sources(db, "de", [_src(name="Nur3", styles=["v3"])], KEYS)
    tid = _topic(db, "Nur3")
    pipe.step_script(RunReport())
    t = db.get(tid)
    assert pipe.writer.calls == ["v3"] and t.status == Status.VERWORFEN  # kein v2-Ersatz
    assert t.note.startswith("v3 nicht möglich")


def test_quellen_seite(tmp_path) -> None:
    from fastapi.testclient import TestClient
    from shorts.web.app import create_app
    from tests.test_web import PW
    settings = replace(Settings(), data_dir=tmp_path / "data", output_dir=tmp_path / "out",
                       telegram_bot_token=None, telegram_chat_id=None)
    settings.data_dir.mkdir()
    client = TestClient(create_app(settings, start_scheduler=False))
    client.post("/setup", data={"password": PW, "password2": PW})
    assert "Quellen bearbeiten" in client.get("/einstellungen").text
    page = client.get("/einstellungen/quellen").text
    assert CH.sources[0].name in page and "Startbestand" in page
    form = {"count": "3",
            "name_0": "Monatsübersicht", "url_0": "https://a.org/", "type_0": "html", "pattern_0": "^/neu-\\d+$",
            "max_0": "6", "enabled_0": "on", "style_v3_0": "on",
            "name_1": "Alt", "url_1": "https://b.org/f", "type_1": "rss", "max_1": "20", "delete_1": "on",
            "name_2": "", "url_2": ""}
    r = client.post("/einstellungen/quellen", data=form)
    assert "Quellen gespeichert" in r.text and "Bearbeitet im Webinterface" in r.text
    got = load_sources(Database(settings.db_path), CH)
    assert [(s.name, s.type, s.styles, s.max_items) for s in got] == [("Monatsübersicht", "html", ("v3",), 6)]
    r = client.post("/einstellungen/quellen", data={**form, "pattern_0": "(["})
    assert "Link-Muster ungültig" in r.text and 'value="(["' in r.text  # Eingabe bleibt stehen
    assert "1 auf bestimmte Stile beschränkt" in client.get("/einstellungen").text
