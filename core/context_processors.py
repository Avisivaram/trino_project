from .permissions import get_role


def role(request):
    user_role = get_role(request.user)
    return {
        "user_role": user_role,
        "is_admin": bool(user_role and user_role.is_admin),
    }
