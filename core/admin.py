from django.contrib import admin

from .models import Role, System, TableName, UserRole


class TableNameInline(admin.TabularInline):
    model = TableName
    extra = 1


@admin.register(System)
class SystemAdmin(admin.ModelAdmin):
    inlines = [TableNameInline]


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("name", "is_admin")
    filter_horizontal = ("systems",)


@admin.register(UserRole)
class UserRoleAdmin(admin.ModelAdmin):
    list_display = ("username", "role")
