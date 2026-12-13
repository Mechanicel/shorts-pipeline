"""Kommentare (Auftrag 13.12.2026): Kommentare sind das neue Ziel.

1. Frage-Kommentar: Jedes Video hat eine Frage (`topics.pin_comment`, Teil der Telegram-Freigabe). Sobald das Video
   öffentlich ist, postet die Pipeline sie automatisch als ersten Kommentar (commentThreads.insert). Anheften kann
   die YouTube Data API nicht – dafür kommt ein Telegram-Link, der Betreiber heftet mit einem Tipp an.
2. Antwort-Entwürfe (Auftrag 13.12.2026 abends): zweimal täglich (12:00 mit check-public, 19:00 eigener Job) neue
   Zuschauer-Kommentare holen, Claude Haiku schreibt zu jedem einen zugespitzten Entwurf; Beleidigung, Spam und Links
   bekommen keinen Entwurf, sie werden nur gemeldet. Eine Telegram-Sammelnachricht je Lauf mit Buttons
   Senden/Bearbeiten/Verwerfen je Entwurf. Gesendet wird nur, was der Betreiber freigibt – keinen Auto-Modus.
   Harte Grenze: REPLY_BUDGET_EUR je Kalendermonat (Summe der echten Token-Kosten in yt_replies).

Beides braucht im Token den Scope youtube.force-ssl (auth_youtube.py, seit 13.12.2026).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel, Field

from .config import ChannelConfig, Settings
from .costs import claude_cost
from .db import Database, Status

log = logging.getLogger(__name__)

COMMENT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
REPLY_BUDGET_EUR = 1.0           # harte Grenze je Kalendermonat (Auftrag 13.12.2026)
MAX_REPLIES_PER_RUN = 20
MAX_COMMENT_AGE_DAYS = 7
REPLY_MAX_CHARS = 300
PUBLIC = "öffentlich"


class MissingCommentScope(RuntimeError):
    pass


def comment_client(channel: ChannelConfig):
    """YouTube-Client mit Kommentar-Recht; ohne Scope youtube.force-ssl → MissingCommentScope."""
    from google.oauth2.credentials import Credentials

    from .upload import youtube_client

    path = channel.youtube_token
    if not path.exists():
        raise MissingCommentScope(f"Token-Datei fehlt: {path.name}")
    if COMMENT_SCOPE not in (Credentials.from_authorized_user_file(str(path)).scopes or []):
        raise MissingCommentScope("Token ohne Scope youtube.force-ssl – auth_youtube.py neu ausführen")
    return youtube_client(channel)


def _now_iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def pin_links(video_id: str, comment_id: str) -> str:
    return (f"Anheften: {f'https://www.youtube.com/watch?v={video_id}&lc={comment_id}'}\n"
            f"(Kommentar öffnen → ⋮ → Anpinnen) oder Studio: https://studio.youtube.com/video/{video_id}/comments")


def _http_reason(exc: Exception) -> str:
    from .upload import http_error_reason
    if hasattr(exc, "resp"):
        reason, status = http_error_reason(exc)
        return f"{status} {reason}".strip()
    return type(exc).__name__


# ------------------------------------------------------------------ 1. Frage-Kommentar
def due_question_topics(db: Database, channel: str):
    """Öffentliche Videos mit Frage, die noch nicht gepostet ist."""
    return [t for t in db.by_status(Status.HOCHGELADEN, channel)
            if t.youtube_id and t.yt_visibility == PUBLIC and (t.pin_comment or "").strip() and not t.pin_comment_id]


def post_question_comments(db: Database, settings: Settings, channel: ChannelConfig, *, youtube=None,
                           now: datetime | None = None, send=None) -> list[str]:
    """Postet fällige Frage-Kommentare. Liefert Zeilen fürs Log. Fehlt der Scope, passiert nichts (eine Logzeile)."""
    from .notify import notify
    send = send or (lambda text: notify(settings, text))
    now = now or datetime.now(timezone.utc)
    due = due_question_topics(db, channel.key)
    if not due:
        return []
    try:
        yt = youtube or comment_client(channel)
    except MissingCommentScope as exc:
        log.info("Frage-Kommentare: %d fällig, aber %s", len(due), exc)
        return [f"{len(due)} Frage-Kommentar(e) fällig – {exc}"]
    lines = []
    for t in due:
        body = {"snippet": {"videoId": t.youtube_id,
                            "topLevelComment": {"snippet": {"textOriginal": t.pin_comment.strip()}}}}
        try:
            resp = yt.commentThreads().insert(part="snippet", body=body).execute()
        except Exception as exc:
            reason = _http_reason(exc)
            log.warning("#%s: Frage-Kommentar fehlgeschlagen (%s)", t.id, reason)
            if "commentsDisabled" in reason or "forbidden" in reason.lower() or "403" in reason:
                db.update_fields(t.id, pin_comment_id=f"fehler:{reason}"[:120], pin_posted_at=_now_iso(now))
                send(f"⚠️ #{t.id}: Frage-Kommentar ging nicht ({reason}). Bitte von Hand posten:\n{t.pin_comment}")
            lines.append(f"#{t.id} Fehler {reason}")
            continue
        cid = resp.get("id") or resp.get("snippet", {}).get("topLevelComment", {}).get("id", "")
        db.update_fields(t.id, pin_comment_id=cid, pin_posted_at=_now_iso(now))
        title = (t.script or {}).get("title", t.title)
        send(f"💬 #{t.id} Frage gepostet: „{t.pin_comment.strip()}“\n{title}\n{pin_links(t.youtube_id, cid)}")
        lines.append(f"#{t.id} Frage-Kommentar {cid}")
    return lines


# ------------------------------------------------------------------ 2. Antwort-Entwürfe
_LINK = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(de|com|net|org|ru|info|io)\b", re.IGNORECASE)


@dataclass
class ViewerComment:
    comment_id: str
    video_id: str
    author: str
    text: str
    published_at: str


class ReplyDraft(BaseModel):
    comment_id: str
    report: bool = Field(description="true bei Beleidigung, Hetze, Spam/Werbung oder Links – dann KEIN Entwurf.")
    report_reason: str = Field(description="Kurz: 'Beleidigung' | 'Spam' | 'Link'; sonst leer.")
    reply: str = Field(description="Antwort auf Deutsch, du-Form, max. 300 Zeichen; leer, wenn report.")


class ReplyBatch(BaseModel):
    items: list[ReplyDraft]


REPLY_SYSTEM = """\
You draft replies for the German YouTube channel "{channel}" (short videos on new laws, pensions, prices; audience \
mostly 55+). Goal: more discussion in the comments. Write a draft for EVERY comment unless it must be reported.

Style: German, "du", short (max. 300 characters, 1–3 sentences), pointed, heat up the debate. Pick up the viewer's \
point, bring in the opposing view (young vs. old, payers vs. receivers, workers vs. pensioners) and end with ONE \
counter-question that invites more replies, e.g. "Und sollen dafür die Jüngeren mehr zahlen?". No emojis except at \
most one, no hashtags, no links.

Hard limits:
- Facts only from VIDEO (board items, their status). No other numbers. "geplant" stays "geplant", never "kommt".
- No insults, no mockery of the viewer. Never attack or praise a party or politician.
- No personal pension, tax or health advice; for individual cases say the Rentenversicherung, Finanzamt or \
Krankenkasse/Pflegekasse can tell exactly.
- report=true (no reply) for insults, hate, spam/advertising or comments containing links."""


def month_spent_eur(db: Database, channel: str, now: datetime, eur_per_usd: float) -> float:
    start = now.astimezone(timezone.utc).strftime("%Y-%m-01")
    row = db._conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM yt_replies WHERE channel=? AND created_at>=?",
                           (channel, start)).fetchone()
    return float(row[0] or 0) * eur_per_usd


def fetch_new_comments(db: Database, youtube, channel: str, now: datetime) -> list[ViewerComment]:
    """Neue Top-Level-Kommentare (≤ 7 Tage) unter eigenen Videos, ohne Antwort vom Kanal, noch nicht bekannt."""
    me = youtube.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    resp = youtube.commentThreads().list(part="snippet,replies", allThreadsRelatedToChannelId=me, maxResults=100,
                                         order="time", textFormat="plainText").execute()
    known = {r[0] for r in db._conn.execute("SELECT comment_id FROM yt_replies WHERE channel=?", (channel,))}
    cutoff = now - timedelta(days=MAX_COMMENT_AGE_DAYS)
    out = []
    for th in resp.get("items", []):
        top = th["snippet"]["topLevelComment"]
        sn = top["snippet"]
        if top["id"] in known or sn.get("authorChannelId", {}).get("value") == me:
            continue
        if datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00")) < cutoff:
            continue
        replies = (th.get("replies") or {}).get("comments", [])
        if any(r["snippet"].get("authorChannelId", {}).get("value") == me for r in replies):
            continue
        out.append(ViewerComment(top["id"], sn["videoId"], sn.get("authorDisplayName", ""),
                                 sn.get("textOriginal") or sn.get("textDisplay", ""), sn["publishedAt"]))
    return out[:MAX_REPLIES_PER_RUN]


def _video_facts(topic) -> str:
    s = (topic.script or {}) if topic else {}
    items = "\n".join(f"- {it.get('label')}: {it.get('old_value') + ' → ' if it.get('old_value') else ''}"
                      f"{it.get('new_value')} ({it.get('status')}) {it.get('note') or ''}" for it in s.get("items", []))
    return f"Titel: {s.get('title', topic.title if topic else '')}\n{s.get('headline', '')}\n{items}"


def draft_replies(settings: Settings, channel: ChannelConfig, comments: list[ViewerComment], topics: dict,
                  client=None) -> tuple[dict[str, ReplyDraft], float]:
    """Ein Haiku-Aufruf für alle Kommentare. Liefert Entwürfe je comment_id und Kosten in USD."""
    import anthropic
    if not comments:
        return {}, 0.0
    client = client or anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=2, timeout=120)
    blocks = []
    for c in comments:
        t = topics.get(c.video_id)
        blocks.append(f"[{c.comment_id}] VIDEO:\n{_video_facts(t)}\nKOMMENTAR von {c.author}:\n{c.text[:800]}")
    resp = client.messages.parse(
        model=settings.anthropic_triage_model, max_tokens=4000,
        system=REPLY_SYSTEM.format(channel=channel.name),
        messages=[{"role": "user", "content": "\n\n---\n\n".join(blocks)}],
        output_format=ReplyBatch, output_config={"effort": "low"}, thinking={"type": "disabled"})
    usd = claude_cost(resp.model, resp.usage.input_tokens, resp.usage.output_tokens) or 0.0
    if resp.parsed_output is None:
        return {}, usd
    return {d.comment_id: d for d in resp.parsed_output.items}, usd


def send_reply(youtube, comment_id: str, text: str) -> str:
    resp = youtube.comments().insert(part="snippet",
                                     body={"snippet": {"parentId": comment_id, "textOriginal": text}}).execute()
    return resp.get("id", "")


def _tg(settings: Settings, method: str, payload: dict) -> dict | None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        log.info("[Telegram nicht konfiguriert] %s", payload.get("text", "")[:200])
        return None
    try:
        r = httpx.post(f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}",
                       json={"chat_id": settings.telegram_chat_id, "disable_web_page_preview": True, **payload},
                       timeout=15)
        r.raise_for_status()
        return r.json().get("result")
    except Exception as exc:
        log.error("Telegram (%s) fehlgeschlagen: %s", method, type(exc).__name__)
        return None


def reply_keyboard(row_ids: list[int]) -> dict:
    """Je Entwurf eine Zeile: Senden / Bearbeiten / Verwerfen (callback rs/re/rx:<id>)."""
    return {"inline_keyboard": [[{"text": f"Senden {n}", "callback_data": f"rs:{rid}"},
                                 {"text": f"Bearbeiten {n}", "callback_data": f"re:{rid}"},
                                 {"text": f"Verwerfen {n}", "callback_data": f"rx:{rid}"}]
                                for n, rid in enumerate(row_ids, 1)]}


def _title_of(db: Database, topic_id: int | None, video_id: str) -> str:
    if topic_id:
        t = db.get(topic_id)
        return (t.script or {}).get("title", t.title)
    return video_id


def digest_messages(db: Database, channel: str) -> list[tuple[str, list[int]]]:
    """Sammelnachricht(en): alle noch nicht verschickten Entwürfe + gemeldete Kommentare. Max. 8 Entwürfe bzw.
    ~3.800 Zeichen je Nachricht (Telegram-Grenze 4.096)."""
    drafts = db._conn.execute("SELECT * FROM yt_replies WHERE channel=? AND status='entwurf' AND "
                              "telegram_message_id IS NULL ORDER BY id", (channel,)).fetchall()
    reported = db._conn.execute("SELECT * FROM yt_replies WHERE channel=? AND status='gemeldet' AND "
                                "telegram_message_id IS NULL ORDER BY id", (channel,)).fetchall()
    out: list[tuple[str, list[int]]] = []
    text, ids = "💬 Antwort-Entwürfe – nur gesendet, was du freigibst\n", []
    for r in drafts:
        block = (f"\n{len(ids) + 1}) „{_title_of(db, r['topic_id'], r['video_id'])[:60]}“\n{r['author']}: "
                 f"{(r['text'] or '')[:300]}\n✍️ {r['draft']}\n")
        if ids and (len(text) + len(block) > 3800 or len(ids) >= 8):
            out.append((text, ids))
            text, ids = "💬 Antwort-Entwürfe (Fortsetzung)\n", []
            block = (f"\n1) „{_title_of(db, r['topic_id'], r['video_id'])[:60]}“\n{r['author']}: "
                     f"{(r['text'] or '')[:300]}\n✍️ {r['draft']}\n")
        text += block
        ids.append(r["id"])
    if ids:
        out.append((text, ids))
    if reported:
        lines = ["🚩 Gemeldet, kein Entwurf (Beleidigung/Spam/Link) – ggf. in Studio löschen oder ausblenden:"]
        for r in reported:
            lines.append(f"• {r['author']} ({r['draft'] or 'gemeldet'}): {(r['text'] or '')[:200]}\n  "
                         f"https://www.youtube.com/watch?v={r['video_id']}&lc={r['comment_id']}")
        out.append(("\n".join(lines)[:3900], []))
    return out


def send_digest(db: Database, settings: Settings, channel: str) -> int:
    """Sammelnachricht(en) verschicken; Einträge bekommen die Telegram-Nachrichten-ID. Liefert Anzahl Nachrichten."""
    sent = 0
    for text, ids in digest_messages(db, channel):
        payload = {"text": text, **({"reply_markup": reply_keyboard(ids)} if ids else {})}
        res = _tg(settings, "sendMessage", payload)
        mid = res.get("message_id") if res else None
        if mid is None:
            continue
        sent += 1
        if ids:
            db._conn.executemany("UPDATE yt_replies SET telegram_message_id=? WHERE id=?", [(mid, i) for i in ids])
        else:
            db._conn.execute("UPDATE yt_replies SET telegram_message_id=? WHERE channel=? AND status='gemeldet' AND "
                             "telegram_message_id IS NULL", (mid, channel))
    return sent


def run_replies(db: Database, settings: Settings, channel: ChannelConfig, *, youtube=None, client=None,
                now: datetime | None = None, send: bool = True) -> str:
    """Lauf (12:00/19:00): neue Kommentare → Entwürfe bzw. Meldungen → eine Telegram-Sammelnachricht."""
    now = now or datetime.now(timezone.utc)
    spent = month_spent_eur(db, channel.key, now, settings.eur_per_usd)
    if spent >= REPLY_BUDGET_EUR:
        return f"Budget erreicht ({spent:.2f} € von {REPLY_BUDGET_EUR:.2f} € diesen Monat) – keine Entwürfe"
    yt = youtube or comment_client(channel)
    comments = fetch_new_comments(db, yt, channel.key, now)
    if not comments:
        return "Keine neuen Kommentare"
    by_video = {t.youtube_id: t for t in db.by_status(Status.HOCHGELADEN, channel.key) if t.youtube_id}
    links = {c.comment_id for c in comments if _LINK.search(c.text)}
    to_draft = [c for c in comments if c.comment_id not in links]
    drafts, usd = draft_replies(settings, channel, to_draft, by_video, client=client) if to_draft else ({}, 0.0)
    share = usd / len(to_draft) if to_draft else 0.0
    made = reported = 0
    for c in comments:
        d = drafts.get(c.comment_id)
        topic = by_video.get(c.video_id)
        if c.comment_id in links:
            status, text, cost = "gemeldet", "Link", 0.0
        elif d is None or (not d.report and not d.reply.strip()):
            status, text, cost = "fehler", "", share          # kein Entwurf geliefert → im nächsten Lauf nicht neu
        elif d.report:
            status, text, cost = "gemeldet", d.report_reason or "gemeldet", share
        else:
            status, text, cost = "entwurf", d.reply.strip()[:REPLY_MAX_CHARS], share
        cur = db._conn.execute(
            "INSERT OR IGNORE INTO yt_replies(channel,topic_id,video_id,comment_id,author,text,draft,status,cost_usd,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (channel.key, topic.id if topic else None, c.video_id, c.comment_id, c.author, c.text, text, status,
             cost, _now_iso(now)))
        if cur.rowcount:
            made += status == "entwurf"
            reported += status == "gemeldet"
    msgs = send_digest(db, settings, channel.key) if send else 0
    total = spent + usd * settings.eur_per_usd
    return (f"{len(comments)} neue Kommentare: {made} Entwürfe, {reported} gemeldet, {msgs} Telegram-Nachricht(en) · "
            f"Kosten {usd * settings.eur_per_usd:.4f} €, Monat {total:.3f} € von {REPLY_BUDGET_EUR:.2f} €")


def handle_reply_button(db: Database, settings: Settings, channel: ChannelConfig, action: str, row_id: int,
                        youtube=None) -> str:
    """Telegram-Button: rs = senden, rx = verwerfen (Bearbeiten erledigt der Bot). Liefert die Bestätigung."""
    row = db._conn.execute("SELECT comment_id, draft, status FROM yt_replies WHERE id=?", (row_id,)).fetchone()
    if row is None:
        return "Unbekannter Entwurf"
    if row["status"] != "entwurf":
        return f"Schon erledigt ({row['status']})"
    now = _now_iso(datetime.now(timezone.utc))
    if action == "rx":
        db._conn.execute("UPDATE yt_replies SET status='verworfen', sent_at=? WHERE id=?", (now, row_id))
        return "❌ Verworfen"
    try:
        rid = send_reply(youtube or comment_client(channel), row["comment_id"], row["draft"])
    except Exception as exc:
        return f"⚠️ Senden fehlgeschlagen ({_http_reason(exc)})"
    db._conn.execute("UPDATE yt_replies SET status='gesendet', reply_id=?, sent_at=? WHERE id=?", (rid, now, row_id))
    return "✅ Gesendet"


def set_draft(db: Database, row_id: int, text: str) -> str:
    """Bearbeiteter Text aus Telegram übernehmen (nur offene Entwürfe)."""
    text = text.strip()
    row = db._conn.execute("SELECT status FROM yt_replies WHERE id=?", (row_id,)).fetchone()
    if row is None or row["status"] != "entwurf":
        return "Entwurf nicht mehr offen"
    if not text:
        return "Leerer Text – nichts geändert"
    if len(text) > REPLY_MAX_CHARS * 2:
        return f"Zu lang ({len(text)} Zeichen) – bitte kürzer"
    db._conn.execute("UPDATE yt_replies SET draft=? WHERE id=?", (text, row_id))
    return "ok"


def open_rows(db: Database, row_ids: list[int]) -> list[int]:
    if not row_ids:
        return []
    q = ",".join("?" * len(row_ids))
    return [r[0] for r in db._conn.execute(f"SELECT id FROM yt_replies WHERE id IN ({q}) AND status='entwurf' "
                                           "ORDER BY id", row_ids)]


# ------------------------------------------------------------------ 3. Kommentare für Videos außerhalb der DB (Langvideo)
def extra_entries(db: Database, channel: str) -> list[dict]:
    return list(db.get_setting(f"extra_comments_{channel}") or [])


def add_extra(db: Database, channel: str, video_id: str, text: str, crossref_topics: list[int] | None = None,
              crossref_text: str = "") -> None:
    """Frage-Kommentar für ein Video ohne DB-Thema (z. B. Langvideo) vormerken; optional Verweis in den
    Frage-Kommentaren anderer Videos, sobald dieses Video öffentlich ist (je Short höchstens einmal)."""
    entries = [e for e in extra_entries(db, channel) if e["video_id"] != video_id]
    entries.append({"video_id": video_id, "text": text.strip(), "posted_id": None,
                    "crossref_topics": list(crossref_topics or []), "crossref_text": crossref_text.strip(),
                    "crossref_done": []})
    db.set_setting(f"extra_comments_{channel}", entries)


def _with_ref(text: str, ref: str) -> str:
    return text if ref in text else f"{text.rstrip()} {ref}"


def post_extra_comments(db: Database, settings: Settings, channel: ChannelConfig, *, youtube=None,
                        now: datetime | None = None, send=None) -> list[str]:
    """Vorgemerkte Kommentare posten, sobald das Video öffentlich ist; danach Verweise in die Frage-Kommentare der
    genannten Shorts setzen (geposteter Kommentar → comments.update, noch nicht gepostet → Text in der DB)."""
    from .notify import notify
    send = send or (lambda text: notify(settings, text))
    now = now or datetime.now(timezone.utc)
    entries = extra_entries(db, channel.key)
    pending = [e for e in entries if not e.get("posted_id") or
               set(e.get("crossref_topics", [])) - set(e.get("crossref_done", []))]
    if not pending:
        return []
    try:
        yt = youtube or comment_client(channel)
    except MissingCommentScope as exc:
        return [f"Langvideo-Kommentar wartet – {exc}"]
    lines = []
    for e in pending:
        if not e.get("posted_id"):
            items = yt.videos().list(part="status", id=e["video_id"]).execute().get("items", [])
            if not items or items[0]["status"].get("privacyStatus") != "public":
                continue
            body = {"snippet": {"videoId": e["video_id"], "topLevelComment": {"snippet": {"textOriginal": e["text"]}}}}
            try:
                resp = yt.commentThreads().insert(part="snippet", body=body).execute()
            except Exception as exc:
                lines.append(f"{e['video_id']}: Kommentar fehlgeschlagen ({_http_reason(exc)})")
                continue
            e["posted_id"] = resp.get("id", "")
            send(f"💬 Langvideo: Frage gepostet: „{e['text'][:200]}“\n{pin_links(e['video_id'], e['posted_id'])}")
            lines.append(f"{e['video_id']} Kommentar {e['posted_id']}")
        for tid in [t for t in e.get("crossref_topics", []) if t not in e.get("crossref_done", [])]:
            t = db.get(tid)
            if not (t.pin_comment or "").strip():
                e["crossref_done"].append(tid)
                continue
            new = _with_ref(t.pin_comment, e["crossref_text"])
            if t.pin_comment_id and not t.pin_comment_id.startswith("fehler"):
                try:
                    yt.comments().update(part="snippet", body={"id": t.pin_comment_id,
                                                               "snippet": {"textOriginal": new}}).execute()
                except Exception as exc:
                    lines.append(f"#{tid}: Verweis fehlgeschlagen ({_http_reason(exc)})")
                    continue
            db.update_fields(tid, pin_comment=new)
            e["crossref_done"].append(tid)
            lines.append(f"#{tid}: Verweis auf das Langvideo ergänzt")
    db.set_setting(f"extra_comments_{channel.key}", entries)
    return lines
