from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


class System(models.Model):
    name = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TableName(models.Model):
    class UpdateType(models.TextChoices):
        OVERWRITE = "overwrite", "Overwrite"
        APPEND = "append", "Append"
        MERGE = "merge", "Merge"

    system = models.ForeignKey(System, on_delete=models.CASCADE, related_name="tables")
    name = models.CharField(max_length=200)
    query = models.TextField()
    source_db = models.CharField(max_length=200)
    source_table = models.CharField(max_length=200)
    destination_db = models.CharField(max_length=200)
    destination_table = models.CharField(max_length=200)
    parallel_connections = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    conditions = models.TextField(blank=True)
    update_type = models.CharField(
        max_length=10, choices=UpdateType.choices, default=UpdateType.APPEND
    )
    merge_keys = models.CharField(
        max_length=500,
        blank=True,
        help_text="Comma-separated column names that identify a row (required for Merge)",
    )
    mail_to = models.CharField(max_length=500, blank=True, help_text="Comma-separated email addresses")
    mail_cc = models.CharField(max_length=500, blank=True, help_text="Comma-separated email addresses")
    wait_hours = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text="Wait time in hours (required when conditions is set)",
    )
    error_mail_to = models.CharField(
        max_length=500, blank=True, help_text="Comma-separated email addresses to notify on error"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["system", "name"], name="unique_table_per_system")
        ]

    def __str__(self):
        return f"{self.system}.{self.name}"

    @property
    def latest_run(self):
        # Uses the prefetch cache when available; runs are ordered newest first.
        runs = list(self.runs.all())
        return runs[0] if runs else None

    @property
    def merge_key_list(self):
        return [k.strip() for k in self.merge_keys.split(",") if k.strip()]

    @property
    def next_schedule(self):
        """Earliest upcoming run time among the enabled schedules (None if none)."""
        times = [s.next_run_at for s in self.schedules.all() if s.enabled and s.next_run_at]
        return min(times) if times else None

    @property
    def is_active(self):
        """True while the latest run is waiting for its condition or running."""
        run = self.latest_run
        return bool(run and run.status in TableRun.ACTIVE_STATUSES)


class TableRun(models.Model):
    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        STOPPED = "stopped", "Stopped"

    ACTIVE_STATUSES = (Status.WAITING, Status.RUNNING)

    table_name = models.ForeignKey(TableName, on_delete=models.CASCADE, related_name="runs")
    start_datetime = models.DateTimeField(default=timezone.now)
    end_datetime = models.DateTimeField(null=True, blank=True)
    # When the run left Waiting and began processing. None = it never got that far.
    running_since = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.WAITING)
    # "Success" when the run completes, the captured error message if it fails.
    success_status = models.TextField(blank=True)
    # What happened to the notification mail for this run (empty if none was due).
    mail_result = models.CharField(max_length=500, blank=True)
    # Number of rows the table's query returned from the source. None = not counted (yet).
    source_count = models.BigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-start_datetime", "-id"]

    def __str__(self):
        return f"{self.table_name} [{self.status}]"


class Role(models.Model):
    name = models.CharField(max_length=50, unique=True)
    is_admin = models.BooleanField(
        default=False, help_text="Full access to every system and the management pages."
    )
    systems = models.ManyToManyField(System, blank=True, related_name="roles")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class UserRole(models.Model):
    username = models.CharField(max_length=150, unique=True)
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name="users")

    class Meta:
        ordering = ["username"]

    def __str__(self):
        return f"{self.username} ({self.role})"


WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]  # date.weekday(): Monday = 0


class Schedule(models.Model):
    """When a group of tables should start running automatically (times use settings.TIME_ZONE)."""

    class Kind(models.TextChoices):
        ONCE = "once", "Once"
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    name = models.CharField(max_length=100, blank=True)
    tables = models.ManyToManyField(TableName, blank=True, related_name="schedules")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.DAILY)
    run_date = models.DateField(null=True, blank=True, help_text="Only for one-time schedules")
    run_time = models.TimeField()
    weekdays = models.CharField(max_length=20, blank=True, help_text="Comma-separated, Monday=0")
    enabled = models.BooleanField(default=True)
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["run_time", "id"]

    def __str__(self):
        return f"{self.name or 'Schedule'}: {self.describe()}"

    @property
    def weekday_list(self):
        return sorted(int(d) for d in self.weekdays.split(",") if d.strip() != "")

    def describe(self):
        at = self.run_time.strftime("%H:%M")
        if self.kind == self.Kind.ONCE:
            return f"Once on {self.run_date:%Y-%m-%d} at {at}"
        if self.kind == self.Kind.WEEKLY:
            return f"Weekly on {', '.join(WEEKDAY_NAMES[d] for d in self.weekday_list)} at {at}"
        return f"Daily at {at}"
