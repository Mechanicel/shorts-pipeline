"""Stil v4.1 „Countdown bis 2027“: v4-Tafel mit Serienkopf „Noch N Tage“ (Safe Zone), fester Termin 14:00,
Titel „Noch N Tage bis 2027: …“, Playlist „Countdown 2027“. Logik in shorts/countdown.py."""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from . import Draft
from .infotafel import InfoTafel
from .merkliste import hook_seconds

log = logging.getLogger(__name__)


class Countdown(InfoTafel):
    key, db_value, label, color = "v4.1", "v4.1-countdown", "v4.1 · Countdown 2027", "#c0392b"
    creatable = True
    auto = False          # nie automatisch – nur recherchierte Folgen (countdown add → style_pick v4.1)
    review_name = "Countdown"
    must_prepare = True   # schlägt das Neu-Rendern fehl, lieber nicht hochladen als mit falscher Zahl
    description_hint = ("Serie „Noch N Tage bis 2027“: v4-Tafel mit großer Zahl oben, 12–13 s, täglich 14 Uhr. Nur "
                        "recherchierte Themen mit amtlicher Quelle (countdown add)")

    def supported(self, writer) -> bool:
        return hasattr(writer, "write_v41")

    def write(self, pipe, topic, args, text) -> Draft:
        from ..countdown import loads_sources, script_json_v41
        from ..merkliste import status_warnings, unverified_items

        merk = pipe.writer.write_v41(**args)
        if merk.discard:
            return Draft("discard", reason=merk.discard_reason)
        if not merk.list_possible:
            return Draft("unfit", reason=merk.list_impossible_reason or "zu wenige listenfähige Fakten")
        data = script_json_v41(merk, topic.publish_at, loads_sources(topic.sources_json))
        items = data["items"]
        return Draft("ok", data=data,
                     warnings=unverified_items(items, text) + status_warnings(items, data.get("headline", "")))

    def render(self, pipe, topic, script, out_dir) -> Path:
        from ..countdown import apply_countdown, apply_teaser
        if topic.publish_at:  # Zahl/Titel immer aus dem aktuellen Termin, Teaser nur mit Folge am nächsten Tag
            script = apply_countdown(script, topic.publish_at)
            script = apply_teaser(script, pipe.db.planned_topics(topic.channel), topic.id, topic.publish_at)
        if script.get("countdown") is not None:
            script["rendered_countdown"] = script["countdown"]
            script["rendered_teaser"] = script.get("teaser", "")
            pipe.db.update_fields(topic.id, script_json=json.dumps(script, ensure_ascii=False, indent=2))
        return super().render(pipe, topic, script, out_dir)

    def review_text(self, topic, eur_per_usd) -> str:
        s = topic.script or {}
        text = super().review_text(topic, eur_per_usd)
        head = f"🔢 Folge „Noch {s.get('countdown', '?')} Tage“ · Termin {s.get('countdown_date', '?')} 14:00"
        head += f"\n🔜 Teaser: {s['teaser']}" if s.get("teaser") else "\n🔜 ohne Teaser (morgen keine Folge geplant)"
        return head + "\n" + text.replace("\n(Abo-Haken B wird beim Upload gewählt, wenn ein Folgevideo eingeplant "
                                          "ist.)", "")

    def description(self, topic, hashtags) -> str:
        from ..countdown import description_v41
        return description_v41(topic.script or {}, topic.url, topic.background_credit)

    def fixed_slot(self, topic) -> str | None:
        from datetime import date

        from ..countdown import slot_for
        day = (topic.script or {}).get("countdown_date")
        return topic.publish_at or (slot_for(date.fromisoformat(day)) if day else None)

    def prepare_upload(self, db, channel, topic, slot, now: datetime) -> tuple[str, dict]:
        """Zahl passt nicht mehr zum Termin (verschoben) → Zahl, Titel und Video neu rendern, bevor hochgeladen wird."""
        from ..countdown import apply_countdown, apply_teaser, days_left
        from ..merkliste import render_v3
        from ..render import probe_duration

        script = topic.script or {}
        fields = {"cta_variant": "A", "cta_text": script.get("cta", ""), "cta_b_possible": "0"}
        if not slot:
            return topic.video_path, fields
        new = apply_teaser(apply_countdown(script, slot), db.planned_topics(channel.key), topic.id, slot)
        same_n = days_left(slot) == script.get("rendered_countdown", script.get("countdown"))
        same_teaser = new.get("teaser", "") == script.get("rendered_teaser", script.get("teaser", ""))
        if same_n and same_teaser:
            return topic.video_path, fields
        new["rendered_countdown"] = new["countdown"]
        new["rendered_teaser"] = new.get("teaser", "")
        log.info("#%s: Countdown %s → %s, Teaser %r → %r (Termin %s) – neu rendern", topic.id,
                 script.get("countdown"), new["countdown"], script.get("rendered_teaser"), new["teaser"], slot)
        out_dir = Path(topic.video_path).parent
        audio = Path(topic.audio_path)
        speech = probe_duration(audio)
        bg = out_dir / "bg.png"
        path = render_v3(new, audio, speech, hook_seconds(new.get("narration", ""), speech),
                         bg if bg.exists() else None, out_dir, lengths=self.lengths,
                         name=f"short_n{new['countdown']}.mp4", board_prefix=f"board_n{new['countdown']}")
        fields["script_json"] = json.dumps(new, ensure_ascii=False, indent=2)
        return str(path), fields

    def after_upload(self, db, channel, topic, video_id, youtube) -> list[str]:
        """Folge in die Playlist; ein anderes Video mit derselben Minute (z. B. #4070) wandert in die Reserve."""
        from ..ytsync import add_to_series_playlist, unschedule
        notes = []
        try:
            add_to_series_playlist(db, youtube, channel.key, video_id)
            notes.append("in Playlist „Countdown 2027“")
        except Exception as exc:
            log.exception("Playlist für #%s fehlgeschlagen", topic.id)
            notes.append(f"⚠️ Playlist fehlgeschlagen ({type(exc).__name__}) – von Hand ergänzen")
        mine = db.get(topic.id)
        minute = (mine.publish_at or "")[:16]
        for other in db.planned_topics(channel.key):
            if other.id != topic.id and minute and (other.publish_at or "")[:16] == minute and other.youtube_id:
                try:
                    unschedule(db, youtube, other.id)
                    notes.append(f"#{other.id} hatte denselben Termin → Reserve (privat, ohne Termin)")
                except Exception as exc:
                    log.exception("#%s ließ sich nicht aus dem Termin nehmen", other.id)
                    notes.append(f"⚠️ #{other.id} hat noch denselben Termin ({type(exc).__name__}) – in Studio lösen")
        return notes
