"""Kommentare (Auftrag 13.12.2026): Kommentare sind das neue Ziel.

1. Frage-Kommentar: Jedes Video hat eine Frage (`topics.pin_comment`, Teil der Telegram-Freigabe). Sobald das Video
   öffentlich ist, postet die Pipeline sie automatisch als ersten Kommentar (commentThreads.insert). Anheften kann
   die YouTube Data API nicht – dafür kommt ein Telegram-Link, der Betreiber heftet mit einem Tipp an.
2. Antwort-Entwürfe: täglich neue Zuschauer-Kommentare holen, Claude Haiku schreibt Entwürfe, Telegram mit
   Buttons Senden/Verwerfen. Modus `replies_mode_<kanal>` in app_settings: "freigabe" (Standard) oder "auto".
   Harte Grenze: REPLY_BUDGET_EUR je Kalendermonat (Summe der echten Token-Kosten in yt_replies).

Beides braucht im Token den Scope youtube.force-ssl (auth_youtube.py, seit 13.12.2026).
"""
from __future__ import annotations

import logging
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
@dataclass
class ViewerComment:
    comment_id: str
    video_id: str
    author: str
    text: str
    published_at: str


class ReplyDraft(BaseModel):
    comment_id: str
    skip: bool = Field(description="true bei Spam, Beleidigung, reinem Emoji/Lob ohne Inhalt oder wenn eine Antwort "
                                   "Fakten bräuchte, die nicht im VIDEO stehen.")
    reply: str = Field(description="Antwort auf Deutsch, max. 300 Zeichen; leer, wenn skip.")


class ReplyBatch(BaseModel):
    items: list[ReplyDraft]


REPLY_SYSTEM = """\
You draft replies for the German YouTube channel "{channel}" (short videos on new laws, pensions, prices; audience \
mostly 55+). Goal: more discussion in the comments. Write in German, address the viewer as "du", max. 300 \
characters, no emojis except at most one, no hashtags, no links.

Rules:
- Use only facts from VIDEO (board items and status). Keep the legal status exactly ("geplant" stays "geplant"). \
Never invent numbers, dates or personal advice; for individual cases point to the Rentenversicherung/Krankenkasse.
- Be pointed and lively: take up the viewer's point, sharpen the conflict (who wins, who loses, young vs. old, \
payers vs. receivers) and end with ONE short counter-question that invites more replies.
- Politically neutral: never attack or praise a party or politician by name; no insults, no mockery of the viewer.
- skip=true for spam, insults, empty praise/emojis, or questions that need facts not in VIDEO."""


def month_spent_eur(db: Database, channel: str, now: datetime, eur_per_usd: float) -> float:
    start = now.astimezone(timezone.utc).strftime("%Y-%m-01")
    row = db._conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM yt_replies WHERE channel=? AND created_at>=?",
                           (channel, start)).fetchone()
    return float(row[0] or 0) * eur_per_usd


def replies_mode(db: Database, channel: str) -> str:
    return "auto" if db.get_setting(f"replies_mode_{channel}") == "auto" else "freigabe"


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


def _telegram_buttons(settings: Settings, text: str, reply_row_id: int) -> int | None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        log.info("[Telegram nicht konfiguriert] %s", text)
        return None
    kb = {"inline_keyboard": [[{"text": "Senden", "callback_data": f"rs:{reply_row_id}"},
                               {"text": "Verwerfen", "callback_data": f"rx:{reply_row_id}"}]]}
    try:
        r = httpx.post(f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                       json={"chat_id": settings.telegram_chat_id, "text": text[:4000], "reply_markup": kb,
                             "disable_web_page_preview": True}, timeout=15)
        r.raise_for_status()
        return r.json()["result"]["message_id"]
    except Exception as exc:
        log.error("Telegram (Antwort-Entwurf) fehlgeschlagen: %s", type(exc).__name__)
        return None


def run_replies(db: Database, settings: Settings, channel: ChannelConfig, *, youtube=None, client=None,
                now: datetime | None = None) -> str:
    """Täglicher Lauf: neue Kommentare → Entwürfe → Telegram (Freigabe) bzw. direkt senden (Modus auto)."""
    now = now or datetime.now(timezone.utc)
    spent = month_spent_eur(db, channel.key, now, settings.eur_per_usd)
    if spent >= REPLY_BUDGET_EUR:
        return f"Budget erreicht ({spent:.2f} € von {REPLY_BUDGET_EUR:.2f} € diesen Monat) – keine Entwürfe"
    yt = youtube or comment_client(channel)
    comments = fetch_new_comments(db, yt, channel.key, now)
    if not comments:
        return "Keine neuen Kommentare"
    by_video = {t.youtube_id: t for t in db.by_status(Status.HOCHGELADEN, channel.key) if t.youtube_id}
    drafts, usd = draft_replies(settings, channel, comments, by_video, client=client)
    mode = replies_mode(db, channel.key)
    share = usd / len(comments)
    made = sent = 0
    for c in comments:
        d = drafts.get(c.comment_id)
        topic = by_video.get(c.video_id)
        skip = d is None or d.skip or not d.reply.strip()
        reply = (d.reply.strip()[:REPLY_MAX_CHARS] if d else "")
        cur = db._conn.execute(
            "INSERT OR IGNORE INTO yt_replies(channel,topic_id,video_id,comment_id,author,text,draft,status,cost_usd,"
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (channel.key, topic.id if topic else None, c.video_id, c.comment_id, c.author, c.text, reply,
             "uebersprungen" if skip else "entwurf", share, _now_iso(now)))
        if skip or not cur.lastrowid:
            continue
        row_id = cur.lastrowid
        made += 1
        if mode == "auto":
            try:
                rid = send_reply(yt, c.comment_id, reply)
                db._conn.execute("UPDATE yt_replies SET status='gesendet', reply_id=?, sent_at=? WHERE id=?",
                                 (rid, _now_iso(now), row_id))
                sent += 1
            except Exception as exc:
                db._conn.execute("UPDATE yt_replies SET status='fehler' WHERE id=?", (row_id,))
                log.warning("Antwort auf %s fehlgeschlagen (%s)", c.comment_id, _http_reason(exc))
            continue
        title = ((topic.script or {}).get("title", topic.title) if topic else c.video_id)
        msg = (f"💬 Kommentar zu „{title}“\nvon {c.author}: {c.text[:600]}\n\n✍️ Entwurf: {reply}\n\n"
               f"https://www.youtube.com/watch?v={c.video_id}&lc={c.comment_id}")
        if (mid := _telegram_buttons(settings, msg, row_id)) is not None:
            db._conn.execute("UPDATE yt_replies SET telegram_message_id=? WHERE id=?", (mid, row_id))
    total = spent + usd * settings.eur_per_usd
    what = f"{sent} gesendet (auto)" if mode == "auto" else f"{made} Entwürfe per Telegram"
    return (f"{len(comments)} neue Kommentare, {what}, {len(comments) - made} übersprungen · Kosten "
            f"{usd * settings.eur_per_usd:.4f} €, Monat {total:.3f} € von {REPLY_BUDGET_EUR:.2f} €")


def handle_reply_button(db: Database, settings: Settings, channel: ChannelConfig, action: str, row_id: int,
                        youtube=None) -> str:
    """Telegram-Button: rs = senden, rx = verwerfen. Liefert den Text für die Bestätigung."""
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
