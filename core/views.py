from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import analytics as analytics_data
from . import monitor
from . import runner
from .forms import RoleForm, ScheduleForm, SystemForm, TableNameForm, UserRoleForm
from .models import Role, Schedule, System, TableName, UserRole
from .scheduling import compute_next_run
from .permissions import (
    accessible_systems,
    admin_required,
    any_role_required,
    get_role,
)


def home(request):
    role = get_role(request.user)
    if role is None:
        return redirect("login")
    return redirect("systems" if role.is_admin else "dashboard")


# ---- Systems & tables (admin roles only) ---------------------------------


@admin_required
def systems(request):
    if request.method == "POST":
        form = SystemForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "System added.")
            return redirect("systems")
    else:
        form = SystemForm()
    return render(
        request,
        "core/systems.html",
        {"systems": System.objects.prefetch_related("tables__schedules"), "form": form},
    )


@admin_required
def add_table(request, system_id):
    system = get_object_or_404(System, pk=system_id)
    if request.method == "POST":
        form = TableNameForm(request.POST, system=system)
        if form.is_valid():
            table = form.save(commit=False)
            table.system = system
            table.save()
            messages.success(request, f"Added table {table.name} to {system.name}.")
            return redirect("systems")
    else:
        form = TableNameForm(system=system)
    return render(request, "core/table_form.html", {"form": form, "system": system})


@admin_required
@require_POST
def delete_table(request, table_id):
    get_object_or_404(TableName, pk=table_id).delete()
    return redirect("systems")


@admin_required
@require_POST
def delete_system(request, system_id):
    get_object_or_404(System, pk=system_id).delete()
    return redirect("systems")


@admin_required
def edit_table(request, table_id):
    table = get_object_or_404(TableName, pk=table_id)
    if request.method == "POST":
        form = TableNameForm(request.POST, instance=table, system=table.system)
        if form.is_valid():
            form.save()
            messages.success(request, f"Updated table {table.name}.")
            return redirect("systems")
    else:
        form = TableNameForm(instance=table, system=table.system)
    return render(
        request,
        "core/table_form.html",
        {"form": form, "system": table.system, "editing": True},
    )


# ---- Analytics (any role, limited to the role's systems) -----------------


@any_role_required
def analytics(request):
    try:
        days = int(request.GET.get("range", analytics_data.DEFAULT_RANGE))
    except ValueError:
        days = analytics_data.DEFAULT_RANGE
    if days not in analytics_data.RANGES:
        days = analytics_data.DEFAULT_RANGE
    try:
        system_id = int(request.GET.get("system") or 0) or None
    except ValueError:
        system_id = None
    runner.reap_orphans()  # runs left active by a previous server process must not show as live
    report = analytics_data.build_report(request.user, days, system_id)
    live_waiting, live_running = monitor.active_counts(request.user)
    return render(
        request,
        "core/analytics.html",
        {
            "report": report,
            "charts": analytics_data.build_charts(report),
            "ranges": analytics_data.RANGES,
            "live_waiting": live_waiting,
            "live_running": live_running,
        },
    )


# ---- Active queries (any role, limited to the role's systems) -------------


def _active_report(request):
    try:
        page = int(request.GET.get("page", 1))
    except ValueError:
        page = 1
    page = max(page, 1)
    return monitor.active_report(
        request.user, request.GET.get("status", ""), request.GET.get("q", ""), page
    )


@any_role_required
def active_queries(request):
    runner.reap_orphans()  # runs left active by a previous server process must not show as live
    return render(request, "core/active.html", {"active": _active_report(request)})


@any_role_required
def active_queries_fragment(request):
    """The live part of the page; it polls this every few seconds with the same filters."""
    runner.reap_orphans()
    response = render(request, "core/_active_monitor.html", {"active": _active_report(request)})
    response["Cache-Control"] = "no-store"
    return response


# ---- Dashboard & run control (any role, limited to the role's systems) ----


@any_role_required
def dashboard(request):
    runner.reap_orphans()
    systems = list(accessible_systems(request.user).prefetch_related("tables__runs", "tables__schedules"))
    any_active = any(t.is_active for s in systems for t in s.tables.all())
    return render(
        request, "core/dashboard.html", {"systems": systems, "any_active": any_active}
    )


def _accessible_table_or_404(request, table_id):
    return get_object_or_404(
        TableName, pk=table_id, system__in=accessible_systems(request.user)
    )


@any_role_required
@require_POST
def start_table(request, table_id):
    table = _accessible_table_or_404(request, table_id)
    runner.reap_orphans()
    if runner.start_run(table) is None:
        messages.info(request, f"{table.name} is already running.")
    else:
        messages.success(request, f"Started {table.name}.")
    return redirect("dashboard")


@any_role_required
@require_POST
def stop_table(request, table_id):
    table = _accessible_table_or_404(request, table_id)
    runner.reap_orphans()
    if runner.stop_runs(table):
        messages.success(request, f"Stopped {table.name}.")
    else:
        messages.info(request, f"{table.name} is not running.")
    return redirect("dashboard")


# ---- Schedules (admin roles only; their own tab) ---------------------------


@admin_required
def schedules(request):
    return render(
        request,
        "core/schedules.html",
        {"schedules": Schedule.objects.prefetch_related("tables__system")},
    )


@admin_required
def add_schedule(request):
    if request.method == "POST":
        form = ScheduleForm(request.POST)
        if form.is_valid():
            schedule = form.save()
            messages.success(request, f"Schedule added: {schedule.describe()}.")
            return redirect("schedules")
    else:
        form = ScheduleForm()
    return render(request, "core/schedule_form.html", {"form": form})


@admin_required
def edit_schedule(request, schedule_id):
    schedule = get_object_or_404(Schedule, pk=schedule_id)
    if request.method == "POST":
        form = ScheduleForm(request.POST, instance=schedule)
        if form.is_valid():
            form.save()
            messages.success(request, f"Schedule updated: {schedule.describe()}.")
            return redirect("schedules")
    else:
        form = ScheduleForm(instance=schedule)
    return render(request, "core/schedule_form.html", {"form": form, "editing": True})


@admin_required
@require_POST
def toggle_schedule(request, schedule_id):
    schedule = get_object_or_404(Schedule, pk=schedule_id)
    schedule.enabled = not schedule.enabled
    schedule.next_run_at = compute_next_run(schedule)
    if schedule.enabled and schedule.next_run_at is None:
        messages.error(request, "That one-time schedule is in the past. Edit it to pick a new date.")
        return redirect("schedules")
    schedule.save(update_fields=["enabled", "next_run_at"])
    messages.success(request, f"Schedule {'enabled' if schedule.enabled else 'disabled'}.")
    return redirect("schedules")


@admin_required
@require_POST
def delete_schedule(request, schedule_id):
    get_object_or_404(Schedule, pk=schedule_id).delete()
    messages.success(request, "Schedule deleted.")
    return redirect("schedules")


# ---- Access control: roles and users (admin roles only) -------------------


@admin_required
def roles(request):
    if request.method == "POST":
        form = RoleForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Role added.")
            return redirect("roles")
    else:
        form = RoleForm()
    return render(
        request,
        "core/roles.html",
        {"roles": Role.objects.prefetch_related("systems", "users"), "form": form},
    )


@admin_required
def edit_role(request, role_id):
    role = get_object_or_404(Role, pk=role_id)
    if role.is_admin:
        messages.info(request, "The admin role always has access to everything.")
        return redirect("roles")
    if request.method == "POST":
        form = RoleForm(request.POST, instance=role)
        if form.is_valid():
            form.save()
            messages.success(request, f"Updated role {role.name}.")
            return redirect("roles")
    else:
        form = RoleForm(instance=role)
    return render(request, "core/role_form.html", {"form": form, "role": role})


@admin_required
@require_POST
def delete_role(request, role_id):
    role = get_object_or_404(Role, pk=role_id)
    if role.is_admin:
        messages.error(request, "The admin role can't be deleted.")
    elif role.users.exists():
        messages.error(request, f"Role {role.name} is still assigned to users. Reassign them first.")
    else:
        role.delete()
        messages.success(request, f"Deleted role {role.name}.")
    return redirect("roles")


@admin_required
def users(request):
    if request.method == "POST":
        form = UserRoleForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "User added.")
            return redirect("users")
    else:
        form = UserRoleForm()
    return render(
        request,
        "core/users.html",
        {
            "entries": UserRole.objects.select_related("role"),
            "roles": Role.objects.all(),
            "form": form,
        },
    )


def _is_self(request, entry):
    return entry.username.lower() == request.user.get_username().lower()


@admin_required
@require_POST
def change_user_role(request, entry_id):
    entry = get_object_or_404(UserRole, pk=entry_id)
    if _is_self(request, entry):
        messages.error(request, "You can't change your own role.")
        return redirect("users")
    role = get_object_or_404(Role, pk=request.POST.get("role"))
    entry.role = role
    entry.save(update_fields=["role"])
    messages.success(request, f"{entry.username} is now {role.name}.")
    return redirect("users")


@admin_required
@require_POST
def delete_user(request, entry_id):
    entry = get_object_or_404(UserRole, pk=entry_id)
    if _is_self(request, entry):
        messages.error(request, "You can't remove your own login.")
    else:
        entry.delete()
        messages.success(request, f"Removed {entry.username}.")
    return redirect("users")
