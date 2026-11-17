"""The Active queries page: tables that were started and are waiting or running right now.

Built to stay cheap when many tables are active at once (for example a schedule that starts
hundreds of them):
- the Waiting / Running counters are two COUNT-style queries over everything the user may see,
- the list is filtered and paged in the database (PAGE_SIZE rows a page),
- Spark progress, which costs a few calls per run, is looked up only for the running rows on the
  page being shown.
"""

from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone

from . import runner
from .analytics import fmt_duration
from .models import TableRun
from .permissions import accessible_systems, get_role

PAGE_SIZE = 25
STATUS_FILTERS = ("waiting", "running")
MAX_SEARCH = 100


def _scope(user):
    return TableRun.objects.filter(
        status__in=TableRun.ACTIVE_STATUSES, table_name__system__in=accessible_systems(user)
    )


def active_counts(user):
    """(waiting, running) over everything the user may see: one grouped query."""
    rows = _scope(user).order_by().values("status").annotate(n=Count("pk"))
    counts = {row["status"]: row["n"] for row in rows}
    return counts.get(TableRun.Status.WAITING, 0), counts.get(TableRun.Status.RUNNING, 0)


def _qs(status, query, page=1):
    data = {}
    if status:
        data["status"] = status
    if query:
        data["q"] = query
    if page and page > 1:
        data["page"] = page
    return urlencode(data)


def active_report(user, status="", query="", page=1, now=None):
    """Everything the Active queries page and its live fragment show."""
    now = now or timezone.now()
    role = get_role(user)
    is_admin = bool(role and role.is_admin)
    status = status if status in STATUS_FILTERS else ""
    query = (query or "").strip()[:MAX_SEARCH]
    waiting_total, running_total = active_counts(user)

    runs = _scope(user)
    if status:
        runs = runs.filter(status=status)
    if query:
        runs = runs.filter(
            Q(table_name__name__icontains=query) | Q(table_name__system__name__icontains=query)
        )
    runs = (
        runs.select_related("table_name__system")
        .annotate(
            _order=Case(
                When(status=TableRun.Status.RUNNING, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("_order", "start_datetime", "id")  # running first; longest-going first within each
    )
    paginator = Paginator(runs, PAGE_SIZE)
    page_obj = paginator.get_page(page)

    rows = []
    for run in page_obj.object_list:
        table = run.table_name
        is_waiting = run.status == TableRun.Status.WAITING
        has_condition = bool((table.conditions or "").strip())
        plural = "" if table.parallel_connections == 1 else "s"
        row = {
            "id": run.pk,
            "system": table.system.name,
            "table": table.name,
            "status": run.status,
            "status_label": run.get_status_display(),
            "is_waiting": is_waiting,
            # Elapsed time counts the stage the run is in: since the click while waiting,
            # since processing began once it is running.
            "since": run.start_datetime if is_waiting or run.running_since is None else run.running_since,
            "started": timezone.localtime(run.start_datetime),
            "load": f"{table.get_update_type_display()} · {table.parallel_connections} connection{plural}",
            "gives_up_at": None,
            "waited": "",
            "progress": None,
            "query": "",
            "query_label": "",
        }
        if is_waiting:
            if has_condition:
                row["gives_up_at"] = run.start_datetime + timedelta(hours=float(table.wait_hours or 0))
        else:
            if run.running_since is not None:
                waited = (run.running_since - run.start_datetime).total_seconds()
                if waited >= 1:
                    row["waited"] = fmt_duration(waited)
            row["progress"] = runner.progress(run.pk)  # only for the rows on this page
        if is_admin:
            if is_waiting and has_condition:
                row["query"], row["query_label"] = table.conditions.strip(), "Conditions query"
            else:
                row["query"], row["query_label"] = (table.query or "").strip(), "Load query"
        rows.append(row)

    total = waiting_total + running_total
    labels = (("", "All", total), ("waiting", "Waiting", waiting_total), ("running", "Running", running_total))
    return {
        "rows": rows,
        "waiting": waiting_total,
        "running": running_total,
        "total": total,
        "filtered": paginator.count,
        "start": page_obj.start_index() if rows else 0,
        "end": page_obj.end_index() if rows else 0,
        "page": page_obj.number,
        "pages": paginator.num_pages,
        "has_prev": page_obj.has_previous(),
        "has_next": page_obj.has_next(),
        "prev_qs": _qs(status, query, page_obj.number - 1),
        "next_qs": _qs(status, query, page_obj.number + 1),
        "status": status,
        "query": query,
        "qs": _qs(status, query, page_obj.number),  # what the live fragment must keep asking for
        "tabs": [
            {"label": label, "count": count, "qs": _qs(key, query), "on": key == status}
            for key, label, count in labels
        ],
        "is_admin": is_admin,
        "recheck": settings.CONDITION_RECHECK_SECONDS,
        "checked_at": timezone.localtime(now),
    }
