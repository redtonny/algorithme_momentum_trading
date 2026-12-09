"""Courbes SVG calculées côté serveur (page Backtest).

Chaque graphique a un seul axe vertical ; les deux séries partagent la même échelle.
"""
from __future__ import annotations

import math
from datetime import date
from typing import Callable, Dict, List, Sequence

WIDTH, HEIGHT = 1000, 300
LEFT, RIGHT, TOP, BOTTOM = 72, 118, 14, 30
MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def _nice_step(span: float, target_ticks: int = 5) -> float:
    raw = span / max(target_ticks, 1)
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * magnitude:
            return factor * magnitude
    return 10 * magnitude


def _ticks(low: float, high: float) -> List[float]:
    if high == low:
        high, low = high + 1, low - 1
    step = _nice_step(high - low)
    start = math.floor(low / step) * step
    ticks = []
    value = start
    while value <= high + step * 0.5:
        ticks.append(round(value, 10))
        value += step
    return ticks


def _x_ticks(dates: Sequence[date]) -> List[Dict]:
    first, last = dates[0], dates[-1]
    span_years = (last - first).days / 365.25
    ticks = []
    if span_years > 3:
        every = 2 if span_years > 12 else 1
        for year in range(first.year + 1, last.year + 1):
            if (year - first.year - 1) % every == 0:
                ticks.append((date(year, 1, 1), str(year)))
    else:
        year, month = first.year, first.month
        while True:
            month += 3 - (month - 1) % 3
            if month > 12:
                year, month = year + 1, month - 12
            day = date(year, month, 1)
            if day > last:
                break
            ticks.append((day, f"{MONTHS[month - 1]} {year}"))
    return ticks


def line_chart(
    dates: Sequence[date],
    series: List[Dict],
    y_format: Callable[[float], str],
    end_format: Callable[[float], str],
) -> Dict:
    """series : [{"key", "label", "values"}] -> géométrie prête pour le gabarit."""
    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM
    all_values = [v for s in series for v in s["values"]]
    ticks = _ticks(min(all_values), max(all_values))
    low, high = ticks[0], ticks[-1]
    origin, span_days = dates[0].toordinal(), max((dates[-1] - dates[0]).days, 1)

    def x(day):
        return LEFT + (day.toordinal() - origin) / span_days * plot_w

    def y(value):
        return TOP + (high - value) / (high - low) * plot_h

    xs = [round(x(day), 1) for day in dates]
    lines = []
    for item in series:
        ys = [round(y(v), 1) for v in item["values"]]
        path = "M" + " L".join(f"{px},{py}" for px, py in zip(xs, ys))
        lines.append(
            {
                "key": item["key"],
                "label": item["label"],
                "path": path,
                "end_x": xs[-1],
                "end_y": ys[-1],
                "end_text": end_format(item["values"][-1]),
            }
        )

    # Étiquettes de fin : seulement si elles ne se chevauchent pas (sinon légende + infobulle).
    ends = sorted(line["end_y"] for line in lines)
    show_end_labels = all(b - a >= 30 for a, b in zip(ends, ends[1:]))

    return {
        "width": WIDTH,
        "height": HEIGHT,
        "left": LEFT,
        "right": WIDTH - RIGHT,
        "top": TOP,
        "bottom": HEIGHT - BOTTOM,
        "y_ticks": [{"y": round(y(t), 1), "label": y_format(t)} for t in ticks],
        "x_ticks": [{"x": round(x(day), 1), "label": label} for day, label in _x_ticks(dates)],
        "lines": lines,
        "show_end_labels": show_end_labels,
        "xs": xs,
    }


def compact_money(value: float) -> str:
    """200000 -> « 200 k$ », 1250000 -> « 1,25 M$ »"""
    if abs(value) >= 1_000_000:
        text = f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return text.replace(".", ",") + " M$"
    if abs(value) >= 10_000:
        text = f"{value / 1_000:.1f}".rstrip("0").rstrip(".")
        return text.replace(".", ",") + " k$"
    return f"{value:,.0f}".replace(",", " ") + " $"


def percent(value: float, decimals: int = 0) -> str:
    sign = "−" if value < 0 else ""
    return f"{sign}{abs(value) * 100:.{decimals}f}".replace(".", ",") + " %"
