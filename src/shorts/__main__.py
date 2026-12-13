"""CLI-Einstieg:  python -m shorts <befehl>  (im Container: docker compose run --rm job <befehl>)."""
from __future__ import annotations

import argparse
import fcntl
import logging
import shutil
import sys
import traceback
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

from . import styles
from .config import get_channel, load_settings
from .db import Database, Status
from .logging_setup import setup_logging
from .notify import notify

log = logging.getLogger("shorts")


def _db(settings, dry_run: bool) -> Database:
    # Dry-Run nutzt eine eigene Datenbank, damit echte Daten unberührt bleiben
    name = "dryrun.sqlite3" if dry_run else "pipeline.sqlite3"
    return Database(settings.data_dir / name)


@contextmanager
def job_lock(settings, name: str = "job") -> Iterator[bool]:
    """Exklusive Sperre über Container-Grenzen (data/ ist gemountet): verhindert, dass
    Timer- und Handläufe gleichzeitig dieselben Themen bearbeiten. Liefert False, wenn belegt."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.data_dir / f"{name}.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _locked(fn):
    """Decorator: echter Lauf nur mit Sperre; ein zweiter gleichzeitiger Lauf beendet sich sauber."""
    def wrapper(args, settings) -> int:
        if getattr(args, "dry_run", False):
            return fn(args, settings)
        with job_lock(settings) as acquired:
            if not acquired:
                log.warning("Ein anderer Pipeline-/Upload-Lauf ist aktiv – breche ab, ohne etwas zu tun.")
                return 0
            return fn(args, settings)
    return wrapper


@_locked
def cmd_pipeline(args, settings) -> int:
    from .pipeline import Pipeline

    if args.dry_run:
        settings = replace(settings, output_dir=settings.output_dir / "dryrun")
    channel = get_channel(args.channel)
    if args.dry_run:  # Test-DB und Test-Ausgabe bei jedem Lauf frisch (nur data/dryrun*, output/dryrun)
        shutil.rmtree(settings.output_dir, ignore_errors=True)
        for f in settings.data_dir.glob("dryrun.sqlite3*"):
            f.unlink()
    db = _db(settings, args.dry_run)
    if args.limit:  # z. B. Testlauf mit genau einem Video; bis zu 4 Claude-Aufrufe je Video
        channel = replace(channel, max_videos_per_run=args.limit,
                          max_new_topics_per_run=min(channel.max_new_topics_per_run, args.limit * 4))
    pipe = Pipeline(settings, channel, db, dry_run=args.dry_run)
    pipe.style_pick = None if args.style == "auto" else args.style
    pipe.only_ids = {int(x) for x in args.ids.split(",") if x.strip()} if args.ids else set()
    report = pipe.run()
    for v in report.videos:  # relativer Pfad statt Container-Pfad; "#ID" verlinkt das Webinterface
        rel = v.relative_to(settings.root) if v.is_relative_to(settings.root) else v
        print(f"Video #{int(v.parent.name)} fertig: {rel}")
    return 1 if report.errors and not report.rendered else 0


def cmd_collect(args, settings) -> int:
    from .sources import collect_topics

    new, errors = collect_topics(_db(settings, False), get_channel(args.channel))
    print(f"{new} neue Themen, {len(errors)} Quellenfehler")
    for e in errors:
        print("  -", e)
    return 0


def cmd_status(args, settings) -> int:
    db = _db(settings, args.dry_run)
    for status, n in sorted(db.counts(args.channel).items()):
        print(f"{status:22} {n}")
    return 0


def cmd_retry(args, settings) -> int:
    db = _db(settings, False)
    t = db.get(args.topic_id)
    if t.status != Status.FEHLER:
        print(f"Thema {t.id} ist im Status {t.status}, nicht 'fehler'.")
        return 1
    back = {"neu": Status.NEU, "skript": Status.SKRIPT, "video": Status.SKRIPT,
            "freigegeben": Status.FREIGEGEBEN}.get(t.prev_status or "neu", Status.NEU)
    if t.prev_status == Status.VIDEO and t.video_path and Path(t.video_path).exists():
        back = Status.VIDEO  # fertiges Video wiederverwenden, statt TTS/Render erneut zu bezahlen
    db.transition(t.id, back, note=None)
    print(f"Thema {t.id} → {back}")
    return 0


def cmd_regenerate(args, settings) -> int:
    """Thema (wartend/abgelehnt/fehler) mit neuem Skript + Video neu einreihen."""
    from .actions import regenerate

    try:
        regenerate(settings, _db(settings, False), args.topic_id, style_pick=args.style)
    except ValueError as exc:
        print(exc)
        return 1
    print(f"Thema {args.topic_id} → neu (wird beim nächsten Pipeline-Lauf bevorzugt neu erzeugt)")
    return 0


def cmd_refresh_dates(args, settings) -> int:
    """Trägt fehlende Quelldaten (z. B. Verbraucherzentrale) für offene Themen von der Artikelseite nach."""
    from .sources import fetch_article

    db = _db(settings, False)
    open_states = [Status.NEU, Status.SKRIPT, Status.VIDEO, Status.WARTET, Status.FREIGEGEBEN]
    todo = [t for st in open_states for t in db.by_status(st, args.channel) if not t.published_at]
    for t in todo:
        try:
            date_str = fetch_article(t.url).date
        except Exception as exc:
            print(f"#{t.id}: {type(exc).__name__}")
            continue
        db.update_fields(t.id, published_at=date_str)
        print(f"#{t.id} {t.status}: {date_str or 'kein Datum gefunden'}  {t.title[:60]}")
    return 0


def cmd_auth_check(args, settings) -> int:
    """Prüft die YouTube-Token-Datei (Refresh, ohne Quota-Verbrauch)."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    from .upload import SCOPES

    path = get_channel(args.channel).youtube_token
    if not path.exists():
        print(f"{path} fehlt – auth_youtube.py auf dem Laptop ausführen und per scp kopieren.")
        return 1
    # Scopes aus der Datei übernehmen – sonst würde das Zurückschreiben das Analytics-Recht aus der Datei streichen
    creds = Credentials.from_authorized_user_file(str(path))
    if SCOPES[0] not in (creds.scopes or []):
        print("Token ohne Upload-Recht – auth_youtube.py erneut ausführen.")
        return 1
    if not creds.refresh_token:
        print("Token ohne refresh_token – auth_youtube.py erneut ausführen.")
        return 1
    creds.refresh(Request())  # erzwungener Refresh: prüft Client + Refresh-Token gegen Google
    path.write_text(creds.to_json(), encoding="utf-8")
    path.chmod(0o600)
    print(f"Token für Kanal {args.channel} gültig (Refresh ok, Scopes: {', '.join(creds.scopes or [])}).")
    from .ytsync import MANAGE_SCOPES
    if not any(sc in (creds.scopes or []) for sc in MANAGE_SCOPES):
        print("Hinweis: Scope 'youtube' fehlt – Abgleich nur von außen, Termine lassen sich nicht ändern. "
              "auth_youtube.py neu ausführen.")
    return 0


def cmd_check_public(args, settings) -> int:
    """Täglich: YouTube-Abgleich (API, sonst von außen) + Vorrats-Prüfung + Analytics."""
    from .deadline import planned_stock, stock_summary, stock_warning, utc_now
    from .publiccheck import run_check

    from .reserve import reserve_candidates, reserve_warning, run_autopilot
    from .result import ERROR, OK, report

    db = _db(settings, False)
    rc = cmd_sync(args, settings, db=db)
    if args.id:  # zusätzliche IDs (nicht in der DB) wie bisher von außen prüfen
        run_check(db, args.channel, args.id)
    if not args.no_autopilot:  # Lücke heute → Reserve-Video einplanen (Auftrag 06.12.2026)
        try:
            ap = run_autopilot(settings, db, get_channel(args.channel), utc_now())
            log.info(ap.message)
            if ap.acted or not ap.ok:
                report(OK if ap.ok else ERROR, ap.message.lstrip("🛟 "))
        except Exception as exc:
            log.exception("Reserve-Autopilot abgebrochen")
            notify(settings, f"🛟 [{args.channel}] Reserve-Autopilot abgebrochen: {type(exc).__name__}: {exc}")
    stock = planned_stock(db.planned_publish_times(args.channel), utc_now())
    if warning := stock_warning(stock):
        log.warning(warning)
        notify(settings, f"[{args.channel}] {warning}")
    else:
        log.info(stock_summary(stock))
    reserve = reserve_candidates(db, args.channel, utc_now())
    if warning := reserve_warning(reserve):
        log.warning(warning)
        notify(settings, f"[{args.channel}] {warning}")
    else:
        log.info("Reserve: %d Videos (%s)", len(reserve), ", ".join(f"#{t.id}" for t in reserve))
    _fetch_analytics(settings, db, args.channel)  # täglich mit der Sichtbarkeitsprüfung; Fehler stoppen nichts
    _comments_daily(settings, db, get_channel(args.channel))
    return rc


def _comments_daily(settings, db, channel) -> None:
    """Frage-Kommentare nachholen + Antwort-Entwürfe (Auftrag 13.12.2026). Fehler stoppen nichts."""
    from .comments import MissingCommentScope, post_extra_comments, post_question_comments, run_replies
    from .slottest import maybe_send_verdict
    try:
        maybe_send_verdict(db, settings, channel.key)
    except Exception:
        log.exception("Slot-Test-Fazit fehlgeschlagen")
    try:
        for line in post_question_comments(db, settings, channel) + post_extra_comments(db, settings, channel):
            log.info("Kommentare: %s", line)
        log.info("Antworten: %s", run_replies(db, settings, channel))
    except MissingCommentScope as exc:
        log.info("Kommentare übersprungen: %s", exc)
    except Exception:
        log.exception("Kommentare/Antworten fehlgeschlagen")


def cmd_score(args, settings) -> int:
    """Themen-Score setzen (Recherche in der Sitzung) oder anzeigen: score set ID 5555534 [--penalty 15] [--reason …]."""
    from . import scoring
    from .result import OK, report

    db = _db(settings, False)
    if args.action == "set":
        values = scoring.parse_values(args.values)
        score = scoring.save(db, args.topic_id, values, args.penalty, args.reason, args.excluded)
        report(OK, f"#{args.topic_id}: Score {score} ({args.values}, Abzug {args.penalty})")
        return 0
    rows = [t for t in db.by_status(Status.NEU, args.channel) + db.by_status(Status.WARTET, args.channel)
            + db.by_status(Status.FREIGEGEBEN, args.channel) + db.by_status(Status.HOCHGELADEN, args.channel) if t.score]
    for t in sorted(rows, key=lambda t: -int(t.score)):
        print(f"{t.score:>3}  {scoring.short_values(t):<13}  #{t.id:<5} {t.status:<20} {(t.script or {}).get('title', t.title)[:70]}")
    report(OK, f"{len(rows)} Themen mit Score")
    return 0


def cmd_comments(args, settings) -> int:
    """Kommentare: post (fällige Fragen posten), replies (Antwort-Entwürfe als Sammelnachricht), set ID 'Frage',
    extra --video ID 'Frage' [--crossref 1,2 --crossref-text '…'] (Video ohne DB-Thema, z. B. Langvideo)."""
    from .comments import add_extra, post_extra_comments, post_question_comments, run_replies
    from .result import OK, report

    db, channel = _db(settings, False), get_channel(args.channel)
    if args.action == "extra":
        if not args.video or not args.value:
            raise ValueError("comments extra --video YOUTUBE_ID 'Frage-Text'")
        refs = [int(x) for x in args.crossref.split(",") if x.strip()]
        add_extra(db, channel.key, args.video, args.value, refs, args.crossref_text)
        report(OK, f"{args.video}: Frage vorgemerkt (wird gepostet, sobald öffentlich), Verweise in {len(refs)} Shorts")
        return 0
    if args.action == "post":
        lines = post_question_comments(db, settings, channel) + post_extra_comments(db, settings, channel)
        report(OK, "; ".join(lines) or "Keine fälligen Frage-Kommentare")
    elif args.action == "replies":
        report(OK, run_replies(db, settings, channel))
    elif args.action == "set":
        if not args.topic_id or not args.value:
            raise ValueError("comments set --topic-id ID 'Frage-Text'")
        db.update_fields(args.topic_id, pin_comment=args.value.strip(), pin_comment_id=None, pin_posted_at=None)
        report(OK, f"#{args.topic_id}: Frage-Kommentar gesetzt (wird gepostet, sobald öffentlich)")
    return 0


def cmd_reschedule(args, settings) -> int:
    """Termin eines privaten Videos ändern (Berliner Zeit), danach per videos.list prüfen."""
    from datetime import datetime, timezone

    from .result import OK, report
    from .upload import parse_publish_at
    from .web.views import fmt_dt
    from .ytsync import manage_client, reschedule, sync_channel, verify_publish_at

    db, channel = _db(settings, False), get_channel(args.channel)
    yt = manage_client(channel)
    sync_channel(db, channel, client=yt)  # erst den Stand von YouTube übernehmen
    old = db.get(args.topic_id).publish_at
    new = reschedule(db, yt, args.topic_id, parse_publish_at(args.when, datetime.now(timezone.utc)),
                     allow_countdown_mismatch=args.force)
    t = db.get(args.topic_id)
    seen = verify_publish_at(yt, t.youtube_id, new)  # Gegenprobe per videos.list (mit Wartezeit)
    if seen != new:
        raise RuntimeError(f"Gegenprobe: YouTube meldet nach 70 s noch {seen} statt {new}")
    report(OK, f"#{t.id} umgeplant: {fmt_dt(old)} → {fmt_dt(new)} (per videos.list bestätigt)")
    return 0


def cmd_countdown(args, settings) -> int:
    """Countdown-Serie: recherchierte Folge anlegen (add), Übersicht (list), Termin verschieben (move)."""
    import json as _json
    from datetime import date, datetime, timezone

    from .countdown import (SERIES_FIRST, SERIES_LAST, apply_countdown, days_left, series_days, slot_for)
    from .result import OK, WARN, report
    from .sources import fetch_article

    db, channel = _db(settings, False), get_channel(args.channel)
    episodes = [t for t in db.recent_topics(list(Status), 2000, channel.key)
                if t.style_pick == "v4.1" and t.status not in (Status.VERWORFEN, Status.ABGELEHNT)]
    if args.action == "list":
        by_day = {}
        for t in episodes:
            if t.publish_at:
                by_day.setdefault(datetime.fromisoformat(t.publish_at.replace("Z", "+00:00")).date(), []).append(t)
        d = SERIES_FIRST
        from datetime import timedelta
        while d <= SERIES_LAST:
            ts = by_day.get(d, [])
            n = (date(2027, 1, 1) - d).days
            line = " | ".join(f"#{t.id} {t.status} {(t.script or {}).get('title_core', t.title)[:60]}" for t in ts)
            print(f"{d:%a %d.%m.}  Noch {n:>2}  {line or '– frei –'}")
            d += timedelta(days=1)
        gaps = series_days(set(by_day))
        report(OK, f"{len(episodes)} Folgen angelegt, {len(gaps)} Serientage ohne Folge")
        return 0
    day = date.fromisoformat(args.date)
    if not SERIES_FIRST <= day <= SERIES_LAST:
        raise ValueError(f"{day} liegt nicht im Serienzeitraum {SERIES_FIRST}–{SERIES_LAST}")
    slot = slot_for(day)
    clash = [t for t in episodes if t.publish_at == slot and (args.action == "add" or t.id != args.topic_id)]
    if clash:
        raise ValueError(f"Am {day} ist schon Folge #{clash[0].id} geplant")
    if args.action == "add":
        if not args.urls:
            raise ValueError("Mindestens eine amtliche Quelle (URL) angeben")
        parts = []
        for i, url in enumerate(args.urls, 1):
            art = fetch_article(url)
            minimum = 300 if i == 1 else 80  # Nebenquellen dürfen kurz sein (z. B. Verordnungstext)
            if len(art.text) < minimum:
                raise ValueError(f"Quelle {url}: kaum Text extrahiert ({len(art.text)} Zeichen) – andere URL nehmen")
            parts.append(f"[Quelle {i}: {url}]\n{art.text}")
            print(f"Quelle {i}: {len(art.text)} Zeichen  {url}")
        tid = db.add_topic(channel.key, args.urls[0], args.source or "Countdown-Recherche", args.title,
                           summary=args.title, published_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if tid is None:
            raise ValueError(f"URL schon als Thema vorhanden: {args.urls[0]}")
        db.update_fields(tid, source_text="\n\n".join(parts), style_pick="v4.1", publish_at=slot,
                         sources_json=_json.dumps(args.urls[1:]), triage="ok: Countdown-Recherche", triage_score="5")
        report(OK, f"Folge #{tid} angelegt: Noch {days_left(slot)} Tage ({day:%d.%m.}, 14:00) – erzeugen mit "
                   f"pipeline --ids {tid}")
        return 0
    # move
    t = db.get(args.topic_id)
    if t.style_pick != "v4.1":
        raise ValueError(f"#{t.id} ist keine Countdown-Folge")
    if t.status == Status.HOCHGELADEN:
        report(WARN, f"#{t.id} ist schon hochgeladen und zeigt „Noch {(t.script or {}).get('countdown')} Tage“ – "
                     f"neuer Termin ergäbe {days_left(slot)}. Nicht automatisch neu hochgeladen: neu erzeugen oder "
                     "bewusst mit `reschedule --force` verschieben.")
        return 1
    script = apply_countdown(t.script, slot) if t.script else None
    db.update_fields(t.id, publish_at=slot, **({"script_json": _json.dumps(script, ensure_ascii=False, indent=2)}
                                               if script else {}))
    report(OK, f"#{t.id} → {day:%d.%m.} 14:00, Noch {days_left(slot)} Tage (Video wird beim Upload neu gerendert)")
    return 0


def cmd_reserve(args, settings) -> int:
    """Reserve: zeitloses Thema mit amtlicher Quelle anlegen (add, Stil v4, ohne Termin) oder auflisten (list)."""
    from datetime import datetime, timezone

    from json import dumps as _json_dumps

    from .reserve import RESERVE_MIN, reserve_candidates
    from .result import OK, WARN, report
    from .sources import fetch_article

    db, channel = _db(settings, False), get_channel(args.channel)
    if args.action == "list":
        cands = reserve_candidates(db, channel.key, datetime.now(timezone.utc))
        for t in cands:
            where = "privat ohne Termin" if t.status == Status.HOCHGELADEN else "freigegeben, nicht hochgeladen"
            flag = "Reserve" if t.reserve == "1" else "alt"
            print(f"#{t.id:<5} {flag:<7} {where:<31} {(t.script or {}).get('title', t.title)[:70]}")
        queued = [t for t in db.recent_topics([Status.NEU, Status.SKRIPT, Status.VIDEO, Status.WARTET], 500, channel.key)
                  if t.reserve == "1"]
        for t in queued:
            print(f"#{t.id:<5} Reserve in Arbeit ({t.status}) {(t.script or {}).get('title', t.title)[:70]}")
        report(OK if len(cands) >= RESERVE_MIN else WARN,
               f"{len(cands)} einsatzbereite Reserve-Videos (Minimum {RESERVE_MIN}), {len(queued)} in Arbeit")
        return 0
    if not args.urls:
        raise ValueError("Mindestens eine amtliche Quelle (URL) angeben")
    parts = []
    for i, url in enumerate(args.urls, 1):
        art = fetch_article(url)
        if len(art.text) < (300 if i == 1 else 80):
            raise ValueError(f"Quelle {url}: kaum Text extrahiert ({len(art.text)} Zeichen) – andere URL nehmen")
        parts.append(f"[Quelle {i}: {url}]\n{art.text}")
        print(f"Quelle {i}: {len(art.text)} Zeichen  {url}")
    tid = db.add_topic(channel.key, args.urls[0], args.source or "Reserve-Recherche", args.title, summary=args.title,
                       published_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if tid is None:
        raise ValueError(f"URL schon als Thema vorhanden: {args.urls[0]}")
    if args.at:  # Serien-Video mit festem Termin (z. B. „Rentenreform im Detail“, Mo–Fr 11:00) statt Reserve
        from .upload import parse_publish_at
        slot = parse_publish_at(args.at, datetime.now(timezone.utc))
        db.update_fields(tid, source_text="\n\n".join(parts), style_pick="v4", publish_at=slot,
                         sources_json=_json_dumps(args.urls[1:]), triage="ok: Serien-Recherche", triage_score="5")
        report(OK, f"Thema #{tid} angelegt (v4, Termin {args.at}) – Skript per import-script, dann render --ids {tid}")
        return 0
    db.update_fields(tid, source_text="\n\n".join(parts), style_pick="v4", reserve="1",
                     sources_json=_json_dumps(args.urls[1:]), triage="ok: Reserve-Recherche", triage_score="5")
    report(OK, f"Reserve-Thema #{tid} angelegt (v4, ohne Termin) – Skript per import-script, dann render --ids {tid}")
    return 0


def cmd_import_script(args, settings) -> int:
    """Skript, das außerhalb der Pipeline geschrieben wurde (z. B. in einer Claude-Code-Sitzung über das Abo),
    mit denselben Prüfungen übernehmen: Regeln/Hook/Layout (Fehler → nicht übernommen), Belege und Zahlen gegen den
    Quelltext, Status, Dubletten (Hinweise → Freigabe-Karte). Danach `render --ids`."""
    import json as _json
    from pathlib import Path

    from .countdown import loads_sources, script_json_v41, validate_v41
    from .infotafel import script_json_v4, validate_v4
    from .merkliste import MerklisteScript, status_warnings, unverified_items
    from .result import ERROR, OK, report
    from .triage import covered_listing, similar_scripts

    db = _db(settings, False)
    topic = db.get(args.topic_id)
    if topic.status != Status.NEU:
        raise ValueError(f"#{topic.id} hat Status {topic.status} – nur offene Themen (neu)")
    style_key = topic.style_pick or "v4"
    if style_key not in ("v4", "v4.1"):
        raise ValueError(f"Import nur für v4/v4.1, nicht {style_key}")
    raw = _json.loads(Path(args.file).read_text(encoding="utf-8"))
    merk = MerklisteScript.model_validate(raw)
    if merk.discard or not merk.list_possible:
        raise ValueError("Skript ist als verworfen/nicht listenfähig markiert – nichts zu übernehmen")
    problems = validate_v41(merk) if style_key == "v4.1" else validate_v4(merk)
    if problems:
        for p in problems:
            print("  -", p)
        report(ERROR, f"#{topic.id}: {len(problems)} Regelverstöße – nicht übernommen")
        return 1
    data = (script_json_v41(merk, topic.publish_at, loads_sources(topic.sources_json)) if style_key == "v4.1"
            else script_json_v4(merk))
    if raw.get("variant") in ("zeile",):  # „Finde deine Zeile“ – getrennt auswertbar (analytics.countdown_summary)
        data["variant"] = raw["variant"]
    if topic.sources_json and style_key == "v4":  # Reserve/v4: weitere Quellen in die Beschreibung
        data["sources"] = loads_sources(topic.sources_json)
    # Auftrag 13.12.2026: letzte Tafel A/B (Frage/Teilen), angehefteter Kommentar, Serien-Badge
    from .merkliste import cta_kind
    data["cta_ab"] = True
    data["cta_kind"] = cta_kind(merk.cta)
    for key in ("pin_comment", "badge", "series"):
        if raw.get(key):
            data[key] = raw[key]
    if not data.get("pin_comment"):
        raise ValueError("pin_comment fehlt (Frage für den angehefteten Kommentar, Auftrag 13.12.2026)")
    items = data["items"]
    warnings = unverified_items(items, topic.source_text or "") + status_warnings(items, data.get("headline", ""))
    covered = [(t.id, t.script or {"title": t.title}) for t in db.covered_topics(topic.channel) if t.id != topic.id]
    if similar := similar_scripts(data, covered):
        titles = dict(covered)
        warnings.append("Ähnliches Thema schon vorhanden: " + " | ".join(f"#{i} {titles[i].get('title', '')}"
                                                                         for i in similar))
    warnings.append("Skript in Claude-Code-Sitzung geschrieben (Abo), Prüfungen wie Pipeline")
    from . import styles
    style = styles.get(style_key)
    db.transition(topic.id, Status.SKRIPT, script_json=_json.dumps(data, ensure_ascii=False, indent=2),
                  note="\n⚠️ ".join(warnings), style=style.db_value, cta_kind=data["cta_kind"],
                  pin_comment=data["pin_comment"])
    for w in warnings:
        print("  Hinweis:", w)
    report(OK, f"#{topic.id} übernommen ({style.label}): {data['title']}")
    return 0


@_locked
def cmd_render(args, settings) -> int:
    """Nur rendern (TTS + Video) für Themen im Status skript – kein Anthropic-Aufruf."""
    from .pipeline import Pipeline
    from .render import probe_duration
    from .result import ERROR, OK, WARN, report

    db, channel = _db(settings, False), get_channel(args.channel)
    pipe = Pipeline(settings, channel, db)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    done, failed = [], []
    for tid in ids:
        topic = db.get(tid)
        if topic.status != Status.SKRIPT:
            failed.append(f"#{tid}: Status {topic.status}, nicht skript")
            continue
        try:
            path = pipe._render_one(topic)
            db.transition(tid, Status.VIDEO, video_path=str(path), video_seconds=f"{probe_duration(path):.1f}")
            done.append(tid)
            print(f"Video #{tid} fertig: {path}")
        except Exception as exc:
            log.exception("Render #%s fehlgeschlagen", tid)
            db.transition(tid, Status.FEHLER, note=f"#{tid} Render: {type(exc).__name__}: {exc}"[:1000])
            failed.append(f"#{tid}: {type(exc).__name__}: {str(exc)[:160]}")
    for f in failed:
        print("  -", f)
    status = OK if done and not failed else (WARN if done else ERROR)
    report(status, f"{len(done)} von {len(ids)} Videos gerendert" + (f", {len(failed)} Fehler" if failed else ""))
    if done:
        notify(settings, f"🎬 [{channel.key}] {len(done)} Videos gerendert ({', '.join(f'#{i}' for i in done)}) – "
                         "kommen gleich zur Freigabe.")
    return 0 if done or not ids else 1


def cmd_swap(args, settings) -> int:
    """Termine zweier geplanter Videos tauschen (Webinterface ↑/↓); hochgeladene per API, danach Gegenprobe."""
    from datetime import datetime, timezone

    from .planning import check_swap
    from .result import OK, report
    from .web.schedule import load_schedule
    from .web.views import fmt_dt
    from .ytsync import manage_client, swap, sync_channel, verify_publish_at

    db = _db(settings, False)
    a, b = db.get(args.a), db.get(args.b)
    channel = get_channel(a.channel)
    now = datetime.now(timezone.utc)
    yt = manage_client(channel) if (a.youtube_id or b.youtube_id) else None
    if yt:
        sync_channel(db, channel, client=yt)  # Stand von YouTube zuerst
        a, b = db.get(args.a), db.get(args.b)
    check = check_swap(db, a, b, load_schedule(db, channel)["plan"], now)
    if not check.ok:
        raise ValueError("; ".join(check.errors))
    new_a, new_b = swap(db, yt, a.id, b.id, now)
    for t, new in ((a, new_a), (b, new_b)):
        if yt and t.youtube_id and t.status == Status.HOCHGELADEN and verify_publish_at(yt, t.youtube_id, new) != new:
            raise RuntimeError(f"Gegenprobe #{t.id}: YouTube meldet nicht {new}")
    for w in check.warnings:
        print("Hinweis:", w)
    report(OK, f"Getauscht: #{a.id} → {fmt_dt(new_a)}, #{b.id} → {fmt_dt(new_b)}")
    return 0


def cmd_discard(args, settings) -> int:
    """Thema/Video verwerfen (Status verworfen, Termin frei, Thema gesperrt). Privat auf YouTube nur mit
    --confirm-id <YouTube-ID> (Bestätigung aus dem Webinterface), öffentlich nie."""
    from .planning import discard, discard_plan
    from .result import OK, report
    from .ytsync import manage_client

    db = _db(settings, False)
    t = db.get(args.topic_id)
    plan = discard_plan(t)
    yt = manage_client(get_channel(t.channel)) if plan.youtube_delete else None
    t = discard(db, t.id, args.reason, youtube=yt, confirmed_id=args.confirm_id)
    from .actions import retire_review_message
    retire_review_message(settings, t.telegram_message_id, f"#{t.id} verworfen (über Webinterface).")
    report(OK, f"#{t.id} verworfen" + (" und auf YouTube gelöscht" if plan.youtube_delete else ""))
    return 0


@_locked
def cmd_topics(args, settings) -> int:
    """Themenliste: offene Themen mit der aktuellen Vorauswahl (Zielgruppe 55+, Dubletten 60 Tage) neu bewerten –
    nur Haiku (Titel + Anriss), nichts wird erzeugt. Danach im Web unter Videos → Themen auswählen."""
    from .pipeline import Pipeline, RunReport
    from .result import OK, report
    from .web.views import topic_rows

    db, channel = _db(settings, False), get_channel(args.channel)
    pipe = Pipeline(settings, channel, db)
    run = RunReport(eur_per_usd=settings.eur_per_usd)
    if args.collect:
        pipe.step_collect(run)
    pipe.screen(run, rescreen=True)
    rows = topic_rows(db, channel.key)
    for r in rows[:args.show]:
        print(f"{r.score if r.score is not None else '-':>2}  #{r.topic.id:<5} {r.topic.title[:70]}  – {r.reason}")
    from collections import Counter
    why = ", ".join(f"{n}× {k}" for k, n in Counter(run.discard_reasons).items())
    eur = f"{run.cost_usd * settings.eur_per_usd:.3f}".replace(".", ",")
    report(OK, f"{len(rows)} offene Themen bewertet" + (f", {run.discarded} verworfen ({why})" if run.discarded else "")
           + f" · ca. {eur} €")
    return 0


def cmd_sync(args, settings, db=None) -> int:
    """YouTube → DB: Sichtbarkeit, Termin (publishAt), Veröffentlichungszeit. YouTube gewinnt."""
    from .result import OK, WARN, report
    from .ytsync import sync_channel

    db = db or _db(settings, False)
    res = sync_channel(db, get_channel(args.channel))
    for line in res.lines:
        print(line)
    for c in res.changes:
        print("Geändert:", c)
    if res.error:
        print(f"Hinweis: YouTube-API nicht nutzbar ({res.error}) – von außen geprüft; Termine privater Videos unverändert.")
    text = res.summary()
    if res.findings:
        report(WARN, f"{text} – " + "; ".join(res.findings))
    elif res.error:
        report(WARN, f"{text} – API: {res.error}")
    else:
        report(OK, f"{text} – alles wie erwartet.")
    return 0


def _fetch_analytics(settings, db, channel_key: str) -> dict | None:
    from .analytics import MissingScope, analytics_client, fetch_stats

    try:
        client = analytics_client(get_channel(channel_key))
        counts = fetch_stats(db, channel_key, lambda **p: client.reports().query(**p).execute())
        log.info("Analytics: %d Videos, %d Zeilen, %d× 72-h-Wert neu", counts["videos"], counts["rows"], counts["h72"])
        return counts
    except MissingScope as exc:
        log.warning("Analytics übersprungen: %s", exc)
    except Exception as exc:
        log.warning("Analytics fehlgeschlagen: %s", type(exc).__name__)
    return None


def cmd_analytics(args, settings) -> int:
    from .result import ERROR, OK, report

    counts = _fetch_analytics(settings, _db(settings, False), args.channel)
    if counts is None:
        report(ERROR, "Analytics nicht abrufbar – Details im Log (Token mit Analytics-Recht nötig?)")
        return 1
    report(OK, f"Analytics: {counts['videos']} Videos aktualisiert, {counts['h72']}× Aufrufe nach 72 h neu")
    return 0


def cmd_research(args, settings) -> int:
    from datetime import date

    from .research import (MIN_REVIEWS_FOR_ANALYSIS, OUR_FORMAT, ResearchAnalyst, ResearchResult, ResearchStore,
                           TopicClassifier, YouTubeAPI, classify_outliers, load_research_config, pattern_stats,
                           render_report, run_research, telegram_summary, write_csv)
    from .result import ERROR, OK, WARN, report

    cfg = load_research_config()
    store = ResearchStore(_db(settings, False))
    out_dir = settings.root / "docs" / "research"
    today = date.today().isoformat()

    if args.analyze_reviews:  # manuelle Sichtung → Muster (Knopf im Webinterface)
        reviews = store.reviewed()
        if len(reviews) < MIN_REVIEWS_FOR_ANALYSIS:
            report(WARN, f"Erst {len(reviews)} von {MIN_REVIEWS_FOR_ANALYSIS} Videos gesichtet.")
            return 0
        analyst = ResearchAnalyst(settings, cfg)
        text = analyst.compare_reviews(reviews, OUR_FORMAT)
        cost = sum(x or 0 for x in analyst.spent)
        path = out_dir / f"review-patterns-{today}.md"
        out_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Muster aus der manuellen Sichtung {today}\n\n{len(reviews)} gesichtete Ausreißer.\n\n"
                        f"{text}\n", encoding="utf-8")
        _db(settings, False).set_setting("research_review_analysis",
                                         {"date": today, "n": len(reviews), "text": text, "path": str(path)})
        print(text)
        report(OK, f"Muster aus {len(reviews)} gesichteten Videos ausgewertet ({cost * settings.eur_per_usd:.2f} €)"
               .replace(".", ",", 1))
        return 0

    if args.reanalyze:  # vorhandene Daten neu filtern und auswerten, ohne search-Kontingent
        removed = store.drop_small_median(cfg.min_channel_median)
        result = ResearchResult([], 0, 0, 0, 0, note=f"Neuauswertung der gespeicherten Ausreißer ohne neue Suche; "
                                f"{removed} entfernt (Kanal-Median < {cfg.min_channel_median:.0f}).")
        pool = store.outliers()
        run_id = None
    else:
        if not settings.yt_api_key:
            report(ERROR, "YT_API_KEY fehlt in .env (API-Schlüssel für die YouTube Data API v3).")
            return 1
        terms = args.term or cfg.search_terms[: args.terms or None]
        run_id = store.start_run(len(terms))
        result = run_research(YouTubeAPI(settings.yt_api_key), store, cfg, terms)
        found = {c.video_id for c in result.outliers}
        pool = [v for v in store.outliers() if v["video_id"] in found]

    cost = 0.0
    if settings.anthropic_api_key and pool:  # Themen-Vorauswahl: Politik/Satire/Unterhaltung aussortieren
        classifier = TopicClassifier(settings)
        try:
            kept, dropped = classify_outliers(store, classifier)
            log.info("Themen-Vorauswahl: %d behalten, %d aussortiert", kept, dropped)
        except Exception as exc:
            log.warning("Themen-Vorauswahl fehlgeschlagen (%s) – alle Ausreißer werden ausgewertet", type(exc).__name__)
        cost += sum(x or 0 for x in classifier.spent)
        relevance = {v["video_id"]: v for v in store.outliers()}
        pool = [relevance.get(v["video_id"], v) for v in pool]
    excluded = [v for v in pool if v.get("relevant") == "nein"]
    top = [v for v in pool if v.get("relevant") != "nein"][: cfg.top_n]
    stats = pattern_stats(top)
    analysis = None
    if top and not args.no_analysis and settings.anthropic_api_key:
        analyst = ResearchAnalyst(settings, cfg)
        try:
            ch = get_channel(args.channel)
            analysis = analyst.analyse(top, stats, ch.name, [src.name for src in ch.sources])
        except Exception as exc:  # Auswertung ist Zugabe – Daten und Bericht gibt es trotzdem
            log.warning("Claude-Auswertung fehlgeschlagen: %s", type(exc).__name__)
        cost += sum(x or 0 for x in analyst.spent)
    path = out_dir / f"outliers-{today}.md"
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(result, top, stats, analysis, cost, settings.eur_per_usd, today, excluded,
                                  cfg.min_channel_median), encoding="utf-8")
    write_csv(top, path.with_suffix(".csv"))
    if run_id:
        store.finish_run(run_id, search_calls=result.search_calls, units=result.units, candidates=result.candidates,
                         outliers=len(result.outliers), quota_stop=result.quota_stop, report_path=str(path))
    notify(settings, telegram_summary(result, top, path, len(excluded)))
    print(path.read_text(encoding="utf-8"))
    summary = (f"{len(top)} passende Ausreißer ({len(excluded)} Politik/Satire aussortiert), "
               f"{result.search_calls} search-Aufrufe")
    if result.quota_stop:
        report(WARN, f"{summary} – abgebrochen: YouTube meldet {result.quota_stop}")
    else:
        report(OK if top else WARN, summary)
    return 0


def cmd_preview(args, settings) -> int:
    """Beide Fassungen (v2 und v3) eines Artikels nur als Vorschau: eigene In-Memory-DB, eigener Ausgabeordner,
    nichts wird hochgeladen oder in die echte Datenbank geschrieben. Ergebnis per Telegram."""
    import re as _re

    import httpx

    from .pipeline import Pipeline, RunReport
    from .result import ERROR, OK, report
    from .sources import fetch_article

    ch = get_channel(args.channel)
    article = fetch_article(args.url)
    if not article.text:
        report(ERROR, "Kein Artikeltext gefunden.")
        return 1
    slug = _re.sub(r"[^a-z0-9]+", "-", args.url.lower().rstrip("/").split("/")[-1])[:40]
    out_root = settings.output_dir / "preview" / slug
    results = {}
    for style in (args.only,) if args.only else styles.creatable_keys():
        st = replace(settings, style_mode=style, output_dir=out_root / style)
        mem = Database(":memory:")
        tid = mem.add_topic(ch.key, args.url, args.source or "Vorschau", args.title or args.url,
                            published_at=article.date)
        mem.update_fields(tid, source_text=article.text, triage="ok: Vorschau")
        pipe = Pipeline(st, replace(ch, max_videos_per_run=1, max_new_topics_per_run=1), mem)
        pipe.skip_age_check = True  # Vorschau: auch ältere Übersichtsseiten erlaubt
        report_ = RunReport()
        try:
            pipe._script_one(mem.get(tid), report_)
        except Exception as exc:
            results[style] = (None, f"{style}: Skript fehlgeschlagen ({type(exc).__name__}: {exc})"[:900])
            continue
        t = mem.get(tid)
        if t.status != Status.SKRIPT:
            results[style] = (None, f"{style}: kein Skript ({t.note})")
            continue
        try:
            path = pipe._render_one(t)
        except Exception as exc:
            results[style] = (None, f"{style}: Render fehlgeschlagen ({type(exc).__name__}: {exc})")
            continue
        s = mem.get(tid).script or {}
        results[style] = (path, f"{style} · {s.get('style')} · {s.get('title')}\n{s.get('narration')}"
                          + (f"\n⚠️ {mem.get(tid).note}" if mem.get(tid).note else ""))
        print(f"{style}: {path}")
    if settings.telegram_bot_token and settings.telegram_chat_id:
        api = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
        for style, (path, text) in results.items():
            if path is None:
                httpx.post(f"{api}/sendMessage", data={"chat_id": settings.telegram_chat_id,
                                                       "text": f"VORSCHAU {text}"}, timeout=30)
                continue
            with open(path, "rb") as fh:
                httpx.post(f"{api}/sendVideo", data={"chat_id": settings.telegram_chat_id,
                                                     "caption": f"VORSCHAU (wird nicht hochgeladen)\n{text}"[:1000],
                                                     "supports_streaming": "true"},
                           files={"video": (f"vorschau_{style}.mp4", fh, "video/mp4")}, timeout=180)
            board = path.parent / "board.png"
            if board.exists():
                with open(board, "rb") as fh:
                    httpx.post(f"{api}/sendPhoto", data={"chat_id": settings.telegram_chat_id,
                                                         "caption": "Tafel v3 in voller Auflösung"},
                               files={"photo": ("tafel.png", fh, "image/png")}, timeout=60)
    ok = [s for s, (p, _) in results.items() if p]
    report(OK if len(ok) == len(results) else ERROR, f"Vorschau: {', '.join(ok) or 'keine'} erstellt ({out_root})")
    return 0 if ok else 1


def cmd_web(args, settings) -> int:
    from .web.app import run_web

    run_web(settings, port=args.port)
    return 0


def cmd_web_reset_password(args, settings) -> int:
    db = _db(settings, False)
    db.delete_setting("password_hash")
    db.delete_setting("session_secret")
    print("Passwort zurückgesetzt – beim nächsten Aufruf des Webinterface neues Passwort festlegen.")
    return 0


def cmd_bot(args, settings) -> int:
    from .review_bot import run_bot

    run_bot(settings)
    return 0


@_locked
def cmd_upload(args, settings) -> int:
    db, channel = _db(settings, False), get_channel(args.channel)
    from .web.schedule import load_schedule
    channel = replace(channel, publish_slots=load_schedule(db, channel)["publish_slots"])  # Termine aus dem Web
    if args.mode:  # Kommandozeile schlägt .env (z. B. für einen gezielten API-Test)
        settings = replace(settings, upload_mode=args.mode)
    log.info("Upload-Modus: %s", settings.upload_mode)
    if settings.upload_mode == "api":
        from datetime import datetime, timezone

        from .upload import parse_publish_at, run_uploads
        if args.sofort and args.publish_at:
            raise ValueError("--sofort und --publish-at schließen sich aus")
        at = parse_publish_at(args.publish_at, datetime.now(timezone.utc)) if args.publish_at else None
        from .ytsync import safe_sync
        return run_uploads(settings, db, channel, dry_run=args.dry_run, publish_at=at, immediate=args.sofort,
                           only=args.only, scheduled=args.scheduled, sync=safe_sync)
    if args.publish_at or args.sofort:
        raise ValueError("--publish-at/--sofort gibt es nur im API-Modus (--mode api)")
    if settings.upload_mode == "manual":
        from .manual import run_manual
        return run_manual(settings, db, channel, dry_run=args.dry_run)
    raise ValueError(f"UPLOAD_MODE '{settings.upload_mode}' unbekannt (manual | api)")


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    setup_logging(settings.log_level)

    p = argparse.ArgumentParser(prog="shorts", description="YouTube-Shorts-Pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str, channel: bool = True, dry: bool = False):
        sp = sub.add_parser(name, help=help_)
        if channel:
            sp.add_argument("--channel", default=settings.default_channel)
        if dry:
            sp.add_argument("--dry-run", action="store_true", help="ohne API-Keys, mit Beispieldaten")
        sp.set_defaults(fn=fn)
        return sp

    sp = add("pipeline", cmd_pipeline, "Quellen abrufen, Skripte schreiben, Videos rendern", dry=True)
    sp.add_argument("--limit", type=int, default=0, help="max. Anzahl Videos in diesem Lauf")
    sp.add_argument("--ids", default="", help="nur diese Themen skripten (Komma-Liste, z. B. nach Freigabe der Themenliste)")
    sp.add_argument("--style", choices=["auto", *styles.creatable_keys()], default="auto",
                    help="Stil für alle Videos dieses Laufs (auto = aktive Stile aus den Einstellungen abwechselnd)")
    add("collect", cmd_collect, "nur Quellen abrufen")
    add("status", cmd_status, "Anzahl Themen je Status", dry=True)
    sp = add("upload", cmd_upload, "fällige Videos: Upload-Paket an Telegram (manual) bzw. YouTube-Upload (api)",
             dry=True)
    sp.add_argument("--mode", choices=["manual", "api"], help="überschreibt UPLOAD_MODE aus .env")
    sp.add_argument("--publish-at", metavar="'JJJJ-MM-TT HH:MM'",
                    help="Wunschtermin (Berliner Zeit) für das erste freigegebene Video, z. B. für einen Test")
    sp.add_argument("--only", type=int, metavar="ID", help="nur dieses freigegebene Thema hochladen")
    sp.add_argument("--scheduled", action="store_true",
                    help="Timer-Lauf: bei von Google gemeldeter Sperre bis zum Reset überspringen")
    sp.add_argument("--sofort", action="store_true",
                    help="alle Videos dieses Laufs sofort öffentlich hochladen (ohne Termin)")
    sp = add("score", cmd_score, "Themen-Score (0–100) setzen oder auflisten")
    sp.add_argument("action", choices=["set", "list"])
    sp.add_argument("topic_id", type=int, nargs="?")
    sp.add_argument("values", nargs="?", default="", help="7 Werte 0–5: Reibung Kommentar Hook Zielgruppe Einsatz "
                                                            "Verständlichkeit Teilbarkeit, z. B. 5555534")
    sp.add_argument("--penalty", type=int, default=0, help="Abzug, z. B. 15 (Themenfeld in den letzten 7 Tagen)")
    sp.add_argument("--reason", default="")
    sp.add_argument("--excluded", default="", help="Grund, warum das Thema trotz Score raus ist")
    sp = add("comments", cmd_comments, "Frage-Kommentare posten, Antwort-Entwürfe (Sammelnachricht), Frage setzen")
    sp.add_argument("action", choices=["post", "replies", "set", "extra"])
    sp.add_argument("value", nargs="?", default="", help="set/extra: Frage-Text")
    sp.add_argument("--topic-id", type=int, help="set: Thema")
    sp.add_argument("--video", default="", help="extra: YouTube-ID des Videos ohne DB-Thema")
    sp.add_argument("--crossref", default="", help="extra: Themen-IDs, deren Frage-Kommentar auf das Video verweist")
    sp.add_argument("--crossref-text", default="", help="extra: Verweis-Satz (ohne Link)")
    sp = add("check-public", cmd_check_public, "YouTube-Abgleich + Reserve-Autopilot + Vorrat + Analytics (täglich)")
    sp.add_argument("--id", action="append", default=[], help="zusätzliche YouTube-Video-ID")
    sp.add_argument("--no-autopilot", action="store_true", help="Lücke heute NICHT mit einem Reserve-Video füllen")
    sp = add("reserve", cmd_reserve, "Reserve: zeitloses Thema mit Quelle anlegen (add) oder auflisten (list)")
    sp.add_argument("action", choices=["add", "list"])
    sp.add_argument("--title", default="", help="Arbeitstitel (add)")
    sp.add_argument("--source", default="", help="Quellenname (add)")
    sp.add_argument("--at", default="", help="fester Termin 'JJJJ-MM-TT HH:MM' (Berlin) statt Reserve, z. B. Serie")
    sp.add_argument("urls", nargs="*", help="amtliche Quellen (add), die erste ist die Hauptquelle")
    sp = add("topics", cmd_topics, "offene Themen neu bewerten (Vorauswahl 55+), nichts erzeugen")
    sp.add_argument("--collect", action="store_true", help="vorher neue Meldungen aus den Quellen holen")
    sp.add_argument("--show", type=int, default=30, help="so viele Themen ausgeben")
    sp = add("swap", cmd_swap, "Termine zweier geplanter Videos tauschen", channel=False)
    sp.add_argument("a", type=int)
    sp.add_argument("b", type=int)
    sp = add("discard", cmd_discard, "Thema/Video verwerfen (privat auf YouTube nur mit --confirm-id)", channel=False)
    sp.add_argument("topic_id", type=int)
    sp.add_argument("--reason", default="", help="passt_nicht | duplikat | schlecht")
    sp.add_argument("--confirm-id", default="", help="YouTube-ID als Bestätigung fürs Löschen")
    sp = add("import-script", cmd_import_script, "extern geschriebenes Skript (JSON) prüfen und übernehmen",
             channel=False)
    sp.add_argument("topic_id", type=int)
    sp.add_argument("file", help="JSON im Format MerklisteScript")
    sp = add("render", cmd_render, "nur rendern (TTS + Video), ohne Claude")
    sp.add_argument("--ids", required=True, help="Komma-Liste von Themen im Status skript")
    sp = add("countdown", cmd_countdown, "Countdown-Serie 2027: Folge anlegen/auflisten/verschieben")
    sp.add_argument("action", choices=["add", "list", "move"])
    sp.add_argument("--date", help="Serientag JJJJ-MM-TT (Termin 14:00 Berlin)")
    sp.add_argument("--title", default="", help="Arbeitstitel der Folge (add)")
    sp.add_argument("--source", default="", help="Quellenname (add), z. B. 'Deutsche Rentenversicherung'")
    sp.add_argument("--topic-id", type=int, help="Folge (move)")
    sp.add_argument("urls", nargs="*", help="amtliche Quellen (add), die erste ist die Hauptquelle")
    sp = add("reschedule", cmd_reschedule, "Termin eines privaten Videos per API ändern")
    sp.add_argument("topic_id", type=int)
    sp.add_argument("when", metavar="'JJJJ-MM-TT HH:MM'", help="neuer Termin, Berliner Zeit")
    sp.add_argument("--force", action="store_true", help="Countdown-Folge trotz falscher Zahl verschieben")
    add("sync", cmd_sync, "YouTube-Abgleich: Sichtbarkeit + Termine aus YouTube übernehmen (stündlich im Web)")
    sp = add("research", cmd_research, "Ausreißer-Recherche: erfolgreiche Shorts kleiner Kanäle (YouTube Data API)")
    sp.add_argument("--terms", type=int, default=0, help="nur die ersten N Suchbegriffe aus research.yaml")
    sp.add_argument("--term", action="append", default=[], help="eigener Suchbegriff (mehrfach möglich)")
    sp.add_argument("--no-analysis", action="store_true", help="ohne Claude-Auswertung")
    sp.add_argument("--analyze-reviews", action="store_true", help="manuell gesichtete Videos auswerten")
    sp.add_argument("--reanalyze", action="store_true",
                    help="gespeicherte Ausreißer neu filtern und auswerten (ohne search-Kontingent)")
    add("analytics", cmd_analytics, "YouTube-Statistiken pro Video abrufen (Analytics API)")
    sp = add("preview", cmd_preview, "v2 und v3 eines Artikels als Vorschau (kein Upload, keine echte DB)")
    sp.add_argument("url")
    sp.add_argument("--title", default="")
    sp.add_argument("--source", default="")
    sp.add_argument("--only", choices=styles.creatable_keys(), help="nur eine Fassung erzeugen")
    add("bot", cmd_bot, "Telegram-Review-Bot (dauerhaft)", channel=False)
    sp = add("web", cmd_web, "Webinterface + Zeitplan (dauerhaft)", channel=False)
    sp.add_argument("--port", type=int, default=8080)
    add("web-reset-password", cmd_web_reset_password, "Webinterface-Passwort zurücksetzen", channel=False)
    sp = add("regenerate", cmd_regenerate, "Thema mit neuem Skript + Video neu einreihen", channel=False)
    sp.add_argument("topic_id", type=int)
    sp.add_argument("--style", choices=styles.creatable_keys(), help="beim Neuerzeugen diesen Stil verwenden")
    add("auth-check", cmd_auth_check, "YouTube-Token prüfen (ohne Quota)")
    add("refresh-dates", cmd_refresh_dates, "fehlende Quelldaten offener Themen nachtragen")
    sp = add("retry", cmd_retry, "Thema im Status 'fehler' erneut einreihen", channel=False)
    sp.add_argument("topic_id", type=int)

    args = p.parse_args(argv)
    try:
        return args.fn(args, settings)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        log.exception("Befehl '%s' abgebrochen", args.cmd)
        if not getattr(args, "dry_run", False):
            notify(settings, f"❌ shorts {args.cmd} abgebrochen: {type(exc).__name__}: {exc}\n"
                             + traceback.format_exc()[-1500:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
