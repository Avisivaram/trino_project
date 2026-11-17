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
        self.phase = "starting"  # starting -> spark -> merging (merge runs only)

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


def progress(run_id):
    """Live progress of a running table, or None when it can't be told (no live worker here).

    Spark reports task counts per stage. A load has a read stage (one JDBC stream, so its length
    can't be predicted) followed by a write stage over `parallel_connections` partitions. With
    Spark's adaptive execution (the default) the read stage runs as its own earlier job and the
    write stage as a later one; with it off both are stages of one job. Either way only the write
    stage gives a determinate "N of M partitions"; while starting, reading, preparing the write or
    merging, `percent` is None and the page shows a busy bar instead of an invented number.

    Returns {"phase", "label", "done", "total", "percent"}.
    """
    handle = _handles.get(run_id)
    if handle is None:
        return None

    def busy(phase, label):
        return {"phase": phase, "label": label, "done": None, "total": None, "percent": None}

    if handle.phase == "merging":
        return busy("merging", "Merging into the destination\u2026")
    if handle.phase == "counting":
        return busy("reading", "Reading and counting source rows…")
    spark = handle.spark
    if handle.phase != "spark" or spark is None:
        return busy("starting", "Starting Spark\u2026")
    try:
        tracker = spark.sparkContext.statusTracker()
        jobs = [tracker.getJobInfo(job_id) for job_id in sorted(tracker.getJobIdsForGroup(handle.job_group))]
        jobs = [job for job in jobs if job is not None]
        if not jobs:
            return busy("starting", "Starting the Spark job\u2026")
        stage_ids = sorted(jobs[-1].stageIds)
        stages = [tracker.getStageInfo(stage_id) for stage_id in stage_ids]
    except Exception:  # noqa: BLE001 - progress is a nicety; never break the page over it
        logger.debug("Could not read Spark progress for run %s", run_id, exc_info=True)
        return None

    # Where is the write stage, and (if we can see it) the read stage?
    if len(jobs) >= 2:
        read, write = None, stages[-1]  # the read stage finished in an earlier job
    elif len(stages) >= 2:
        read, write = stages[0], stages[-1]
    else:
        read, write = stages[0], None  # one job, one stage: still reading

    if write is not None and write.numTasks > 0 and (write.numActiveTasks + write.numCompletedTasks) > 0:
        done, total = int(write.numCompletedTasks), int(write.numTasks)
        return {
            "phase": "writing",
            "label": f"Writing: {done} of {total} partitions",
            "done": done,
            "total": total,
            "percent": min(100, int(done * 100 / total)),
        }
    if read is not None and read.numTasks > 0 and read.numCompletedTasks < read.numTasks:
        return busy("reading", "Reading from the source\u2026")
    if len(jobs) == 1 and len(stages) == 1 and stages[0] is not None and stages[0].numCompletedTasks < stages[0].numTasks:
        return busy("reading", "Reading from the source\u2026")
    return busy("preparing", "Preparing the write\u2026")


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
