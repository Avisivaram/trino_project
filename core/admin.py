from django.contrib import admin

from .models import System, TableName


class TableNameInline(admin.TabularInline):
    model = TableName
    extra = 1


@admin.register(System)
class SystemAdmin(admin.ModelAdmin):
    inlines = [TableNameInline]
