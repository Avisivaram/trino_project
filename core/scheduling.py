"""Scheduling: when is the next run due, and a background ticker that starts runs.

Schedule times are wall-clock times in settings.TIME_ZONE. The ticker is a
daemon thread inside the web-server process (runs live in that process too, see
core/runner.py). A schedule found overdue by more than
SCHEDULER_MISSED_GRACE_SECONDS (for example the server was off) is skipped and
recorded as "Missed" instead of starting late.
"""

import logging
import threading
from datetime import datetime, timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from . import runner
from .models import Schedule

logger = logging.getLogger(__name__)


def next_run(kind, run_time, run_date, weekdays, after):
    """First run time strictly after `after` (aware datetime), or None if there is none."""
    tz = timezone.get_current_timezone()

    def at(day):
        return timezone.make_aware(datetime.combine(day, run_time), tz)

    if kind == Schedule.Kind.ONCE:
        if run_date is None:
            return None
        candidate = at(run_date)
        return candidate if candidate > after else None

    start = after.astimezone(tz).date()
    for offset in range(8):
        day = start + timedelta(days=offset)
        if kind == Schedule.Kind.WEEKLY and day.weekday() not in weekdays:
            continue
        candidate = at(day)
        if candidate > after:
            return candidate
    return None


def compute_next_run(schedule, after=None):
    if not schedule.enabled:
        return None
    return next_run(
        schedule.kind,
        schedule.run_time,
        schedule.run_date,
        schedule.weekday_list,
        after or timezone.now(),
    )


def _start_tables(schedule):
    """Start every table of the schedule; tables already running are skipped."""
    tables = list(schedule.tables.all())
    if not tables:
        return "Nothing to start: this schedule has no tables"
    started, skipped = 0, []
    for table in tables:
        if runner.start_run(table) is None:
            skipped.append(table.name)
        else:
            started += 1
    result = f"Started {started} table(s)"
    if skipped:
        result += f"; skipped (already running): {', '.join(skipped)}"
    return result


def fire(schedule, now):
    """Run one due schedule: advance it, then start its tables (or record why not)."""
    due_at = schedule.next_run_at
    updates = {"next_run_at": next_run(
        schedule.kind, schedule.run_time, schedule.run_date, schedule.weekday_list, now
    ), "last_run_at": now}
    if schedule.kind == Schedule.Kind.ONCE:
        updates["enabled"] = False
        updates["next_run_at"] = None

    # Claim it: only one caller can move next_run_at away from the value it saw.
    claimed = Schedule.objects.filter(
        pk=schedule.pk, next_run_at=due_at, enabled=True
    ).update(**updates)
    if not claimed:
        return None

    late = (now - due_at).total_seconds()
    if late > settings.SCHEDULER_MISSED_GRACE_SECONDS:
        local_due = timezone.localtime(due_at).strftime("%Y-%m-%d %H:%M")
        result = f"Missed: was due {local_due} but the server was not running"
    else:
        result = _start_tables(schedule)
    Schedule.objects.filter(pk=schedule.pk).update(last_result=result)
    return result


def tick(now=None):
    """Start every schedule that is due. Returns how many were handled."""
    now = now or timezone.now()
    runner.reap_orphans()  # runs left active by a previous server process
    due = list(
        Schedule.objects.filter(enabled=True, next_run_at__lte=now).prefetch_related("tables")
    )
    return sum(1 for s in due if fire(s, now) is not None)


# ---- background thread -----------------------------------------------------

_lock = threading.Lock()
_thread = None
_stop = threading.Event()


def _loop():
    while not _stop.wait(settings.SCHEDULER_TICK_SECONDS):
        try:
            tick()
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            logger.exception("Scheduler tick failed")
        finally:
            close_old_connections()


def start():
    """Start the ticker thread (idempotent). Returns True if it was started."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="scheduler", daemon=True)
        _thread.start()
        return True


def stop():
    _stop.set()
