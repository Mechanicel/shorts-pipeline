"""Wöchentlicher Pipeline-Lauf: Quellen → Skript → TTS → Video (→ Review über den Bot)."""
from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import sample_data
from .config import ChannelConfig, Settings
from .db import Database, Status, Topic
from .notify import notify
from . import styles
from .source_store import allowed_styles
from .render import probe_duration
from .script import ClaudeScriptWriter, SampleScriptWriter, ScriptWriter
from .result import ERROR, OK, WARN, plural, report as report_result
from .sources import collect_topics, fetch_article
from .triage import (Candidate, HaikuTriage, PassAllTriage, Triage, Verdict, covered_listing, prefilter_reason,
                     similar_scripts)
from .tts import TTSEngine, get_tts

log = logging.getLogger(__name__)

STALE_AFTER_DAYS = 21       # neu-Themen, die so lange liegen bleiben, werden verworfen
MAX_SOURCE_AGE_DAYS = 21    # Quelle (Artikeldatum) darf höchstens so alt sein


def _score(topic: Topic) -> int:
    try:
        return int(topic.triage_score or 3)
    except ValueError:
        return 3


def source_age_problem(date_str: str | None, today: datetime) -> str | None:
    """None = ok, sonst Verwerfungsgrund. date_str: ISO-Datum oder -Zeitstempel der Quelle."""
    if not date_str:
        return "kein Datum (Ratgeber ohne Datum)"
    d = datetime.fromisoformat(date_str[:10]).date()
    age = (today.date() - d).days
    if age > MAX_SOURCE_AGE_DAYS:
        return f"zu alt (Quelle vom {d:%d.%m.%Y}, {age} Tage)"
    return None



@dataclass
class RunReport:
    new_topics: int = 0
    scripted: int = 0
    discarded: int = 0
    rendered: int = 0
    errors: list[str] = field(default_factory=list)
    videos: list[Path] = field(default_factory=list)
    cost_usd: float = 0.0
    eur_per_usd: float = 0.9
    discard_reasons: list[str] = field(default_factory=list)
    discard_examples: list[str] = field(default_factory=list)
    checked: int = 0  # Themen, die das Skript-Modell bekommen hat
    style_skipped: list[str] = field(default_factory=list)  # fest gewählter Stil passte nicht → kein Ersatz-Video
    skipped_style: str = ""  # Kurzname dieses Stils (für die Meldung)

    def result(self) -> tuple[str, str]:
        """(Status, Zusammenfassung) für result.report – ✅ nur, wenn Videos entstanden sind."""
        from collections import Counter
        why = ", ".join(f"{n}× {r}" for r, n in Counter(self.discard_reasons).items())
        unfit = (f"{plural(len(self.style_skipped), 'Thema passt', 'Themen passen')} nicht zu {self.skipped_style}"
                 if self.style_skipped else "")
        if not self.rendered and not self.errors:
            if not self.discarded and not self.checked:
                return WARN, "Kein Video: keine offenen Themen – neue Meldungen der Quellen abwarten."
            if self.style_skipped:
                return WARN, (f"Kein Video: kein Thema passt zu {self.skipped_style} (" + unfit
                              + (f", {self.discarded} verworfen: {why}" if self.discarded else "")
                              + "). Die Themen bleiben für andere Stile oder „Abwechselnd“ erhalten.")
            return WARN, f"Kein Video: {plural(self.discarded, 'Thema', 'Themen')} geprüft und verworfen ({why})."
        text = (f"{plural(self.rendered, 'Video', 'Videos')} erstellt, {self.discarded} verworfen"
                + (f" ({why})" if why else "") + (f", {unfit}" if unfit else "")
                + f", {plural(len(self.errors), 'Fehler', 'Fehler')}")
        if self.rendered and not self.errors:
            return OK, text
        if self.rendered:
            return WARN, text
        return ERROR, text

    def summary(self, channel: str) -> str:
        s = (f"Pipeline [{channel}]: {self.new_topics} neue Themen, {self.scripted} Skripte, "
             f"{self.discarded} verworfen, {self.rendered} Videos gerendert.")
        if self.cost_usd:
            eur = f"{self.cost_usd * self.eur_per_usd:.2f}".replace(".", ",")
            s += f"\n💶 Kosten dieses Laufs: ca. {eur} € (inkl. verworfener Themen)"
        if self.errors:
            s += f"\n⚠️ {len(self.errors)} Fehler:\n- " + "\n- ".join(self.errors[:10])
        return s


class Pipeline:
    def __init__(self, settings: Settings, channel: ChannelConfig, db: Database, *,
                 dry_run: bool = False, writer: ScriptWriter | None = None,
                 tts: TTSEngine | None = None, triage: Triage | None = None) -> None:
        self.s = settings
        self.ch = channel
        self.db = db
        self.dry_run = dry_run
        self.writer = writer or (SampleScriptWriter(sample_data.SAMPLE_SCRIPT) if dry_run
                                 else ClaudeScriptWriter(settings, channel))
        self.tts = tts or get_tts(settings, channel, dry_run=dry_run)
        self._run_cost = 0.0
        self.skip_age_check = False  # nur für Vorschauen (preview): ältere Quellen zulassen
        self.style_pick: str | None = None  # 'v2'/'v3' von Hand für diesen Lauf (pipeline --style), sonst STYLE_MODE
        self.only_ids: set[int] = set()     # nur diese Themen skripten (pipeline --ids)
        self.triage = triage or (PassAllTriage() if dry_run else HaikuTriage(settings, channel))

    # ------------------------------------------------------------------ steps
    def step_collect(self, report: RunReport) -> None:
        if self.dry_run:
            t = sample_data.SAMPLE_TOPIC
            tid = self.db.add_topic(self.ch.key, t["url"], t["source_name"], t["title"], t["summary"])
            if tid:
                self.db.update_fields(tid, source_text=sample_data.SAMPLE_SOURCE_TEXT)
                report.new_topics += 1
            return
        new, errors = collect_topics(self.db, self.ch)
        report.new_topics = new
        report.errors += [f"Quelle {e}" for e in errors]
        self._expire_stale()

    def _expire_stale(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_AFTER_DAYS)).isoformat()
        for t in self.db.by_status(Status.NEU, self.ch.key):
            if t.created_at < cutoff:
                self.db.transition(t.id, Status.VERWORFEN, note="veraltet")

    def _discard(self, topic: Topic, report: RunReport, category: str, note: str) -> None:
        self.db.transition(topic.id, Status.VERWORFEN, note=note)
        log.info("Thema %s verworfen (%s): %s", topic.id, category, note)
        report.discarded += 1
        report.discard_reasons.append(category)
        report.discard_examples.append(f"#{topic.id} {topic.title[:60]} – {note}")

    def screen(self, report: RunReport, rescreen: bool = False) -> list[Topic]:
        """Stufen 0–2 (Alter, Vorfilter, Haiku-Vorauswahl inkl. Dubletten und Priorität) für offene Themen.
        rescreen=True: auch schon eingeschätzte Themen neu bewerten (Befehl `topics`, z. B. nach neuen Kriterien).
        Liefert die Themen, die weiter dürfen."""
        # Per 'regenerate' neu eingereihte Themen zuerst (prev_status gesetzt) – sie überspringen Filter/Vorauswahl
        queue = sorted(self.db.by_status(Status.NEU, self.ch.key), key=lambda t: t.prev_status is None)
        # Stufe 0: Themen mit bekanntem, zu altem Quelldatum gleich aussortieren (spart auch die Vorauswahl)
        now = datetime.now(timezone.utc)
        fresh: list[Topic] = []
        for t in queue:
            if not self.dry_run and not t.prev_status and t.published_at and (
                    problem := source_age_problem(t.published_at, now)):
                self._discard(t, report, problem.split(" (")[0], problem)
            else:
                fresh.append(t)
        queue = fresh

        # Stufe 1: Vorfilter (kostenlos)
        kept: list[Topic] = []
        for t in queue:
            term = None if t.prev_status else prefilter_reason(t.title, self.ch.title_blocklist)
            if term:
                self._discard(t, report, "Vorfilter (Diplomatie/Termine)", f"Vorfilter: Titel enthält „{term}“")
            else:
                kept.append(t)

        # Stufe 2: Vorauswahl mit günstigem Modell (nur Titel + Anriss, ein Aufruf) inkl. Dubletten und Priorität
        pending = [t for t in kept if (rescreen or t.triage is None) and not t.prev_status]
        if not rescreen:
            pending = pending[: self.s.triage_max]  # normaler Lauf: ein Aufruf
        for start in range(0, len(pending), self.s.triage_max):
            self._screen_batch(pending[start:start + self.s.triage_max], report)
        return kept

    def _screen_batch(self, to_screen: list[Topic], report: RunReport) -> None:
        if to_screen:  # ein Haiku-Aufruf für bis zu TRIAGE_MAX Themen
            covered = covered_listing(self._covered())
            try:
                verdicts = self.triage.screen([Candidate(t.id, t.title, t.summary or "") for t in to_screen], covered)
            except Exception as exc:  # Vorauswahl ist eine Sparmaßnahme – bei Ausfall alles durchlassen
                log.warning("Vorauswahl fehlgeschlagen (%s) – Themen ohne Vorauswahl weiter", type(exc).__name__)
                verdicts = {t.id: Verdict(True, "Vorauswahl ausgefallen") for t in to_screen}
            finally:
                spent = sum(x or 0.0 for x in getattr(self.triage, "spent", []))
                report.cost_usd += spent
                for t in to_screen:  # Kosten anteilig auf die geprüften Themen verteilen
                    self.db.add_cost(t.id, "vorauswahl", spent / len(to_screen))
            for t in to_screen:
                v = verdicts[t.id]
                dup = v.duplicate_of
                if dup in verdicts and not verdicts[dup].relevant:
                    dup = None  # Verweis auf ein selbst verworfenes Item zählt nicht
                if not v.relevant:
                    self.db.update_fields(t.id, triage=v.reason, triage_score=str(v.score))
                    self._discard(t, report, "Vorauswahl: kein Verbraucherbezug", f"Vorauswahl: {v.reason}")
                elif dup is not None:
                    self.db.update_fields(t.id, triage=f"Dublette von #{dup}: {v.reason}", triage_score=str(v.score))
                    self._discard(t, report, "Dublette", f"Vorauswahl: Dublette von #{dup} ({v.reason})")
                elif not v.dated_change:
                    self.db.update_fields(t.id, triage=f"Ratgeber: {v.reason}", triage_score=str(v.score))
                    self._discard(t, report, "Vorauswahl: Ratgeber ohne Änderung mit Datum", f"Vorauswahl: {v.reason}")
                else:
                    self.db.update_fields(t.id, triage=f"ok: {v.reason}", triage_score=str(v.score))

    def step_script(self, report: RunReport) -> None:
        target = self.ch.max_videos_per_run - len(self.db.by_status(Status.SKRIPT, self.ch.key))
        if target <= 0:
            return
        kept = self.screen(report)
        # Stufe 3: Skript mit dem großen Modell – nur für Themen, die die Vorauswahl bestanden haben,
        # neu eingereihte zuerst, dann nach Priorität der Vorauswahl
        budget_calls = self.ch.max_new_topics_per_run
        ready = [self.db.get(t.id) for t in kept]
        ready = [t for t in ready if t.status == Status.NEU and (t.prev_status or (t.triage or "").startswith("ok"))]
        if self.only_ids:  # vom Betreiber freigegebene Themenliste (pipeline --ids)
            ready = [t for t in ready if t.id in self.only_ids]
        if self.style_pick:  # schon festgestellt, dass das Thema nicht zum Stil passt → nicht erneut bezahlen
            unfit = styles.get(self.style_pick).unfit_note("")
            ready = [t for t in ready if not (t.note or "").startswith(unfit)
                     and self._allowed(t, [self.style_pick])]  # nur Themen aus Quellen, die den Stil erlauben
        ready.sort(key=lambda t: (t.prev_status is None, -_score(t)))
        for topic in ready:
            if budget_calls <= 0 or report.scripted >= target:
                break
            report.checked += 1
            try:
                if self._script_one(topic, report):  # nur echte Claude-Aufrufe zählen gegen das Budget
                    budget_calls -= 1
            except Exception as exc:
                budget_calls -= 1
                self._fail(topic, "Skript", exc, report)

    def _covered(self, exclude: int | None = None) -> list[tuple[int, dict]]:
        return [(t.id, t.script or {"title": t.title}) for t in self.db.covered_topics(self.ch.key) if t.id != exclude]

    def _script_one(self, topic: Topic, report: RunReport) -> bool:
        """Liefert True, wenn Claude aufgerufen wurde (kostenlose Verwerfungen zählen nicht gegen das Budget)."""
        text, date_str = topic.source_text, topic.published_at
        if not text or (not date_str and not self.dry_run):  # Datum notfalls von der Artikelseite (z. B. VZ)
            article = fetch_article(topic.url)
            text, date_str = text or article.text, date_str or article.date
            self.db.update_fields(topic.id, source_text=text, published_at=date_str)
        if not self.dry_run and not self.skip_age_check and (
                problem := source_age_problem(date_str, datetime.now(timezone.utc))):
            self._discard(topic, report, problem.split(" (")[0], problem)  # vor Claude → kostet nichts
            return False
        if len(text) < 300:
            self.db.transition(topic.id, Status.VERWORFEN, source_text=text, note="Quelltext zu kurz")
            report.discarded += 1
            return False
        covered = self._covered(exclude=topic.id)
        args = dict(headline=topic.title, url=topic.url, source_name=topic.source_name, text=text,
                    source_date=(date_str or "unbekannt")[:10], covered=covered_listing(covered))
        if self.style_pick and not topic.style_pick:  # von Hand gewählt → am Thema merken (Statistik)
            self.db.update_fields(topic.id, style_pick=self.style_pick)
            topic = self.db.get(topic.id)
        style = self.choose_style(topic)
        if not style.supported(self.writer):
            style = self._fallback_style(style, topic)
            if style is None:
                self._discard(topic, report, "Kein erlaubter Stil", "Quelle erlaubt nur Stile, die hier nicht gehen")
                return False
        fallback_note = None
        draft = self._write(style, topic, args, text, report)
        if draft.kind == "unfit":
            if self.style_pick or topic.style_pick:  # Stil von Hand gewählt → kein Ersatz-Video in anderem Stil
                self._style_unfit(topic, text, style, draft.reason, report)
                return True
            fallback_note = style.unfit_note(draft.reason)
            failed, style = style, self._fallback_style(style, topic)
            if style is None:  # Quelle erlaubt nur diesen Stil → kein Video
                self.db.update_fields(topic.id, source_text=text)
                self._discard(topic, report, f"Passt nicht zu {failed.key} (einziger Stil der Quelle)",
                              fallback_note)
                return True
            log.info("#%s %s – läuft als %s", topic.id, fallback_note, style.key)
            draft = self._write(style, topic, args, text, report)
        if draft.kind in ("discard", "unfit"):
            self.db.update_fields(topic.id, source_text=text)
            dup = draft.reason.lower().startswith("dublette")
            self._discard(topic, report, "Dublette" if dup else "Skript-Prüfung: kein passendes Thema",
                          f"Claude: {draft.reason}")
            return True
        warnings = ([fallback_note] if fallback_note else []) + draft.warnings
        if similar := similar_scripts(draft.data, covered):
            titles = {tid: s.get("title", "") for tid, s in covered}
            warnings.append("Ähnliches Thema schon vorhanden: " + " | ".join(f"#{i} {titles[i]}" for i in similar))
        draft.data["style"] = style.db_value
        self.db.transition(topic.id, Status.SKRIPT, source_text=text,
                           script_json=json.dumps(draft.data, ensure_ascii=False, indent=2),
                           note="\n⚠️ ".join(warnings) or None, style=style.db_value)
        report.scripted += 1
        return True

    def _write(self, style: styles.Style, topic: Topic, args: dict, text: str, report: RunReport) -> styles.Draft:
        try:
            return style.write(self, topic, args, text)
        finally:  # auch fehlgeschlagene/verworfene Versuche kosten Geld
            self._book_writer_cost(topic, report)

    def _allowed(self, topic: Topic, candidates: list[str]) -> list[str]:
        return allowed_styles(self.db, self.ch, topic.source_name, candidates)

    def _fallback_style(self, failed: styles.Style, topic: Topic | None = None) -> styles.Style | None:
        """Ersatz, wenn ein Stil nicht passt: zuerst aktive, dann alle Stile, die immer möglich sind."""
        active = styles.active_keys(self.db, self.ch.key, self.s.style_mode)
        candidates = active + styles.creatable_keys()
        if topic is not None:
            candidates = self._allowed(topic, candidates)
        for key in candidates:
            st = styles.get(key)
            if st is not failed and st.always_possible and st.supported(self.writer):
                return st
        if topic is not None:
            return None  # Quelle erlaubt keinen anderen Stil
        raise RuntimeError(f"Kein Ersatzstil für {failed.key} verfügbar")

    def _style_unfit(self, topic: Topic, text: str, style: styles.Style, reason: str, report: RunReport) -> None:
        """Stil fest gewählt, passt aber nicht. Lauf-Wahl (--style): Thema bleibt offen für andere Stile.
        Thema-Wahl (Neu erzeugen als …): Fehler mit Klartext, damit es unter „Braucht dich“ auftaucht."""
        note = style.unfit_note(reason)
        if self.style_pick:
            self.db.update_fields(topic.id, source_text=text, note=note, style_pick=None)
        else:
            self.db.update_fields(topic.id, source_text=text)
            self.db.transition(topic.id, Status.FEHLER, note=note + " – Neu erzeugen (automatisch oder anderer Stil)")
        log.info("#%s %s – kein Video (Stil fest gewählt)", topic.id, note)
        report.style_skipped.append(f"#{topic.id} {topic.title[:60]} – {reason}")
        report.skipped_style = style.key

    def _book_writer_cost(self, topic: Topic, report: RunReport) -> None:
        for usd in getattr(self.writer, "spent", []):
            self.db.add_cost(topic.id, "claude", usd)
            report.cost_usd += usd or 0.0
        self.writer.spent = []

    def choose_style(self, topic: Topic | None = None) -> styles.Style:
        """Von Hand gewählter Stil (am Thema oder für den Lauf) vor den aktiven Stilen aus den Einstellungen.
        Mehrere aktiv („Abwechselnd“): der bisher seltenste, bei Gleichstand der neueste – so erscheinen alle
        gleich oft und an wechselnden Wochentagen."""
        pick = (topic.style_pick if topic else None) or self.style_pick
        if pick:
            return styles.get(pick)
        active = styles.active_keys(self.db, self.ch.key, self.s.style_mode)
        if topic:  # Quelle kann Stile einschränken; erlaubt sie keinen aktiven, gilt ihre eigene Auswahl
            active = self._allowed(topic, active) or self._allowed(topic, styles.creatable_keys())
        counts = self.db.style_counts(self.ch.key)
        return styles.get(min(reversed(active), key=lambda k: counts.get(styles.get(k).db_value, 0)))

    def step_render(self, report: RunReport) -> None:
        for topic in self.db.by_status(Status.SKRIPT, self.ch.key, limit=self.ch.max_videos_per_run):
            try:
                path = self._render_one(topic)
                self.db.transition(topic.id, Status.VIDEO, video_path=str(path),
                                   video_seconds=f"{probe_duration(path):.1f}")
                report.rendered += 1
                report.videos.append(path)
            except Exception as exc:
                self._fail(topic, "Render", exc, report)

    def _render_one(self, topic: Topic) -> Path:
        script = topic.script or {}
        out_dir = self.s.output_dir / self.ch.key / f"{topic.id:05d}"
        if out_dir.exists():
            shutil.rmtree(out_dir)  # nur eigene, generierte Zwischendateien dieses Themas
        out_dir.mkdir(parents=True)
        return styles.of_script(script).render(self, topic, script, out_dir)

    def _spend(self, topic_id: int, part: str, usd: float) -> None:
        self.db.add_cost(topic_id, part, usd)
        self._run_cost += usd

    def _fail(self, topic: Topic, stage: str, exc: Exception, report: RunReport) -> None:
        log.exception("%s für Thema %s fehlgeschlagen", stage, topic.id)
        msg = f"#{topic.id} {stage}: {type(exc).__name__}: {exc}"
        report.errors.append(msg[:300])
        self.db.transition(topic.id, Status.FEHLER, note=msg[:1000])

    # ------------------------------------------------------------------ run
    def run(self) -> RunReport:
        report = RunReport(eur_per_usd=self.s.eur_per_usd)
        self._run_cost = 0.0
        self.step_collect(report)
        self.step_script(report)
        self.step_render(report)
        report.cost_usd += self._run_cost
        report_result(*report.result())
        for example in report.discard_examples[:8]:  # Begründungen im Job-Log/Detail
            print(f"  verworfen: {example}", flush=True)
        for example in report.style_skipped[:8]:
            print(f"  passt nicht zu {report.skipped_style}: {example}", flush=True)
        log.info(report.summary(self.ch.key))
        if not self.dry_run:
            notify(self.s, report.summary(self.ch.key)
                   + (f"\n{len(report.style_skipped)} Themen passten nicht zu {report.skipped_style} (kein Ersatz-Video)."
                      if report.style_skipped else "")
                   + ("\nDie Videos kommen gleich zur Freigabe." if report.rendered else ""))
        return report
