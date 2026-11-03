from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .forms import SystemForm
from .models import System, TableName


def home(request):
    return redirect("systems" if request.user.is_authenticated else "login")


@login_required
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
        {"systems": System.objects.prefetch_related("tables"), "form": form},
    )


@login_required
@require_POST
def add_table(request, system_id):
    system = get_object_or_404(System, pk=system_id)
    # Accept several names at once, one per line or comma-separated.
    raw = request.POST.get("names", "").replace(",", "\n")
    names = [n.strip() for n in raw.splitlines() if n.strip()]
    added = 0
    for name in names:
        _, created = TableName.objects.get_or_create(system=system, name=name)
        added += created
    messages.success(request, f"Added {added} table(s) to {system.name}.")
    return redirect("systems")


@login_required
@require_POST
def delete_table(request, table_id):
    get_object_or_404(TableName, pk=table_id).delete()
    return redirect("systems")


@login_required
@require_POST
def delete_system(request, system_id):
    get_object_or_404(System, pk=system_id).delete()
    return redirect("systems")
