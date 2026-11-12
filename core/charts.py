"""Server-side chart builders for the analytics page: inline SVG / HTML, no JS libraries.

Design rules followed (see the dataviz guidance): thin bars (<= 24px) with a 4px rounded
data end and a square baseline end, a 2px gap between stacked segments, hairline recessive
grid, one value axis, colours supplied by CSS classes (so light/dark live in one place), and
a hover/focus target per category that carries every value (also available in a table view).

All text that originates from data is escaped here; tooltips are filled by the page's JS
with textContent from a JSON attribute.
"""

import json
import math
from html import escape

from django.utils.safestring import mark_safe

W, H = 560, 260
ML, MR, MT, MB = 40, 12, 20, 30
PW, PH = W - ML - MR, H - MT - MB

BAR_MAX = 24  # px, never fill the slot
GAP = 2  # px of surface between touching segments
RADIUS = 4
MIN_LABEL_SPACING = 46  # px between x labels


def nice_step(max_value, integer=True, target=4):
    """A round tick step so that about `target` steps cover max_value."""
    if max_value <= 0:
        return 1
    raw = max_value / target
    magnitude = 10 ** math.floor(math.log10(raw))
    multiples = (1, 2, 5, 10) if integer else (1, 2, 2.5, 5, 10)
    step = multiples[-1] * magnitude
    for m in multiples:
        if m * magnitude >= raw:
            step = m * magnitude
            break
    return max(1, math.ceil(step)) if integer else step


def _n(v):
    return f"{v:.1f}".rstrip("0").rstrip(".")


def _tip(title, rows):
    return (
        f'data-title="{escape(title, quote=True)}" '
        f'data-rows="{escape(json.dumps(rows), quote=True)}"'
    )


def _segment_path(x, w, y_top, y_bottom, round_end):
    """A column segment; `round_end` is None, 'top' or 'bottom' (only the data end is rounded)."""
    h = y_bottom - y_top
    r = min(RADIUS, w / 2, h) if round_end else 0
    if r <= 0:
        return f"M{_n(x)},{_n(y_top)}H{_n(x + w)}V{_n(y_bottom)}H{_n(x)}Z"
    if round_end == "top":
        return (
            f"M{_n(x)},{_n(y_bottom)}V{_n(y_top + r)}Q{_n(x)},{_n(y_top)} {_n(x + r)},{_n(y_top)}"
            f"H{_n(x + w - r)}Q{_n(x + w)},{_n(y_top)} {_n(x + w)},{_n(y_top + r)}V{_n(y_bottom)}Z"
        )
    return (
        f"M{_n(x)},{_n(y_top)}H{_n(x + w)}V{_n(y_bottom - r)}Q{_n(x + w)},{_n(y_bottom)} {_n(x + w - r)},{_n(y_bottom)}"
        f"H{_n(x + r)}Q{_n(x)},{_n(y_bottom)} {_n(x)},{_n(y_bottom - r)}Z"
    )


def columns_chart(cats, series, *, aria, integer=True, divisor=1.0, unit_label="", value_fmt=str):
    """Stacked columns with an optional mirrored (downward) stack.

    cats:   [{"short": "03 Nov", "long": "Tue 03 Nov 2026"}, ...]
    series: [{"css": "c-completed", "label": "Completed", "values": [...], "side": "up"|"down"}, ...]
            Series stack in the given order, away from the zero line, per side.
    divisor / unit_label: values are divided by `divisor` on the axis (e.g. seconds -> hours).
    Returns {"svg": SafeString, "headers": [...], "rows": [...]} or None when everything is zero.
    """
    n = len(cats)
    up = [s for s in series if s.get("side", "up") == "up"]
    down = [s for s in series if s.get("side") == "down"]
    up_tot = [sum(s["values"][i] for s in up) for i in range(n)]
    down_tot = [sum(s["values"][i] for s in down) for i in range(n)]
    max_up, max_down = max(up_tot, default=0), max(down_tot, default=0)
    if max_up == 0 and max_down == 0:
        return None

    step_units = nice_step(max(max_up, max_down) / divisor, integer)
    step = step_units * divisor
    up_steps = max(1, math.ceil(max_up / step - 1e-9))
    down_steps = math.ceil(max_down / step - 1e-9)
    px_per_unit = PH / ((up_steps + down_steps) * step)
    y0 = MT + up_steps * step * px_per_unit  # the zero line

    parts = [
        f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="{escape(aria, quote=True)}">'
    ]
    if unit_label:
        parts.append(f'<text x="{ML}" y="{MT - 8}" class="unit">{escape(unit_label)}</text>')
    for k in range(-down_steps, up_steps + 1):
        y = y0 - k * step * px_per_unit
        if k != 0:
            parts.append(f'<line x1="{ML}" x2="{W - MR}" y1="{_n(y)}" y2="{_n(y)}" class="grid"/>')
        parts.append(
            f'<text x="{ML - 6}" y="{_n(y + 3.5)}" text-anchor="end" class="tick">{abs(k) * step_units:g}</text>'
        )
    parts.append(f'<line x1="{ML}" x2="{W - MR}" y1="{_n(y0)}" y2="{_n(y0)}" class="base"/>')

    band = PW / n
    bar_w = min(BAR_MAX, band * 0.7)
    every = max(1, math.ceil(MIN_LABEL_SPACING / band))
    for i, cat in enumerate(cats):
        cx = ML + band * (i + 0.5)
        x = cx - bar_w / 2
        for group, direction in ((up, -1), (down, 1)):
            visible = [s for s in group if s["values"][i] > 0]
            cum = 0.0
            for idx, s in enumerate(visible):
                lo, hi = cum, cum + s["values"][i]
                cum = hi
                # pixel edges, measured away from the zero line
                near, far = lo * px_per_unit, hi * px_per_unit
                if idx > 0:
                    near += GAP / 2
                if idx < len(visible) - 1:
                    far -= GAP / 2
                if far - near < 2:
                    far = near + 2
                y_a, y_b = y0 + direction * near, y0 + direction * far
                top, bottom = (y_b, y_a) if direction < 0 else (y_a, y_b)
                end = idx == len(visible) - 1
                round_end = ("top" if direction < 0 else "bottom") if end else None
                parts.append(
                    f'<path d="{_segment_path(x, bar_w, top, bottom, round_end)}" class="mark {s["css"]}"/>'
                )
        if i % every == 0:
            parts.append(
                f'<text x="{_n(cx)}" y="{H - 10}" text-anchor="middle" class="tick">{escape(cat["short"])}</text>'
            )
        rows = [{"k": s["css"], "l": s["label"], "v": value_fmt(s["values"][i])} for s in series]
        if len(series) > 1:
            rows.append({"k": "", "l": "Total", "v": value_fmt(sum(s["values"][i] for s in series))})
        summary = f'{cat["long"]}: ' + ", ".join(f'{r["l"]} {r["v"]}' for r in rows)
        parts.append(
            f'<rect x="{_n(ML + band * i)}" y="{MT}" width="{_n(band)}" height="{PH}" class="hit" '
            f'tabindex="0" role="img" aria-label="{escape(summary, quote=True)}" {_tip(cat["long"], rows)}/>'
        )
    parts.append("</svg>")

    headers = ["Day"] + [s["label"] for s in series] + (["Total"] if len(series) > 1 else [])
    table_rows = []
    for i, cat in enumerate(cats):
        row = [cat["long"]] + [value_fmt(s["values"][i]) for s in series]
        if len(series) > 1:
            row.append(value_fmt(sum(s["values"][i] for s in series)))
        table_rows.append(row)
    return {"svg": mark_safe("".join(parts)), "headers": headers, "rows": table_rows}


def ranked_bars(items, *, css="c-count"):
    """Horizontal ranked bars as HTML. items: [{"label", "value", "title", "rows"}] largest first."""
    if not items:
        return None
    top = max(i["value"] for i in items) or 1
    out = ['<div class="rb">']
    for item in items:
        width = max(1.5, item["value"] / top * 100)
        out.append(
            f'<div class="rb-row hit" tabindex="0" {_tip(item["title"], item["rows"])}>'
            f'<span class="rb-label" title="{escape(item["title"], quote=True)}">{escape(item["label"])}</span>'
            f'<span class="rb-track"><span class="rb-bar {css}" style="width:{width:.1f}%"></span></span>'
            f'<span class="rb-val">{item["value"]}</span></div>'
        )
    out.append("</div>")
    headers = ["Error", "Count"]
    rows = [[i["title"], str(i["value"])] for i in items]
    return {"html": mark_safe("".join(out)), "headers": headers, "rows": rows}


def table_html(headers, rows):
    """The table-view twin of a chart (every cell escaped)."""
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in r) + "</tr>" for r in rows)
    return mark_safe(f'<div class="tv-wrap"><table class="tv"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>')
