"""Themen-Score 0–100 (Auftrag 13.12.2026): Vorhersage vor dem Skript, Kalibrierung gegen Ergebnis.

Kriterien je 0–5, gewichtet (Summe der Gewichte 19 → max. 95 Rohpunkte → 100):
Reibung ×4 · Kommentar-Potenzial ×4 · Hook ×3 · Zielgruppe ×3 · persönlicher Einsatz ×2 · Verständlichkeit ×2 ·
Teilbarkeit ×1. Abzüge: gleiches Themenfeld in den letzten 7 Tagen −15; Dublette (60 Tage) oder kein Stichtag/keine
Quelle → raus (Score bleibt zur Auswertung gespeichert, `excluded` nennt den Grund).

Gespeichert in topics.score (Zahl als Text) und topics.score_json (Einzelwerte, Gewichte, Abzug, Begründung).
Kalibrierung: Score gegen „angesehen vs. weggewischt“ und gegen Kommentare je 1.000 Aufrufe; ab MIN_REGRESSION
Videos mit Wert schlägt eine lineare Regression neue Gewichte vor (nur Anzeige, übernommen wird von Hand).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

CRITERIA: list[tuple[str, str, int]] = [
    ("reibung", "Reibung/Kritik", 4),
    ("kommentar", "Kommentar-Potenzial", 4),
    ("hook", "Hook-Potenzial", 3),
    ("zielgruppe", "Zielgruppe", 3),
    ("einsatz", "Persönlicher Einsatz", 2),
    ("verstaendlich", "Verständlichkeit", 2),
    ("teilbar", "Teilbarkeit", 1),
]
KEYS = [k for k, _, _ in CRITERIA]
DEFAULT_WEIGHTS = {k: w for k, _, w in CRITERIA}
FIELD_PENALTY = 15
MIN_REGRESSION = 30


def compute(values: dict[str, int], penalty: int = 0, weights: dict[str, float] | None = None) -> int:
    """Rohpunkte / Maximum × 100 − Abzug, auf 0–100 begrenzt."""
    w = weights or DEFAULT_WEIGHTS
    for k in KEYS:
        if not 0 <= int(values.get(k, 0)) <= 5:
            raise ValueError(f"{k} muss 0–5 sein, ist {values.get(k)}")
    raw = sum(int(values.get(k, 0)) * w[k] for k in KEYS)
    top = sum(5 * w[k] for k in KEYS)
    return max(0, min(100, round(raw / top * 100) - int(penalty)))


def parse_values(text: str) -> dict[str, int]:
    """'5,5,5,5,5,3,4' oder '5555534' (Reihenfolge wie CRITERIA) → dict."""
    digits = [int(x) for x in (text.split(",") if "," in text else list(text.strip()))]
    if len(digits) != len(KEYS):
        raise ValueError(f"{len(KEYS)} Werte erwartet (R K H Z E V T), bekommen: {text}")
    return dict(zip(KEYS, digits))


def save(db, topic_id: int, values: dict[str, int], penalty: int = 0, reason: str = "",
         excluded: str = "") -> int:
    score = compute(values, penalty)
    data = {"values": values, "weights": DEFAULT_WEIGHTS, "penalty": penalty, "reason": reason,
            "excluded": excluded, "version": 1}
    db.update_fields(topic_id, score=str(score), score_json=json.dumps(data, ensure_ascii=False))
    return score


def details(topic) -> dict | None:
    try:
        return json.loads(topic.score_json) if topic.score_json else None
    except ValueError:
        return None


def short_values(topic) -> str:
    d = details(topic)
    return " ".join(str(d["values"].get(k, "–")) for k in KEYS) if d else ""


# ------------------------------------------------------------------ Kalibrierung
@dataclass
class Point:
    topic_id: int
    title: str
    score: int
    values: dict[str, int]
    viewed: float | None          # angesehen vs. weggewischt in %
    comments_per_1000: float | None
    views: int | None


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gauß-Elimination mit Teilpivot (kleine Systeme, ohne numpy)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-9:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


def regression_weights(points: list[Point], target: str, ridge: float = 1.0) -> dict[str, float] | None:
    """Lineare Regression (Ridge, mit Achsenabschnitt) der Zielgröße auf die 7 Einzelwerte → Gewichte, auf Summe 19
    skaliert, negative auf 0. None, wenn zu wenige Videos mit Wert."""
    rows = [(p.values, getattr(p, target)) for p in points if getattr(p, target) is not None]
    if len(rows) < MIN_REGRESSION:
        return None
    k = len(KEYS) + 1
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for vals, y in rows:
        x = [1.0] + [float(vals.get(key, 0)) for key in KEYS]
        for i in range(k):
            xty[i] += x[i] * y
            for j in range(k):
                xtx[i][j] += x[i] * x[j]
    for i in range(1, k):
        xtx[i][i] += ridge
    beta = _solve(xtx, xty)
    if beta is None:
        return None
    coef = [max(0.0, c) for c in beta[1:]]
    total = sum(coef)
    if total == 0:
        return None
    scale = sum(DEFAULT_WEIGHTS.values()) / total
    return {key: round(c * scale, 1) for key, c in zip(KEYS, coef)}


def calibration(db, channel: str, stats: dict[int, dict]) -> dict:
    """Score gegen Ergebnis für veröffentlichte Videos mit gespeichertem Score."""
    from .db import Status
    points = []
    for t in db.by_status(Status.HOCHGELADEN, channel):
        if t.yt_visibility != "öffentlich" or not t.score:
            continue
        d = details(t) or {}
        st = stats.get(t.id, {})
        views = st.get("views")
        comments = st.get("comments")
        cpk = (comments / views * 1000) if views and comments is not None else None
        points.append(Point(t.id, (t.script or {}).get("title", t.title), int(t.score), d.get("values", {}),
                            float(t.yt_viewed_rate) if t.yt_viewed_rate else None, cpk, views))
    points.sort(key=lambda p: -p.score)
    with_viewed = [p for p in points if p.viewed is not None]
    with_cpk = [p for p in points if p.comments_per_1000 is not None]
    return {
        "points": points,
        "r_viewed": pearson([p.score for p in with_viewed], [p.viewed for p in with_viewed]),
        "r_comments": pearson([p.score for p in with_cpk], [p.comments_per_1000 for p in with_cpk]),
        "n_viewed": len(with_viewed), "n_comments": len(with_cpk), "min_regression": MIN_REGRESSION,
        "weights_viewed": regression_weights(points, "viewed"),
        "weights_comments": regression_weights(points, "comments_per_1000"),
        "criteria": CRITERIA,
    }
