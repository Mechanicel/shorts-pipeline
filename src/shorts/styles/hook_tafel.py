"""Stil v2 „Hook-Tafel“: Sprechtext 55–68 Wörter, Hook als Tafel ab Frame 0, Faktenkarten, Wort-Untertitel."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import Draft, Style

_PLAN_WORDS = re.compile(r"\b(Gesetzentwurf|Referentenentwurf|Entwurf|Eckpunkte|geplant|plant|soll(en)? künftig)\b", re.I)
_HEDGE_WORDS = re.compile(r"\b(soll|sollen|geplant|plant|Entwurf|voraussichtlich|könnte|kann)\b", re.I)


class HookTafel(Style):
    key, db_value, label, color = "v2", "v2-hook-frame0", "v2 · Hook-Tafel", "#0b1f3a"
    card_template = "styles/hook_tafel.html"
    description_hint = "Hook als Tafel ab dem ersten Bild, danach Faktenkarten und Wort-Untertitel, etwa 25 s. Passt zu jedem Thema"
    creatable = False  # seit 30.11.2026 durch v4 ersetzt; bleibt für Anzeige/Statistik alter Videos

    def write(self, pipe, topic, args, text) -> Draft:
        from ..script import unverified_numbers, unverified_quotes

        script = pipe.writer.write(**args)
        if script.discard:
            return Draft("discard", reason=script.discard_reason)
        warnings = []
        if missing := unverified_quotes(script, text):
            warnings.append("Zitate nicht wörtlich im Quelltext: " + " | ".join(missing))
        if numbers := unverified_numbers(script, text):
            warnings.append("Grafik-Zahlen nicht im Quelltext: " + " | ".join(numbers))
        data = script.model_dump()
        data["style"] = self.db_value  # Variante merken, um Varianten in Analytics vergleichen zu können
        return Draft("ok", data=data, warnings=warnings)

    def render(self, pipe, topic, script, out_dir) -> Path:
        from ..backgrounds import pick_background
        from ..costs import per_minute_cost
        from ..render import RenderJob, probe_duration, render
        from ..subtitles import estimate_timings, hook_window, split_words, whisper_timings
        from ..tts import apply_speed

        s, ch = pipe.s, pipe.ch
        narration: str = script["narration"]
        audio = pipe.tts.synthesize(narration, out_dir)
        if pipe.tts.name == "openai":
            pipe._spend(topic.id, "tts", per_minute_cost(probe_duration(audio), s.tts_usd_per_min))
        if abs(s.tts_speed - 1.0) > 0.01:  # vor Whisper, damit die Zeitstempel passen
            audio = apply_speed(audio, s.tts_speed)
        pipe.db.update_fields(topic.id, audio_path=str(audio))
        duration = probe_duration(audio)
        words = split_words(narration)
        if s.subtitle_timing == "whisper" and not pipe.dry_run and s.openai_api_key:
            timings = whisper_timings(audio, words, s.openai_api_key, ch.language, duration)
            pipe._spend(topic.id, "whisper", per_minute_cost(duration, s.whisper_usd_per_min))
        else:
            timings = estimate_timings(words, 0.15, max(duration - 0.25, 0.5))
        (out_dir / "timings.json").write_text(
            json.dumps([t.__dict__ for t in timings], ensure_ascii=False), encoding="utf-8")
        bg = pick_background(
            assets_dir=s.assets_dir, cache_dir=s.data_dir / "backgrounds", seed=topic.id,
            pixabay_api_key=None if pipe.dry_run else s.pixabay_api_key,
            queries=ch.background_queries)
        pipe.db.update_fields(topic.id, background_credit=bg.credit)
        hook, hook_end = hook_window(narration, timings)
        return render(RenderJob(
            audio=audio, timings=timings, title=script.get("overlay_title") or script["title"],
            source_url=topic.url, outro=ch.outro_text, out_dir=out_dir,
            background=bg.path, key_facts=script.get("key_facts") or [],
            date_label=script.get("date_label") or "",
            badge="TESTVIDEO · DRY-RUN" if pipe.dry_run else None, hook=hook, hook_end=hook_end))

    def review_text(self, topic, eur_per_usd) -> str:
        from ..costs import format_cost
        from ..review_bot import source_date_label
        from ..script import word_count

        s = topic.script or {}
        narration = s.get("narration", "")
        lines = [
            f"🎬 #{topic.id} [{topic.channel}] {s.get('title', topic.title)}",
            f"Quelle: {topic.source_name} · {source_date_label(topic.published_at)}",
            topic.url,
            "",
            f"📝 Sprechtext ({word_count(narration)} Wörter):",
            narration,
            "",
            "🔢 Grafik: " + (f"[{s['date_label']}] " if s.get("date_label") else "")
            + " · ".join(f"{f.get('value')} = {f.get('label')}" for f in s.get("key_facts", [])),
            "",
            "🔎 Belege:",
        ]
        for ev in s.get("evidence", []):
            lines.append(f"• {ev.get('claim', '')}\n  „{ev.get('quote', '')}“")
        if topic.note:
            lines += ["", f"⚠️ {topic.note}"]
        lines += ["", f"💶 Kosten: {format_cost(topic.cost_json, eur_per_usd)}"]
        lines += ["", f"Beschreibung: {s.get('description', '')}",
                  f"Hashtags: {' '.join(s.get('hashtags', []))}"]
        return "\n".join(lines)

    def warning_badges(self, topic) -> list[str]:
        narration = (topic.script or {}).get("narration", "")
        if topic.source_text and _PLAN_WORDS.search(topic.source_text) and not _HEDGE_WORDS.search(narration):
            return ["Rechtsstatus prüfen: Quelle spricht von Plan/Entwurf"]
        return []
