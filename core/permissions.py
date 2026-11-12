from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from .models import System, UserRole


def get_role(user):
    """Return the user's Role object, or None if the user is not listed."""
    if not user.is_authenticated:
        return None
    entry = (
        UserRole.objects.select_related("role")
        .filter(username__iexact=user.get_username())
        .first()
    )
    return entry.role if entry else None


def is_admin(user):
    role = get_role(user)
    return bool(role and role.is_admin)


def accessible_systems(user):
    """Systems the user may see: all for admin roles, else the role's systems."""
    role = get_role(user)
    if role is None:
        return System.objects.none()
    if role.is_admin:
        return System.objects.all()
    return role.systems.all()


def _deny(request, role):
    if role is not None:
        messages.error(request, "You don't have permission to open that page.")
        return redirect("dashboard")
    messages.error(request, "Contact admin to include your login.")
    return redirect("login")


def admin_required(view):
    """Login required, and the user's role must be an admin role."""

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        role = get_role(request.user)
        if role is not None and role.is_admin:
            return view(request, *args, **kwargs)
        return _deny(request, role)

    return wrapper


def any_role_required(view):
    """Login required, and the user must be listed with some role."""

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        role = get_role(request.user)
        if role is not None:
            return view(request, *args, **kwargs)
        return _deny(request, role)

    return wrapper
