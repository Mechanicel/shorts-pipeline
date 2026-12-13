"""Themen-Score, Frage-/Teilen-CTA, Frage-Kommentar und Antwort-Entwürfe (Auftrag 13.12.2026)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from shorts import scoring
from shorts.comments import (REPLY_BUDGET_EUR, ReplyBatch, ReplyDraft, digest_messages, due_question_topics,
                             handle_reply_button, month_spent_eur, post_question_comments, run_replies, set_draft)
from shorts.config import Settings, load_channels
from shorts.db import Database, Status
from shorts.merkliste import cta_kind, cta_problems

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _db() -> Database:
    return Database(":memory:")


def _video(db, url="u1", vid="VID1", visibility="öffentlich", pin="Gerecht oder nicht?", **fields) -> int:
    tid = db.add_topic("de", url, "Test", url)
    db.update_fields(tid, status=Status.HOCHGELADEN, youtube_id=vid, yt_visibility=visibility, pin_comment=pin,
                     script_json=json.dumps({"title": f"Titel {url}", "headline": "H", "items": [
                         {"label": "Rente", "old_value": "63", "new_value": "64", "status": "geplant", "note": ""}]}),
                     **fields)
    return tid


# ------------------------------------------------------------------ Score
def test_score_formel_und_abzug() -> None:
    v = scoring.parse_values("5555534")
    assert scoring.compute(v) == 95
    assert scoring.compute(scoring.parse_values("3545544"), 15) == 70
    assert scoring.compute(scoring.parse_values("5,5,5,5,5,5,5")) == 100
    try:
        scoring.parse_values("555")
    except ValueError:
        pass
    else:
        raise AssertionError("zu wenige Werte müssen abgelehnt werden")


def test_score_speichern_und_kalibrierung() -> None:
    db = _db()
    a = _video(db, "a", "A", yt_viewed_rate="49")
    b = _video(db, "b", "B", yt_viewed_rate="20")
    c = _video(db, "c", "C", yt_viewed_rate="35")
    scoring.save(db, a, scoring.parse_values("5555534"))
    scoring.save(db, b, scoring.parse_values("1232343"))
    scoring.save(db, c, scoring.parse_values("3443353"))
    stats = {a: {"views": 2000, "comments": 10}, b: {"views": 1000, "comments": 0}, c: {"views": 1000, "comments": 2}}
    cal = scoring.calibration(db, "de", stats)
    assert [p.topic_id for p in cal["points"]] == [a, c, b]          # höchster Score zuerst
    assert cal["points"][0].comments_per_1000 == 5.0
    assert cal["r_viewed"] > 0.9 and cal["n_comments"] == 3
    assert cal["weights_viewed"] is None                             # Regression erst ab 30 Videos


def test_regression_ab_30_videos_findet_wichtiges_kriterium() -> None:
    import random
    rnd = random.Random(1)
    points = []
    for i in range(40):
        vals = {k: rnd.randint(0, 5) for k in scoring.KEYS}
        points.append(scoring.Point(i, "", 0, vals, 10 + 8 * vals["kommentar"] + rnd.random(), None, None))
    w = scoring.regression_weights(points, "viewed")
    assert w is not None and max(w, key=w.get) == "kommentar" and abs(sum(w.values()) - 19) < 0.5


# ------------------------------------------------------------------ CTA
def test_frage_cta_erlaubt_und_variante() -> None:
    assert cta_problems("Gerecht oder nicht? Schreib's in die Kommentare") == []
    assert cta_problems("Welcher Jahrgang bist du?") == []
    assert cta_problems("Abonnier den Kanal")                       # weder Frage noch Teilen
    assert cta_problems("Was meinst du? Folge uns")                  # Folgen bleibt verboten
    assert cta_kind("Schick das deiner Mutter.") == "teilen"
    assert cta_kind("Gerecht oder nicht?") == "frage"


# ------------------------------------------------------------------ Frage-Kommentar
class FakeYT:
    def __init__(self, fail: Exception | None = None, threads: list | None = None) -> None:
        self.inserted, self.replies, self.fail, self.threads = [], [], fail, threads or []

    def commentThreads(self):
        yt = self

        class CT:
            def insert(self, part, body):
                return SimpleNamespace(execute=lambda: yt._insert(body))

            def list(self, **kw):
                return SimpleNamespace(execute=lambda: {"items": yt.threads})
        return CT()

    def _insert(self, body):
        if self.fail:
            raise self.fail
        self.inserted.append(body)
        return {"id": f"C{len(self.inserted)}"}

    def comments(self):
        yt = self

        class CM:
            def insert(self, part, body):
                yt.replies.append(body)
                return SimpleNamespace(execute=lambda: {"id": "R1"})
        return CM()

    def channels(self):
        return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [{"id": "ME"}]}))


def test_frage_nur_fuer_oeffentliche_videos_und_nur_einmal() -> None:
    db = _db()
    pub = _video(db, "a", "A")
    _video(db, "b", "B", visibility="privat")
    _video(db, "c", "C", pin="")
    assert [t.id for t in due_question_topics(db, "de")] == [pub]
    yt, sent = FakeYT(), []
    ch = load_channels()["de"]
    lines = post_question_comments(db, Settings(), ch, youtube=yt, now=NOW, send=sent.append)
    assert len(yt.inserted) == 1 and yt.inserted[0]["snippet"]["videoId"] == "A"
    assert db.get(pub).pin_comment_id == "C1" and "lc=C1" in sent[0] and lines
    assert post_question_comments(db, Settings(), ch, youtube=yt, now=NOW, send=sent.append) == []


def test_frage_kommentare_aus_merkt_fehler_einmal() -> None:
    class Forbidden(Exception):
        pass
    db = _db()
    tid = _video(db)
    sent = []
    post_question_comments(db, Settings(), load_channels()["de"], youtube=FakeYT(fail=Forbidden("403 forbidden")),
                           now=NOW, send=sent.append)
    assert db.get(tid).pin_comment_id.startswith("fehler:") and "von Hand" in sent[0]


# ------------------------------------------------------------------ Antwort-Entwürfe
def _thread(cid, vid, author_channel="X", published="2026-12-19T10:00:00Z", replies=None):
    return {"snippet": {"topLevelComment": {"id": cid, "snippet": {
        "videoId": vid, "authorDisplayName": "Erika", "authorChannelId": {"value": author_channel},
        "textOriginal": "Das ist ungerecht!", "publishedAt": published}}},
        "replies": {"comments": replies or []}}


class FakeClaude:
    def __init__(self, drafts):
        self.drafts, self.calls = drafts, 0

    @property
    def messages(self):
        outer = self

        class M:
            def parse(self, **kw):
                outer.calls += 1
                return SimpleNamespace(model="claude-haiku-5-5", parsed_output=ReplyBatch(items=outer.drafts),
                                       usage=SimpleNamespace(input_tokens=2000, output_tokens=300))
        return M()


def _draft(cid, reply="", report=False, reason=""):
    return ReplyDraft(comment_id=cid, report=report, report_reason=reason, reply=reply)


def test_antworten_sammelnachricht_nur_mit_freigabe(monkeypatch) -> None:
    import shorts.comments as cm
    sent_tg = []
    monkeypatch.setattr(cm, "_tg", lambda s, method, payload: sent_tg.append(payload) or {"message_id": 70 + len(sent_tg)})
    db = _db()
    _video(db, "a", "A")
    link = _thread("K6", "A")
    link["snippet"]["topLevelComment"]["snippet"]["textOriginal"] = "Mehr dazu auf www.abzocke-info.de"
    yt = FakeYT(threads=[_thread("K1", "A"), _thread("K2", "A", author_channel="ME"),          # eigener Kommentar
                         _thread("K3", "A", published="2026-11-01T10:00:00Z"),                # zu alt
                         _thread("K4", "A", replies=[{"snippet": {"authorChannelId": {"value": "ME"}}}]),  # beantwortet
                         _thread("K5", "A"), link])
    claude = FakeClaude([_draft("K1", "Ungerecht für wen? Und sollen dafür die Jüngeren mehr zahlen?"),
                         _draft("K5", report=True, reason="Beleidigung")])
    msg = run_replies(db, Settings(), load_channels()["de"], youtube=yt, client=claude, now=NOW)
    assert "3 neue Kommentare: 1 Entwürfe, 2 gemeldet, 2 Telegram" in msg and yt.replies == []   # nichts automatisch
    assert len(sent_tg) == 2                                         # eine Sammelnachricht + eine Meldung
    first = sent_tg[0]
    assert "✍️ Ungerecht für wen?" in first["text"]
    labels = [b["text"] for b in first["reply_markup"]["inline_keyboard"][0]]
    assert labels == ["Senden 1", "Bearbeiten 1", "Verwerfen 1"]
    assert "Gemeldet" in sent_tg[1]["text"] and "reply_markup" not in sent_tg[1] and "Link" in sent_tg[1]["text"]
    row_id = int(first["reply_markup"]["inline_keyboard"][0][0]["callback_data"][3:])
    assert set_draft(db, row_id, "Und wer soll das bezahlen?") == "ok"
    assert handle_reply_button(db, Settings(), load_channels()["de"], "rs", row_id, youtube=yt) == "✅ Gesendet"
    assert yt.replies[0]["snippet"] == {"parentId": "K1", "textOriginal": "Und wer soll das bezahlen?"}
    assert handle_reply_button(db, Settings(), load_channels()["de"], "rs", row_id, youtube=yt).startswith("Schon")
    assert digest_messages(db, "de") == []                          # nichts doppelt verschicken
    assert run_replies(db, Settings(), load_channels()["de"], youtube=yt, client=claude, now=NOW) == \
        "Keine neuen Kommentare"


def test_antworten_budget_stoppt_vor_dem_abruf() -> None:
    db = _db()
    _video(db, "a", "A")
    db._conn.execute("INSERT INTO yt_replies(channel,video_id,comment_id,status,cost_usd,created_at) "
                     "VALUES ('de','A','alt','gesendet',?,?)",
                     (REPLY_BUDGET_EUR / Settings().eur_per_usd + 0.01, NOW.isoformat()))
    assert month_spent_eur(db, "de", NOW, Settings().eur_per_usd) >= REPLY_BUDGET_EUR
    claude = FakeClaude([])
    out = run_replies(db, Settings(), load_channels()["de"], youtube=FakeYT(threads=[_thread("K1", "A")]),
                      client=claude, now=NOW)
    assert out.startswith("Budget") and claude.calls == 0
