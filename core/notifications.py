"""Email notifications for finished table runs (sent through Django's SMTP settings).

Completed run -> "Mail to" and "Mail cc" of the table.
Failed run    -> "Mail to (when error)" of the table.
Stopped runs send nothing. A mail problem never changes the run itself: it is
recorded on TableRun.mail_result instead.
"""

import logging

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.utils import timezone

from .models import TableRun

logger = logging.getLogger(__name__)


def emails(value):
    return [e.strip() for e in (value or "").replace(";", ",").split(",") if e.strip()]


def _fmt(dt):
    return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M:%S %Z") if dt else "-"


def build_message(run):
    """The EmailMessage to send for a finished run, or None if nobody is to be mailed."""
    table = run.table_name
    if run.status == TableRun.Status.COMPLETED:
        to, cc, outcome = emails(table.mail_to), emails(table.mail_cc), "completed"
    elif run.status == TableRun.Status.FAILED:
        to, cc, outcome = emails(table.error_mail_to), [], "FAILED"
    else:
        return None
    if not (to or cc):
        return None

    duration = ""
    if run.end_datetime:
        seconds = int((run.end_datetime - run.start_datetime).total_seconds())
        duration = f"{seconds // 3600}h {seconds % 3600 // 60}m {seconds % 60}s"
    lines = [
        f"Table:       {table.name}",
        f"System:      {table.system.name}",
        f"Status:      {run.get_status_display()}",
        f"Source:      {table.source_db}.{table.source_table}",
        f"Destination: {table.destination_db}.{table.destination_table} ({table.get_update_type_display()})",
        f"Started:     {_fmt(run.start_datetime)}",
        f"Ended:       {_fmt(run.end_datetime)}",
        f"Duration:    {duration}",
    ]
    if run.status == TableRun.Status.FAILED:
        lines += ["", "Error:", run.success_status]
    return EmailMessage(
        subject=f"[trino_project] {table.system.name} / {table.name} {outcome}",
        body="\n".join(lines) + "\n",
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=to,
        cc=cc,
    )


def notify_run_finished(run_id):
    """Send the mail for a finished run and record the outcome on the run."""
    try:
        run = TableRun.objects.select_related("table_name__system").get(pk=run_id)
        message = build_message(run)
        if message is None:
            return ""
        message.send(fail_silently=False)
        result = "Sent to " + ", ".join(message.to)
        if message.cc:
            result += " (cc " + ", ".join(message.cc) + ")"
    except Exception as exc:  # noqa: BLE001 - never break the run over a mail problem
        logger.exception("Could not send mail for run %s", run_id)
        result = f"Mail failed: {type(exc).__name__}: {exc}"
    TableRun.objects.filter(pk=run_id).update(mail_result=result[:500])
    return result


def send_test_mail(recipients):
    """Send a small test message with the current SMTP settings (raises on failure)."""
    connection = get_connection(fail_silently=False)
    message = EmailMessage(
        subject="[trino_project] SMTP test",
        body="If you can read this, the SMTP settings work.\n",
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
        connection=connection,
    )
    return message.send()
