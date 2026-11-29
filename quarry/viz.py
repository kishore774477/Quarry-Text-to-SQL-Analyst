"""Picks a chart for a result and writes a one-line, computed (not generated) headline."""
from __future__ import annotations

import re

_PERIOD = re.compile(r"^\d{4}(-\d{2}(-\d{2})?|-Q[1-4]|-W\d{2})?$")
_RATE = re.compile(r"rate|pct|percent|avg|average|per_|_per|ratio|share", re.I)
_MONEY = re.compile(r"revenue|mrr|refund|amount|price|spend|sales|income|rate_per|value", re.I)
_WEEKDAYS = {"sun", "mon", "tue", "wed", "thu", "fri", "sat"}


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def fmt(v, col: str = "") -> str:
    if not _is_num(v):
        return str(v)
    if re.search(r"rate|pct|percent", col, re.I):
        return f"{v:,.1f}%"
    if _MONEY.search(col):
        return f"${v:,.0f}" if abs(v) >= 100 else f"${v:,.2f}"
    if isinstance(v, float) and not v.is_integer():
        return f"{v:,.2f}"
    return f"{int(v):,}"


def choose_chart(columns: list[str], rows: list[list]) -> dict:
    if not rows or not columns:
        return {"type": "empty"}
    numeric = [i for i, c in enumerate(columns) if all(_is_num(r[i]) or r[i] is None for r in rows)
               and any(_is_num(r[i]) for r in rows)]
    text = [i for i in range(len(columns)) if i not in numeric]
    if len(rows) == 1 and len(numeric) >= 1 and not text:
        return {"type": "kpi", "values": numeric}
    if not numeric:
        return {"type": "table"}
    first = columns[0].lower()
    x = text[0] if text else 0
    vals = [str(r[x]) for r in rows]
    is_time = all(_PERIOD.match(v) for v in vals) or first in ("month", "quarter", "year", "week") \
        or all(v.lower() in _WEEKDAYS for v in vals) or first in ("hour", "weekday")
    if first == "hour" and numeric and numeric[0] == 0:          # hour column is numeric
        x = 0
        numeric = numeric[1:]
        is_time = True
        if not numeric:
            return {"type": "table"}
    ys = [i for i in numeric if i != x][:3]
    if not ys:
        return {"type": "table"}
    series = None
    if len(text) >= 2 and len(ys) == 1:                           # long format: period, group, value
        series = text[1] if is_time else None
    if first == "weekday" or all(v.lower() in _WEEKDAYS for v in vals):
        return {"type": "bar", "x": x, "y": ys[:1], "series": None, "cyclic": True}
    if is_time and len(rows) >= 2:
        return {"type": "line", "x": x, "y": ys[:1] if series is not None else ys, "series": series}
    if len(rows) <= 30:
        return {"type": "bar", "x": x, "y": ys[:1], "series": series if series is not None else (text[1] if len(text) >= 2 else None)}
    return {"type": "table"}


def headline(columns: list[str], rows: list[list], chart: dict, metric_label: str | None = None) -> str:
    if not rows:
        return "The query ran but returned no rows."
    t = chart.get("type")
    if t == "kpi":
        parts = [f"{(metric_label if len(chart['values']) == 1 and metric_label else columns[i].replace('_', ' '))}: "
                 f"{fmt(rows[0][i], columns[i])}" for i in chart["values"]]
        return " · ".join(parts)
    if t in ("bar", "line") and chart.get("y"):
        x, y = chart["x"], chart["y"][0]
        col = columns[y]
        name = (metric_label or col.replace("_", " ")).replace(" (%)", "")
        cyclic = columns[x].lower() in ("hour", "weekday") or chart.get("cyclic")
        vals = [(f"{r[x]}:00" if columns[x].lower() == "hour" else r[x], r[y]) for r in rows if _is_num(r[y])]
        if not vals:
            return f"{len(rows)} rows returned."
        if cyclic:
            ranked = sorted(vals, key=lambda kv: kv[1], reverse=True)
            return (f"{name} peaks at {ranked[0][0]} ({fmt(ranked[0][1], col)}) and is lowest at "
                    f"{ranked[-1][0]} ({fmt(ranked[-1][1], col)}).")
        if t == "line" and chart.get("series") is None:
            (p0, v0), (p1, v1) = vals[0], vals[-1]
            peak = max(vals, key=lambda kv: kv[1])
            change = f" ({(v1 - v0) / v0 * 100:+.0f}%)" if v0 else ""
            return (f"{name} went from {fmt(v0, col)} in {p0} to {fmt(v1, col)} in {p1}{change}; "
                    f"the peak was {fmt(peak[1], col)} in {peak[0]}.")
        if chart.get("series") is not None:
            s = chart["series"]
            totals: dict = {}
            for r in rows:
                if _is_num(r[y]):
                    totals[r[s]] = totals.get(r[s], 0) + r[y]
            if totals and not _RATE.search(col):
                lead = max(totals, key=totals.get)
                return f"Across the whole period, {lead} leads with {fmt(totals[lead], col)} {name.lower()}."
            return f"{name} for {len(totals)} groups over {len({r[x] for r in rows})} periods."
        ranked = sorted(vals, key=lambda kv: kv[1], reverse=True)
        top, bottom = ranked[0], ranked[-1]
        if len(ranked) == 1:
            return f"{top[0]}: {fmt(top[1], col)} {name.lower()}."
        total = sum(v for _, v in vals)
        share = ""
        if not _RATE.search(col) and total > 0 and all(v >= 0 for _, v in vals):
            share = f" ({top[1] / total * 100:.0f}% of the {fmt(total, col)} total)"
        return (f"{top[0]} is highest at {fmt(top[1], col)}{share}; {bottom[0]} is lowest at "
                f"{fmt(bottom[1], col)}.")
    return f"{len(rows)} row{'s' if len(rows) != 1 else ''} returned."
