"""Stil v4 „Infotafel 55+“ (ersetzt v2/v3): v3-Tafel mit 12–13 s, Hook mit Alter/Status/Geld, Abo-Haken A/B.
Prompt, Prüfungen und CTA-Logik in shorts/infotafel.py; Tafel und Video wie v3 (shorts/merkliste.py)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from . import Draft
from .merkliste import Merkliste, hook_seconds


class InfoTafel(Merkliste):
    key, db_value, label, color = "v4", "v4-infotafel", "v4 · Infotafel 55+", "#2e7d5b"
    creatable = True
    lengths = (12.0, 13.0)
    review_name = "Infotafel"
    description_hint = ("Infotafel mit 3–6 Punkten, 12–13 s, Loop. Hook nennt Alter, Status oder Geld; nur echte "
                        "Änderungen mit Datum; Abo-Haken als A/B-Test")

    def supported(self, writer) -> bool:
        return hasattr(writer, "write_v4")

    def write(self, pipe, topic, args, text) -> Draft:
        from ..infotafel import script_json_v4
        from ..merkliste import status_warnings, unverified_items

        merk = pipe.writer.write_v4(**args)
        if merk.discard:
            return Draft("discard", reason=merk.discard_reason)
        if not merk.list_possible:
            return Draft("unfit", reason=merk.list_impossible_reason or "zu wenige listenfähige Fakten")
        data = script_json_v4(merk)
        items = data["items"]
        return Draft("ok", data=data,
                     warnings=unverified_items(items, text) + status_warnings(items, data.get("headline", "")))

    def review_text(self, topic, eur_per_usd) -> str:
        text = super().review_text(topic, eur_per_usd)
        return text.replace("\n📣 ", "\n📣 A: ", 1) + ("\n(Abo-Haken B wird beim Upload gewählt, wenn ein "
                                                       "Folgevideo eingeplant ist.)")

    def prepare_upload(self, db, channel, topic, slot: str | None, now: datetime) -> tuple[str, dict]:
        """Abo-Haken wählen (erst jetzt steht der Termin fest). Variante B → Tafel mit B-Text neu rendern."""
        from ..infotafel import choose_cta
        from ..merkliste import render_v3
        from ..render import probe_duration

        from ..merkliste import cta_kind
        script = topic.script or {}
        if script.get("cta_ab"):  # Frage/Teilen-Test seit 14.12.2026: kein Abo-Haken B, Tafel bleibt wie freigegeben
            return topic.video_path, {"cta_variant": "A", "cta_text": script.get("cta", ""), "cta_b_possible": "0",
                                      "cta_kind": cta_kind(script.get("cta", ""))}
        slot_iso = slot or now.strftime("%Y-%m-%dT%H:%M:%SZ")
        choice = choose_cta(script, db.planned_topics(channel.key), topic.id, slot_iso, db.cta_counts(channel.key))
        fields = {"cta_variant": choice.variant, "cta_text": choice.text,
                  "cta_b_possible": "1" if choice.b_possible else "0",
                  "cta_followup_id": str(choice.followup_id) if choice.followup_id else None}
        if choice.variant != "B":
            return topic.video_path, fields
        out_dir = Path(topic.video_path).parent
        audio = Path(topic.audio_path)
        speech = probe_duration(audio)
        bg = out_dir / "bg.png"
        path = render_v3({**script, "cta": choice.text}, audio, speech, hook_seconds(script.get("narration", ""), speech),
                         bg if bg.exists() else None, out_dir, lengths=self.lengths, name="short_b.mp4",
                         board_prefix="board_b")
        return str(path), fields
