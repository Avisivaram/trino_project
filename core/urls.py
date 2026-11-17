from django.contrib.auth import views as auth_views
from django.urls import path

from . import views
from .forms import RoleCheckedAuthenticationForm

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", auth_views.LoginView.as_view(authentication_form=RoleCheckedAuthenticationForm), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("analytics/", views.analytics, name="analytics"),
    path("active/", views.active_queries, name="active"),
    path("active/fragment/", views.active_queries_fragment, name="active_fragment"),
    path("systems/", views.systems, name="systems"),
    path("systems/<int:system_id>/tables/add/", views.add_table, name="add_table"),
    path("systems/<int:system_id>/delete/", views.delete_system, name="delete_system"),
    path("schedules/", views.schedules, name="schedules"),
    path("schedules/add/", views.add_schedule, name="add_schedule"),
    path("schedules/<int:schedule_id>/edit/", views.edit_schedule, name="edit_schedule"),
    path("schedules/<int:schedule_id>/toggle/", views.toggle_schedule, name="toggle_schedule"),
    path("schedules/<int:schedule_id>/delete/", views.delete_schedule, name="delete_schedule"),
    path("roles/", views.roles, name="roles"),
    path("roles/<int:role_id>/edit/", views.edit_role, name="edit_role"),
    path("roles/<int:role_id>/delete/", views.delete_role, name="delete_role"),
    path("users/", views.users, name="users"),
    path("users/<int:entry_id>/role/", views.change_user_role, name="change_user_role"),
    path("users/<int:entry_id>/delete/", views.delete_user, name="delete_user"),
    path("tables/<int:table_id>/edit/", views.edit_table, name="edit_table"),
    path("tables/<int:table_id>/start/", views.start_table, name="start_table"),
    path("tables/<int:table_id>/stop/", views.stop_table, name="stop_table"),
    path("tables/<int:table_id>/delete/", views.delete_table, name="delete_table"),
]
