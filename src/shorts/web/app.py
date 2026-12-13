"""FastAPI-App: Übersicht, Freigabe, Upload, Zeitplan, Job-Logs. Nur fürs Heimnetz gedacht."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import json
import re

from fastapi import FastAPI, Form, HTTPException, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import actions, styles
from ..config import ChannelConfig, Settings, load_channels, load_settings
from ..costs import format_cost
from ..analytics import countdown_summary, cta_comparison, group_summary, latest_stats, style_comparison
from ..deadline import choose_slot, deadline_of
from ..render import probe_duration
from ..db import Database, Status
from ..script import word_count
from ..source_store import load_sources
from ..review_bot import source_date_label
from ..upload import (BERLIN, STUDIO_URL, parse_publish_at, quota_reset,
                      upcoming_free_slots, upload_status)
from ..ytsync import last_sync, studio_marked
from . import auth
from .jobs import JobRunner, args_label, tail
from .schedule import DAY_LABELS, DAYS, Scheduler, load_schedule, outside_window, save_schedule
from .views import (STYLE_COLORS, STYLE_LONG, STYLE_SHORT, TABS, fmt_dt, fmt_rel, humanize_error, needs_attention,
                    old_style_videos,
                    parse_iso, parse_rate, scatter_svg, style_key, tab_counts, timeline, video_rows, video_state,
                    views_last_days)
from markupsafe import Markup

JOBS_PER_PAGE = 25

log = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
PUBLIC_PATHS = {"/login", "/setup", "/healthz"}
CHANNEL_COOKIE = "kanal"


def style_choices() -> dict[str, str]:
    """Auswahl beim Erstellen/Neuerzeugen: automatisch + alle Stile aus dem Register, die neu erzeugt werden können."""
    return {"auto": "Abwechselnd", **{k: styles.get(k).label for k in styles.auto_keys()}}


def local_time(iso: str | None) -> str:
    return fmt_dt(iso)


def job_label(args_json: str) -> str:
    """CLI-Argumente → lesbarer Name ('Upload · sofort · #623')."""
    a = json.loads(args_json)
    kind = a[0] if a else "?"
    if kind == "pipeline":
        n = a[a.index("--limit") + 1] if "--limit" in a else "?"
        style = a[a.index("--style") + 1] if "--style" in a else "auto"
        return f"Videos erstellen ({n})" + (f" · {style}" if style != "auto" else "")
    if kind == "upload":
        how = "sofort" if "--sofort" in a else ("Wunschtermin" if "--publish-at" in a else "nächste Termine")
        only = f" · #{a[a.index('--only') + 1]}" if "--only" in a else ""
        return f"Upload · {how}{only}"
    if kind == "research":
        if "--analyze-reviews" in a:
            return "Recherche · Muster auswerten"
        n = a[a.index("--terms") + 1] if "--terms" in a else "alle"
        return f"Recherche ({n} Suchbegriffe)"
    return {"check-public": "Abgleich mit YouTube", "sync": "Abgleich mit YouTube",
            "topics": "Themen bewerten", "reschedule": "Termin ändern", "swap": "Termine tauschen",
            "discard": "Verwerfen", "comments": "Antwort-Entwürfe"}.get(kind, " ".join(a))


def duration(job: dict) -> str:
    if not job.get("finished_at"):
        return "läuft"
    secs = int((datetime.fromisoformat(job["finished_at"]) - datetime.fromisoformat(job["started_at"])).total_seconds())
    return f"{secs // 60}:{secs % 60:02d} min"


def linkify_topics(text: str) -> str:
    """'#123' im (bereits escapten) Log → Link zur Karte in der Übersicht."""
    return re.sub(r"#(\d{1,6})\b", r'<a href="/videos/\1">#\1</a>', text)


def warning_badges(topic, today=None) -> list[str]:
    """Auffällige Hinweise oben auf der Freigabe-Karte (Faktencheck-Hilfe)."""
    from datetime import date
    badges = []
    if dl := deadline_of(topic.script, today or date.today()):
        badges.append(f"{dl.kind} {dl.day:%d.%m.%Y} – spätestens {dl.latest_publish_day:%d.%m.} veröffentlichen")
    if topic.note:
        if "Zitate" in topic.note:
            badges.append("Zitat nicht wörtlich belegt")
        if "Grafik-Zahlen" in topic.note:
            badges.append("Zahl nicht im Quelltext")
        if "Ähnliches Thema" in topic.note:
            badges.append("Mögliche Dublette")
    if topic.published_at:
        age = ((today or date.today()) - datetime.fromisoformat(topic.published_at[:10]).date()).days
        if age > 7:
            badges.append(f"Quelle {age} Tage alt")
    else:
        badges.append("Datum unbekannt")
    return badges + styles.of_topic(topic).warning_badges(topic)


def plural_de(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


TEMPLATES.env.filters["local_time"] = local_time
TEMPLATES.env.filters["dt"] = fmt_dt
TEMPLATES.env.filters["day"] = lambda iso: fmt_dt(iso, False)
TEMPLATES.env.filters["rel"] = fmt_rel
TEMPLATES.env.filters["args_label"] = args_label
TEMPLATES.env.filters["job_label"] = job_label
def _discard_plan(topic):
    from ..planning import discard_plan
    return discard_plan(topic)


def _local_value(iso):
    from ..planning import local_value
    return local_value(iso)


TEMPLATES.env.globals.update(duration=duration, warning_badges=warning_badges, plural=plural_de,
                             discard_plan=_discard_plan, local_value=_local_value,
                             discard_reasons={"passt_nicht": "Thema passt nicht", "duplikat": "Duplikat",
                                              "schlecht": "schlecht", "": "ohne Grund"})


def create_app(settings: Settings | None = None, start_scheduler: bool = True) -> FastAPI:
    s = settings or load_settings()
    channels = load_channels(s.channels_file)
    default_key = s.default_channel if s.default_channel in channels else next(iter(channels))

    def db() -> Database:  # eine Verbindung pro Request/Thread (sqlite3 ist nicht threadsicher)
        return Database(s.db_path)

    def current(request: Request) -> ChannelConfig:
        """Gewählter Kanal (Cookie), sonst DEFAULT_CHANNEL."""
        return channels.get(request.cookies.get(CHANNEL_COOKIE, ""), channels[default_key])

    runner = JobRunner(s, db)
    schedulers = {key: Scheduler(db, ch, runner.launch) for key, ch in channels.items()}  # Zeitplan je Kanal
    throttle = auth.LoginThrottle()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            for sch in schedulers.values():
                sch.start()
        yield
        if start_scheduler:
            for sch in schedulers.values():
                sch.shutdown()

    app = FastAPI(title="Shorts-Pipeline", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runner, app.state.schedulers = runner, schedulers

    # ------------------------------------------------------------------ Zugriffsschutz
    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if path not in PUBLIC_PATHS:
            d = db()
            if not auth.is_configured(d):
                return RedirectResponse("/setup", status_code=303)
            if not auth.valid_cookie(d, request.cookies.get(auth.COOKIE)):
                return RedirectResponse("/login", status_code=303)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        text = {404: "Seite oder Eintrag nicht gefunden", 405: "Diese Aktion geht so nicht"}.get(
            exc.status_code, f"Fehler {exc.status_code}")
        return TEMPLATES.TemplateResponse(request, "error.html", {"channel": current(request), "channels": channels, "running": None, "nav": {},
                                          "path": request.url.path, "code": exc.status_code, "text": text},
                                          status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception):
        log.exception("Fehler bei %s", request.url.path)
        return TEMPLATES.TemplateResponse(request, "error.html", {"channel": current(request), "channels": channels, "running": None, "nav": {},
                                          "path": request.url.path, "code": 500,
                                          "text": "Interner Fehler, Details stehen im Log des Web-Dienstes"},
                                          status_code=500)

    def waiting_count(d: Database, key: str) -> int:
        return len(d.by_status(Status.VIDEO, key)) + len(d.by_status(Status.WARTET, key))

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        d = db()
        channel = current(request)
        running = runner.running()
        nav = {"freigabe": waiting_count(d, channel.key),
               "jobs": "läuft" if running else d.job_problems_since(max(  # Fehler seit dem letzten Blick, max. 24 h
                   (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds"),
                   d.get_setting("jobs_seen_at", "") or ""))}
        # Andere Kanäle mit wartenden Videos: Hinweis im Kanal-Umschalter, damit nichts liegen bleibt
        others = {k: waiting_count(d, k) for k in channels if k != channel.key} if len(channels) > 1 else {}
        return TEMPLATES.TemplateResponse(request, name, {"channel": channel, "channels": channels,
                                                          "others_waiting": others, "running": running, "nav": nav,
                                                          "path": request.url.path, **ctx})

    def safe_next(target: str | None, default: str) -> str:
        """Nur interne Pfade als Rücksprung (kein offener Redirect)."""
        return target if target and target.startswith("/") and not target.startswith("//") else default

    def back(msg: str = "", err: str = "", to: str = "/") -> RedirectResponse:
        """Rücksprung mit Meldung; hängt an vorhandene Parameter an und lässt einen #Anker am Ende."""
        path, _, anchor = to.partition("#")
        q = f"msg={quote(msg)}" if msg else (f"err={quote(err)}" if err else "")
        url = path + (("&" if "?" in path else "?") + q if q else "") + (f"#{anchor}" if anchor else "")
        return RedirectResponse(url, status_code=303)

    def login_response(d: Database) -> RedirectResponse:
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(auth.COOKIE, auth.make_cookie(d), max_age=auth.SESSION_SECONDS,
                     httponly=True, samesite="strict")
        return r

    @app.get("/healthz")
    def healthz():
        return PlainTextResponse("ok")

    @app.get("/setup")
    def setup_form(request: Request):
        if auth.is_configured(db()):
            return RedirectResponse("/login", status_code=303)
        return page(request, "setup.html", min_len=auth.MIN_PASSWORD_LEN)

    @app.post("/setup")
    def setup(request: Request, password: str = Form(...), password2: str = Form(...)):
        d = db()
        if auth.is_configured(d):  # nur beim allerersten Start möglich
            return RedirectResponse("/login", status_code=303)
        if password != password2:
            return page(request, "setup.html", min_len=auth.MIN_PASSWORD_LEN, err="Passwörter stimmen nicht überein.")
        try:
            auth.set_password(d, password)
        except ValueError as exc:
            return page(request, "setup.html", min_len=auth.MIN_PASSWORD_LEN, err=str(exc))
        return login_response(d)

    @app.get("/login")
    def login_form(request: Request):
        if not auth.is_configured(db()):
            return RedirectResponse("/setup", status_code=303)
        return page(request, "login.html")

    @app.post("/login")
    def login(request: Request, password: str = Form(...)):
        d, ip = db(), (request.client.host if request.client else "?")
        if throttle.locked(ip):
            return page(request, "login.html", err="Zu viele Fehlversuche – bitte 5 Minuten warten.")
        if not auth.verify_password(password, d.get_setting("password_hash", "")):
            throttle.failed(ip)
            return page(request, "login.html", err="Falsches Passwort.")
        throttle.succeeded(ip)
        return login_response(d)

    @app.post("/logout")
    def logout():
        r = RedirectResponse("/login", status_code=303)
        r.delete_cookie(auth.COOKIE)
        return r

    # ------------------------------------------------------------------ Gemeinsame Daten
    def approval_context(d: Database, channel: ChannelConfig, now: datetime) -> dict:
        sched = load_schedule(d, channel)
        free_slots = upcoming_free_slots(sched["publish_slots"], d.taken_publish_slots(channel.key), now, 6)
        approved = d.by_status(Status.FREIGEGEBEN, channel.key)
        many_free = upcoming_free_slots(sched["publish_slots"], d.taken_publish_slots(channel.key), now, 40)
        slot_hints = {t.id: choose_slot(many_free, deadline_of(t.script, now.date()), now) for t in approved}
        waiting = d.by_status(Status.VIDEO, channel.key) + d.by_status(Status.WARTET, channel.key)
        return {"sched": sched, "free_slots": free_slots, "approved": approved, "slot_hints": slot_hints,
                "waiting": waiting}

    # ------------------------------------------------------------------ Heute
    @app.get("/")
    def heute(request: Request, msg: str = "", err: str = ""):
        from ..costs import total as cost_total
        from ..deadline import MIN_STOCK_DAYS, TARGET_STOCK_DAYS, planned_stock, stock_warning
        from ..reserve import reserve_candidates, reserve_warning

        d = db()
        channel = current(request)
        now = datetime.now(timezone.utc)
        ctx = approval_context(d, channel, now)
        stock = planned_stock(d.planned_publish_times(channel.key), now)
        month_start = (now - timedelta(days=30)).isoformat()
        videos_30 = [t for t in d.recent_topics([Status.VIDEO, Status.WARTET, Status.FREIGEGEBEN, Status.PAKET,
                                                  Status.HOCHGELADEN], 300, channel.key)
                     if t.cost_json and t.updated_at >= month_start]
        avg_video = (sum(cost_total(t.cost_json) for t in videos_30) / len(videos_30)) if videos_30 else 0.0
        deadline_warnings = [(t, h.warning) for t in ctx["approved"] if (h := ctx["slot_hints"][t.id]).warning]
        for t in ctx["waiting"]:
            if (dl := deadline_of(t.script, now.date())) and dl.latest_publish_day < now.astimezone(BERLIN).date():
                deadline_warnings.append((t, f"{dl.kind} {dl.day:%d.%m.} – zum Veröffentlichen fast zu spät"))
        block = upload_status(s, d, now)["block"]
        kept = set(d.get_setting(f"style_kept_{channel.key}") or [])
        reserve = reserve_candidates(d, channel.key, now)
        # Telegram-Texte ohne führendes Emoji (Web: keine Emojis, docs/ui/DESIGN.md)
        stock_text = " ".join(w.lstrip("📦🛟 ") for w in (stock_warning(stock), reserve_warning(reserve)) if w) or None
        attention = needs_attention(d.by_status(Status.FEHLER, channel.key), deadline_warnings,
                                    stock_text, block["text"] if block else None,
                                    old_style_videos(d, channel.key, kept))
        return page(request, "heute.html", msg=msg, err=err, attention=attention, stock=stock,
                    stock_min=MIN_STOCK_DAYS, stock_target=TARGET_STOCK_DAYS, reserve_n=len(reserve),
                    waiting_n=len(ctx["waiting"]), views7=views_last_days(d, 7, channel=channel.key),
                    cost_month=d.costs_since(month_start, channel.key), style_choices=style_choices(),
                    active_styles=styles.active_keys(d, channel.key, s.style_mode), avg_video=avg_video, eur=s.eur_per_usd,
                    rows=timeline(d, channel.key, ctx["sched"]["publish_slots"], now), now=now,
                    ysync=last_sync(d, channel.key),
                    in_work=d.by_status(Status.SKRIPT, channel.key))

    # ------------------------------------------------------------------ Freigabe
    @app.get("/freigabe")
    def freigabe(request: Request, msg: str = "", err: str = ""):
        d = db()
        channel = current(request)
        now = datetime.now(timezone.utc)
        ctx = approval_context(d, channel, now)
        uploaded = d.recent_topics([Status.HOCHGELADEN, Status.PAKET], 15, channel.key)
        return page(request, "freigabe.html", msg=msg, err=err, **ctx, uploads=upload_status(s, d, now),
                    api_public=any(t.youtube_id and t.yt_visibility == "öffentlich" for t in uploaded),
                    upload_mode=s.upload_mode, source_date_label=source_date_label, format_cost=format_cost,
                    word_count=word_count, eur=s.eur_per_usd, style_choices=style_choices(),
                    style_of=styles.of_topic)

    # ------------------------------------------------------------------ Videos
    @app.get("/videos")
    def videos(request: Request, tab: str = "geplant", msg: str = "", err: str = ""):
        d = db()
        channel = current(request)
        now = datetime.now(timezone.utc)
        tab = tab if tab in TABS else "geplant"
        rows = video_rows(d, channel.key, tab, now, latest_stats(d))
        checked = max((t.yt_checked_at for t in d.by_status(Status.HOCHGELADEN, channel.key) if t.yt_checked_at),
                      default=None)
        return page(request, "videos.html", msg=msg, err=err, rows=rows, tab=tab, tabs=TABS,
                    counts=tab_counts(d, channel.key, now), checked=checked, ysync=last_sync(d, channel.key),
                    plan=load_schedule(d, channel)["plan"])

    @app.get("/videos/{topic_id}")
    def video_detail(request: Request, topic_id: int, msg: str = "", err: str = ""):
        d = db()
        try:
            t = d.get(topic_id)
        except KeyError:
            raise HTTPException(404)
        now = datetime.now(timezone.utc)
        return page(request, "video.html", msg=msg, err=err, t=t, s_=t.script or {}, state=video_state(t, now),
                    studio=studio_marked(t, now), style=STYLE_LONG.get(style_key(t), style_key(t)), stats=latest_stats(d).get(t.id),
                    history=d.visibility_history(t.id), format_cost=format_cost, eur=s.eur_per_usd,
                    studio_url=STUDIO_URL, source_date_label=source_date_label, word_count=word_count,
                    error=humanize_error(t.note) if t.status == Status.FEHLER else None,
                    has_board=bool(t.video_path and (Path(t.video_path).parent / "board.png").exists()),
                    style_choices=style_choices(),
                    channel_name=channels[t.channel].name if t.channel in channels else t.channel)

    # ------------------------------------------------------------------ Statistik
    @app.get("/statistik")
    def statistik(request: Request, msg: str = "", err: str = ""):
        d = db()
        channel = current(request)
        now = datetime.now(timezone.utc)
        stats = latest_stats(d)
        public = video_rows(d, channel.key, "oeffentlich", now, stats)
        styles = style_comparison(d, channel.key, probe_duration)
        for row in styles:  # Ø gesehen % und Ø angesehen vs. weggewischt % je Stil
            mine = [r for r in public if r.style == STYLE_SHORT.get(row["style"], row["style"])]
            pct = [r.avg_pct for r in mine if r.avg_pct is not None]
            rate = [float(r.viewed_rate) for r in mine if r.viewed_rate]
            row["avg_pct"] = sum(pct) / len(pct) if pct else None
            row["avg_rate"] = sum(rate) / len(rate) if rate else None
            row["with_rate"] = len(rate)
            g = group_summary([r.topic for r in mine], stats)
            row["avg_subs"], row["with_subs"], row["avg_comments"] = g["avg_subs"], g["with_subs"], g["avg_comments"]
        points = [(parse_iso(r.topic.yt_published_at or r.topic.publish_at), float(r.viewed_rate), r.style,
                   (r.topic.script or {}).get("title", r.topic.title)) for r in public if r.viewed_rate]
        from ..analytics import cta_kind_comparison
        from ..scoring import calibration
        from ..slottest import comparison as slot_comparison
        return page(request, "statistik.html", msg=msg, err=err, styles=styles, style_labels=STYLE_LONG,
                    slot_test=slot_comparison(d, channel.key, stats),
                    calib=calibration(d, channel.key, stats), cta_kind=cta_kind_comparison(d, channel.key, stats),
                    cta=cta_comparison(d, channel.key, stats), countdown=countdown_summary(d, channel.key, stats),
                    chart=Markup(scatter_svg([p for p in points if p[0]])), style_colors=STYLE_COLORS,
                    missing=[r for r in public if not r.viewed_rate], n_points=len(points))

    @app.post("/statistik/studio-werte")
    async def studio_werte(request: Request):
        form = await request.form()
        d, saved, bad = db(), 0, []
        for key, value in form.items():
            if not key.startswith("rate_"):
                continue
            tid = int(key[5:])
            try:
                rate = parse_rate(str(value))
            except ValueError:
                bad.append(f"#{tid}")
                continue
            if rate is not None:
                d.update_fields(tid, yt_viewed_rate=f"{rate:g}")
                saved += 1
        if bad:
            return back(err=f"Ungültige Werte bei {', '.join(bad)} – bitte 0 bis 100 eintragen. "
                            f"{saved} gespeichert.", to="/statistik")
        return back(msg=f"{plural_de(saved, 'Wert', 'Werte')} gespeichert.", to="/statistik")

    # ------------------------------------------------------------------ Jobs
    @app.get("/jobs")
    def jobs(request: Request, filter: str = "", seite: int = 1):
        d = db()
        d.set_setting("jobs_seen_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))  # Badge quittiert
        rows, total = d.jobs_page(filter, max(seite, 1), JOBS_PER_PAGE)
        pages = max(1, -(-total // JOBS_PER_PAGE))
        return page(request, "jobs.html", jobs=rows, total=total, flt=filter, seite=max(seite, 1), pages=pages)

    @app.get("/static/lucide.ttf")
    def icon_font():  # Lucide-Icons (ISC) lokal ausgeliefert, kein CDN
        return FileResponse(s.assets_dir / "icons" / "lucide.ttf", media_type="font/ttf",
                            headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/media/{topic_id}.mp4")
    def media(topic_id: int):
        t = db().get(topic_id)
        if not t.video_path:
            raise HTTPException(404)
        path = Path(t.video_path).resolve()
        if not path.is_relative_to(s.output_dir.resolve()) or not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="video/mp4")

    @app.get("/media/{topic_id}/board.png")
    def media_board(topic_id: int):
        t = db().get(topic_id)
        if not t.video_path:
            raise HTTPException(404)
        path = (Path(t.video_path).parent / "board.png").resolve()
        if not path.is_relative_to(s.output_dir.resolve()) or not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/png")

    # ------------------------------------------------------------------ Aktionen
    def start(kind: str, args: list[str], label: str, to: str = "/") -> RedirectResponse:
        if runner.launch(kind, args, "web") is None:
            return back(err="Es läuft bereits ein Job. Bitte warten, bis er fertig ist", to=to)
        return back(msg=f"{label} gestartet", to=to)

    @app.post("/kanal")
    def switch_channel(key: str = Form(...), next: str = Form("/")):
        if key not in channels:
            raise HTTPException(404)
        to = safe_next(next, "/")
        if re.match(r"^/(videos|recherche|jobs)/[^/]+$", to.split("?")[0]):  # Detailseite → Liste
            to = to.split("?")[0].rsplit("/", 1)[0]
        r = RedirectResponse(to, status_code=303)
        r.set_cookie(CHANNEL_COOKIE, key, max_age=365 * 86400, httponly=True, samesite="strict")
        return r

    @app.post("/actions/new-video")
    def new_video(request: Request, count: int = Form(1), style: str = Form("auto")):
        channel = current(request)
        count = max(1, min(count, 10))
        args = ["pipeline", "--channel", channel.key, "--limit", str(count)]
        picked = style if style in styles.auto_keys() else None  # Countdown nur über `countdown add`
        if picked:
            args += ["--style", picked]
        label = f"Erstellung von {plural_de(count, 'Video', 'Videos')}" + (f" ({picked})" if picked else "")
        return start("pipeline", args, label)

    @app.post("/actions/upload")
    def upload(request: Request, when: str = Form("termin"), at: str = Form("")):
        args = ["upload", "--channel", current(request).key]
        if when == "sofort":
            args.append("--sofort")
        elif when == "wunsch":
            try:
                parse_publish_at(at.replace("T", " "), datetime.now(timezone.utc))
            except ValueError as exc:
                return back(err=str(exc))
            args += ["--publish-at", at.replace("T", " ")]
        if when in ("sofort", "wunsch"):
            args += ["--mode", "api"]
        return start("upload", args, "Upload", to="/freigabe")

    @app.post("/actions/upload-one")
    def upload_one(topic_id: int = Form(...), slot: str = Form("next"), at: str = Form("")):
        from ..planning import check_target, parse_local, to_iso
        d, now = db(), datetime.now(timezone.utc)
        t = d.get(topic_id)
        args = ["upload", "--channel", t.channel, "--only", str(topic_id)]
        hint = ""
        if slot == "sofort":
            args += ["--sofort", "--mode", "api"]
        elif at:  # Datum + Uhrzeit aus dem Picker (Berliner Zeit)
            try:
                when = parse_local(at)
            except ValueError:
                return back(err=f"#{topic_id}: Datum und Uhrzeit angeben", to="/freigabe")
            if to_iso(when) != t.publish_at:  # unveränderter Vorschlag/fester Termin → nichts prüfen
                check = check_target(d, t, when, load_schedule(d, channels[t.channel])["plan"], now)
                if not check.ok:
                    return back(err=f"#{topic_id}: " + "; ".join(check.errors), to="/freigabe")
                hint = (" · Hinweis: " + "; ".join(check.warnings)) if check.warnings else ""
            args += ["--publish-at", when.astimezone(BERLIN).strftime("%Y-%m-%d %H:%M"), "--mode", "api"]
        elif slot != "next":  # konkreter Termin (UTC-ISO), alte Formulare
            local = datetime.fromisoformat(slot.replace("Z", "+00:00")).astimezone(BERLIN)
            args += ["--publish-at", local.strftime("%Y-%m-%d %H:%M"), "--mode", "api"]
        return start("upload", args, f"Upload von #{topic_id}{hint}", to="/freigabe")

    @app.post("/topics/{topic_id}/viewed-rate")
    def topic_viewed_rate(topic_id: int, rate: str = Form(""), next: str = Form("")):
        to = safe_next(next, f"/videos/{topic_id}")
        try:
            value = parse_rate(rate)
        except ValueError:
            return back(err=f"#{topic_id}: Bitte einen Prozentwert zwischen 0 und 100 eintragen", to=to)
        db().update_fields(topic_id, yt_viewed_rate=f"{value:g}" if value is not None else None)
        return back(msg=f"#{topic_id}: Angesehen vs. weggewischt gespeichert", to=to)

    @app.post("/topics/{topic_id}/meta")
    def topic_meta(topic_id: int, title: str = Form(...), description: str = Form(""), hashtags: str = Form(""),
                   next: str = Form("")):
        to = safe_next(next, "/freigabe")
        try:
            actions.update_metadata(db(), topic_id, title, description, hashtags)
        except Exception as exc:
            return back(err=f"#{topic_id}: {exc}", to=to)
        return back(msg=f"#{topic_id}: YouTube-Angaben gespeichert", to=to)

    @app.post("/actions/check-public")
    def check_public(request: Request):
        return start("check-public", ["check-public", "--channel", current(request).key], "Abgleich mit YouTube")

    # ------------------------------------------------------------------ Planung je Video, Verwerfen
    @app.post("/topics/{topic_id}/schedule")
    def topic_schedule(request: Request, topic_id: int, at: str = Form(...), next: str = Form("")):
        from ..planning import apply_local, check_target, needs_api, parse_local
        d, now = db(), datetime.now(timezone.utc)
        to = safe_next(next, "/videos?tab=geplant")
        t = d.get(topic_id)
        try:
            when = parse_local(at)
        except ValueError:
            return back(err=f"#{topic_id}: Datum und Uhrzeit angeben", to=to)
        check = check_target(d, t, when, load_schedule(d, channels[t.channel])["plan"], now)
        if not check.ok:
            return back(err=f"#{topic_id}: " + "; ".join(check.errors), to=to)
        hint = (" · Hinweis: " + "; ".join(check.warnings)) if check.warnings else ""
        local = when.astimezone(BERLIN).strftime("%Y-%m-%d %H:%M")
        if needs_api(t):
            if (block := upload_status(s, d, now)["block"]):
                return back(err=f"#{topic_id}: {block['text']} – Termin später ändern", to=to)
            return start("reschedule", ["reschedule", "--channel", t.channel, str(topic_id), local],
                         f"Neuer Termin für #{topic_id} ({fmt_dt(when.isoformat())}){hint}", to=to)
        apply_local(d, t, when)
        return back(msg=f"#{topic_id}: Termin {fmt_dt(when.isoformat())} gespeichert{hint}", to=to)

    @app.post("/topics/{topic_id}/move")
    def topic_move(topic_id: int, direction: str = Form(...), next: str = Form("")):
        from ..planning import check_swap, needs_api, neighbour
        from ..ytsync import swap
        d, now = db(), datetime.now(timezone.utc)
        to = safe_next(next, "/videos?tab=geplant")
        t = d.get(topic_id)
        other = neighbour(d, topic_id, "up" if direction == "up" else "down", now)
        if other is None:
            return back(err=f"#{topic_id}: kein Termin {'davor' if direction == 'up' else 'danach'}", to=to)
        check = check_swap(d, t, other, load_schedule(d, channels[t.channel])["plan"], now)
        if not check.ok:
            return back(err="; ".join(check.errors), to=to)
        if needs_api(t) or needs_api(other):
            return start("swap", ["swap", str(t.id), str(other.id)], f"Tausch #{t.id} ↔ #{other.id}", to=to)
        swap(d, None, t.id, other.id, now)
        hint = (" · Hinweis: " + "; ".join(check.warnings)) if check.warnings else ""
        return back(msg=f"#{t.id} und #{other.id} getauscht{hint}", to=to)

    @app.post("/topics/{topic_id}/discard")
    def topic_discard(topic_id: int, reason: str = Form(""), confirm_id: str = Form(""), next: str = Form("")):
        from ..planning import discard, discard_plan
        d = db()
        to = safe_next(next, "/")
        t = d.get(topic_id)
        plan = discard_plan(t)
        if not plan.allowed:
            return back(err=f"#{topic_id}: {plan.reason}", to=to)
        if plan.youtube_delete:
            if confirm_id != t.youtube_id:
                return back(err=f"#{topic_id}: Löschen auf YouTube nicht bestätigt", to=to)
            return start("discard", ["discard", str(topic_id), "--reason", reason, "--confirm-id", confirm_id],
                         f"Verwerfen von #{topic_id} (inkl. Löschen auf YouTube)", to=to)
        try:
            t = discard(d, topic_id, reason)
        except Exception as exc:
            return back(err=f"#{topic_id}: {exc}", to=to)
        actions.retire_review_message(s, t.telegram_message_id, f"#{topic_id} verworfen (über Webinterface).")
        return back(msg=f"#{topic_id} verworfen, Termin frei, Thema gesperrt", to=to)

    @app.post("/topics/{topic_id}/keep-style")
    def topic_keep_style(request: Request, topic_id: int, next: str = Form("")):
        d = db()
        key = f"style_kept_{current(request).key}"
        d.set_setting(key, sorted(set(d.get_setting(key) or []) | {topic_id}))
        return back(msg=f"#{topic_id} bleibt im alten Stil", to=safe_next(next, "/"))

    @app.post("/actions/rescore-topics")
    def rescore_topics(request: Request):
        return start("topics", ["topics", "--channel", current(request).key, "--collect"],
                     "Neubewertung der Themen (55+)", to="/videos?tab=themen")

    @app.post("/actions/create-topics")
    async def create_topics(request: Request):
        form = await request.form()
        ids = [k[6:] for k in form.keys() if k.startswith("topic_") and k[6:].isdigit()]
        if not ids:
            return back(err="Keine Themen ausgewählt", to="/videos?tab=themen")
        channel = current(request)
        return start("pipeline", ["pipeline", "--channel", channel.key, "--ids", ",".join(ids), "--limit",
                                  str(len(ids))], f"Erstellung aus {plural_de(len(ids), 'Thema', 'Themen')}",
                     to="/videos?tab=themen")

    @app.post("/topics/{topic_id}/{action}")
    def topic_action(topic_id: int, action: str, next: str = Form(""), style: str = Form("auto")):
        d = db()
        to = safe_next(next, "/freigabe")
        try:
            if action == "approve":
                actions.decide(s, d, topic_id, approve=True)
                return back(msg=f"#{topic_id} freigegeben", to=to)
            if action == "reject":
                actions.decide(s, d, topic_id, approve=False)
                return back(msg=f"#{topic_id} abgelehnt", to=to)
            if action == "unapprove":
                actions.unapprove(d, topic_id)
                return back(msg=f"#{topic_id}: Freigabe zurückgenommen", to=to)
            if action == "regenerate":
                pick = style if style in styles.creatable_keys() else None
                actions.regenerate(s, d, topic_id, style_pick=pick)
                return back(msg=f"#{topic_id} wird beim nächsten Lauf neu erzeugt" + (f" (als {pick})" if pick else ""),
                            to=to)
            if action == "retry":
                t = d.get(topic_id)
                back_to = {"neu": Status.NEU, "skript": Status.SKRIPT, "video": Status.SKRIPT,
                           "freigegeben": Status.FREIGEGEBEN}.get(t.prev_status or "neu", Status.NEU)
                d.transition(topic_id, back_to, note=None)
                return back(msg=f"#{topic_id} wird erneut versucht", to=to)
        except Exception as exc:
            return back(err=f"#{topic_id}: {exc}", to=to)
        raise HTTPException(404)

    # ------------------------------------------------------------------ Zeitplan
    def settings_page(request: Request, sched: dict, msg: str = "", err: str = "", active: list[str] | None = None):
        d, now = db(), datetime.now(timezone.utc)
        channel = current(request)
        try:
            preview = upcoming_free_slots(sched["publish_slots"], d.taken_publish_slots(channel.key), now, 5)
        except Exception:
            preview = []
        per_week = len(sched["pipeline"]["days"]) * int(sched["pipeline"]["limit"] or 0)
        slots_week = len(sched["publish_slots"])
        balance = ""
        if sched["pipeline"]["enabled"] and per_week > slots_week:
            balance = (f"Es entstehen bis zu {per_week} Videos pro Woche, aber es gibt nur "
                       f"{plural_de(slots_week, 'Veröffentlichungstag', 'Veröffentlichungstage')} – "
                       "freigegebene Videos stauen sich. Mehr Tage wählen oder weniger Videos pro Lauf.")
        elif sched["pipeline"]["enabled"] and per_week < slots_week:
            balance = (f"Nur bis zu {plural_de(per_week, 'Video', 'Videos')} pro Woche für "
                       f"{plural_de(slots_week, 'Veröffentlichungstag', 'Veröffentlichungstage')} – einige Tage "
                       "bleiben leer.")
        from ..web.schedule import longform_taken, next_longform_slots
        try:
            longform_preview = [c.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for c in
                                next_longform_slots(sched["plan"], now, longform_taken(s.data_dir))]
        except Exception:
            longform_preview = []
        plan_warn = ("Die Standard-Uhrzeit liegt außerhalb des Fensters – Vorschläge kommen trotzdem zu dieser Uhrzeit"
                     if outside_window(sched["plan"]["time"], sched["plan"]) else "")
        return page(request, "einstellungen.html", msg=msg, err=err, sched=sched, days=DAYS, day_labels=DAY_LABELS,
                    next_runs=schedulers[channel.key].next_runs(), preview=preview, balance=balance,
                    longform_preview=longform_preview,
                    plan_warn=plan_warn,
                    all_styles=[styles.get(k) for k in styles.auto_keys()], sources=load_sources(d, channel),
                    active_styles=active if active is not None else styles.active_keys(d, channel.key, s.style_mode),
                    reset_time=f"{quota_reset(now):%H:%M}")

    # ---------------------------------------------------------------- Ausreißer-Recherche
    @app.get("/recherche")
    def recherche(request: Request, sort: str = "score", msg: str = "", err: str = ""):
        from ..research import MIN_REVIEWS_FOR_ANALYSIS, REVIEW_FIELDS, ResearchStore, short_url

        d = db()
        store = ResearchStore(d)
        rows = store.outliers(order=sort)
        return page(request, "recherche.html", rows=[r for r in rows if r.get("relevant") != "nein"],
                    excluded=[r for r in rows if r.get("relevant") == "nein"], sort=sort, fields=REVIEW_FIELDS,
                    reviewed=store.review_count(), min_reviews=MIN_REVIEWS_FOR_ANALYSIS, last_run=store.last_run(),
                    analysis=d.get_setting("research_review_analysis"), short_url=short_url,
                    has_key=bool(s.yt_api_key), msg=msg, err=err)

    @app.get("/recherche/{video_id}")
    def recherche_item(request: Request, video_id: str, msg: str = "", err: str = ""):
        from ..research import REVIEW_FIELDS, ResearchStore, short_url

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", video_id):
            raise HTTPException(404)
        row = ResearchStore(db()).get_outlier(video_id)
        if not row:
            raise HTTPException(404)
        return page(request, "recherche_item.html", r=row, fields=REVIEW_FIELDS, short_url=short_url,
                    tags=json.loads(row.get("tags") or "[]"), msg=msg, err=err)

    @app.post("/recherche/{video_id}/sichtung")
    @app.post("/research/{video_id}/review")
    async def research_review(video_id: str, request: Request):
        from ..research import ResearchStore

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", video_id):
            raise HTTPException(404)
        form = await request.form()
        ResearchStore(db()).save_review(video_id, {k: str(v) for k, v in form.items()})
        return back(msg="Sichtung gespeichert", to="/recherche")

    @app.post("/actions/research")
    def research_run(request: Request, terms: int = Form(10)):
        terms = max(1, min(terms, 40))
        return start("research", ["research", "--channel", current(request).key, "--terms", str(terms)],
                     f"Recherche mit {terms} Suchbegriffen", to="/recherche")

    @app.post("/actions/research-patterns")
    def research_patterns(request: Request):
        return start("research", ["research", "--channel", current(request).key, "--analyze-reviews"],
                     "Muster-Auswertung", to="/recherche")

    @app.get("/einstellungen")
    def einstellungen(request: Request, msg: str = "", err: str = ""):
        return settings_page(request, load_schedule(db(), current(request)), msg, err)

    # Alte Adressen (Lesezeichen, Telegram-Links) leiten weiter
    @app.get("/settings")
    def old_settings(request: Request):
        return RedirectResponse("/einstellungen" + (f"?{request.url.query}" if request.url.query else ""), 307)

    @app.get("/research")
    def old_research(request: Request):
        return RedirectResponse("/recherche", status_code=307)

    @app.post("/einstellungen")
    @app.post("/settings")
    async def settings_save(request: Request):
        form = await request.form()
        d = db()
        channel = current(request)
        sched = load_schedule(d, channel)
        sched["pipeline"] = {
            "enabled": form.get("pipeline_enabled") == "on",
            "days": [day for day in DAYS if form.get(f"day_{day}") == "on"],
            "time": str(form.get("pipeline_time", "")),
            "limit": int(form.get("pipeline_limit") or 0),
        }
        sched["upload"] = {"enabled": form.get("upload_enabled") == "on", "time": str(form.get("upload_time", ""))}
        if form.get("plan_sent"):  # Veröffentlichung: ein Video pro Tag zur Standard-Uhrzeit
            sched["plan"] = {"time": str(form.get("plan_time", "")).strip(),
                             "window_from": str(form.get("plan_from", "")).strip(),
                             "window_to": str(form.get("plan_to", "")).strip(),
                             "days": [day for day in DAYS if form.get(f"plan_day_{day}") == "on"],
                             "longform_day": str(form.get("longform_day", "sun")),
                             "longform_time": str(form.get("longform_time", "15:30")).strip(),
                             "longform_alt": [day for day in DAYS if form.get(f"longform_alt_{day}") == "on"]}
        if form.get("styles_sent"):  # Abschnitt „Stile“ war im Formular (Checkboxen fehlen, wenn abgewählt)
            chosen = [k for k in styles.auto_keys() if form.get(f"style_{k}") == "on"]
        else:
            chosen = styles.active_keys(d, channel.key, s.style_mode)
        problems = [] if chosen else ["Mindestens einen Stil für „Abwechselnd“ auswählen."]
        problems = problems or save_schedule(d, channel, sched)
        if not problems:
            styles.save_active(d, channel.key, chosen)
        if problems:
            return settings_page(request, sched, err=" ".join(problems), active=chosen)
        schedulers[channel.key].apply()
        return back(msg="Zeitplan gespeichert", to="/einstellungen")

    # ---------------------------------------------------------------- Quellen (je Kanal, mit Stil-Auswahl)
    def sources_page(request: Request, rows: list[dict], msg: str = "", err: str = ""):
        from ..source_store import TYPES, source_stats
        d, channel = db(), current(request)
        blank = {"name": "", "type": "rss", "url": "", "link_pattern": "", "max_items": 20, "enabled": True,
                 "styles": []}
        return page(request, "quellen.html", msg=msg, err=err, rows=rows + [dict(blank)],
                    types=TYPES, all_styles=[styles.get(k) for k in styles.creatable_keys()],
                    stats=source_stats(d, channel.key), customized=bool(d.get_setting(f"sources_{channel.key}")))

    @app.get("/einstellungen/quellen")
    def quellen(request: Request, msg: str = "", err: str = ""):
        from ..source_store import as_dicts, load_sources
        return sources_page(request, as_dicts(load_sources(db(), current(request))), msg, err)

    @app.post("/einstellungen/quellen")
    async def quellen_save(request: Request):
        from ..source_store import save_sources
        form = await request.form()
        rows = []
        for i in range(min(int(form.get("count") or 0), 200)):
            name, url = str(form.get(f"name_{i}", "")).strip(), str(form.get(f"url_{i}", "")).strip()
            if (not name and not url) or form.get(f"delete_{i}"):
                continue  # leere Zeile oder „Entfernen“
            try:
                max_items = int(form.get(f"max_{i}") or 20)
            except ValueError:
                max_items = 0
            rows.append({"name": name, "url": url, "type": str(form.get(f"type_{i}", "rss")),
                         "link_pattern": str(form.get(f"pattern_{i}", "")).strip() or None,
                         "max_items": max_items, "enabled": form.get(f"enabled_{i}") == "on",
                         "styles": [k for k in styles.creatable_keys() if form.get(f"style_{k}_{i}") == "on"]})
        problems = save_sources(db(), current(request).key, rows, styles.creatable_keys())
        if problems:
            return sources_page(request, rows, err=" ".join(problems))
        return back(msg="Quellen gespeichert", to="/einstellungen/quellen")

    @app.post("/settings/password")
    def change_password(request: Request, old: str = Form(...), new: str = Form(...), new2: str = Form(...)):
        d = db()
        if not auth.verify_password(old, d.get_setting("password_hash", "")):
            return back(err="Altes Passwort falsch", to="/einstellungen")
        if new != new2:
            return back(err="Neue Passwörter stimmen nicht überein", to="/einstellungen")
        try:
            auth.set_password(d, new)
        except ValueError as exc:
            return back(err=str(exc), to="/einstellungen")
        return login_response(d)

    # ------------------------------------------------------------------ Logs
    @app.get("/jobs/{job_id}")
    def job_log(request: Request, job_id: int):
        job = db().get_job(job_id)
        if not job:
            raise HTTPException(404)
        from markupsafe import Markup, escape
        log_html = Markup(linkify_topics(str(escape(tail(job["log_path"], 400)))))
        return page(request, "job.html", job=job, log_html=log_html)

    return app


def run_web(settings: Settings, host: str = "0.0.0.0", port: int = 8080) -> None:
    import uvicorn

    uvicorn.run(create_app(settings), host=host, port=port, log_level="warning")
