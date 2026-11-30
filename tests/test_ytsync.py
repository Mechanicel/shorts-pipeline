"""YouTube-Abgleich (Auftrag 30.11.2026): YouTube gewinnt, öffentliche Videos sind nie Termine,
Studio-Änderungen landen in der DB und werden markiert, API-Ausfall → Prüfung von außen."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from shorts import sample_data, upload
from shorts.config import Settings, load_channels
from shorts.db import Database, Status
from shorts.publiccheck import Visibility
from shorts.web.views import timeline, video_state
from shorts.ytsync import MissingScope, parse_item, studio_marked, sync_channel

NOW = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)
SLOTS = ["Mon 17:00", "Tue 17:00", "Wed 17:00", "Thu 17:00", "Fri 17:00", "Sat 11:00", "Sun 11:00"]
CH = load_channels()["de"]


def _uploaded(db: Database, n: int, vid: str, publish_at: str | None, visibility: str | None = "privat") -> int:
    tid = db.add_topic("de", f"https://bund.de/{n}", "Q", f"Titel {n}")
    db.transition(tid, Status.SKRIPT, script_json=json.dumps(sample_data.SAMPLE_SCRIPT))
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4")
    db.transition(tid, Status.FREIGEGEBEN)
    db.transition(tid, Status.HOCHGELADEN, youtube_id=vid, publish_at=publish_at)
    db.update_fields(tid, yt_visibility=visibility)
    return tid


def item(vid: str, privacy: str, publish_at: str | None = None, published: str = "2026-11-25T10:00:00Z",
         upload_status: str = "processed") -> dict:
    status = {"privacyStatus": privacy, "uploadStatus": upload_status}
    if publish_at:
        status["publishAt"] = publish_at
    return {"id": vid, "status": status, "snippet": {"publishedAt": published}}


class FakeYouTube:
    """Minimaler googleapiclient-Ersatz: videos().list(...).execute()."""

    def __init__(self, items: list[dict]) -> None:
        self.items, self.calls = {i["id"]: i for i in items}, []

    def videos(self):
        return self

    def list(self, part: str, id: str, maxResults: int = 50):
        self.calls.append((part, id))
        self._ids = id.split(",")
        return self

    def execute(self):
        return {"items": [self.items[i] for i in self._ids if i in self.items]}


def no_external(vid):  # darf im API-Fall nur für fehlende IDs aufgerufen werden
    raise AssertionError(f"unerwartete Prüfung von außen für {vid}")


# ------------------------------------------------------------------ parse_item
def test_parse_item_mappt_status() -> None:
    pub = parse_item(item("A", "public", published="2026-11-27T10:00:28.000Z"))
    assert (pub.visibility, pub.publish_at, pub.published_at) == ("öffentlich", None, "2026-11-27T10:00:28Z")
    sched = parse_item(item("B", "private", "2026-12-07T16:00:00.000Z"))
    assert (sched.visibility, sched.publish_at, sched.published_at) == ("privat", "2026-12-07T16:00:00Z", None)
    assert parse_item(item("C", "unlisted")).visibility == "nicht gelistet"
    assert parse_item(item("D", "private", upload_status="rejected")).visibility == "gelöscht"


# ------------------------------------------------------------------ Abgleich
def test_in_studio_vorgezogen_wird_veroeffentlicht_und_markiert() -> None:
    """Der 30.11.-Fall: DB sagt Termin 01.12., YouTube sagt seit 27.11. öffentlich."""
    db = Database(":memory:")
    tid = _uploaded(db, 1, "VID1", "2026-12-01T16:00:00Z", "öffentlich")
    yt = FakeYouTube([item("VID1", "public", published="2026-11-27T10:00:28Z")])
    res = sync_channel(db, CH, client=yt, checker=no_external, now=NOW)
    t = db.get(tid)
    assert res.source == "api" and res.checked == 1 and res.studio == [tid]
    assert t.publish_at is None and t.yt_published_at == "2026-11-27T10:00:28Z"
    assert t.yt_publish_prev == "2026-12-01T16:00:00Z" and studio_marked(t, NOW)
    assert not studio_marked(t, NOW + timedelta(days=4))         # Markierung nur kurz
    assert db.taken_publish_slots("de") == set() and db.planned_publish_times("de") == []
    assert yt.calls == [("status,snippet", "VID1")]


def test_puenktlich_veroeffentlicht_ist_keine_studio_aenderung() -> None:
    db = Database(":memory:")
    tid = _uploaded(db, 1, "VID1", "2026-11-29T10:00:00Z")
    sync_channel(db, CH, client=FakeYouTube([item("VID1", "public", published="2026-11-29T10:00:13Z")]),
                 checker=no_external, now=NOW)
    t = db.get(tid)
    assert t.yt_visibility == "öffentlich" and t.publish_at is None and t.yt_publish_changed_at is None


def test_termin_in_studio_verschoben_ueberschreibt_db() -> None:
    db = Database(":memory:")
    tid = _uploaded(db, 1, "VID1", "2026-12-07T16:00:00Z")
    res = sync_channel(db, CH, client=FakeYouTube([item("VID1", "private", "2026-12-03T13:30:00Z")]),
                       checker=no_external, now=NOW)
    t = db.get(tid)
    assert t.publish_at == "2026-12-03T13:30:00Z" and t.yt_publish_prev == "2026-12-07T16:00:00Z"
    assert res.studio == [tid] and any("Termin 2026-12-03T13:30:00Z" in c for c in res.changes)
    assert db.taken_publish_slots("de") == {"2026-12-03T13:30:00Z"}   # alter Slot ist frei


def test_unveraendert_bleibt_still() -> None:
    db = Database(":memory:")
    tid = _uploaded(db, 1, "VID1", "2026-12-07T16:00:00Z")
    res = sync_channel(db, CH, client=FakeYouTube([item("VID1", "private", "2026-12-07T16:00:00.000Z")]),
                       checker=no_external, now=NOW)
    assert res.changes == [] and res.studio == [] and res.findings == []
    assert db.get(tid).yt_publish_changed_at is None


def test_privat_ohne_termin_und_ueberfaellig_sind_befunde() -> None:
    db = Database(":memory:")
    a = _uploaded(db, 1, "VID1", "2026-12-07T16:00:00Z")
    b = _uploaded(db, 2, "VID2", "2026-11-30T16:00:00Z")
    res = sync_channel(db, CH, client=FakeYouTube([item("VID1", "private"), item("VID2", "private",
                                                                                "2026-11-30T16:00:00Z")]),
                       checker=no_external, now=NOW)
    assert f"#{a} privat ohne Termin" in res.findings
    assert f"#{b} Termin vorbei, aber nicht öffentlich" in res.findings
    assert db.get(a).publish_at is None and video_state(db.get(a), NOW) == "privat"


def test_fehlt_in_api_wird_von_aussen_gegengeprueft() -> None:
    db = Database(":memory:")
    gone = _uploaded(db, 1, "GONE", "2026-12-07T16:00:00Z")
    hidden = _uploaded(db, 2, "HIDDEN", "2026-12-08T16:00:00Z")
    known = _uploaded(db, 3, "KNOWN", "2026-11-20T16:00:00Z", "gelöscht")
    seen = []

    def checker(vid):
        seen.append(vid)
        return Visibility(vid, 403 if vid == "HIDDEN" else 404,
                          "LOGIN_REQUIRED" if vid == "HIDDEN" else "ERROR", "")
    res = sync_channel(db, CH, client=FakeYouTube([]), checker=checker, now=NOW)
    assert sorted(seen) == ["GONE", "HIDDEN"]                    # bekannte Löschung nicht erneut abfragen
    assert db.get(gone).yt_visibility == "gelöscht" and db.get(gone).yt_deleted_at
    assert db.get(hidden).yt_visibility == "privat" and db.get(hidden).publish_at == "2026-12-08T16:00:00Z"
    assert any("anderes Konto" in f for f in res.findings)
    assert db.get(known).yt_visibility == "gelöscht"


def test_api_ausfall_faellt_auf_pruefung_von_aussen_zurueck() -> None:
    db = Database(":memory:")
    pub = _uploaded(db, 1, "PUB", "2026-12-02T16:00:00Z")
    priv = _uploaded(db, 2, "PRIV", "2026-12-07T16:00:00Z")

    def factory(ch):
        raise MissingScope("Token ohne Recht zum Lesen/Ändern (Scope youtube)")

    def checker(vid):
        return (Visibility(vid, 200, "OK", "", "2026-11-29T08:00:07Z") if vid == "PUB"
                else Visibility(vid, 403, "LOGIN_REQUIRED", "Privates Video"))
    res = sync_channel(db, CH, client_factory=factory, checker=checker, now=NOW)
    assert res.source == "extern" and "Scope youtube" in res.error
    assert db.get(pub).yt_visibility == "öffentlich" and db.get(pub).publish_at is None
    assert db.get(pub).yt_published_at == "2026-11-29T08:00:07Z" and res.studio == [pub]
    assert db.get(priv).publish_at == "2026-12-07T16:00:00Z"     # Termin von außen unbekannt → bleibt
    assert db.get_setting("ytsync_de")["source"] == "extern"


def test_viele_videos_je_50_ein_aufruf() -> None:
    db = Database(":memory:")
    for n in range(120):
        _uploaded(db, n, f"V{n}", "2026-12-07T16:00:00Z")
    yt = FakeYouTube([item(f"V{n}", "private", "2026-12-07T16:00:00Z") for n in range(120)])
    sync_channel(db, CH, client=yt, checker=no_external, now=NOW)
    assert [len(c[1].split(",")) for c in yt.calls] == [50, 50, 20]


# ------------------------------------------------------------------ Termine / Slots
def test_oeffentlich_mit_altem_termin_belegt_keinen_slot_und_fehlt_in_timeline() -> None:
    """Vor dem ersten API-Abgleich: publish_at noch alt, aber Prüfung von außen sagt öffentlich."""
    db = Database(":memory:")
    _uploaded(db, 1, "PUB", "2026-12-01T16:00:00Z", "öffentlich")
    planned = _uploaded(db, 2, "PRIV", "2026-12-02T13:00:00Z", "privat")   # 14:00 Berlin, außerhalb des Plans
    assert db.taken_publish_slots("de") == {"2026-12-02T13:00:00Z"}
    rows = timeline(db, "de", SLOTS, NOW)
    assert all(r.state != "öffentlich" for r in rows)
    assert rows[0].slot == "2026-12-01T16:00:00Z" and rows[0].topic is None      # Di 17:00 ist frei
    assert rows[1].slot == "2026-12-02T13:00:00Z" and rows[1].topic.id == planned
    assert rows[2].slot == "2026-12-03T16:00:00Z" and rows[2].topic is None      # Mi belegt (1 Video/Tag) → Do
    assert len(rows) == 7


def test_verworfene_themen_belegen_keinen_slot() -> None:
    db = Database(":memory:")
    tid = db.add_topic("de", "https://bund.de/x", "Q", "X")
    db.transition(tid, Status.VERWORFEN, publish_at="2026-12-03T16:00:00Z")
    assert db.taken_publish_slots("de") == set()


# ------------------------------------------------------------------ Upload ruft den Abgleich
@pytest.fixture
def quiet() -> Settings:
    return replace(Settings(), telegram_bot_token=None, telegram_chat_id=None)


def test_upload_gleicht_vor_planung_und_danach_ab(monkeypatch, quiet) -> None:
    db = Database(":memory:")
    stale = _uploaded(db, 1, "OLD", "2026-12-01T16:00:00Z", "privat")   # in Studio vorgezogen, schon öffentlich
    tid = db.add_topic("de", "https://bund.de/new", "Q", "Neu")
    db.transition(tid, Status.SKRIPT, script_json=json.dumps(sample_data.SAMPLE_SCRIPT))
    db.transition(tid, Status.VIDEO, video_path="/tmp/x.mp4")
    db.transition(tid, Status.FREIGEGEBEN)
    calls = []

    def sync(d, ch):
        calls.append(d.taken_publish_slots("de").copy())
        d.update_fields(stale, yt_visibility="öffentlich", publish_at=None)
    monkeypatch.setattr(upload, "youtube_client", lambda ch: object())
    monkeypatch.setattr(upload, "upload_video", lambda yt, path, body: "NEWID")
    monkeypatch.setattr(upload, "notify", lambda s, text: None)
    ch = replace(CH, publish_slots=SLOTS)
    upload.run_uploads(quiet, db, ch, now=NOW, sync=sync, sleep=lambda s: None)
    assert len(calls) == 2                                                # davor + danach
    assert db.get(tid).publish_at == "2026-12-01T16:00:00Z"               # der in Studio frei gewordene Slot


# ------------------------------------------------------------------ Umplanen
class FakeUpdate(FakeYouTube):
    def update(self, part: str, body: dict):
        self.updated = body
        self.items[body["id"]]["status"].update(body["status"])
        return self

    def execute(self):
        if hasattr(self, "updated") and not hasattr(self, "_done"):
            self._done = True
            return self.items[self.updated["id"]]
        return super().execute()


def test_reschedule_sendet_vollen_status_und_prueft_kollision() -> None:
    from shorts.ytsync import RescheduleError, reschedule
    db = Database(":memory:")
    a = _uploaded(db, 1, "A", "2026-12-08T16:00:00Z")
    _uploaded(db, 2, "B", "2026-12-02T13:00:00Z")
    pub = _uploaded(db, 3, "P", None, "öffentlich")
    db.update_fields(a, yt_publish_changed_at="2026-11-30T20:00:00Z", yt_publish_prev="x")
    yt = FakeUpdate([{**item("A", "private", "2026-12-08T16:00:00Z"),
                      "status": {"privacyStatus": "private", "publishAt": "2026-12-08T16:00:00Z", "license": "youtube",
                                 "embeddable": True, "selfDeclaredMadeForKids": False, "uploadStatus": "processed",
                                 "containsSyntheticMedia": True}}])
    with pytest.raises(RescheduleError, match="denselben Termin"):
        reschedule(db, yt, a, "2026-12-02T13:00:00Z", now=NOW)
    with pytest.raises(RescheduleError, match="Zukunft"):
        reschedule(db, yt, a, "2026-11-30T21:05:00Z", now=NOW)
    assert reschedule(db, yt, a, "2026-12-01T13:00:00Z", now=NOW) == "2026-12-01T13:00:00Z"
    sent = yt.updated["status"]
    assert sent["publishAt"] == "2026-12-01T13:00:00Z" and sent["containsSyntheticMedia"] is True
    assert "uploadStatus" not in sent and sent["license"] == "youtube"
    t = db.get(a)
    assert t.publish_at == "2026-12-01T13:00:00Z" and t.yt_publish_changed_at is None   # eigene Änderung
    with pytest.raises(RescheduleError, match="nur private Videos"):
        reschedule(db, FakeUpdate([item("P", "public")]), pub, "2026-12-03T13:00:00Z", now=NOW)


def test_frischer_eigener_termin_wird_nicht_vom_alten_lesestand_ueberschrieben() -> None:
    db = Database(":memory:")
    tid = _uploaded(db, 1, "A", "2026-12-01T13:00:00Z")
    db.update_fields(tid, yt_publish_set_at="2026-11-30T20:55:00Z")
    stale = FakeYouTube([item("A", "private", "2026-12-01T10:00:00Z")])
    sync_channel(db, CH, client=stale, checker=no_external, now=NOW)                       # 5 min später
    assert db.get(tid).publish_at == "2026-12-01T13:00:00Z" and db.get(tid).yt_publish_changed_at is None
    sync_channel(db, CH, client=stale, checker=no_external, now=NOW + timedelta(minutes=20))  # danach gilt YouTube
    assert db.get(tid).publish_at == "2026-12-01T10:00:00Z" and db.get(tid).yt_publish_changed_at


def test_verify_publish_at_wartet_auf_konsistenz() -> None:
    from shorts.ytsync import verify_publish_at
    answers = iter(["2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z", "2026-12-01T13:00:00.000Z"])

    class Lagging:
        def videos(self):
            return self

        def list(self, part, id):
            return self

        def execute(self):
            return {"items": [{"status": {"publishAt": next(answers)}}]}
    waits = []
    assert verify_publish_at(Lagging(), "A", "2026-12-01T13:00:00Z", sleep=waits.append) == "2026-12-01T13:00:00Z"
    assert len(waits) == 2
