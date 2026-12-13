"""Stil v3 „Merkliste“: Infotafel mit 3–6 Punkten (alt → neu, Status, Beleg), 8–12 s, Loop.
Prompt, Prüfungen und Tafel-Renderer liegen in shorts/merkliste.py; hier nur die Anbindung ans Register."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from . import Draft, Style


def hook_seconds(narration: str, speech: float) -> float:
    """Ende des Hook-Satzes (geschätzt nach Wortanteil) – ab dann werden die Zeilen nacheinander hervorgehoben."""
    from ..script import hook_of
    from ..subtitles import split_words
    words = split_words(narration)
    return speech * len(split_words(hook_of(narration))) / max(len(words), 1)


class Merkliste(Style):
    key, db_value, label, color = "v3", "v3-merkliste", "v3 · Merkliste", "#d4a017"
    always_possible = False  # ohne listenfähige Fakten keine Merkliste
    has_board = True
    card_template = "styles/merkliste.html"
    shows_word_count = False
    description_hint = "Infotafel mit 3–6 Punkten (alt → neu, Status, Beleg), 8–12 s. Nur für Themen mit mehreren listenfähigen Fakten"
    creatable = False        # seit 30.11.2026 durch v4 ersetzt; bleibt für Anzeige/Statistik alter Videos
    lengths = (8.0, 12.0)    # Videolänge min/max in Sekunden
    review_name = "Merkliste"

    def supported(self, writer) -> bool:
        return hasattr(writer, "write_v3")

    def write(self, pipe, topic, args, text) -> Draft:
        import json

        from ..merkliste import script_json_v3, status_warnings, unverified_items

        merk = pipe.writer.write_v3(**args)
        if merk.discard:
            return Draft("discard", reason=merk.discard_reason)
        if not merk.list_possible:
            return Draft("unfit", reason=merk.list_impossible_reason or "zu wenige listenfähige Fakten")
        data = json.loads(script_json_v3(merk))
        items = data["items"]
        return Draft("ok", data=data,
                     warnings=unverified_items(items, text) + status_warnings(items, data.get("headline", "")))

    def render(self, pipe, topic, script, out_dir) -> Path:
        from ..backgrounds import pick_topic_image
        from ..costs import per_minute_cost
        from ..merkliste import render_v3
        from ..render import probe_duration
        from ..tts import apply_speed

        s = pipe.s
        narration = script["narration"]
        audio = pipe.tts.synthesize(narration, out_dir, instructions=pipe.ch.tts_instructions_v3)
        if pipe.tts.name == "openai":
            pipe._spend(topic.id, "tts", per_minute_cost(probe_duration(audio), s.tts_usd_per_min))
        if abs(s.tts_speed_v3 - 1.0) > 0.01:
            audio = apply_speed(audio, s.tts_speed_v3)
        speech = probe_duration(audio)
        limit = self.lengths[1] - 1.0  # mindestens 1 s Lesezeit nach dem letzten Wort
        if speech > limit:  # hart begrenzt: leicht beschleunigen statt abschneiden
            factor = speech / (limit - 0.3)
            if factor > 1.25:
                raise RuntimeError(f"Sprechtext zu lang für {self.key} ({speech:.1f}s)")
            audio = apply_speed(audio, factor)
            speech = probe_duration(audio)
        pipe.db.update_fields(topic.id, audio_path=str(audio))
        hook_end = hook_seconds(narration, speech)
        bg = pick_topic_image(None if pipe.dry_run else s.pixabay_api_key, script.get("background_query", ""),
                              s.data_dir / "backgrounds" / "pixabay_images", seed=topic.id)
        pipe.db.update_fields(topic.id, background_credit=bg.credit)
        return render_v3(script, audio, speech, hook_end, bg.path, out_dir, lengths=self.lengths)

    def review_text(self, topic, eur_per_usd) -> str:
        from ..costs import format_cost
        from ..deadline import deadline_of
        from ..merkliste import STATUS_EMOJI, status_warnings
        from ..review_bot import source_date_label

        s = topic.script or {}
        lines = [f"📋 #{topic.id} [{topic.channel}] {self.review_name}: {s.get('title', topic.title)}",
                 f"Quelle: {topic.source_name} · {source_date_label(topic.published_at)}", topic.url, "",
                 f"🗣 {s.get('narration', '')}", "",
                 f"🟨 {s.get('headline', '')}" + (f" · {s['date_label']}" if s.get("date_label") else "")]
        for it in s.get("items", []):
            change = f"{it['old_value']} → {it['new_value']}" if it.get("old_value") else it.get("new_value", "")
            note = f" ({it['note']})" if it.get("note") else ""
            lines.append(f"{STATUS_EMOJI.get(it.get('status'), '•')} {it.get('label')}: {change}{note} "
                         f"[{it.get('status')}]\n   „{it.get('evidence', '')}“")
        kind = {"frage": "Frage", "teilen": "Teilen"}.get(s.get("cta_kind", ""), "")
        lines += ["", f"📣 {s.get('cta', '')}" + (f" [{kind}]" if kind else ""),
                  f"Hintergrund: {s.get('background_query', '')}"]
        if s.get("pin_comment"):
            lines.append(f"💬 Erster Kommentar (wird nach Veröffentlichung gepostet): {s['pin_comment']}")
        if dl := deadline_of(s, date.today()):
            lines.append(f"⏰ {dl.kind} {dl.day:%d.%m.%Y} – spätestens {dl.latest_publish_day:%d.%m.} veröffentlichen")
        warnings = status_warnings(s.get("items", []), s.get("headline", ""))
        if topic.note or warnings:
            lines += [""] + [f"⚠️ {w}" for w in warnings] + ([f"⚠️ {topic.note}"] if topic.note else [])
        lines += ["", f"💶 Kosten: {format_cost(topic.cost_json, eur_per_usd)}"]
        return "\n".join(lines)

    def description(self, topic, hashtags) -> str:
        from ..merkliste import description_v3
        return description_v3(topic.script or {}, topic.url, topic.background_credit)

    def warning_badges(self, topic) -> list[str]:
        from ..merkliste import status_warnings
        s = topic.script or {}
        return ["Status nicht eindeutig belegt"] if status_warnings(s.get("items", []), s.get("headline", "")) else []
