"""Numbers and chart data for the Analytics page.

Everything is scoped to the systems the user may access, to a date range of whole days
(in settings.TIME_ZONE) ending today, and optionally to one system. Only *finished* runs
(completed / failed / stopped) are counted; runs still waiting or running are reported
separately. Each number is compared with the previous period of the same length.
"""

from collections import Counter
from datetime import datetime, time, timedelta

from django.utils import timezone

from . import charts
from .models import TableName, TableRun
from .permissions import accessible_systems

RANGES = (7, 30, 90)
DEFAULT_RANGE = 30
FINISHED = (TableRun.Status.COMPLETED, TableRun.Status.FAILED, TableRun.Status.STOPPED)
ACTIVE = TableRun.ACTIVE_STATUSES
MAX_ERRORS = 5


def fmt_duration(seconds):
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    minutes, s = divmod(s, 60)
    if minutes < 60:
        return f"{minutes}m {s:02d}s" if s else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if minutes else f"{hours}h"


def split_times(run):
    """(waiting_seconds, processing_seconds) of a finished run.

    Waiting = from the click/schedule until the run began processing (the condition wait).
    A run with no running_since never got past waiting.
    """
    total = max(0.0, (run.end_datetime - run.start_datetime).total_seconds())
    if run.running_since is None:
        return total, 0.0
    waiting = min(total, max(0.0, (run.running_since - run.start_datetime).total_seconds()))
    return waiting, total - waiting


def _first_line(text, limit=160):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:limit]
    return "(no message)"


class Totals:
    """Counters for one period."""

    def __init__(self):
        self.completed = self.failed = self.stopped = 0
        self.waiting = self.processing = 0.0
        self.completed_processing = 0.0

    def add(self, run):
        waiting, processing = split_times(run)
        self.waiting += waiting
        self.processing += processing
        if run.status == TableRun.Status.COMPLETED:
            self.completed += 1
            self.completed_processing += processing
        elif run.status == TableRun.Status.FAILED:
            self.failed += 1
        else:
            self.stopped += 1

    @property
    def runs(self):
        return self.completed + self.failed + self.stopped

    @property
    def total_seconds(self):
        return self.waiting + self.processing

    @property
    def success_rate(self):
        done = self.completed + self.failed  # a run stopped by a person is not a failure
        return self.completed / done if done else None

    @property
    def avg_processing(self):
        return self.completed_processing / self.completed if self.completed else None


def _delta(cur, prev, days, *, kind, good_when=None):
    """Comparison with the previous period: {"text", "tone" (good/bad/neutral), "arrow"}."""
    period = f"the previous {days} days"
    none = {"text": "", "tone": "neutral", "arrow": ""}
    if cur is None and prev is None:
        return none
    if cur is None or prev is None:
        return {"text": f"no data in {period}" if prev is None else f"no data now; {prev:g} before", "tone": "neutral", "arrow": ""}
    if kind in ("abs", "pct") and cur == 0 and prev == 0:
        return none
    if kind == "pct" and prev == 0:
        return {"text": f"none in {period}", "tone": "neutral", "arrow": ""}

    diff = cur - prev
    if kind == "pct":
        diff = diff / prev * 100
        body, tail = f"{abs(diff):.0f}%", f"vs {period}"
        flat = abs(diff) < 0.5
    elif kind == "pts":
        diff *= 100
        body, tail = f"{abs(diff):.1f} pts", f"vs {period}"
        flat = abs(diff) < 0.05
    else:
        body, tail = f"{abs(diff):g}", ("more than " if diff > 0 else "fewer than ") + period
        flat = diff == 0
    if flat:
        return {"text": f"no change vs {period}", "tone": "neutral", "arrow": "–"}
    arrow = "▲" if diff > 0 else "▼"
    tone = "neutral"
    if good_when == "up":
        tone = "good" if diff > 0 else "bad"
    elif good_when == "down":
        tone = "good" if diff < 0 else "bad"
    return {"text": f"{body} {tail}", "tone": tone, "arrow": arrow}


def build_report(user, days=DEFAULT_RANGE, system_id=None, now=None):
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    today = timezone.localdate(now)
    first_day = today - timedelta(days=days - 1)
    prev_first = first_day - timedelta(days=days)

    def day_start(d):
        return timezone.make_aware(datetime.combine(d, time.min), tz)

    systems = accessible_systems(user)
    system_options = list(systems.values("id", "name").order_by("name"))
    if system_id and not any(s["id"] == system_id for s in system_options):
        system_id = None
    if system_id:
        systems = systems.filter(pk=system_id)
    tables = list(TableName.objects.filter(system__in=systems).select_related("system"))

    runs = list(
        TableRun.objects.filter(
            table_name__in=tables,
            start_datetime__gte=day_start(prev_first),
            start_datetime__lt=day_start(today + timedelta(days=1)),
        ).select_related("table_name__system")
    )

    cur, prev = Totals(), Totals()
    daily = {first_day + timedelta(days=i): Totals() for i in range(days)}
    hourly = [0] * 24
    per_table = {t.pk: {"table": t, "totals": Totals(), "longest": 0.0, "last": None} for t in tables}
    errors = {}
    in_progress = 0

    for run in runs:
        day = timezone.localdate(run.start_datetime)
        in_cur = day >= first_day
        stat = per_table[run.table_name_id]
        if in_cur and (stat["last"] is None or run.start_datetime > stat["last"].start_datetime):
            stat["last"] = run
        if run.status in ACTIVE:
            in_progress += in_cur
            continue
        if run.status not in FINISHED or run.end_datetime is None:
            continue
        if not in_cur:
            prev.add(run)
            continue
        cur.add(run)
        daily[day].add(run)
        hourly[timezone.localtime(run.start_datetime).hour] += 1
        stat["totals"].add(run)
        stat["longest"] = max(stat["longest"], sum(split_times(run)))
        if run.status == TableRun.Status.FAILED:
            entry = errors.setdefault(_first_line(run.success_status), {"n": 0, "tables": set()})
            entry["n"] += 1
            entry["tables"].add(f"{run.table_name.system.name} / {run.table_name.name}")

    tile = lambda label, value, delta, sub="": {"label": label, "value": value, "delta": delta, "sub": sub}
    rate = lambda t: "—" if t.success_rate is None else f"{t.success_rate * 100:.0f}%"
    tiles = [
        tile(
            "Runs",
            f"{cur.runs:,}",
            _delta(cur.runs, prev.runs, days, kind="abs"),
            f"{in_progress} still in progress" if in_progress else "",
        ),
        tile(
            "Success rate",
            rate(cur),
            _delta(cur.success_rate, prev.success_rate, days, kind="pts", good_when="up"),
            "completed ÷ (completed + failed)",
        ),
        tile("Failed runs", f"{cur.failed:,}", _delta(cur.failed, prev.failed, days, kind="abs", good_when="down")),
        tile(
            "Total run time",
            fmt_duration(cur.total_seconds) if cur.runs else "—",
            _delta(cur.total_seconds, prev.total_seconds, days, kind="pct"),
            f"{fmt_duration(cur.waiting)} of it waiting for conditions" if cur.waiting >= 1 else "",
        ),
        tile(
            "Avg processing time",
            fmt_duration(cur.avg_processing) if cur.avg_processing is not None else "—",
            _delta(cur.avg_processing, prev.avg_processing, days, kind="pct"),
            "per completed run, without waiting",
        ),
    ]

    table_rows = []
    idle = []
    for stat in per_table.values():
        t, tot = stat["table"], stat["totals"]
        if stat["last"] is None:
            idle.append(f"{t.system.name} / {t.name}")
            continue
        table_rows.append(
            {
                "name": t.name,
                "system": t.system.name,
                "runs": tot.runs,
                "success": rate(tot),
                "failed": tot.failed,
                "avg_processing": fmt_duration(tot.avg_processing) if tot.avg_processing is not None else "—",
                "longest": fmt_duration(stat["longest"]) if tot.runs else "—",
                "last_status": stat["last"].get_status_display(),
                "last_status_key": stat["last"].status,
                "last_start": timezone.localtime(stat["last"].start_datetime),
            }
        )
    table_rows.sort(key=lambda r: (-r["runs"], r["system"], r["name"]))
    idle.sort()

    top_errors = sorted(errors.items(), key=lambda kv: (-kv[1]["n"], kv[0]))[:MAX_ERRORS]
    return {
        "days": days,
        "first_day": first_day,
        "last_day": today,
        "system_id": system_id,
        "system_options": system_options,
        "tiles": tiles,
        "daily": [{"date": d, "totals": t} for d, t in daily.items()],
        "hourly": hourly,
        "tables": table_rows,
        "idle_tables": idle,
        "errors": [{"message": m, "count": e["n"], "tables": sorted(e["tables"])} for m, e in top_errors],
        "in_progress": in_progress,
        "finished_runs": cur.runs,
    }


def build_charts(report):
    """Chart HTML for the report: dicts with svg/html + the table-view twin (or None if empty)."""
    daily = report["daily"]
    cats = [
        {"short": f"{d['date']:%d %b}", "long": f"{d['date']:%a %d %b %Y}"} for d in daily
    ]
    days = report["days"]

    runs_chart = charts.columns_chart(
        cats,
        [
            {"css": "c-completed", "label": "Completed", "side": "up", "values": [d["totals"].completed for d in daily]},
            {"css": "c-stopped", "label": "Stopped", "side": "up", "values": [d["totals"].stopped for d in daily]},
            {"css": "c-failed", "label": "Failed", "side": "down", "values": [d["totals"].failed for d in daily]},
        ],
        aria=f"Runs per day for the last {days} days: completed and stopped above the line, failed below it.",
        integer=True,
    )

    proc = [d["totals"].processing for d in daily]
    wait = [d["totals"].waiting for d in daily]
    biggest = max((p + w for p, w in zip(proc, wait)), default=0)
    divisor, unit = (3600.0, "hours") if biggest >= 2 * 3600 else (60.0, "minutes") if biggest >= 120 else (1.0, "seconds")
    time_chart = charts.columns_chart(
        cats,
        [
            {"css": "c-processing", "label": "Processing", "side": "up", "values": proc},
            {"css": "c-waiting", "label": "Waiting for condition", "side": "up", "values": wait},
        ],
        aria=f"Time spent per day for the last {days} days, split into processing and waiting for conditions.",
        integer=False,
        divisor=divisor,
        unit_label=unit,
        value_fmt=fmt_duration,
    )

    hour_cats = [{"short": f"{h:02d}", "long": f"{h:02d}:00 – {h:02d}:59"} for h in range(24)]
    hour_chart = charts.columns_chart(
        hour_cats,
        [{"css": "c-count", "label": "Runs started", "side": "up", "values": report["hourly"]}],
        aria="Number of runs by the hour of day they started.",
        integer=True,
    )
    if hour_chart:
        hour_chart["headers"][0] = "Hour"

    errors = charts.ranked_bars(
        [
            {
                "label": e["message"][:90] + ("…" if len(e["message"]) > 90 else ""),
                "value": e["count"],
                "title": e["message"],
                "rows": [
                    {"k": "c-failed", "l": "Occurrences", "v": str(e["count"])},
                    {"k": "", "l": "Tables", "v": ", ".join(e["tables"][:4]) + (" …" if len(e["tables"]) > 4 else "")},
                ],
            }
            for e in report["errors"]
        ],
        css="c-failed",
    )

    def twin(chart):
        return charts.table_html(chart["headers"], chart["rows"]) if chart else ""

    return {
        "runs": runs_chart,
        "runs_table": twin(runs_chart),
        "time": time_chart,
        "time_table": twin(time_chart),
        "hours": hour_chart,
        "hours_table": twin(hour_chart),
        "errors": errors,
        "errors_table": twin(errors),
    }
