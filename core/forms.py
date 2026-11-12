import re

from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.core.validators import validate_email
from django.utils import timezone

from .models import WEEKDAY_NAMES, Role, Schedule, System, TableName, UserRole
from .scheduling import compute_next_run, next_run


class SystemForm(forms.ModelForm):
    class Meta:
        model = System
        fields = ["name"]


class TableNameForm(forms.ModelForm):
    class Meta:
        model = TableName
        fields = [
            "name",
            "query",
            "source_db",
            "source_table",
            "destination_db",
            "destination_table",
            "parallel_connections",
            "conditions",
            "update_type",
            "merge_keys",
            "mail_to",
            "mail_cc",
            "wait_hours",
            "error_mail_to",
        ]
        labels = {
            "name": "Table name",
            "source_db": "Source DB",
            "destination_db": "Destination DB",
            "parallel_connections": "No. of parallel connections",
            "conditions": "Conditions (optional)",
            "update_type": "Updation type",
            "merge_keys": "Merge key column(s) - required for Merge, comma-separated",
            "mail_to": "Mail to (optional)",
            "mail_cc": "Mail cc (optional)",
            "wait_hours": "Wait timing (in hours) - required if conditions is set",
            "error_mail_to": "Mail to (when error) (optional)",
        }
        widgets = {
            "query": forms.Textarea(attrs={"rows": 3}),
            "conditions": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, system=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.system = system

    @staticmethod
    def _clean_emails(value):
        emails = [e.strip() for e in value.replace(";", ",").split(",") if e.strip()]
        for e in emails:
            validate_email(e)
        return ", ".join(emails)

    def clean_mail_to(self):
        return self._clean_emails(self.cleaned_data["mail_to"])

    def clean_mail_cc(self):
        return self._clean_emails(self.cleaned_data["mail_cc"])

    def clean_merge_keys(self):
        keys = [k.strip() for k in self.cleaned_data["merge_keys"].replace(";", ",").split(",") if k.strip()]
        for key in keys:
            if not re.fullmatch(r"[A-Za-z0-9_$]+", key):
                raise forms.ValidationError(
                    f"Invalid column name {key!r}: use letters, digits, _ and $ only."
                )
        if len({k.lower() for k in keys}) != len(keys):
            raise forms.ValidationError("A key column is listed more than once.")
        return ", ".join(keys)

    def clean_error_mail_to(self):
        return self._clean_emails(self.cleaned_data["error_mail_to"])

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("update_type") == TableName.UpdateType.MERGE and not cleaned.get("merge_keys") \
                and "merge_keys" not in self.errors:
            self.add_error("merge_keys", "Merge needs at least one key column to match rows on.")
        conditions = (cleaned.get("conditions") or "").strip()
        if conditions and cleaned.get("wait_hours") is None and "wait_hours" not in self.errors:
            self.add_error("wait_hours", "Wait timing is required when conditions is set.")
        return cleaned

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if self.system and self.system.tables.filter(name=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("This system already has a table with that name.")
        return name


class RoleCheckedAuthenticationForm(AuthenticationForm):
    """Login form that only lets in usernames listed in UserRole."""

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not UserRole.objects.filter(username__iexact=user.get_username()).exists():
            raise forms.ValidationError(
                "Contact admin to include your login.", code="no_role"
            )


class RoleForm(forms.ModelForm):
    class Meta:
        model = Role
        fields = ["name", "systems"]
        labels = {"systems": "Systems this role can access"}
        widgets = {"systems": forms.CheckboxSelectMultiple}


class UserRoleForm(forms.ModelForm):
    class Meta:
        model = UserRole
        fields = ["username", "role"]

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if UserRole.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("This username is already listed.")
        return username


class TablesChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.system.name} / {obj.name}"


class ScheduleForm(forms.ModelForm):
    tables = TablesChoiceField(
        queryset=TableName.objects.select_related("system").order_by("system__name", "name"),
        widget=forms.CheckboxSelectMultiple,
        label="Tables to start",
        error_messages={"required": "Pick at least one table."},
    )
    weekdays = forms.MultipleChoiceField(
        choices=list(enumerate(WEEKDAY_NAMES)),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Days of the week",
    )
    field_order = ["name", "tables", "kind", "run_date", "run_time", "weekdays", "enabled"]

    class Meta:
        model = Schedule
        fields = ["name", "kind", "run_date", "run_time", "enabled"]
        labels = {
            "name": "Name (optional)",
            "kind": "Repeat",
            "run_date": "Date",
            "run_time": "Time",
            "enabled": "Enabled",
        }
        widgets = {
            "run_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "run_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kind"].widget.attrs["data-kind-toggle"] = "1"
        if self.instance.pk:
            self.initial["weekdays"] = [str(d) for d in self.instance.weekday_list]
            self.initial["tables"] = list(self.instance.tables.values_list("pk", flat=True))
        else:
            self.initial["enabled"] = True

    @property
    def picker(self):
        """Data for the System -> Table dropdowns: every system with its tables, plus the
        tables already chosen (from the submitted form, or the saved schedule)."""
        systems = {}
        for table in self.fields["tables"].queryset:
            entry = systems.setdefault(
                table.system_id, {"id": table.system_id, "name": table.system.name, "tables": []}
            )
            entry["tables"].append({"id": table.pk, "name": table.name})
        selected = []
        for value in self["tables"].value() or []:
            try:
                selected.append(int(value))
            except (TypeError, ValueError):
                pass  # tampered input; the field's own validation reports it
        return {"systems": list(systems.values()), "selected": selected}

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get("kind")
        run_date = cleaned.get("run_date")
        run_time = cleaned.get("run_time")
        weekdays = cleaned.get("weekdays") or []
        if kind == Schedule.Kind.ONCE:
            if run_date is None:
                self.add_error("run_date", "Pick a date for a one-time schedule.")
            elif run_time is not None:
                if next_run(kind, run_time, run_date, [], timezone.now()) is None:
                    self.add_error("run_date", "That date and time is already in the past.")
            cleaned["weekdays"] = []
        elif kind == Schedule.Kind.WEEKLY:
            if not weekdays:
                self.add_error("weekdays", "Pick at least one day of the week.")
            cleaned["run_date"] = None
        elif kind == Schedule.Kind.DAILY:
            cleaned["run_date"] = None
            cleaned["weekdays"] = []
        return cleaned

    def save(self, commit=True):
        schedule = super().save(commit=False)
        schedule.run_date = self.cleaned_data.get("run_date")
        days = sorted(int(x) for x in self.cleaned_data["weekdays"])
        schedule.weekdays = ",".join(str(d) for d in days)
        schedule.next_run_at = compute_next_run(schedule)
        if commit:
            schedule.save()
            schedule.tables.set(self.cleaned_data["tables"])
        else:
            old_save_m2m = self.save_m2m

            def save_m2m():
                old_save_m2m()
                schedule.tables.set(self.cleaned_data["tables"])

            self.save_m2m = save_m2m
        return schedule
