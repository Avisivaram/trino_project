"""Background execution of table runs.

Each Start click creates a TableRun (Waiting) and a daemon thread that walks
through: wait for condition -> Running -> copy data -> Completed. Any error is
captured into TableRun.success_status. Stop can interrupt it at any point.

Runs live in threads of the web-server process, so this assumes a single
server process. Runs found in an active state with no live thread (for example
after a server restart) are marked Failed by reap_orphans().
"""

import logging
import threading
import time

from django.conf import settings
from django.db import connection
from django.utils import timezone

from . import notifications, transfer
from .models import TableRun

logger = logging.getLogger(__name__)

ACTIVE = TableRun.ACTIVE_STATUSES

_handles = {}
_lock = threading.Lock()


class StopRequested(Exception):
    """Raised inside a run when the user pressed Stop."""


class ConditionTimeout(Exception):
    pass


class RunHandle:
    def __init__(self, run_id):
        self.run_id = run_id
        self.stop_event = threading.Event()
        self.job_group = f"tablerun-{run_id}"
        self.spark = None

    def check_stop(self):
        if self.stop_event.is_set():
            raise StopRequested()

    def sleep(self, seconds):
        """Sleep that wakes immediately when Stop is pressed."""
        if self.stop_event.wait(seconds):
            raise StopRequested()

    def stop(self):
        self.stop_event.set()
        if self.spark is not None:
            try:
                self.spark.sparkContext.cancelJobGroup(self.job_group)
            except Exception:  # noqa: BLE001 - best effort
                logger.exception("Could not cancel Spark job group %s", self.job_group)


# ---- public API ------------------------------------------------------------


def start_run(table):
    """Create a Waiting run and start its thread. Returns None if the table
    already has an active run."""
    with _lock:
        if TableRun.objects.filter(table_name=table, status__in=ACTIVE).exists():
            return None
        run = TableRun.objects.create(table_name=table, status=TableRun.Status.WAITING)
        handle = RunHandle(run.pk)
        _handles[run.pk] = handle
    threading.Thread(
        target=_execute, args=(run.pk, handle), name=f"tablerun-{run.pk}", daemon=True
    ).start()
    return run


def stop_runs(table):
    """Stop the table's active runs. Returns how many were stopped."""
    ids = list(
        TableRun.objects.filter(table_name=table, status__in=ACTIVE).values_list("pk", flat=True)
    )
    stopped = TableRun.objects.filter(pk__in=ids, status__in=ACTIVE).update(
        status=TableRun.Status.STOPPED,
        end_datetime=timezone.now(),
        success_status="Stopped by user",
    )
    for run_id in ids:
        handle = _handles.get(run_id)
        if handle is not None:
            handle.stop()
    return stopped


def reap_orphans():
    """Mark active runs that have no live thread as Failed."""
    with _lock:
        live = list(_handles)
        return (
            TableRun.objects.filter(status__in=ACTIVE)
            .exclude(pk__in=live)
            .update(
                status=TableRun.Status.FAILED,
                end_datetime=timezone.now(),
                success_status="Interrupted: the server restarted while this run was active.",
            )
        )


# ---- the run itself --------------------------------------------------------


def _finish(run_id, status, message):
    # Conditional update: if Stop already moved the run on, Stop wins.
    updated = TableRun.objects.filter(pk=run_id, status__in=ACTIVE).update(
        status=status, end_datetime=timezone.now(), success_status=message[:4000]
    )
    if updated:
        notifications.notify_run_finished(run_id)  # never raises
    return updated


def _wait_for_condition(table, handle):
    interval = settings.CONDITION_RECHECK_SECONDS
    wait_hours = table.wait_hours or 0
    deadline = time.monotonic() + float(wait_hours) * 3600
    while True:
        handle.check_stop()
        if transfer.check_condition(table):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ConditionTimeout(f"Condition was not met within {wait_hours} hour(s).")
        handle.sleep(min(interval, remaining))


def _execute(run_id, handle):
    try:
        run = TableRun.objects.select_related("table_name").get(pk=run_id)
        table = run.table_name
        handle.check_stop()

        if (table.conditions or "").strip():
            _wait_for_condition(table, handle)

        moved = TableRun.objects.filter(pk=run_id, status=TableRun.Status.WAITING).update(
            status=TableRun.Status.RUNNING, running_since=timezone.now()
        )
        if not moved:  # stopped while waiting
            return
        handle.check_stop()

        transfer.run_transfer(table, handle)
        _finish(run_id, TableRun.Status.COMPLETED, "Success")
    except StopRequested:
        pass  # stop_runs() already recorded the stop
    except Exception as exc:  # noqa: BLE001 - every failure is reported on the run
        if handle.stop_event.is_set():
            return  # errors caused by cancelling the job are not failures
        logger.exception("Run %s failed", run_id)
        _finish(run_id, TableRun.Status.FAILED, f"{type(exc).__name__}: {exc}")
    finally:
        with _lock:
            _handles.pop(run_id, None)
        connection.close()
