import re
import threading
import time
from datetime import datetime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from . import analytics, charts, runner, transfer
from .models import Role, System, TableName, TableRun, UserRole

NOW = timezone.make_aware(datetime(2026, 11, 12, 12, 0), timezone.get_current_timezone())


def at(days_ago, hour=2, minute=0):
    day = timezone.localdate(NOW) - timedelta(days=days_ago)
    return timezone.make_aware(datetime(day.year, day.month, day.day, hour, minute), timezone.get_current_timezone())


def make_table(system, name="t", **kw):
    return TableName.objects.create(
        system=system, name=name, query="q", source_db="a", source_table="b",
        destination_db="c", destination_table="d", parallel_connections=1, **kw,
    )


def make_run(table, status, start, wait_s=0, proc_s=600, message="", never_ran=False):
    """A finished run: waits `wait_s`, then processes `proc_s` (never_ran: stuck in Waiting)."""
    run = TableRun.objects.create(table_name=table, status=status, success_status=message)
    running_since = None if never_ran else start + timedelta(seconds=wait_s)
    end = start + timedelta(seconds=wait_s + proc_s) if status not in ("running", "waiting") else None
    TableRun.objects.filter(pk=run.pk).update(start_datetime=start, running_since=running_since, end_datetime=end)
    return TableRun.objects.get(pk=run.pk)


class FormatTests(TestCase):
    def test_fmt_duration(self):
        f = analytics.fmt_duration
        self.assertEqual([f(0), f(45), f(60), f(125), f(3600), f(3660), f(7200)], ["0s", "45s", "1m", "2m 05s", "1h", "1h 01m", "2h"])

    def test_split_times(self):
        table = make_table(System.objects.create(name="s"))
        run = make_run(table, "completed", at(1), wait_s=1800, proc_s=600)
        self.assertEqual(analytics.split_times(run), (1800.0, 600.0))
        stuck = make_run(table, "failed", at(1, 5), proc_s=3600, never_ran=True)
        self.assertEqual(analytics.split_times(stuck), (3600.0, 0.0))  # never left Waiting


class ReportTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user("boss", password="pw12345")
        admin_role = Role.objects.create(name="adm", is_admin=True)
        UserRole.objects.create(username="boss", role=admin_role)
        self.user = get_user_model().objects.get(username="boss")
        self.sys_a = System.objects.create(name="A")
        self.sys_b = System.objects.create(name="B")
        self.orders = make_table(self.sys_a, "orders")
        self.items = make_table(self.sys_a, "items")
        self.other = make_table(self.sys_b, "other")
        self.idle = make_table(self.sys_a, "idle")

        # current 30-day window: 14 Oct .. 12 Nov
        make_run(self.orders, "completed", at(2, 2), wait_s=0, proc_s=600, message="Success")
        make_run(self.orders, "completed", at(2, 14), wait_s=1800, proc_s=1200, message="Success")  # same day, 14:00
        make_run(self.orders, "completed", at(5, 2), proc_s=1800, message="Success")
        make_run(self.orders, "failed", at(5, 3), proc_s=60, message="OperationalError: boom\ntraceback line")
        make_run(self.items, "failed", at(8, 3), proc_s=30, message="OperationalError: boom")
        make_run(self.items, "stopped", at(3, 9), proc_s=100, message="Stopped by user")
        make_run(self.items, "running", at(0, 9))  # still in progress today
        # previous window: 14 Sep .. 13 Oct
        make_run(self.orders, "completed", at(40, 2), proc_s=300, message="Success")
        make_run(self.orders, "completed", at(41, 2), proc_s=300, message="Success")
        make_run(self.orders, "failed", at(42, 2), proc_s=10, message="x")
        make_run(self.orders, "failed", at(43, 2), proc_s=10, message="x")
        # too old for either window
        make_run(self.orders, "completed", at(80, 2), proc_s=300, message="Success")
        # a different system
        make_run(self.other, "completed", at(1, 2), proc_s=900, message="Success")

    def report(self, **kw):
        kw.setdefault("now", NOW)
        return analytics.build_report(self.user, kw.pop("days", 30), kw.pop("system_id", None), **kw)

    def tile(self, report, label):
        return next(t for t in report["tiles"] if t["label"] == label)

    def test_headline_numbers(self):
        r = self.report()
        # finished runs in the window: orders 4 (3 ok + 1 fail), items 2 (1 fail + 1 stopped), other 1 ok = 7
        self.assertEqual(self.tile(r, "Runs")["value"], "7")
        # completed 4 vs failed 2 -> stopped is not a failure
        self.assertEqual(self.tile(r, "Success rate")["value"], "67%")
        self.assertEqual(self.tile(r, "Failed runs")["value"], "2")
        self.assertEqual(r["in_progress"], 1)
        self.assertEqual(self.tile(r, "Runs")["sub"], "1 still in progress")

    def test_time_totals_split_waiting_from_processing(self):
        r = self.report()
        # total = every finished run's wait+processing (seconds)
        total = 600 + (1800 + 1200) + 1800 + 60 + 30 + 100 + 900
        self.assertEqual(self.tile(r, "Total run time")["value"], analytics.fmt_duration(total))
        self.assertIn("30m of it waiting", self.tile(r, "Total run time")["sub"])
        # avg processing over the 4 completed runs only: (600+1200+1800+900)/4 = 1125s
        self.assertEqual(self.tile(r, "Avg processing time")["value"], analytics.fmt_duration(1125))

    def test_deltas_compare_with_the_previous_period(self):
        r = self.report()
        runs = self.tile(r, "Runs")["delta"]  # 7 now vs 4 before
        self.assertEqual((runs["arrow"], runs["text"], runs["tone"]), ("▲", "3 more than the previous 30 days", "neutral"))
        rate = self.tile(r, "Success rate")["delta"]  # 67% vs 50%
        self.assertEqual((rate["arrow"], rate["tone"]), ("▲", "good"))
        self.assertIn("16.7 pts", rate["text"])
        failed = self.tile(r, "Failed runs")["delta"]  # 2 vs 2
        self.assertEqual(failed["text"], "no change vs the previous 30 days")

    def test_no_delta_noise_when_both_periods_are_empty(self):
        later = NOW + timedelta(days=400)
        r = analytics.build_report(self.user, 7, now=later)
        self.assertEqual(self.tile(r, "Runs")["value"], "0")
        self.assertEqual(self.tile(r, "Runs")["delta"]["text"], "")
        self.assertEqual(self.tile(r, "Success rate")["value"], "—")

    def test_daily_buckets_cover_every_day_including_empty_ones(self):
        r = self.report()
        days = {d["date"]: d["totals"] for d in r["daily"]}
        self.assertEqual(len(r["daily"]), 30)
        self.assertEqual(r["daily"][0]["date"], timezone.localdate(NOW) - timedelta(days=29))
        self.assertEqual(r["daily"][-1]["date"], timezone.localdate(NOW))
        d = days[timezone.localdate(at(2))]
        self.assertEqual((d.completed, d.failed, d.stopped), (2, 0, 0))
        self.assertEqual((d.waiting, d.processing), (1800, 1800))
        self.assertEqual(days[timezone.localdate(at(4))].runs, 0)

    def test_runs_are_bucketed_by_local_day_not_utc(self):
        # 00:30 IST is still the previous day in UTC
        t = make_table(self.sys_b, "late")
        make_run(t, "completed", at(1, 0, 30), proc_s=60)
        r = self.report(system_id=self.sys_b.pk)
        day = next(d for d in r["daily"] if d["date"] == timezone.localdate(at(1)))
        self.assertEqual(day["totals"].completed, 2)  # 'other' (02:00) + 'late' (00:30)

    def test_hours_use_local_time(self):
        r = self.report()
        self.assertEqual(r["hourly"][2], 3)   # 02:00 IST: orders x2, other x1
        self.assertEqual(r["hourly"][3], 2)   # the two failures
        self.assertEqual(r["hourly"][9], 1)   # the stopped run
        self.assertEqual(r["hourly"][14], 1)
        self.assertEqual(sum(r["hourly"]), 7)

    def test_per_table_rows_and_idle_tables(self):
        r = self.report()
        rows = {x["name"]: x for x in r["tables"]}
        self.assertEqual(rows["orders"]["runs"], 4)
        self.assertEqual(rows["orders"]["success"], "75%")
        self.assertEqual(rows["orders"]["failed"], 1)
        self.assertEqual(rows["items"]["last_status"], "Running")  # latest run, even in progress
        self.assertEqual([x["name"] for x in r["tables"]][0], "orders")  # busiest first
        self.assertEqual(r["idle_tables"], ["A / idle"])

    def test_common_errors_group_on_the_first_line(self):
        r = self.report()
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(r["errors"][0]["message"], "OperationalError: boom")
        self.assertEqual(r["errors"][0]["count"], 2)
        self.assertEqual(r["errors"][0]["tables"], ["A / items", "A / orders"])

    def test_system_filter(self):
        r = self.report(system_id=self.sys_b.pk)
        self.assertEqual(self.tile(r, "Runs")["value"], "1")
        self.assertEqual(r["system_id"], self.sys_b.pk)
        self.assertEqual(self.report(system_id=99999)["system_id"], None)  # unknown id ignored

    def test_a_role_only_sees_its_own_systems(self):
        get_user_model().objects.create_user("ex", password="pw12345")
        role = Role.objects.create(name="r")
        role.systems.set([self.sys_b])
        UserRole.objects.create(username="ex", role=role)
        user = get_user_model().objects.get(username="ex")
        r = analytics.build_report(user, 30, now=NOW)
        self.assertEqual(self.tile(r, "Runs")["value"], "1")
        self.assertEqual([o["name"] for o in r["system_options"]], ["B"])
        # asking for another system's data does nothing
        r = analytics.build_report(user, 30, self.sys_a.pk, now=NOW)
        self.assertEqual(self.tile(r, "Runs")["value"], "1")


def path_points(d):
    """x and y coordinates used by a chart segment path (commands M H V Q Z only)."""
    xs, ys = [], []
    for cmd, args in re.findall(r"([MHVQ])([^MHVQZ]*)", d):
        n = [float(v) for v in re.findall(r"-?\d+\.?\d*", args)]
        if cmd == "M":
            xs.append(n[0]); ys.append(n[1])
        elif cmd == "H":
            xs.append(n[0])
        elif cmd == "V":
            ys.append(n[0])
        elif cmd == "Q":
            xs += [n[0], n[2]]; ys += [n[1], n[3]]
    return xs, ys


def marks(svg, css):
    return re.findall(rf'<path d="([^"]+)" class="mark {css}"', svg)


class ChartTests(TestCase):
    def cats(self, n):
        return [{"short": f"d{i}", "long": f"Day {i}"} for i in range(n)]

    def test_nice_step(self):
        self.assertEqual([charts.nice_step(8), charts.nice_step(3), charts.nice_step(0), charts.nice_step(23)], [2, 1, 1, 10])
        self.assertEqual(charts.nice_step(5.2, integer=False), 2)
        self.assertEqual(charts.nice_step(0.5, integer=False), 0.2)

    def test_all_zero_means_no_chart(self):
        self.assertIsNone(charts.columns_chart(self.cats(3), [{"css": "c-count", "label": "x", "values": [0, 0, 0]}], aria="x"))

    def test_one_mark_and_one_hover_target_per_day(self):
        chart = charts.columns_chart(self.cats(30), [{"css": "c-count", "label": "Runs", "values": [i % 5 + 1 for i in range(30)]}], aria="x")
        svg = str(chart["svg"])
        self.assertEqual(svg.count('class="hit"'), 30)
        self.assertEqual(len(marks(svg, "c-count")), 30)
        self.assertNotIn("nan", svg.lower())

    def test_bars_are_never_thicker_than_24px(self):
        for n in (3, 7, 30):
            svg = str(charts.columns_chart(self.cats(n), [{"css": "c-count", "label": "Runs", "values": [4] * n}], aria="x")["svg"])
            for d in marks(svg, "c-count"):
                xs, _ = path_points(d)
                self.assertLessEqual(max(xs) - min(xs), 24.01, n)

    def test_data_end_is_rounded_and_baseline_end_is_square(self):
        svg = str(charts.columns_chart(self.cats(2), [{"css": "c-count", "label": "Runs", "values": [5, 5]}], aria="x")["svg"])
        d = marks(svg, "c-count")[0]
        self.assertEqual(d.count("Q"), 2)  # only the top corners are curved
        self.assertTrue(d.startswith("M"))
        xs, ys = path_points(d)
        base_y = float(re.search(r'y1="([\d.]+)" y2="[\d.]+" class="base"', svg).group(1))
        self.assertAlmostEqual(max(ys), base_y, places=1)  # sits on the baseline

    def test_failed_side_hangs_below_the_zero_line(self):
        series = [
            {"css": "c-completed", "label": "Completed", "side": "up", "values": [4, 0]},
            {"css": "c-failed", "label": "Failed", "side": "down", "values": [1, 2]},
        ]
        chart = charts.columns_chart(self.cats(2), series, aria="x")
        svg = str(chart["svg"])
        base_y = float(re.search(r'y1="([\d.]+)" y2="[\d.]+" class="base"', svg).group(1))
        up = marks(svg, "c-completed")
        down = marks(svg, "c-failed")
        self.assertEqual((len(up), len(down)), (1, 2))
        self.assertLessEqual(max(path_points(up[0])[1]), base_y + 0.01)    # above the line
        self.assertGreaterEqual(min(path_points(down[0])[1]), base_y - 0.01)  # below the line
        # one scale on both sides: 2 failed runs are twice as tall as 1
        h = [max(path_points(d)[1]) - min(path_points(d)[1]) for d in down]
        self.assertAlmostEqual(h[1] / h[0], 2.0, places=1)
        self.assertEqual(chart["headers"], ["Day", "Completed", "Failed", "Total"])
        self.assertEqual(chart["rows"][0], ["Day 0", "4", "1", "5"])

    def test_no_failures_means_no_space_wasted_below_the_line(self):
        svg = str(charts.columns_chart(self.cats(2), [{"css": "c-failed", "label": "F", "side": "down", "values": [0, 0]}, {"css": "c-completed", "label": "C", "values": [3, 4]}], aria="x")["svg"])
        base_y = float(re.search(r'y1="([\d.]+)" y2="[\d.]+" class="base"', svg).group(1))
        self.assertAlmostEqual(base_y, charts.MT + charts.PH, places=1)  # zero line is the bottom of the plot

    def test_stacked_segments_leave_a_two_pixel_surface_gap(self):
        series = [
            {"css": "c-processing", "label": "P", "values": [10]},
            {"css": "c-waiting", "label": "W", "values": [10]},
        ]
        svg = str(charts.columns_chart(self.cats(1), series, aria="x", integer=False)["svg"])
        lower = path_points(marks(svg, "c-processing")[0])[1]
        upper = path_points(marks(svg, "c-waiting")[0])[1]
        self.assertAlmostEqual(min(lower) - max(upper), charts.GAP, places=1)

    def test_tiny_segments_stay_visible(self):
        series = [{"css": "c-a", "label": "A", "values": [1000]}, {"css": "c-b", "label": "B", "values": [1]}]
        svg = str(charts.columns_chart(self.cats(1), series, aria="x")["svg"])
        ys = path_points(marks(svg, "c-b")[0])[1]
        self.assertGreaterEqual(max(ys) - min(ys), 2.0)

    def test_time_axis_is_scaled_by_the_divisor(self):
        chart = charts.columns_chart(self.cats(2), [{"css": "c-count", "label": "T", "values": [7200, 3600]}], aria="x", integer=False, divisor=3600.0, unit_label="hours")
        svg = str(chart["svg"])
        self.assertIn(">hours<", svg)
        ticks = [float(t) for t in re.findall(r'class="tick">([\d.]+)</text>', svg) if "." in t or t.isdigit()]
        self.assertIn(2.0, ticks)
        self.assertLessEqual(max(ticks), 4.0)

    def test_data_in_labels_is_escaped(self):
        cats = [{"short": "<b>x</b>", "long": '"><script>alert(1)</script>'}]
        svg = str(charts.columns_chart(cats, [{"css": "c-count", "label": "<i>Runs</i>", "values": [3]}], aria='a"b')["svg"])
        for raw in ("<script>", "<b>x</b>", "<i>Runs</i>"):
            self.assertNotIn(raw, svg)

    def test_ranked_bars(self):
        items = [
            {"label": "<img src=x>", "value": 6, "title": "<img src=x>", "rows": []},
            {"label": "small", "value": 3, "title": "small", "rows": []},
        ]
        out = charts.ranked_bars(items)
        self.assertNotIn("<img", str(out["html"]))
        self.assertIn("width:100.0%", str(out["html"]))
        self.assertIn("width:50.0%", str(out["html"]))
        self.assertIsNone(charts.ranked_bars([]))


class AnalyticsViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        User.objects.create_user("boss", password="pw12345")
        User.objects.create_user("ex", password="pw12345")
        self.system = System.objects.create(name="Sales")
        self.hidden = System.objects.create(name="Secret")
        admin_role = Role.objects.create(name="adm", is_admin=True)
        role = Role.objects.create(name="r")
        role.systems.set([self.system])
        UserRole.objects.create(username="boss", role=admin_role)
        UserRole.objects.create(username="ex", role=role)
        self.admin, self.executer = self.client_class(), self.client_class()
        self.admin.login(username="boss", password="pw12345")
        self.executer.login(username="ex", password="pw12345")
        self.table = make_table(self.system, "orders")
        self.secret_table = make_table(self.hidden, "payroll")
        make_run(self.table, "completed", timezone.now() - timedelta(days=1), proc_s=300, message="Success")
        make_run(self.secret_table, "failed", timezone.now() - timedelta(days=1), proc_s=30, message="payroll exploded")

    def test_anonymous_users_are_sent_to_login(self):
        self.assertEqual(self.client_class().get("/analytics/").status_code, 302)

    def test_every_role_sees_the_tab_and_the_page(self):
        for client in (self.admin, self.executer):
            page = client.get("/analytics/")
            self.assertEqual(page.status_code, 200)
            self.assertIn(">Analytics</a>", page.content.decode())

    def test_a_role_never_sees_other_systems_data(self):
        page = self.executer.get("/analytics/").content.decode()
        self.assertIn("Sales / orders", page)
        self.assertNotIn("payroll", page)
        self.assertNotIn("Secret", page)
        self.assertNotIn("exploded", page)
        # even when asking for it directly
        page = self.executer.get(f"/analytics/?system={self.hidden.pk}").content.decode()
        self.assertNotIn("payroll", page)

    def test_admin_sees_everything_and_can_filter(self):
        page = self.admin.get("/analytics/").content.decode()
        self.assertIn("Sales / orders", page)
        self.assertIn("Secret / payroll", page)
        self.assertIn("payroll exploded", page)
        only = self.admin.get(f"/analytics/?system={self.system.pk}").content.decode()
        self.assertNotIn("payroll", only)

    def test_range_filter(self):
        for value, expected in (("7", 7), ("90", 90), ("30", 30), ("5", 30), ("abc", 30), ("", 30)):
            page = self.admin.get(f"/analytics/?range={value}").content.decode()
            self.assertIn(f'class="on" aria-current="true">Last {expected} days', page, value)

    def test_junk_system_param_is_ignored(self):
        self.assertEqual(self.admin.get("/analytics/?system=abc").status_code, 200)
        self.assertEqual(self.admin.get("/analytics/?system=-5").status_code, 200)

    def test_each_chart_has_a_table_view_and_a_legend(self):
        page = self.admin.get("/analytics/").content.decode()
        self.assertEqual(page.count("Table view"), 4)
        self.assertIn("Completed", page)
        self.assertIn("Waiting for condition", page)

    def test_names_and_errors_from_data_are_escaped(self):
        evil = make_table(self.system, "<img src=x onerror=alert(1)>")
        make_run(evil, "failed", timezone.now() - timedelta(hours=3), proc_s=5, message="<script>alert('x')</script>")
        page = self.admin.get("/analytics/").content.decode()
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;alert", page)

    def test_empty_period_shows_empty_states(self):
        TableRun.objects.all().delete()
        page = self.admin.get("/analytics/").content.decode()
        self.assertIn("No finished runs in this period.", page)
        self.assertIn("No table has run in this period yet.", page)
        self.assertEqual(self.admin.get("/analytics/").status_code, 200)


@override_settings(CONDITION_RECHECK_SECONDS=0.05)
class RunningSinceTests(TransactionTestCase):
    """runner records when a run leaves Waiting - the basis of the waiting/processing split."""

    def patch(self, **fns):
        for name, fn in fns.items():
            p = mock.patch.object(transfer, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def wait_for(self, run, statuses):
        end = time.time() + 5
        while time.time() < end:
            run.refresh_from_db()
            if run.status in statuses:
                return run
            time.sleep(0.02)
        raise AssertionError(run.status)

    def test_completed_run_records_when_it_started_processing(self):
        calls = iter([False, False, True])
        self.patch(check_condition=lambda t: next(calls), run_transfer=lambda t, h: time.sleep(0.05))
        table = make_table(System.objects.create(name="s"), conditions="x", wait_hours=1)
        run = runner.start_run(table)
        run = self.wait_for(run, ["completed"])
        self.assertIsNotNone(run.running_since)
        self.assertGreater(run.running_since, run.start_datetime)  # it waited first
        self.assertGreaterEqual(run.end_datetime, run.running_since)
        waiting, processing = analytics.split_times(run)
        self.assertGreater(waiting, 0.05)
        self.assertGreater(processing, 0.04)

    def test_a_run_that_never_got_past_waiting_has_no_running_since(self):
        self.patch(check_condition=lambda t: False, run_transfer=mock.Mock())
        table = make_table(System.objects.create(name="s2"), conditions="x", wait_hours="0.00002")
        run = self.wait_for(runner.start_run(table), ["failed"])
        self.assertIsNone(run.running_since)
        waiting, processing = analytics.split_times(run)
        self.assertEqual(processing, 0.0)
        self.assertGreater(waiting, 0)
