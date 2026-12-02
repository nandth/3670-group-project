"""Grouped bar charts as standalone SVG files, using only the standard library.

SVG opens in any browser and can be inserted into PowerPoint or Google
Slides directly (Insert -> Pictures), and it stays sharp at any size.
"""

import math
from typing import Dict, List, Optional
from xml.sax.saxutils import escape

# Categorical slots 1-2 of a colour-blind-safe palette: blue, then orange.
SERIES_COLORS = ["#257de0", "#f47230"]
TEXT_PRIMARY = "#191919"
TEXT_SECONDARY = "#666666"
GRID = "#e5e5e5"
AXIS = "#bdbdbd"
SURFACE = "#ffffff"
FONT = "system-ui, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"

WIDTH, HEIGHT = 760, 420
MARGIN_LEFT, MARGIN_RIGHT, MARGIN_TOP, MARGIN_BOTTOM = 72, 24, 76, 64


def nice_ceiling(value: float) -> float:
    """Round up to 1, 2, 2.5 or 5 x 10^n so the axis gets readable ticks."""
    if value <= 0:
        return 1.0
    exponent = math.floor(math.log10(value))
    base = 10 ** exponent
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * base:
            return step * base
    return 10 * base


def format_number(value: float) -> str:
    if value >= 1000:
        return f"{value:,.0f}"
    if value >= 100:
        return f"{value:.0f}"
    if value >= 10:
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{value:.2f}".rstrip("0").rstrip(".") if value else "0"


def bar_path(x: float, y: float, width: float, height: float, radius: float) -> str:
    """A bar with rounded top corners only; the bottom sits square on the baseline."""
    radius = min(radius, width / 2, height)
    if height <= 0:
        return ""
    return (f"M{x:.2f},{y + height:.2f} V{y + radius:.2f} "
            f"Q{x:.2f},{y:.2f} {x + radius:.2f},{y:.2f} H{x + width - radius:.2f} "
            f"Q{x + width:.2f},{y:.2f} {x + width:.2f},{y + radius:.2f} "
            f"V{y + height:.2f} Z")


def grouped_bar_chart(path: str, title: str, subtitle: str, categories: List[str],
                      series: Dict[str, List[float]], y_label: str,
                      x_label: Optional[str] = None) -> None:
    """Write one chart: a group of bars per category, one bar per series (max 2).

    A single series needs no legend (the title names it); two series get a
    legend. Every bar has a value label and a hover tooltip, so identity
    never depends on colour alone.
    """
    if not 1 <= len(series) <= len(SERIES_COLORS):
        raise ValueError(f"1 to {len(SERIES_COLORS)} series are supported")
    names = list(series)
    for name in names:
        if len(series[name]) != len(categories):
            raise ValueError(f"Series {name!r} needs one value per category")

    plot_left, plot_right = MARGIN_LEFT, WIDTH - MARGIN_RIGHT
    plot_top, plot_bottom = MARGIN_TOP, HEIGHT - MARGIN_BOTTOM
    plot_width, plot_height = plot_right - plot_left, plot_bottom - plot_top

    peak = max((value for values in series.values() for value in values), default=0)
    y_max = nice_ceiling(peak * 1.12)  # headroom for value labels
    ticks = 5

    def y_of(value: float) -> float:
        return plot_bottom - (value / y_max) * plot_height

    out: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}" font-family="{FONT}" role="img" '
        f'aria-label="{escape(title)}">',
        f"<title>{escape(title)}</title>",
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{SURFACE}"/>',
        f'<text x="{plot_left}" y="28" font-size="17" font-weight="600" '
        f'fill="{TEXT_PRIMARY}">{escape(title)}</text>',
        f'<text x="{plot_left}" y="48" font-size="12.5" fill="{TEXT_SECONDARY}">'
        f"{escape(subtitle)}</text>",
    ]

    # Recessive grid and y-axis labels.
    for i in range(ticks + 1):
        value = y_max * i / ticks
        y = y_of(value)
        out.append(f'<line x1="{plot_left}" x2="{plot_right}" y1="{y:.2f}" y2="{y:.2f}" '
                   f'stroke="{GRID if i else AXIS}" stroke-width="1"/>')
        out.append(f'<text x="{plot_left - 8}" y="{y + 4:.2f}" font-size="11" '
                   f'text-anchor="end" fill="{TEXT_SECONDARY}">{format_number(value)}</text>')
    out.append(f'<text transform="translate(18,{plot_top + plot_height / 2:.1f}) rotate(-90)" '
               f'font-size="11.5" text-anchor="middle" fill="{TEXT_SECONDARY}">'
               f"{escape(y_label)}</text>")
    if x_label:
        out.append(f'<text x="{plot_left + plot_width / 2:.1f}" y="{HEIGHT - 14}" '
                   f'font-size="11.5" text-anchor="middle" fill="{TEXT_SECONDARY}">'
                   f"{escape(x_label)}</text>")

    # Legend for two series, placed above the plot.
    if len(names) > 1:
        x = plot_left
        for index, name in enumerate(names):
            out.append(f'<rect x="{x}" y="58" width="10" height="10" rx="2" '
                       f'fill="{SERIES_COLORS[index]}"/>')
            out.append(f'<text x="{x + 15}" y="67" font-size="12" fill="{TEXT_PRIMARY}">'
                       f"{escape(name)}</text>")
            x += 15 + 7.2 * len(name) + 24

    # Bars: thin, 2px gap between neighbours, rounded tops.
    group_width = plot_width / len(categories)
    bar_width = min(56.0, group_width * 0.62 / len(names))
    gap = 2.0
    for c_index, category in enumerate(categories):
        group_center = plot_left + group_width * (c_index + 0.5)
        total = bar_width * len(names) + gap * (len(names) - 1)
        for s_index, name in enumerate(names):
            value = series[name][c_index]
            x = group_center - total / 2 + s_index * (bar_width + gap)
            y = y_of(value)
            label = f"{category}: {format_number(value)} {y_label}"
            if len(names) > 1:
                label = f"{name}, " + label
            out.append("<g>")
            out.append(f"<title>{escape(label)}</title>")
            # A transparent hit target taller than the bar makes hovering easy.
            out.append(f'<rect x="{x - gap:.2f}" y="{plot_top}" width="{bar_width + 2 * gap:.2f}" '
                       f'height="{plot_height}" fill="transparent"/>')
            shape = bar_path(x, y, bar_width, plot_bottom - y, 4)
            if shape:
                out.append(f'<path d="{shape}" fill="{SERIES_COLORS[s_index]}"/>')
            out.append(f'<text x="{x + bar_width / 2:.2f}" y="{y - 6:.2f}" font-size="11" '
                       f'text-anchor="middle" fill="{TEXT_PRIMARY}">{format_number(value)}</text>')
            out.append("</g>")
        out.append(f'<text x="{group_center:.2f}" y="{plot_bottom + 18}" font-size="12" '
                   f'text-anchor="middle" fill="{TEXT_PRIMARY}">{escape(category)}</text>')

    out.append("</svg>")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out) + "\n")
