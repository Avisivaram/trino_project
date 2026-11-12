from datetime import date, datetime, timedelta
from datetime import time as dtime
from datetime import timezone as dt_timezone
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from . import runner, scheduling
from .forms import ScheduleForm
from .models import Role, Schedule, System, TableName, UserRole


def make_table(**overrides):
    system = overrides.pop("system", None) or System.objects.get_or_create(name="sys")[0]
    fields = dict(
        system=system,
        name="t",
        query="select 1",
        source_db="src",
        source_table="s",
        destination_db="dst",
        destination_table="d",
        parallel_connections=2,
        update_type=TableName.UpdateType.APPEND,
    )
    fields.update(overrides)
    return TableName.objects.create(**fields)


def ist(y, m, d, hh=0, mm=0, ss=0):
    return timezone.make_aware(datetime(y, m, d, hh, mm, ss), timezone.get_current_timezone())


class NextRunTests(TestCase):
    def test_project_uses_india_time(self):
        self.assertEqual(settings.TIME_ZONE, "Asia/Kolkata")

    def test_daily_today_if_still_ahead_else_tomorrow(self):
        t = dtime(9, 0)
        nr = scheduling.next_run
        self.assertEqual(nr("daily", t, None, [], ist(2026, 11, 9, 8, 0)), ist(2026, 11, 9, 9, 0))
        self.assertEqual(nr("daily", t, None, [], ist(2026, 11, 9, 9, 0)), ist(2026, 11, 10, 9, 0))
        self.assertEqual(nr("daily", t, None, [], ist(2026, 11, 9, 23, 0)), ist(2026, 11, 10, 9, 0))

    def test_weekly_picks_next_chosen_weekday(self):
        # 2026-11-09 is a Monday; Monday=0, Wednesday=2
        self.assertEqual(date(2026, 11, 9).weekday(), 0)
        t = dtime(9, 0)
        nr = scheduling.next_run
        self.assertEqual(nr("weekly", t, None, [0, 2], ist(2026, 11, 9, 8, 0)), ist(2026, 11, 9, 9, 0))
        self.assertEqual(nr("weekly", t, None, [0, 2], ist(2026, 11, 9, 10, 0)), ist(2026, 11, 11, 9, 0))
        self.assertEqual(nr("weekly", t, None, [0], ist(2026, 11, 9, 10, 0)), ist(2026, 11, 16, 9, 0))

    def test_once_only_in_the_future(self):
        t = dtime(9, 0)
        nr = scheduling.next_run
        self.assertEqual(nr("once", t, date(2026, 11, 12), [], ist(2026, 11, 9)), ist(2026, 11, 12, 9, 0))
        self.assertIsNone(nr("once", t, date(2026, 11, 8), [], ist(2026, 11, 9)))

    def test_time_is_read_in_india_time_not_utc(self):
        nxt = scheduling.next_run("daily", dtime(9, 0), None, [], ist(2026, 11, 9, 8, 0))
        self.assertEqual(nxt.astimezone(dt_timezone.utc).strftime("%H:%M"), "03:30")  # 09:00 IST


class TickTests(TestCase):
    def setUp(self):
        self.table = make_table()
        self.table2 = make_table(name="t2")
        for name in ("start_run", "reap_orphans"):
            p = mock.patch.object(runner, name)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def schedule(self, tables=None, **kw):
        fields = dict(kind="daily", run_time=dtime(9, 0), enabled=True)
        fields.update(kw)
        s = Schedule.objects.create(**fields)
        s.tables.set([self.table] if tables is None else tables)
        return s

    def test_due_schedule_starts_the_table_and_moves_to_next_day(self):
        s = self.schedule(next_run_at=ist(2026, 11, 9, 9, 0))
        self.assertEqual(scheduling.tick(ist(2026, 11, 9, 9, 0, 20)), 1)
        self.start_run.assert_called_once_with(self.table)
        s.refresh_from_db()
        self.assertEqual(s.last_result, "Started 1 table(s)")
        self.assertEqual(s.next_run_at, ist(2026, 11, 10, 9, 0))
        self.assertTrue(s.enabled)

    def test_one_schedule_starts_all_of_its_tables(self):
        self.other = make_table(name="t3")
        s = self.schedule(tables=[self.table, self.table2, self.other], next_run_at=ist(2026, 11, 9, 9, 0))
        scheduling.tick(ist(2026, 11, 9, 9, 0, 5))
        started = {c.args[0] for c in self.start_run.call_args_list}
        self.assertEqual(started, {self.table, self.table2, self.other})
        s.refresh_from_db()
        self.assertEqual(s.last_result, "Started 3 table(s)")

    def test_a_table_in_two_schedules_is_started_by_each(self):
        self.schedule(next_run_at=ist(2026, 11, 9, 9, 0))
        self.schedule(tables=[self.table, self.table2], run_time=dtime(9, 2), next_run_at=ist(2026, 11, 9, 9, 2))
        scheduling.tick(ist(2026, 11, 9, 9, 3))
        self.assertEqual(self.start_run.call_count, 3)

    def test_not_yet_due_does_nothing(self):
        self.schedule(next_run_at=ist(2026, 11, 9, 9, 0))
        self.assertEqual(scheduling.tick(ist(2026, 11, 9, 8, 59)), 0)
        self.start_run.assert_not_called()

    def test_disabled_schedule_never_fires(self):
        self.schedule(next_run_at=ist(2026, 11, 9, 9, 0), enabled=False)
        self.assertEqual(scheduling.tick(ist(2026, 11, 9, 9, 1)), 0)
        self.start_run.assert_not_called()

    def test_once_fires_then_disables_itself(self):
        s = self.schedule(kind="once", run_date=date(2026, 11, 9), next_run_at=ist(2026, 11, 9, 9, 0))
        now = ist(2026, 11, 9, 9, 0, 5)
        scheduling.tick(now)
        s.refresh_from_db()
        self.assertFalse(s.enabled)
        self.assertIsNone(s.next_run_at)
        scheduling.tick(now + timedelta(days=1))
        self.assertEqual(self.start_run.call_count, 1)

    def test_missed_schedule_is_skipped_not_run_late(self):
        s = self.schedule(next_run_at=ist(2026, 11, 9, 9, 0))
        scheduling.tick(ist(2026, 11, 9, 14, 0))  # server was off all morning
        self.start_run.assert_not_called()
        s.refresh_from_db()
        self.assertTrue(s.last_result.startswith("Missed"))
        self.assertIn("2026-11-09 09:00", s.last_result)
        self.assertEqual(s.next_run_at, ist(2026, 11, 10, 9, 0))

    def test_tables_already_running_are_skipped_and_named(self):
        self.start_run.side_effect = lambda table: None if table.name == "t" else object()
        s = self.schedule(tables=[self.table, self.table2], next_run_at=ist(2026, 11, 9, 9, 0))
        scheduling.tick(ist(2026, 11, 9, 9, 0, 5))
        s.refresh_from_db()
        self.assertEqual(s.last_result, "Started 1 table(s); skipped (already running): t")

    def test_schedule_without_tables_says_so(self):
        s = self.schedule(tables=[], next_run_at=ist(2026, 11, 9, 9, 0))
        scheduling.tick(ist(2026, 11, 9, 9, 0, 5))
        s.refresh_from_db()
        self.assertIn("no tables", s.last_result)
        self.start_run.assert_not_called()

    def test_two_tickers_cannot_both_fire_the_same_schedule(self):
        s = self.schedule(next_run_at=ist(2026, 11, 9, 9, 0))
        stale_copy = Schedule.objects.get(pk=s.pk)  # what a second process would have read
        now = ist(2026, 11, 9, 9, 0, 5)
        self.assertIsNotNone(scheduling.fire(s, now))
        self.assertIsNone(scheduling.fire(stale_copy, now))
        self.assertEqual(self.start_run.call_count, 1)


class ScheduleFormTests(TestCase):
    def setUp(self):
        self.t1 = make_table()
        self.t2 = make_table(name="t2", system=System.objects.create(name="other"))

    def data(self, **kw):
        d = {"tables": [self.t1.pk], "kind": "daily", "run_time": "09:30", "enabled": "on"}
        d.update(kw)
        return d

    def test_daily_computes_next_run_and_keeps_the_tables(self):
        form = ScheduleForm(self.data(tables=[self.t1.pk, self.t2.pk], name="Morning load"))
        self.assertTrue(form.is_valid(), form.errors)
        s = form.save()
        self.assertEqual(set(s.tables.all()), {self.t1, self.t2})
        self.assertEqual((s.name, s.run_time, s.enabled), ("Morning load", dtime(9, 30), True))
        self.assertGreater(s.next_run_at, timezone.now())
        self.assertEqual(s.describe(), "Daily at 09:30")

    def test_at_least_one_table_is_needed(self):
        form = ScheduleForm(self.data(tables=[]))
        self.assertFalse(form.is_valid())
        self.assertIn("Pick at least one table.", form.errors["tables"])

    def test_table_choices_are_labelled_with_their_system(self):
        labels = [label for _, label in ScheduleForm().fields["tables"].choices]
        self.assertIn("sys / t", labels)
        self.assertIn("other / t2", labels)

    def test_time_is_required(self):
        self.assertFalse(ScheduleForm(self.data(run_time="")).is_valid())

    def test_weekly_needs_days(self):
        self.assertFalse(ScheduleForm(self.data(kind="weekly")).is_valid())
        form = ScheduleForm(self.data(kind="weekly", weekdays=["4", "0"]))
        self.assertTrue(form.is_valid(), form.errors)
        s = form.save()
        self.assertEqual(s.weekdays, "0,4")
        self.assertEqual(s.describe(), "Weekly on Mon, Fri at 09:30")

    def test_once_needs_a_future_date(self):
        self.assertFalse(ScheduleForm(self.data(kind="once")).is_valid())
        self.assertFalse(ScheduleForm(self.data(kind="once", run_date="2020-01-01")).is_valid())
        future = (timezone.localdate() + timedelta(days=3)).isoformat()
        self.assertTrue(ScheduleForm(self.data(kind="once", run_date=future)).is_valid())

    def test_disabled_schedule_has_no_next_run(self):
        data = self.data()
        del data["enabled"]
        form = ScheduleForm(data)
        self.assertTrue(form.is_valid())
        self.assertIsNone(form.save().next_run_at)

    def test_new_form_starts_enabled(self):
        self.assertTrue(ScheduleForm().initial["enabled"])


class SchedulePickerTests(TestCase):
    """The System -> Table dropdowns are driven by JSON from the form; plain checkboxes remain as a no-JS fallback."""

    def setUp(self):
        get_user_model().objects.create_user("boss", password="pw12345")
        UserRole.objects.create(username="boss", role=Role.objects.create(name="adm", is_admin=True))
        self.client.login(username="boss", password="pw12345")
        self.a = System.objects.create(name="Alpha")
        self.b = System.objects.create(name="Beta")
        self.a1 = make_table(system=self.a, name="a1")
        self.a2 = make_table(system=self.a, name="a2")
        self.b1 = make_table(system=self.b, name="b1")

    def picker_json(self, response):
        import json
        import re

        match = re.search(r'<script id="picker-data" type="application/json">(.*?)</script>', response.content.decode(), re.S)
        self.assertIsNotNone(match, "picker data missing")
        return json.loads(match.group(1))

    def test_add_page_has_system_and_table_dropdowns(self):
        page = self.client.get("/schedules/add/").content.decode()
        self.assertIn("data-picker-system", page)
        self.assertIn("data-picker-table", page)
        self.assertIn("data-picker-add", page)
        self.assertIn('for="picker-system">System<', page)
        self.assertIn('for="picker-table">Table<', page)

    def test_picker_data_groups_tables_by_system(self):
        data = self.picker_json(self.client.get("/schedules/add/"))
        self.assertEqual([s["name"] for s in data["systems"]], ["Alpha", "Beta"])
        alpha = data["systems"][0]
        self.assertEqual([t["name"] for t in alpha["tables"]], ["a1", "a2"])
        self.assertEqual({t["id"] for t in alpha["tables"]}, {self.a1.pk, self.a2.pk})
        self.assertEqual(data["selected"], [])

    def test_edit_page_preselects_the_saved_tables(self):
        schedule = Schedule.objects.create(kind="daily", run_time=dtime(9, 0))
        schedule.tables.set([self.a2, self.b1])
        data = self.picker_json(self.client.get(f"/schedules/{schedule.pk}/edit/"))
        self.assertEqual(sorted(data["selected"]), sorted([self.a2.pk, self.b1.pk]))

    def test_a_failed_submit_keeps_the_chosen_tables(self):
        r = self.client.post(
            "/schedules/add/", {"tables": [self.a1.pk, self.b1.pk], "kind": "weekly", "run_time": "09:00"}
        )  # weekly without days -> invalid
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(self.picker_json(r)["selected"]), sorted([self.a1.pk, self.b1.pk]))
        self.assertFalse(Schedule.objects.exists())

    def test_tampered_table_ids_do_not_break_the_page(self):
        r = self.client.post("/schedules/add/", {"tables": ["abc", "99999"], "kind": "daily", "run_time": "09:00"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.picker_json(r)["selected"], [99999])

    def test_tables_from_several_systems_save_together(self):
        r = self.client.post(
            "/schedules/add/",
            {"tables": [self.a1.pk, self.a2.pk, self.b1.pk], "kind": "daily", "run_time": "02:00", "enabled": "on"},
        )
        self.assertEqual(r.status_code, 302)
        self.assertEqual(set(Schedule.objects.get().tables.all()), {self.a1, self.a2, self.b1})

    def test_checkbox_fallback_is_kept_for_browsers_without_javascript(self):
        page = self.client.get("/schedules/add/").content.decode()
        fallback = page.split("<noscript>")[1].split("</noscript>")[0]
        for table in (self.a1, self.a2, self.b1):
            self.assertIn(f'value="{table.pk}"', fallback)
            self.assertIn('name="tables"', fallback)

    def test_picker_data_is_json_escaped(self):
        make_table(system=System.objects.create(name="</script><b>x"), name="t")
        page = self.client.get("/schedules/add/").content.decode()
        self.assertNotIn("</script><b>x", page)


class ScheduleTabTests(TestCase):
    """The Schedules tab: a page of its own, admin roles only, schedules with many tables."""

    def setUp(self):
        User = get_user_model()
        User.objects.create_user("boss", password="pw12345")
        User.objects.create_user("exec1", password="pw12345")
        self.system = System.objects.create(name="sys")
        self.t1 = make_table(system=self.system)
        self.t2 = make_table(system=self.system, name="t2")
        admin_role = Role.objects.create(name="adm", is_admin=True)
        exec_role = Role.objects.create(name="r1")
        exec_role.systems.set([self.system])
        UserRole.objects.create(username="boss", role=admin_role)
        UserRole.objects.create(username="exec1", role=exec_role)
        self.admin = self.client_class()
        self.admin.login(username="boss", password="pw12345")
        self.executer = self.client_class()
        self.executer.login(username="exec1", password="pw12345")

    def test_schedules_is_a_tab_next_to_dashboard_and_manage_systems(self):
        nav = self.admin.get("/schedules/").content.decode()
        for label in ("Dashboard", "Manage systems", "Schedules", "Roles", "Users"):
            self.assertIn(f">{label}</a>", nav)
        self.assertNotIn(">Schedules</a>", self.executer.get("/dashboard/").content.decode())

    def test_table_form_has_no_schedule_section_any_more(self):
        page = self.admin.get(f"/systems/{self.system.id}/tables/add/").content.decode()
        self.assertNotIn("sched-", page)
        self.assertNotIn("<legend>", page)
        self.assertNotIn("start this table automatically", page)

    def test_add_schedule_with_several_tables(self):
        r = self.admin.post(
            "/schedules/add/",
            {"name": "Nightly", "tables": [self.t1.pk, self.t2.pk], "kind": "daily", "run_time": "02:00", "enabled": "on"},
        )
        self.assertEqual((r.status_code, r.url), (302, "/schedules/"))
        s = Schedule.objects.get()
        self.assertEqual(set(s.tables.all()), {self.t1, self.t2})
        page = self.admin.get("/schedules/").content.decode()
        self.assertIn("Nightly", page)
        self.assertIn("Daily at 02:00", page)
        self.assertIn("sys / t", page)
        self.assertIn("sys / t2", page)

    def test_invalid_schedule_is_not_saved(self):
        r = self.admin.post("/schedules/add/", {"tables": [], "kind": "daily", "run_time": "02:00"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Pick at least one table.", r.content.decode())
        self.assertFalse(Schedule.objects.exists())

    def test_edit_changes_tables_and_time_in_place(self):
        self.admin.post("/schedules/add/", {"tables": [self.t1.pk], "kind": "daily", "run_time": "02:00", "enabled": "on"})
        s = Schedule.objects.get()
        page = self.admin.get(f"/schedules/{s.id}/edit/").content.decode()
        self.assertIn('value="02:00"', page)
        self.assertRegex(page, rf'value="{self.t1.pk}"[^>]*checked')
        r = self.admin.post(
            f"/schedules/{s.id}/edit/",
            {"tables": [self.t2.pk], "kind": "weekly", "weekdays": ["1"], "run_time": "03:30", "enabled": "on"},
        )
        self.assertEqual(r.status_code, 302)
        s.refresh_from_db()
        self.assertEqual(Schedule.objects.count(), 1)
        self.assertEqual(list(s.tables.all()), [self.t2])
        self.assertEqual((s.kind, s.weekdays, s.run_time), ("weekly", "1", dtime(3, 30)))

    def test_toggle_and_delete(self):
        self.admin.post("/schedules/add/", {"tables": [self.t1.pk], "kind": "daily", "run_time": "02:00", "enabled": "on"})
        s = Schedule.objects.get()
        self.admin.post(f"/schedules/{s.id}/toggle/")
        s.refresh_from_db()
        self.assertFalse(s.enabled)
        self.assertIsNone(s.next_run_at)
        self.admin.post(f"/schedules/{s.id}/toggle/")
        s.refresh_from_db()
        self.assertTrue(s.enabled)
        self.assertIsNotNone(s.next_run_at)
        self.admin.post(f"/schedules/{s.id}/delete/")
        self.assertFalse(Schedule.objects.exists())
        self.assertEqual(TableName.objects.count(), 2)  # tables are untouched

    def test_deleting_a_table_just_drops_it_from_its_schedules(self):
        self.admin.post("/schedules/add/", {"tables": [self.t1.pk, self.t2.pk], "kind": "daily", "run_time": "02:00", "enabled": "on"})
        self.t1.delete()
        self.assertEqual(list(Schedule.objects.get().tables.all()), [self.t2])

    def test_non_admin_cannot_open_or_change_schedules(self):
        s = Schedule.objects.create(kind="daily", run_time=dtime(9, 0))
        s.tables.set([self.t1])
        for method, path in (
            ("get", "/schedules/"), ("get", "/schedules/add/"), ("post", "/schedules/add/"),
            ("get", f"/schedules/{s.id}/edit/"), ("post", f"/schedules/{s.id}/edit/"),
            ("post", f"/schedules/{s.id}/toggle/"), ("post", f"/schedules/{s.id}/delete/"),
        ):
            r = getattr(self.executer, method)(path)
            self.assertEqual((r.status_code, r.url), (302, "/dashboard/"), path)
        self.assertEqual(Schedule.objects.count(), 1)
        self.assertTrue(Schedule.objects.get().enabled)

    def test_dashboard_shows_countdown_to_the_earliest_enabled_schedule_of_the_table(self):
        now = timezone.now()
        late = Schedule.objects.create(kind="daily", run_time=dtime(9, 0), next_run_at=now + timedelta(hours=5, minutes=2))
        soon = Schedule.objects.create(kind="daily", run_time=dtime(8, 0), next_run_at=now + timedelta(hours=2, minutes=30))
        off = Schedule.objects.create(kind="daily", run_time=dtime(7, 0), next_run_at=now + timedelta(minutes=10), enabled=False)
        for sch in (late, soon, off):
            sch.tables.set([self.t1, self.t2] if sch is soon else [self.t1])
        for client in (self.admin, self.executer):
            page = client.get("/dashboard/").content.decode()
            self.assertIn("Next schedule in:", page)
            self.assertIn("2\xa0hours", page)       # soon (2h30m), shared by both tables
            self.assertNotIn("10\xa0minutes", page)  # disabled one ignored
            self.assertNotIn("/schedules/", page.split("<main")[1])  # no schedule controls in the page body

    def test_dashboard_says_not_scheduled_for_tables_in_no_schedule(self):
        s = Schedule.objects.create(kind="daily", run_time=dtime(9, 0), next_run_at=timezone.now() + timedelta(hours=1))
        s.tables.set([self.t1])
        page = self.executer.get("/dashboard/").content.decode()
        self.assertEqual(page.count("not scheduled"), 1)  # t2 only

    def test_dashboard_shows_the_time_in_india_time(self):
        s = Schedule.objects.create(kind="daily", run_time=dtime(9, 0), next_run_at=ist(2026, 12, 1, 9, 0))
        s.tables.set([self.t1])
        self.assertIn("(2026-12-01 09:00)", self.executer.get("/dashboard/").content.decode())
