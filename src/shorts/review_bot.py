"""Telegram-Review-Bot: verschickt fertige Videos zur Freigabe und verarbeitet die Buttons.

Reagiert ausschließlich auf TELEGRAM_CHAT_ID. Nachrichten aus anderen Chats werden ignoriert
(nur deren Chat-ID wird geloggt, damit man beim Einrichten die eigene ID findet).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .config import Settings
from .db import Database, Status, Topic, TransitionError
from .costs import format_cost
from .notify import notify
from .script import word_count

log = logging.getLogger(__name__)

POLL_SECONDS = 60
TG_TEXT_LIMIT = 4000


def format_review(topic: Topic, eur_per_usd: float = 0.9) -> str:
    """Review-Text: alles, was für Faktencheck und Freigabe nötig ist (Inhalt bestimmt der Stil)."""
    from . import styles
    text = styles.of_topic(topic).review_text(topic, eur_per_usd)
    return text if len(text) <= TG_TEXT_LIMIT else text[: TG_TEXT_LIMIT - 20] + "\n… (gekürzt)"


def source_date_label(published_at: str | None, today: date | None = None) -> str:
    """'vom 22.10.2026 (vor 29 Tagen) ⚠️' – Alter der Quelle ist beim Faktencheck entscheidend."""
    if not published_at:
        return "Datum unbekannt ⚠️"
    d = datetime.fromisoformat(published_at[:10]).date()
    age = ((today or date.today()) - d).days
    warn = " ⚠️" if age > 7 else ""
    return f"vom {d:%d.%m.%Y} (vor {age} Tagen){warn}" if age else f"vom {d:%d.%m.%Y} (heute)"


def review_keyboard(topic_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Freigeben", callback_data=f"ok:{topic_id}"),
        InlineKeyboardButton("❌ Ablehnen", callback_data=f"no:{topic_id}"),
    ]])


def parse_callback(data: str) -> tuple[Status, int] | None:
    action, _, raw_id = data.partition(":")
    target = {"ok": Status.FREIGEGEBEN, "no": Status.ABGELEHNT, "up": Status.HOCHGELADEN}.get(action)
    if target is None or not raw_id.isdigit():
        return None
    return target, int(raw_id)


class ReviewBot:
    def __init__(self, settings: Settings) -> None:
        if not settings.telegram_bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN muss in .env gesetzt sein")
        self.s = settings
        # Ohne Chat-ID: Einrichtungsmodus – nur eingehende Chat-IDs loggen, nichts versenden
        self.chat_id: int | None = int(settings.telegram_chat_id) if settings.telegram_chat_id else None
        self.db = Database(settings.db_path)

    def _authorized(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is not None and self.chat_id is not None and chat.id == self.chat_id:
            return True
        log.warning("Ignoriere Update aus fremdem Chat (chat_id=%s)", chat.id if chat else "?")
        return False

    # -------------------------------------------------------------- Versand
    async def send_pending(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        for topic in self.db.by_status(Status.VIDEO):
            try:
                await self._send_one(context, topic)
            except Exception:
                log.exception("Versand von Thema %s fehlgeschlagen – nächster Versuch in %ss",
                              topic.id, POLL_SECONDS)
                break  # Telegram-Problem: nicht alle Themen durchprobieren

    async def _send_one(self, context: ContextTypes.DEFAULT_TYPE, topic: Topic) -> None:
        if not topic.video_path or not Path(topic.video_path).exists():
            self.db.transition(topic.id, Status.FEHLER, note=f"Videodatei fehlt: {topic.video_path}")
            return
        s = topic.script or {}
        with open(topic.video_path, "rb") as f:
            await context.bot.send_video(
                chat_id=self.chat_id, video=f, supports_streaming=True,
                caption=f"#{topic.id} {s.get('title', topic.title)}"[:1000],
                read_timeout=120, write_timeout=120)
        board = Path(topic.video_path).parent / "board.png"
        from . import styles
        if styles.of_topic(topic).has_board and board.exists():  # Tafel groß als Bild zum Gegenlesen
            with open(board, "rb") as f:
                await context.bot.send_photo(chat_id=self.chat_id, photo=f, caption=f"#{topic.id} Tafel",
                                             read_timeout=60, write_timeout=60)
        msg = await context.bot.send_message(
            chat_id=self.chat_id, text=format_review(topic, self.s.eur_per_usd), reply_markup=review_keyboard(topic.id),
            disable_web_page_preview=True)
        self.db.transition(topic.id, Status.WARTET, telegram_message_id=msg.message_id)

    # -------------------------------------------------------------- Handler
    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or not self._authorized(update):
            return
        data = query.data or ""
        if data[:3] in ("rs:", "rx:", "re:") and data[3:].isdigit():  # Antwort-Entwürfe (comments.py)
            await self._reply_button(query, context, data[:2], int(data[3:]))
            return
        parsed = parse_callback(data)
        if parsed is None:
            await query.answer("Unbekannte Aktion")
            return
        target, topic_id = parsed
        try:
            self.db.transition(topic_id, target)
        except (TransitionError, KeyError):
            await query.answer("Schon erledigt.")
            return
        label = {
            Status.FREIGEGEBEN: ("✅ FREIGEGEBEN – Upload-Paket kommt am Termin-Tag um 09:30"
                                 if self.s.upload_mode == "manual"
                                 else "✅ FREIGEGEBEN – wird beim nächsten Upload eingeplant"),
            Status.ABGELEHNT: "❌ ABGELEHNT",
            Status.HOCHGELADEN: "📺 Als hochgeladen markiert – danke!",
        }[target]
        await query.answer(label[:60])
        await query.edit_message_text(f"{query.message.text}\n\n{label}" if query.message else label,
                                      disable_web_page_preview=True)

    # -------------------------------------------------------------- Antwort-Entwürfe (comments.py)
    def _keyboard_for(self, message_id: int):
        """Tastatur einer Sammelnachricht neu bauen: nur noch offene Entwürfe, Nummern wie im Text."""
        rows = self.db._conn.execute("SELECT id, status FROM yt_replies WHERE telegram_message_id=? ORDER BY id",
                                     (message_id,)).fetchall()
        buttons = [[InlineKeyboardButton(f"Senden {n}", callback_data=f"rs:{r['id']}"),
                    InlineKeyboardButton(f"Bearbeiten {n}", callback_data=f"re:{r['id']}"),
                    InlineKeyboardButton(f"Verwerfen {n}", callback_data=f"rx:{r['id']}")]
                   for n, r in enumerate(rows, 1) if r["status"] == "entwurf"]
        return InlineKeyboardMarkup(buttons) if buttons else None

    async def _reply_button(self, query, context, action: str, row_id: int) -> None:
        from telegram import ForceReply

        from .comments import handle_reply_button
        from .config import get_channel
        row = self.db._conn.execute("SELECT channel, author, draft, status FROM yt_replies WHERE id=?",
                                    (row_id,)).fetchone()
        if row is None:
            await query.answer("Unbekannter Entwurf")
            return
        if action == "re":
            if row["status"] != "entwurf":
                await query.answer(f"Schon erledigt ({row['status']})")
                return
            await query.answer("Neuen Text als Antwort schicken")
            prompt = await context.bot.send_message(
                chat_id=self.chat_id, text=f"✏️ Neuer Text für die Antwort an {row['author']}.\nBisher: {row['draft']}",
                reply_markup=ForceReply(selective=True, input_field_placeholder="Antwort-Text"))
            self.db._conn.execute("UPDATE yt_replies SET edit_prompt_id=? WHERE id=?", (prompt.message_id, row_id))
            return
        label = handle_reply_button(self.db, self.s, get_channel(row["channel"]), action, row_id)
        await query.answer(label[:60])
        if query.message:
            await query.edit_message_reply_markup(reply_markup=self._keyboard_for(query.message.message_id))
            await context.bot.send_message(chat_id=self.chat_id, text=f"{label}: Antwort an {row['author']}",
                                           reply_to_message_id=query.message.message_id)

    async def on_edit_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Antwort auf eine „Bearbeiten“-Aufforderung → Entwurf ersetzen, einzeln mit Buttons neu schicken."""
        from .comments import set_draft
        msg = update.effective_message
        if not self._authorized(update) or msg is None or msg.reply_to_message is None:
            return
        row = self.db._conn.execute("SELECT id, author FROM yt_replies WHERE edit_prompt_id=?",
                                    (msg.reply_to_message.message_id,)).fetchone()
        if row is None:
            return
        result = set_draft(self.db, row["id"], msg.text or "")
        if result != "ok":
            await msg.reply_text(result)
            return
        sent = await context.bot.send_message(
            chat_id=self.chat_id, text=f"✍️ Neuer Entwurf an {row['author']}:\n{(msg.text or '').strip()}")
        self.db._conn.execute("UPDATE yt_replies SET telegram_message_id=?, edit_prompt_id=NULL WHERE id=?",
                              (sent.message_id, row["id"]))
        kb = self._keyboard_for(sent.message_id)
        if kb:
            await sent.edit_reply_markup(reply_markup=kb)

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        counts = self.db.counts()
        text = "\n".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "Keine Themen."
        await update.effective_message.reply_text(text)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        await update.effective_message.reply_text(
            "Ich schicke neue Shorts zur Freigabe.\n/status – Themen je Status")

    async def log_foreign(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._authorized(update)  # loggt fremde Chat-IDs, antwortet nie

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Bot-Fehler", exc_info=context.error)
        notify(self.s, f"⚠️ Review-Bot-Fehler: {type(context.error).__name__}: {context.error}")

    def build(self) -> Application:
        app = Application.builder().token(self.s.telegram_bot_token).build()
        app.add_error_handler(self.on_error)
        if self.chat_id is None:
            log.warning("TELEGRAM_CHAT_ID fehlt – Einrichtungsmodus: schreib dem Bot, die chat_id "
                        "erscheint hier im Log. Danach in .env eintragen und Bot neu starten.")
            app.add_handler(MessageHandler(filters.ALL, self.log_foreign))
            return app
        mine = filters.Chat(chat_id=self.chat_id)
        app.add_handler(CommandHandler("status", self.cmd_status, filters=mine))
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help, filters=mine))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_handler(MessageHandler(mine & filters.REPLY & filters.TEXT & ~filters.COMMAND, self.on_edit_text))
        app.add_handler(MessageHandler(~mine, self.log_foreign))
        app.job_queue.run_repeating(self.send_pending, interval=POLL_SECONDS, first=5)
        return app


def run_bot(settings: Settings) -> None:
    bot = ReviewBot(settings)
    log.info("Review-Bot startet (Chat %s)", bot.chat_id or "– Einrichtungsmodus")
    bot.build().run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)
