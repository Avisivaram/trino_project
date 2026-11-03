from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("systems/", views.systems, name="systems"),
    path("systems/<int:system_id>/tables/add/", views.add_table, name="add_table"),
    path("systems/<int:system_id>/delete/", views.delete_system, name="delete_system"),
    path("tables/<int:table_id>/delete/", views.delete_table, name="delete_table"),
]
