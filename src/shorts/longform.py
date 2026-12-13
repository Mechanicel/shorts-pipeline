"""Langvideo 16:9 (ca. 10 min) aus einem Kapitel-Skript (YAML).

Ablauf: Medien (Pixabay, 24-h-Cache, gedrosselt) → Stimme je Einstellung (OpenAI-TTS, gecacht) →
Satzgrenzen per Stille-Erkennung → Grafik-Ebenen (PIL, Kanal-Design) → ffmpeg je Einstellung →
Verkettung + Lautheit −14 LUFS → Untertitel (SRT), Kapitelmarken, Beschreibung, Thumbnail.

Aufruf: python -m shorts.longform data/longform/<name>/script.yaml [--only-media] [--only-audio] [--shots 0-5]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import logging
import math
import re
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .backgrounds import _throttle, matches_query, pixabay_search
from .config import load_settings
from .merkliste import ICON_FONT, ICONS

log = logging.getLogger("longform")

W, H, FPS = 1920, 1080, 30
NAVY = (11, 31, 58)
NAVY2 = (20, 46, 82)
YELLOW = (255, 210, 63)
WHITE = (255, 255, 255)
GREY = (160, 172, 190)
FD = Path("/usr/share/fonts/opentype/montserrat")
F_BLACK, F_XB, F_BOLD, F_SEMI, F_MED = (FD / f"Montserrat-{n}.otf" for n in
                                         ("Black", "ExtraBold", "Bold", "SemiBold", "Medium"))
TAIL = 0.35          # Pause nach jeder Einstellung
CHAPTER_TAIL = 0.6   # längere Pause am Kapitelende
SPEED = 1.15         # Zielgruppe 55+ → ruhiger als Shorts (1.25), Ziel ≈ 10–11 min
FADE = 0.3
SLIDE = 26


def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def probe_duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).stdout
    return float(out.strip())


# ====================================================================== Medien
PIXABAY_IMAGES = "https://pixabay.com/api/"


def image_search(api_key: str, query: str, cache: Path) -> list[dict]:
    import time
    f = cache / f"lf_imgsearch_{hashlib.sha1(query.encode()).hexdigest()[:16]}.json"
    if f.exists() and time.time() - json.loads(f.read_text())["ts"] < 86400:
        return json.loads(f.read_text())["hits"]
    _throttle()
    r = httpx.get(PIXABAY_IMAGES, timeout=20, params={
        "key": api_key, "q": query, "image_type": "photo", "orientation": "horizontal",
        "safesearch": "true", "order": "popular", "per_page": 30, "min_width": 1280})
    r.raise_for_status()  # Fehlermeldung enthält den Key → nie loggen
    hits = r.json().get("hits", [])
    f.write_text(json.dumps({"ts": time.time(), "hits": hits}))
    return hits


def _download(url: str, out: Path) -> None:
    _throttle()
    with httpx.stream("GET", url, timeout=120, follow_redirects=True) as r:
        r.raise_for_status()
        with out.open("wb") as fh:
            for chunk in r.iter_bytes():
                fh.write(chunk)


def fetch_media(spec: dict, media_dir: Path, pool_dir: Path, api_key: str | None,
                want_video: set[str]) -> dict[str, dict]:
    """Je Schlüssel ein Foto (für unscharfe Hintergründe) und – falls gewünscht – ein Video (Vollbild-B-Roll)."""
    media_dir.mkdir(parents=True, exist_ok=True)
    index_f = media_dir / "index.json"
    index: dict[str, dict] = json.loads(index_f.read_text()) if index_f.exists() else {}
    used_ids = {v.get(k) for v in index.values() for k in ("photo_id", "video_id")}
    for key, m in spec.items():
        entry = index.setdefault(key, {})
        if m["kind"] == "pool":
            entry["video"] = str(pool_dir / m["file"])
            meta = json.loads((pool_dir / m["file"]).with_suffix(".json").read_text())
            entry["video_credit"] = meta.get("pageURL")
            continue
        q = m["q"]
        if api_key and "photo" not in entry:
            try:
                hits = [h for h in image_search(api_key, q, media_dir) if matches_query(h, q)
                        and h["id"] not in used_ids]
                if hits:
                    h = hits[0]
                    out = media_dir / f"img_{h['id']}.jpg"
                    if not out.exists():
                        _download(h["largeImageURL"], out)
                    entry.update(photo=str(out), photo_id=h["id"], photo_credit=h["pageURL"])
                    used_ids.add(h["id"])
                else:
                    log.warning("kein Foto für %s (%s)", key, q)
            except Exception as exc:  # noqa: BLE001
                log.warning("Foto %s: %s", key, type(exc).__name__)
        if api_key and key in want_video and "video" not in entry:
            try:
                hits = [h for h in pixabay_search(api_key, q, media_dir) if matches_query(h, q)
                        and h["id"] not in used_ids and h.get("duration", 0) >= 8]
                for h in hits:
                    vs = [v for v in h["videos"].values() if v.get("url") and v.get("height", 0) >= 1080
                          and v.get("width", 0) >= 1920 and v["width"] <= 3840]
                    if not vs:
                        continue
                    v = min(vs, key=lambda v: v["width"])
                    out = media_dir / f"vid_{h['id']}.mp4"
                    if not out.exists():
                        _download(v["url"], out)
                    entry.update(video=str(out), video_id=h["id"], video_credit=h["pageURL"])
                    used_ids.add(h["id"])
                    break
                else:
                    log.warning("kein Video für %s (%s)", key, q)
            except Exception as exc:  # noqa: BLE001
                log.warning("Video %s: %s", key, type(exc).__name__)
        index_f.write_text(json.dumps(index, indent=1))
    index_f.write_text(json.dumps(index, indent=1))
    return index


# ====================================================================== Audio
@dataclass
class Shot:
    idx: int
    chapter: int
    chapter_key: str
    chapter_name: str
    src: str
    bg: str
    v: dict
    say: list[str]
    last_in_chapter: bool
    audio: Path | None = None
    duration: float = 0.0
    starts: list[float] = field(default_factory=list)   # Satzanfänge relativ zur Einstellung
    ends: list[float] = field(default_factory=list)


def tts(shot: Shot, adir: Path, client, model: str, voice: str, instructions: str) -> None:
    text = " ".join(shot.say)
    h = hashlib.sha1(f"{model}|{voice}|{instructions}|{text}".encode()).hexdigest()[:12]
    raw = adir / f"s{shot.idx:03d}_{h}.wav"
    if not raw.exists():
        kw = dict(model=model, voice=voice, input=text, response_format="wav")
        if not model.startswith("tts-1"):
            kw["instructions"] = instructions
        with client.audio.speech.with_streaming_response.create(**kw) as resp:
            resp.stream_to_file(raw)
    fast = raw.with_name(raw.stem + f"_x{SPEED}.wav")
    if not fast.exists():
        # Stille am Anfang/Ende kappen, Tempo, 48 kHz
        run(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-af",
             "silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
             "silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
             f"atempo={SPEED},aresample=48000", "-ac", "1", str(fast)])
    shot.audio = fast
    speech = probe_duration(fast)
    shot.duration = speech + (CHAPTER_TAIL if shot.last_in_chapter else TAIL)
    shot.starts, shot.ends = sentence_times(fast, shot.say, speech)


def sentence_times(audio: Path, sentences: list[str], total: float) -> tuple[list[float], list[float]]:
    """Satzanfänge über die längsten Pausen; Rückfall: Verteilung nach Zeichen."""
    n = len(sentences)
    if n == 1:
        return [0.0], [total]
    err = subprocess.run(["ffmpeg", "-v", "info", "-i", str(audio), "-af", "silencedetect=noise=-38dB:d=0.16",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    sil = []
    for m in re.finditer(r"silence_start: ([\d.]+)[\s\S]*?silence_end: ([\d.]+)", err):
        s, e = float(m.group(1)), float(m.group(2))
        if 0.3 < s < total - 0.3:
            sil.append((s, e))
    # erwartete Grenzen nach Zeichenanteil; je Grenze die nächstgelegene Pause nehmen
    chars = [len(s) for s in sentences]
    tot = sum(chars)
    expected = [total * sum(chars[:i]) / tot for i in range(1, n)]
    starts = [0.0]
    ends = []
    for exp in expected:
        cands = [p for p in sil if p[1] > starts[-1] + 0.4]
        best = min(cands, key=lambda p: abs((p[0] + p[1]) / 2 - exp) - 0.8 * (p[1] - p[0]), default=None)
        if best and abs((best[0] + best[1]) / 2 - exp) < 2.5:
            ends.append(best[0])
            starts.append(best[1] - 0.05)
            sil.remove(best)
        else:
            ends.append(exp)
            starts.append(exp)
    ends.append(total)
    return starts, ends


# ====================================================================== Grafik
def _wrap(text: str, f: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if f.getlength(t) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit(text: str, path: Path, size: int, min_size: int, max_w: int) -> ImageFont.FreeTypeFont:
    while size > min_size and font(path, size).getlength(text) > max_w:
        size -= 4
    return font(path, size)


def _layer() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img)


def _shadow_panel(img: Image.Image, box: tuple[int, int, int, int], radius: int = 28,
                  fill=NAVY + (236,), accent: bool = True) -> None:
    x0, y0, x1, y1 = box
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 14, x1, y1 + 14), radius, fill=(0, 0, 0, 120))
    sh = sh.filter(ImageFilter.GaussianBlur(22))
    img.alpha_composite(sh)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(box, radius, fill=fill)
    if accent:
        d.rounded_rectangle((x0, y0, x1, y0 + 10), 5, fill=YELLOW + (255,))


def _icon(d: ImageDraw.ImageDraw, name: str | None, cx: int, cy: int, size: int, color=NAVY, circle=YELLOW) -> None:
    if not name:
        return
    if circle:
        r = int(size * 0.95)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=circle + (255,))
    d.text((cx, cy), chr(ICONS.get(name, ICONS["info"])), font=font(ICON_FONT, size), fill=color, anchor="mm")


def _pill(d: ImageDraw.ImageDraw, text: str, cx: int, y: int, size: int = 40) -> int:
    f = font(F_XB, size)
    tw = f.getlength(text)
    h = int(size * 1.75)
    d.rounded_rectangle((cx - tw / 2 - 32, y, cx + tw / 2 + 32, y + h), h // 2, fill=YELLOW + (255,))
    d.text((cx, y + h / 2), text, font=f, fill=NAVY, anchor="mm")
    return h


def _strike(d: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, f, fill, anchor: str = "ls") -> None:
    x, y = xy
    d.text((x, y), text, font=f, fill=fill, anchor=anchor)
    bb = d.textbbox((x, y), text, font=f, anchor=anchor)
    my = (bb[1] + bb[3]) / 2
    d.line((bb[0] - 6, my, bb[2] + 6, my), fill=(225, 80, 80, 255), width=max(4, f.size // 14))


PANEL = (300, 200, 1620, 900)


def layers_for(shot: Shot, outdir: Path) -> list[tuple[Path, int]]:
    """Gibt [(png, satzindex)] zurück; Ebene 0 erscheint ab 0 s."""
    v, t = shot.v, shot.v["type"]
    out: list[tuple[Image.Image, int]] = []
    at = list(v.get("at", []))

    def at_i(i: int, default: int = 0) -> int:
        return at[i] if i < len(at) else default

    cx = W // 2
    if t == "big":
        img, d = _layer()
        f_val = _fit(v["value"], F_BLACK, 210, 90, 940 if v.get("icon") else 1120)
        vb = f_val.getbbox(v["value"], anchor="ms")
        val_h = vb[3] - vb[1]
        f_lab = font(F_XB, 54)
        lines = _wrap(v["label"], f_lab, 1100)
        pill_h = int(40 * 1.75) if v.get("pill") else 0
        content = (pill_h + 44 if pill_h else 0) + val_h + 46 + len(lines) * 70 - 16
        ph = content + 2 * 72
        y0 = (H - ph) // 2 - 10
        _shadow_panel(img, (300, y0, 1620, y0 + ph))
        y = y0 + 72
        if pill_h:
            _pill(d, v["pill"], cx, y)
            y += pill_h + 44
        d.text((cx, y - vb[1]), v["value"], font=f_val, fill=YELLOW, anchor="ms")
        y += val_h + 46
        for line in lines:
            d.text((cx, y), line, font=f_lab, fill=WHITE, anchor="ma")
            y += 70
        if v.get("icon"):
            _icon(d, v["icon"], 300 + 90, y0 + 92, 44)
        out.append((img, 0))
    elif t == "compare":
        base, d = _layer()
        y0, y1 = 280, 790 if v.get("note") else 730
        _shadow_panel(base, (300, y0, 1620, y1))
        if v.get("icon"):
            _icon(d, v["icon"], 390, y0 + 92, 44)
        f_lab = _fit(v["label"], F_XB, 62, 40, 1050)
        d.text((cx + 40, y0 + 92), v["label"], font=f_lab, fill=WHITE, anchor="mm")
        base_y = y0 + 350
        f_old = _fit(v["old"], F_BLACK, 140, 60, 470)
        _strike(d, (640, base_y), v["old"], f_old, GREY + (255,), anchor="ms")
        out.append((base, at_i(0)))
        lay, d2 = _layer()
        f_new = _fit(v["new"], F_BLACK, 160, 70, 540)
        cap = f_new.getbbox("0", anchor="ms")
        d2.text((965, base_y + (cap[1] + cap[3]) / 2), "→", font=font(F_BLACK, 120), fill=YELLOW, anchor="mm")
        d2.text((1300, base_y), v["new"], font=f_new, fill=YELLOW, anchor="ms")
        if v.get("note"):
            d2.text((cx, base_y + 95), v["note"], font=font(F_SEMI, 44), fill=(215, 222, 232), anchor="mm")
        out.append((lay, at_i(1, 1)))
    elif t in ("rows", "calc"):
        rows = v.get("rows") if t == "rows" else v.get("lines")
        n = len(rows) + (1 if t == "calc" else 0)
        row_h = 118
        top = 250
        bottom = top + 150 + n * row_h + (60 if v.get("foot") else 0) + 40
        base, d = _layer()
        _shadow_panel(base, (300, top, 1620, bottom))
        d.text((380, top + 70), v["head"], font=_fit(v["head"], F_XB, 60, 40, 1160), fill=WHITE, anchor="lm")
        if v.get("foot"):
            d.text((380, bottom - 60), v["foot"], font=font(F_MED, 36), fill=GREY, anchor="lm")
        out.append((base, 0))
        y = top + 150
        for i, row in enumerate(rows):
            lay, dl = _layer()
            ymid = y + row_h // 2
            dl.line((380, y, 1540, y), fill=(255, 255, 255, 40), width=2)
            if t == "rows":
                label, old, new = row
                f_n = _fit(new, F_BLACK, 76, 40, 520 if old else 600)
                used = f_n.getlength(new) + (font(F_BOLD, 54).getlength(old) + 110 if old else 0)
                f_l = _fit(label, F_SEMI, 52, 34, int(1160 - used - 50))
                dl.text((380, ymid), label, font=f_l, fill=WHITE, anchor="lm")
                dl.text((1540, ymid + 2), new, font=f_n, fill=YELLOW, anchor="rm")
                if old:
                    nw = f_n.getlength(new)
                    f_o = font(F_BOLD, 54)
                    ox = 1540 - nw - 70 - f_o.getlength(old)
                    _strike(dl, (ox, ymid + 20), old, f_o, GREY + (255,))
                    dl.text((1540 - nw - 35, ymid), "→", font=font(F_BLACK, 50), fill=YELLOW, anchor="mm")
            else:
                label, val = row
                f_v = _fit(val, F_BLACK, 66, 36, 640) if val else None
                free = 1160 - (f_v.getlength(val) + 50 if val else 0)
                dl.text((380, ymid), label, font=_fit(label, F_SEMI, 50, 32, int(free)), fill=WHITE, anchor="lm")
                if val:
                    dl.text((1540, ymid), val, font=f_v, fill=WHITE, anchor="rm")
            out.append((lay, at_i(i + (0 if t == "rows" else 0), i)))
            y += row_h
        if t == "calc":
            lay, dl = _layer()
            label, val = v["result"]
            dl.rounded_rectangle((360, y + 10, 1560, y + row_h - 4), 18, fill=YELLOW + (255,))
            dl.text((400, y + row_h // 2 + 3), label, font=font(F_XB, 50), fill=NAVY, anchor="lm")
            dl.text((1520, y + row_h // 2 + 3), val, font=font(F_BLACK, 72), fill=NAVY, anchor="rm")
            out.append((lay, at_i(len(rows), len(rows))))
    elif t == "list":
        items = v["items"]
        row_h = 112 if len(items) <= 4 else 100
        top = 230 if len(items) <= 4 else 190
        bottom = top + 150 + len(items) * row_h + 30
        base, d = _layer()
        _shadow_panel(base, (300, top, 1620, bottom))
        d.text((380, top + 72), v["head"], font=_fit(v["head"], F_XB, 60, 40, 1160), fill=WHITE, anchor="lm")
        out.append((base, 0))
        y = top + 150
        for i, it in enumerate(items):
            lay, dl = _layer()
            ymid = y + row_h // 2
            if v.get("numbered"):
                dl.ellipse((380, ymid - 34, 448, ymid + 34), fill=YELLOW + (255,))
                dl.text((414, ymid + 2), str(i + 1), font=font(F_BLACK, 40), fill=NAVY, anchor="mm")
            else:
                _icon(dl, it.get("icon"), 414, ymid, 34)
            f_t = font(F_SEMI, 50)
            lines = _wrap(it["text"], f_t, 1040)
            if len(lines) > 1:
                f_t = font(F_SEMI, 40)
                lines = _wrap(it["text"], f_t, 1040)[:2]
            ly = ymid - (len(lines) - 1) * 24
            for ln in lines:
                dl.text((490, ly), ln, font=f_t, fill=WHITE, anchor="lm")
                ly += 48
            out.append((lay, at_i(i, i)))
            y += row_h
    elif t == "title":
        img, d = _layer()
        d.rectangle((0, 0, W, H), fill=NAVY + (150,))
        num = str(v["num"])
        d.ellipse((cx - 95, 230, cx + 95, 420), fill=YELLOW + (255,))
        d.text((cx, 327), num, font=font(F_BLACK, 120), fill=NAVY, anchor="mm")
        out.append((img, 0))
        lay, dl = _layer()
        f_t = _fit(v["title"], F_BLACK, 130, 70, 1600)
        dl.text((cx, 560), v["title"], font=f_t, fill=WHITE, anchor="mm")
        dl.rounded_rectangle((cx - 120, 650, cx + 120, 662), 6, fill=YELLOW + (255,))
        dl.text((cx, 730), v.get("sub", ""), font=font(F_SEMI, 50), fill=(225, 232, 242), anchor="mm")
        out.append((lay, 0))
    elif t == "hero":
        img, d = _layer()
        d.rectangle((0, 0, W, H), fill=NAVY + (165,))
        d.text((cx, 330), v.get("kicker", ""), font=font(F_XB, 40), fill=YELLOW, anchor="mm")
        f_t = _fit(v["title"], F_BLACK, 140, 70, 1700)
        d.text((cx, 480), v["title"], font=f_t, fill=WHITE, anchor="mm")
        out.append((img, 0))
        lay, dl = _layer()
        f_s = _fit(v.get("sub", ""), F_XB, 70, 40, 1600)
        tw = f_s.getlength(v.get("sub", ""))
        dl.rounded_rectangle((cx - tw / 2 - 40, 590, cx + tw / 2 + 40, 700), 20, fill=YELLOW + (255,))
        dl.text((cx, 647), v.get("sub", ""), font=f_s, fill=NAVY, anchor="mm")
        out.append((lay, min(1, len(shot.say) - 1)))
    elif t == "broll":
        img, d = _layer()
        f_c = _fit(v["caption"], F_XB, 60, 40, 1300)
        tw = int(f_c.getlength(v["caption"]))
        x0, y0 = 100, 850
        _shadow_panel(img, (x0, y0, x0 + tw + 110, y0 + 120), radius=16, fill=NAVY + (235,), accent=False)
        d.rectangle((x0, y0, x0 + 14, y0 + 120), fill=YELLOW + (255,))
        d.text((x0 + 60, y0 + 62), v["caption"], font=f_c, fill=WHITE, anchor="lm")
        out.append((img, 0))
    else:
        raise ValueError(f"unbekannter Typ {t}")

    paths = []
    for i, (img, sent) in enumerate(out):
        p = outdir / f"s{shot.idx:03d}_l{i}.png"
        img.save(p)
        paths.append((p, min(sent, len(shot.say) - 1)))
    return paths


def chrome_layer(shot: Shot, chapters: list[dict], outdir: Path) -> Path:
    """Kapitel-Chip oben links, Kanalname oben rechts, Fortschritt unten, Quelle."""
    img, d = _layer()
    numbered = [c for c in chapters if c["key"] not in ("intro", "outro")]
    t = shot.v["type"]
    if shot.chapter_key not in ("intro", "outro") and t not in ("title",):
        num = next(i for i, c in enumerate(numbered, 1) if c["key"] == shot.chapter_key)
        label = f"{shot.chapter_name}"
        f = font(F_XB, 30)
        tw = f.getlength(label)
        d.rounded_rectangle((48, 40, 48 + 64 + tw + 36, 100), 30, fill=NAVY + (225,))
        d.ellipse((54, 46, 102, 94), fill=YELLOW + (255,))
        d.text((78, 71), str(num), font=font(F_BLACK, 28), fill=NAVY, anchor="mm")
        d.text((116, 71), label, font=f, fill=WHITE, anchor="lm")
    if t not in ("hero",):
        d.text((W - 48, 70), "Was ändert sich für dich?", font=font(F_BOLD, 28), fill=(255, 255, 255, 190), anchor="rm")
    # Fortschritt: ein Segment je Kapitel
    gap, x, y = 8, 48, H - 22
    seg = (W - 96 - gap * (len(numbered) - 1)) / len(numbered)
    cur = next((i for i, c in enumerate(numbered) if c["key"] == shot.chapter_key), -1 if shot.chapter_key == "intro" else len(numbered))
    for i in range(len(numbered)):
        col = YELLOW + (255,) if i <= cur else (255, 255, 255, 70)
        d.rounded_rectangle((x, y, x + seg, y + 8), 4, fill=col)
        x += seg + gap
    if shot.src and t not in ("title", "hero", "broll"):
        d.text((48, H - 50), shot.src, font=font(F_MED, 26), fill=(255, 255, 255, 175), anchor="lm")
    p = outdir / f"s{shot.idx:03d}_chrome.png"
    img.save(p)
    return p


# ====================================================================== Render je Einstellung
def bg_input(entry: dict, prefer_video: bool, seed: int, dur: float) -> tuple[list[str], str, bool]:
    """ffmpeg-Eingabe + Filter für den Hintergrund. Gibt (args, filter, ist_video) zurück."""
    if (prefer_video or not entry.get("photo")) and entry.get("video"):
        vd = probe_duration(Path(entry["video"]))
        off = (seed * 7.3) % max(0.1, vd - min(vd, dur) - 0.1) if vd > dur + 1 else 0
        return (["-ss", f"{off:.2f}", "-stream_loop", "-1", "-i", entry["video"]],
                f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1", True)
    if entry.get("photo"):
        # langsamer Schwenk; auf 1.15-facher Größe, Richtung wechselt je Einstellung
        sx = int(W * 1.15)
        sy = int(H * 1.15)
        direction = "(iw-ow)*t/{d}" if seed % 2 == 0 else "(iw-ow)*(1-t/{d})"
        return (["-loop", "1", "-framerate", str(FPS), "-i", entry["photo"]],
                f"scale={sx}:{sy}:force_original_aspect_ratio=increase,crop={sx}:{sy},"
                f"crop={W}:{H}:x='{direction.format(d=dur)}':y='(ih-oh)/2',setsar=1", False)
    return (["-f", "lavfi", "-i", f"color=c=0x0B1F3A:s={W}x{H}:r={FPS}"], "setsar=1", False)


RENDER_VERSION = 1   # bei Änderungen an Filterkette/Kodierung erhöhen → alles neu


def shot_key(shot: Shot, layers: list[tuple[Path, int]], chrome: Path) -> str:
    """Cache-Schlüssel aus dem Inhalt der Grafik-Ebenen (nicht dem Code) → nur Geändertes neu rendern."""
    h = hashlib.sha1()
    for p, sent in layers:
        h.update(p.read_bytes())
        h.update(f"{sent}:{shot.starts[sent]:.3f}".encode())
    h.update(chrome.read_bytes())
    h.update(json.dumps([RENDER_VERSION, shot.v["type"], shot.bg, shot.duration, str(shot.audio)]).encode())
    return h.hexdigest()


def render_shot(shot: Shot, media: dict, chapters: list[dict], wdir: Path, whoosh: Path | None) -> Path:
    out = wdir / f"shot_{shot.idx:03d}.mp4"
    stamp = wdir / f"shot_{shot.idx:03d}.json"
    layers = layers_for(shot, wdir)
    chrome = chrome_layer(shot, chapters, wdir)
    key = shot_key(shot, layers, chrome)
    if out.exists() and stamp.exists() and json.loads(stamp.read_text()).get("key") == key:
        return out
    t = shot.v["type"]
    dur = shot.duration
    entry = media.get(shot.bg, {})
    args, bgf, _ = bg_input(entry, prefer_video=(t == "broll" or not entry.get("photo")), seed=shot.idx, dur=dur)
    inputs = args[:]
    if t in ("broll",):
        bg_chain = f"[0:v]{bgf},eq=brightness=-0.03:saturation=1.05[bg]"
    elif t in ("title", "hero"):
        bg_chain = f"[0:v]{bgf},eq=brightness=-0.06[bg]"
    else:
        # ruhiger, unscharfer, abgedunkelter Hintergrund hinter den Karten
        bg_chain = (f"[0:v]{bgf},scale=480:270,gblur=sigma=6,scale={W}:{H},"
                    f"eq=brightness=-0.12:saturation=0.8[bg]")
    filters = [bg_chain]
    n_in = 1
    last = "bg"
    for i, (png, sent) in enumerate(layers):
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 0.5:.3f}", "-i", str(png)]
        st = max(0.0, shot.starts[sent] - 0.05) if sent > 0 else 0.0
        if t in ("hero", "title") and i == 0:
            st = 0.0
        filters.append(f"[{n_in}:v]format=rgba,fade=t=in:st={st:.2f}:d={FADE}:alpha=1[l{i}]")
        y = f"if(lt(t,{st:.2f}),{SLIDE},if(lt(t,{st + FADE:.2f}),{SLIDE}*(1-(t-{st:.2f})/{FADE}),0))"
        filters.append(f"[{last}][l{i}]overlay=x=0:y='{y}':eval=frame[o{i}]")
        last = f"o{i}"
        n_in += 1
    inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 0.5:.3f}", "-i", str(chrome)]
    filters.append(f"[{last}][{n_in}:v]overlay=0:0,format=yuv420p[v]")
    n_in += 1
    inputs += ["-i", str(shot.audio)]
    a_idx = n_in
    n_in += 1
    if whoosh and t == "title":
        inputs += ["-i", str(whoosh)]
        filters.append(f"[{a_idx}:a]adelay=350|350,apad[voice];[{n_in}:a]volume=0.35[w];"
                       f"[voice][w]amix=inputs=2:duration=first:normalize=0[a]")
        # Titelkarten: Sprache setzt 0,35 s nach dem Wusch ein
    else:
        filters.append(f"[{a_idx}:a]apad[a]")
    cmd = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(filters),
           "-map", "[v]", "-map", "[a]", "-t", f"{dur + (0.35 if whoosh and t == 'title' else 0):.3f}",
           "-r", str(FPS), "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(out)]
    run(cmd)
    stamp.write_text(json.dumps({"key": key}))
    return out


def make_whoosh(path: Path) -> Path:
    if not path.exists():
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=0.7:c=pink:a=0.5:r=48000",
             "-af", "highpass=f=300,lowpass=f=3500,afade=t=in:d=0.35,afade=t=out:st=0.35:d=0.35,"
             "volume=0.5", "-ac", "2", str(path)])
    return path


# ====================================================================== Untertitel, Kapitel, Thumbnail
def fmt_srt(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write_srt(shots: list[Shot], offsets: list[float], path: Path) -> None:
    cues = []
    for sh, off in zip(shots, offsets):
        for s, a, b in zip(sh.say, sh.starts, sh.ends):
            parts = textwrap.wrap(s, 84) if len(s) > 84 else [s]
            span = b - a
            tot = sum(len(p) for p in parts)
            t0 = a
            for p in parts:
                t1 = t0 + span * len(p) / tot
                cues.append((off + t0, off + t1, "\n".join(textwrap.wrap(p, 42))))
                t0 = t1
    path.write_text("\n".join(f"{i}\n{fmt_srt(a)} --> {fmt_srt(b)}\n{txt}\n" for i, (a, b, txt) in enumerate(cues, 1)),
                    encoding="utf-8")


THUMB_DEFAULT = {"pill": "AB 1. JANUAR", "big": "2027", "lines": ["Das ändert sich", "für Rentner"],
                 "badge": "+ Checkliste"}


def thumbnail(photo: str | None, path: Path, text: dict | None = None) -> None:
    """Thumbnail 1280×720; Texte aus `thumbnail_text` im Skript (pill, big, lines, badge), sonst Rentner-2027-Text."""
    tx = {**THUMB_DEFAULT, **(text or {})}
    tw, th = 1280, 720
    img = Image.new("RGB", (tw, th), NAVY)
    if photo:
        p = Image.open(photo).convert("RGB")
        scale = max(760 / p.width, th / p.height)
        p = p.resize((int(p.width * scale), int(p.height * scale)))
        p = p.crop(((p.width - 760) // 2, (p.height - th) // 2, (p.width - 760) // 2 + 760, (p.height - th) // 2 + th))
        img.paste(p, (tw - 760, 0))
        grad = Image.new("L", (760, th))
        gd = ImageDraw.Draw(grad)
        for x in range(760):
            gd.line((x, 0, x, th), fill=int(255 * max(0, 1 - x / 420)))
        navy = Image.new("RGB", (760, th), NAVY)
        img.paste(navy, (tw - 760, 0), grad)
    d = ImageDraw.Draw(img)
    f_p = font(F_XB, 40)
    d.rounded_rectangle((60, 60, 60 + f_p.getlength(tx["pill"]) + 56, 128), 34, fill=YELLOW)
    d.text((88, 94), tx["pill"], font=f_p, fill=NAVY, anchor="lm")
    d.text((50, 150), tx["big"], font=_fit(tx["big"], F_BLACK, 250, 120, 1180), fill=YELLOW, anchor="la")
    for i, line in enumerate(tx["lines"][:2]):
        d.text((62, 445 + i * 85), line, font=_fit(line, F_BLACK, 76, 48, 1150), fill=WHITE, anchor="la")
    if tx.get("badge"):
        f_b = font(F_XB, 36)
        lab = tx["badge"]
        d.rounded_rectangle((62, 635, 62 + f_b.getlength(lab) + 44, 690), 12, fill=WHITE)
        d.text((84, 663), lab, font=f_b, fill=NAVY, anchor="lm")
    img.save(path, quality=95)


# ====================================================================== Upload
def upload(wdir: Path, doc: dict, when: str, channel_key: str = "de") -> dict:
    """Privat hochladen mit publishAt (Europe/Berlin), danach Thumbnail und Untertitel. Einmalig (upload.json)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    from .config import load_channels
    from .upload import upload_with_retry, youtube_client

    state_f = wdir / "upload.json"
    state = json.loads(state_f.read_text()) if state_f.exists() else {}
    channel = load_channels()[channel_key]
    yt = youtube_client(channel)
    if not state.get("video_id"):
        local = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("Europe/Berlin"))
        if local <= datetime.now(ZoneInfo("Europe/Berlin")):
            raise SystemExit("Termin liegt in der Vergangenheit")
        publish_at = local.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        desc = (wdir / "description.txt").read_text(encoding="utf-8").replace("<", "").replace(">", "")
        body = {
            "snippet": {"title": doc["title"][:100], "description": desc[:5000], "tags": doc.get("tags", [])[:30],
                        "categoryId": channel.youtube_category_id, "defaultLanguage": channel.language,
                        "defaultAudioLanguage": channel.language},
            "status": {"privacyStatus": "private", "publishAt": publish_at, "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": channel.contains_synthetic_media},
        }
        state["video_id"] = upload_with_retry(yt, str(wdir / "final.mp4"), body)
        state["publish_at"] = publish_at
        state_f.write_text(json.dumps(state, indent=1))
        log.info("hochgeladen: %s, Termin %s", state["video_id"], publish_at)
    vid = state["video_id"]
    if not state.get("thumbnail"):
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(wdir / "thumbnail.jpg"),
                                                                       mimetype="image/jpeg")).execute()
            state["thumbnail"] = "ok"
        except HttpError as exc:
            state["thumbnail"] = f"Fehler {exc.resp.status}: {exc.reason}"
    if not state.get("captions"):
        try:
            yt.captions().insert(part="snippet", body={"snippet": {
                "videoId": vid, "language": channel.language, "name": "Deutsch", "isDraft": False}},
                media_body=MediaFileUpload(str(wdir / "captions.srt"), mimetype="application/octet-stream")).execute()
            state["captions"] = "ok"
        except HttpError as exc:
            state["captions"] = f"Fehler {exc.resp.status}: {exc.reason}"
    state_f.write_text(json.dumps(state, indent=1))
    return state


# ====================================================================== Hauptablauf
def build_shots(doc: dict) -> list[Shot]:
    shots, idx = [], 0
    for ci, ch in enumerate(doc["chapters"]):
        for si, s in enumerate(ch["shots"]):
            shots.append(Shot(idx=idx, chapter=ci, chapter_key=ch["key"], chapter_name=ch["name"],
                              src=ch.get("src", ""), bg=s["bg"], v=s["v"], say=s["say"],
                              last_in_chapter=si == len(ch["shots"]) - 1))
            idx += 1
    return shots


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "openai"):   # Request-URLs enthalten den Pixabay-Key → nie loggen
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser()
    ap.add_argument("script")
    ap.add_argument("--only-media", action="store_true")
    ap.add_argument("--only-audio", action="store_true")
    ap.add_argument("--shots", help="z. B. 0-5 (nur diese Einstellungen rendern, kein Gesamtvideo)")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--assemble", action="store_true", help="nur vorhandene Einstellungen zusammensetzen")
    ap.add_argument("--upload", metavar="'JJJJ-MM-TT HH:MM'", help="fertiges Video privat mit Termin hochladen ('auto' = Standardtermin)")
    a = ap.parse_args()

    script = Path(a.script)
    wdir = script.parent
    doc = yaml.safe_load(script.read_text(encoding="utf-8"))
    settings = load_settings()
    if a.upload:
        when = a.upload
        if when == "auto":  # Standardtermin aus den Einstellungen (So 15:30, Ausweich Di/Do), nächster freier
            from datetime import datetime, timezone

            from .config import get_channel
            from .db import Database
            from .web.schedule import load_schedule, longform_taken, next_longform_slots
            plan = load_schedule(Database(settings.db_path), get_channel("de"))["plan"]
            slots = next_longform_slots(plan, datetime.now(timezone.utc), longform_taken(settings.data_dir))
            if not slots:
                raise SystemExit("Kein freier Langvideo-Termin gefunden")
            when = slots[0].strftime("%Y-%m-%d %H:%M")
            log.info("Standardtermin: %s", when)
        print(json.dumps(upload(wdir, doc, when), indent=1))
        return
    shots = build_shots(doc)

    want_video = {s.bg for s in shots if s.v["type"] == "broll"} | set(doc.get("video_keys", []))
    media = fetch_media(doc["media"], wdir / "media", settings.data_dir / "backgrounds" / "pixabay",
                        settings.pixabay_api_key, want_video)
    missing = sorted({s.bg for s in shots if not (media.get(s.bg, {}).get("photo") or media.get(s.bg, {}).get("video"))})
    if missing:
        log.warning("ohne Medien (Navy-Fläche): %s", missing)
    if a.only_media:
        return

    from openai import OpenAI
    client = OpenAI(api_key=settings.openai_api_key, max_retries=3)
    adir = wdir / "audio"
    adir.mkdir(exist_ok=True)
    with cf.ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda s: tts(s, adir, client, settings.openai_tts_model, settings.openai_tts_voice,
                                  doc["voice_instructions"]), shots))
    total = sum(s.duration for s in shots)
    log.info("Sprechzeit gesamt: %.1f s (%d:%02d)", total, int(total // 60), int(total % 60))
    if a.only_audio:
        return

    rdir = wdir / "render"
    rdir.mkdir(exist_ok=True)
    whoosh = make_whoosh(rdir / "whoosh.wav")
    sel = shots
    if a.shots:
        lo, _, hi = a.shots.partition("-")
        sel = [s for s in shots if int(lo) <= s.idx <= int(hi or lo)]
    if a.assemble:
        sel = []
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(render_shot, s, media, doc["chapters"], rdir, whoosh): s for s in sel}
        for f in cf.as_completed(futs):
            f.result()
            log.info("Einstellung %d fertig", futs[f].idx)
    if a.shots:
        return

    # Verketten (gleiche Kodierparameter → copy), danach Lautheit
    lst = rdir / "concat.txt"
    lst.write_text("".join(f"file '{(rdir / f'shot_{s.idx:03d}.mp4').resolve()}'\n" for s in shots))
    joined = rdir / "joined.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    final = wdir / "final.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(joined), "-c:v", "copy", "-af",
         "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
         "-movflags", "+faststart", str(final)])

    # echte Längen der Einstellungen (inkl. Wusch-Vorlauf) für Untertitel und Kapitel
    offsets, t = [], 0.0
    for s in shots:
        d = probe_duration(rdir / f"shot_{s.idx:03d}.mp4")
        lead = 0.35 if s.v["type"] == "title" else 0.0
        offsets.append(t + lead)
        t += d
    write_srt(shots, offsets, wdir / "captions.srt")
    chap_lines, seen = [], set()
    for s, off in zip(shots, offsets):
        if s.chapter_key in seen:
            continue
        seen.add(s.chapter_key)
        start = 0 if not chap_lines else off - (0.35 if s.v["type"] == "title" else 0)
        label = {"intro": "Darum geht's", "outro": "Quellen und Abschluss"}.get(s.chapter_key)
        if not label:
            title_v = next(x.v for x in shots if x.chapter_key == s.chapter_key and x.v["type"] == "title")
            label = f"{title_v['title']}: {title_v.get('sub', '')}"
        chap_lines.append(f"{int(start // 60)}:{int(start % 60):02d} {label}")
    credits = sorted({m.get(k) for key in {s.bg for s in shots} for m in [media.get(key, {})]
                      for k in ("photo_credit", "video_credit") if m.get(k)})
    (wdir / "chapters.txt").write_text("\n".join(chap_lines) + "\n", encoding="utf-8")
    (wdir / "credits.txt").write_text("\n".join(credits) + "\n", encoding="utf-8")
    thumbnail(media.get(doc.get("thumbnail_bg", "seniors"), {}).get("photo"), wdir / "thumbnail.jpg",
              doc.get("thumbnail_text"))
    log.info("fertig: %s (%.1f s)", final, probe_duration(final))


if __name__ == "__main__":
    main()
