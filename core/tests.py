import os
import threading
import time
import unittest
from unittest import mock

import MySQLdb
from django.conf import settings
from django.test import TestCase, TransactionTestCase, override_settings

from . import runner, transfer
from .models import System, TableName, TableRun


def make_table(**overrides):
    system, _ = System.objects.get_or_create(name="sys")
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


def wait_for(run, statuses, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run.refresh_from_db()
        if run.status in statuses:
            return run
        time.sleep(0.02)
    raise AssertionError(f"run stayed {run.status!r}, wanted {statuses}")


@override_settings(CONDITION_RECHECK_SECONDS=0.05)
class RunnerTests(TransactionTestCase):
    """The run state machine, with the database/Spark work replaced by fakes."""

    def patch(self, **fns):
        for name, fn in fns.items():
            p = mock.patch.object(transfer, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_no_conditions_goes_straight_through(self):
        calls = []
        self.patch(run_transfer=lambda table, handle: calls.append(table.name))
        run = runner.start_run(make_table())
        self.assertEqual(run.status, TableRun.Status.WAITING)  # step 1
        run = wait_for(run, ["completed"])
        self.assertEqual(run.success_status, "Success")
        self.assertIsNotNone(run.end_datetime)
        self.assertEqual(calls, ["t"])

    def test_waits_until_condition_true(self):
        results = iter([False, False, True])
        seen = []

        def check(table):
            seen.append(TableRun.objects.get(table_name=table).status)
            return next(results)

        self.patch(check_condition=check, run_transfer=lambda t, h: None)
        run = runner.start_run(make_table(conditions="select 1 as `Condition`", wait_hours=1))
        wait_for(run, ["completed"])
        self.assertEqual(seen, ["waiting"] * 3)  # still Waiting while checking

    def test_status_is_running_during_transfer(self):
        inside = threading.Event()
        release = threading.Event()

        def transfer_fn(table, handle):
            inside.set()
            release.wait(5)

        self.patch(run_transfer=transfer_fn)
        run = runner.start_run(make_table())
        self.assertTrue(inside.wait(5))
        run.refresh_from_db()
        self.assertEqual(run.status, TableRun.Status.RUNNING)
        release.set()
        wait_for(run, ["completed"])

    def test_condition_never_true_fails_after_wait_hours(self):
        self.patch(check_condition=lambda t: False, run_transfer=mock.Mock())
        run = runner.start_run(make_table(conditions="x", wait_hours="0.00002"))  # ~0.07s
        run = wait_for(run, ["failed"])
        self.assertIn("not met within", run.success_status)
        transfer.run_transfer.assert_not_called()

    def test_condition_error_is_captured(self):
        def boom(table):
            raise ValueError("Conditions query must return a column named 'Condition'.")

        self.patch(check_condition=boom)
        run = wait_for(runner.start_run(make_table(conditions="x", wait_hours=1)), ["failed"])
        self.assertIn("named 'Condition'", run.success_status)

    def test_transfer_error_is_captured(self):
        def boom(table, handle):
            raise RuntimeError("destination unreachable")

        self.patch(run_transfer=boom)
        run = wait_for(runner.start_run(make_table()), ["failed"])
        self.assertEqual(run.success_status, "RuntimeError: destination unreachable")
        self.assertIsNotNone(run.end_datetime)

    def test_stop_while_waiting(self):
        self.patch(check_condition=lambda t: False, run_transfer=mock.Mock())
        table = make_table(conditions="x", wait_hours=1)
        run = runner.start_run(table)
        time.sleep(0.15)
        self.assertEqual(runner.stop_runs(table), 1)
        run = wait_for(run, ["stopped"])
        self.assertEqual(run.success_status, "Stopped by user")
        time.sleep(0.2)
        run.refresh_from_db()
        self.assertEqual(run.status, TableRun.Status.STOPPED)
        transfer.run_transfer.assert_not_called()
        self.assertNotIn(run.pk, runner._handles)  # thread exited

    def test_stop_while_running_wins_over_completion(self):
        inside = threading.Event()
        finished = threading.Event()

        def transfer_fn(table, handle):
            inside.set()
            handle.stop_event.wait(5)  # like a Spark job that gets cancelled...
            finished.set()  # ...and returns normally

        self.patch(run_transfer=transfer_fn)
        table = make_table()
        run = runner.start_run(table)
        self.assertTrue(inside.wait(5))
        runner.stop_runs(table)
        self.assertTrue(finished.wait(5))
        time.sleep(0.2)
        run.refresh_from_db()
        self.assertEqual(run.status, TableRun.Status.STOPPED)
        self.assertEqual(run.success_status, "Stopped by user")

    def test_error_after_stop_is_not_reported_as_failure(self):
        inside = threading.Event()

        def transfer_fn(table, handle):
            inside.set()
            handle.stop_event.wait(5)
            raise RuntimeError("job cancelled")

        self.patch(run_transfer=transfer_fn)
        table = make_table()
        run = runner.start_run(table)
        inside.wait(5)
        runner.stop_runs(table)
        time.sleep(0.3)
        run.refresh_from_db()
        self.assertEqual(run.status, TableRun.Status.STOPPED)

    def test_cannot_start_twice(self):
        release = threading.Event()
        self.patch(run_transfer=lambda t, h: release.wait(5))
        table = make_table()
        first = runner.start_run(table)
        self.assertIsNotNone(first)
        self.assertIsNone(runner.start_run(table))
        release.set()
        wait_for(first, ["completed"])
        second = runner.start_run(table)  # fine once finished
        self.assertIsNotNone(second)
        wait_for(second, ["completed"])  # finish while the fake transfer is still patched in

    def test_orphaned_active_runs_are_failed(self):
        table = make_table()
        orphan = TableRun.objects.create(table_name=table, status=TableRun.Status.RUNNING)
        self.assertEqual(runner.reap_orphans(), 1)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, TableRun.Status.FAILED)
        self.assertIn("restarted", orphan.success_status)


def mysql_available():
    cfg = settings.TRANSFER_DB
    try:
        MySQLdb.connect(
            host=cfg["HOST"], port=int(cfg["PORT"]), user=cfg["USER"], passwd=cfg["PASSWORD"]
        ).close()
        return True
    except MySQLdb.Error:
        return False


class MySQLTransferTests(TransactionTestCase):
    """Condition check and merge against a real MySQL server (temporary schemas)."""

    SRC, DST = "tmp_trino_src", "tmp_trino_dst"

    def setUp(self):
        if not mysql_available():
            self.skipTest("MySQL not reachable")
        self.conn = transfer.connect(None)
        cur = self.conn.cursor()
        for db in (self.SRC, self.DST):
            cur.execute(f"DROP DATABASE IF EXISTS {db}")
            cur.execute(f"CREATE DATABASE {db}")
        cur.execute(f"CREATE TABLE {self.SRC}.flags (ready INT, name VARCHAR(20))")
        self.addCleanup(self.cleanup)

    def cleanup(self):
        cur = self.conn.cursor()
        for db in (self.SRC, self.DST):
            cur.execute(f"DROP DATABASE IF EXISTS {db}")
        self.conn.close()

    def table(self, conditions):
        self._n = getattr(self, "_n", 0) + 1
        return make_table(
            name=f"t{self._n}", source_db=self.SRC, conditions=conditions, wait_hours=1
        )

    def test_condition_reads_first_cell_of_condition_column(self):
        cur = self.conn.cursor()
        t = self.table("SELECT COUNT(*) > 0 AS `Condition` FROM flags WHERE ready = 1;")
        self.assertFalse(transfer.check_condition(t))  # no rows yet
        cur.execute(f"INSERT INTO {self.SRC}.flags VALUES (0, 'a')")
        self.conn.commit()
        self.assertFalse(transfer.check_condition(t))
        cur.execute(f"INSERT INTO {self.SRC}.flags VALUES (1, 'b')")
        self.conn.commit()
        self.assertTrue(transfer.check_condition(t))

    def test_condition_column_name_is_case_insensitive_and_strings_work(self):
        self.assertTrue(transfer.check_condition(self.table("SELECT 'true' AS `CONDITION`")))
        self.assertTrue(transfer.check_condition(self.table("SELECT 1 AS `condition`")))
        self.assertFalse(transfer.check_condition(self.table("SELECT 0 AS `Condition`")))
        self.assertFalse(transfer.check_condition(self.table("SELECT 'no' AS `Condition`")))

    def test_condition_without_condition_column_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "named 'Condition'"):
            transfer.check_condition(self.table("SELECT 1 AS other"))

    def test_condition_query_cannot_write(self):
        with self.assertRaises(MySQLdb.Error):
            transfer.check_condition(self.table(f"INSERT INTO flags VALUES (9, 'x')"))

    def make_dest(self, with_key=False, extra_cols=""):
        """Destination d(id, grp, v) holding (1,a,old1) (2,a,old2) (3,b,old3); staging with new data."""
        cur = self.conn.cursor()
        key = ", PRIMARY KEY (id)" if with_key else ""
        cur.execute(f"CREATE TABLE {self.DST}.d (id INT, grp VARCHAR(5), v VARCHAR(10){key})")
        cur.execute(f"INSERT INTO {self.DST}.d VALUES (1,'a','old1'),(2,'a','old2'),(3,'b','old3')")
        cur.execute(f"CREATE TABLE {self.DST}.d_staging (id INT, grp VARCHAR(5), v VARCHAR(10))")
        self.conn.commit()

    def stage(self, rows):
        cur = self.conn.cursor()
        cur.executemany(f"INSERT INTO {self.DST}.d_staging VALUES (%s,%s,%s)", rows)
        self.conn.commit()

    def rows(self):
        cur = self.conn.cursor()
        cur.execute(f"SELECT id, grp, v FROM {self.DST}.d ORDER BY id, grp")
        return list(cur.fetchall())

    def merge(self, keys):
        transfer.merge_staging_into_destination(self.DST, "d", "d_staging", keys)

    def test_merge_on_chosen_key_updates_matches_and_inserts_new_rows(self):
        self.make_dest()  # note: no primary key on the destination
        self.stage([(2, "a", "new2"), (4, "c", "new4")])
        self.merge(["id"])
        self.assertEqual(
            self.rows(), [(1, "a", "old1"), (2, "a", "new2"), (3, "b", "old3"), (4, "c", "new4")]
        )

    def test_merge_never_deletes_rows_missing_from_the_source(self):
        self.make_dest()
        self.stage([(1, "a", "x")])
        self.merge(["id"])
        self.assertEqual(len(self.rows()), 3)

    def test_merge_is_repeatable_without_creating_duplicates(self):
        self.make_dest()
        self.stage([(2, "a", "new2"), (4, "c", "new4")])
        self.merge(["id"])
        self.merge(["id"])
        self.assertEqual(len(self.rows()), 4)

    def test_composite_key_must_match_on_every_key_column(self):
        self.make_dest()
        self.stage([(2, "a", "same-key"), (2, "z", "other-grp")])
        self.merge(["id", "grp"])
        self.assertEqual(
            self.rows(),
            [(1, "a", "old1"), (2, "a", "same-key"), (2, "z", "other-grp"), (3, "b", "old3")],
        )

    def test_key_names_are_case_insensitive(self):
        self.make_dest()
        self.stage([(2, "a", "new2")])
        self.merge(["ID"])
        self.assertIn((2, "a", "new2"), self.rows())

    def test_null_keys_match_each_other(self):
        cur = self.conn.cursor()
        self.make_dest()
        cur.execute(f"INSERT INTO {self.DST}.d VALUES (NULL, 'n', 'oldnull')")
        self.conn.commit()
        self.stage([(None, "n", "newnull")])
        self.merge(["id"])
        self.assertEqual(self.rows()[0], (None, "n", "newnull"))
        self.assertEqual(len(self.rows()), 4)  # updated, not inserted again

    def test_all_columns_are_keys_just_inserts_missing_rows(self):
        self.make_dest()
        self.stage([(1, "a", "old1"), (9, "z", "new")])
        self.merge(["id", "grp", "v"])
        self.assertEqual(len(self.rows()), 4)

    def test_duplicate_keys_in_the_source_are_an_error_and_nothing_changes(self):
        self.make_dest()
        self.stage([(7, "a", "first"), (7, "a", "second")])
        with self.assertRaisesRegex(ValueError, "more than one row for merge key"):
            self.merge(["id"])
        self.assertEqual(len(self.rows()), 3)

    def test_bad_keys_are_errors(self):
        self.make_dest()
        self.stage([(1, "a", "x")])
        with self.assertRaisesRegex(ValueError, "at least one key"):
            self.merge([])
        with self.assertRaisesRegex(ValueError, "not in the query result"):
            self.merge(["nope"])
        with self.assertRaisesRegex(ValueError, "to exist"):
            transfer.merge_staging_into_destination(self.DST, "missing", "d_staging", ["id"])

    def test_extra_source_columns_missing_in_destination_are_an_error(self):
        self.make_dest()
        cur = self.conn.cursor()
        cur.execute(f"ALTER TABLE {self.DST}.d_staging ADD COLUMN extra INT")
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "Columns not in"):
            self.merge(["id"])

    def test_identifiers_are_validated(self):
        with self.assertRaises(ValueError):
            transfer.ident("d; DROP TABLE x", "destination table")


@unittest.skipUnless(os.environ.get("RUN_SPARK_TESTS") == "1", "set RUN_SPARK_TESTS=1 to run (needs Java)")
class SparkEndToEndTests(TransactionTestCase):
    """Real Spark + MySQL. Slow: starts a local Spark session."""

    SRC, DST = "tmp_trino_src", "tmp_trino_dst"

    def setUp(self):
        if not mysql_available():
            self.skipTest("MySQL not reachable")
        self.conn = transfer.connect(None)
        self.conn.autocommit(True)  # no stale snapshot while Spark writes
        cur = self.conn.cursor()
        for db in (self.SRC, self.DST):
            cur.execute(f"DROP DATABASE IF EXISTS {db}")
            cur.execute(f"CREATE DATABASE {db}")
        cur.execute(f"CREATE TABLE {self.SRC}.items (id INT PRIMARY KEY, v VARCHAR(20))")
        cur.executemany(
            f"INSERT INTO {self.SRC}.items VALUES (%s, %s)", [(i, f"v{i}") for i in range(1, 11)]
        )
        self.conn.commit()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        cur = self.conn.cursor()
        for db in (self.SRC, self.DST):
            cur.execute(f"DROP DATABASE IF EXISTS {db}")
        self.conn.close()

    def table(self, update_type, name="t", **kw):
        return make_table(
            name=name,
            query="SELECT id, v FROM items WHERE id <= 5;",
            source_db=self.SRC,
            destination_db=self.DST,
            destination_table="d",
            update_type=update_type,
            **kw,
        )

    def run_to_end(self, table, timeout=240):
        run = runner.start_run(table)
        return wait_for(run, ["completed", "failed", "stopped"], timeout=timeout)

    def dest_rows(self, name="d"):
        cur = self.conn.cursor()
        cur.execute(f"SELECT id, v FROM {self.DST}.{name} ORDER BY id")
        return list(cur.fetchall())

    def test_overwrite_append_merge_and_partitions(self):
        partitions_seen = []
        real_write = transfer._write

        def spy(df, db, table_name, mode, partitions):
            partitions_seen.append((df.rdd.getNumPartitions(), partitions, mode))
            return real_write(df, db, table_name, mode, partitions)

        with mock.patch.object(transfer, "_write", spy):
            # overwrite: creates the table, then replaces it
            run = self.run_to_end(self.table("overwrite", parallel_connections=4))
            self.assertEqual((run.status, run.success_status), ("completed", "Success"), run.success_status)
            self.assertEqual(len(self.dest_rows()), 5)
            self.conn.cursor().execute(f"INSERT INTO {self.DST}.d VALUES (99, 'stale')")
            self.conn.commit()
            run = self.run_to_end(TableName.objects.get(name="t"))
            self.assertEqual(run.status, "completed", run.success_status)
            self.assertEqual([r[0] for r in self.dest_rows()], [1, 2, 3, 4, 5])  # stale row gone

            # append: adds on top of existing rows (use a table without a PK clash)
            cur = self.conn.cursor()
            cur.execute(f"DROP TABLE {self.DST}.d")
            self.conn.commit()
            t2 = self.table("append", name="t_append", parallel_connections=3)
            self.assertEqual(self.run_to_end(t2).status, "completed")
            self.assertEqual(len(self.dest_rows()), 5)
            self.assertEqual(self.run_to_end(t2).status, "completed")
            self.assertEqual(len(self.dest_rows()), 10)  # appended again

        self.assertEqual(partitions_seen[0][:2], (4, 4))
        self.assertEqual(partitions_seen[-1][:2], (3, 3))

    def test_merge_uses_staging_table(self):
        cur = self.conn.cursor()
        cur.execute(f"CREATE TABLE {self.DST}.d (id INT, v VARCHAR(20))")  # no primary key needed
        cur.execute(f"INSERT INTO {self.DST}.d VALUES (1, 'old1'), (50, 'keep')")
        self.conn.commit()
        run = self.run_to_end(self.table("merge", name="t_merge", merge_keys="id"))
        self.assertEqual((run.status, run.success_status), ("completed", "Success"), run.success_status)
        self.assertEqual(
            self.dest_rows(), [(1, "v1"), (2, "v2"), (3, "v3"), (4, "v4"), (5, "v5"), (50, "keep")]
        )
        self.assertEqual(len(self.dest_rows("d_staging")), 5)  # staging = destination table + "_staging"

    def test_error_is_written_to_success_status(self):
        t = self.table("overwrite", name="t_bad")
        t.query = "SELECT nope FROM items"
        t.save()
        run = self.run_to_end(t)
        self.assertEqual(run.status, "failed")
        self.assertIn("nope", run.success_status)

    def test_stop_cancels_a_running_spark_job(self):
        t = self.table("overwrite", name="t_slow")
        t.query = "SELECT id, SLEEP(60) AS s FROM items WHERE id = 1"
        t.save()
        run = runner.start_run(t)
        wait_for(run, ["running"], timeout=240)
        time.sleep(5)  # let the Spark job actually start
        handle = runner._handles[run.pk]
        began = time.time()
        runner.stop_runs(t)
        run = wait_for(run, ["stopped"])
        self.assertEqual(run.success_status, "Stopped by user")
        deadline = time.time() + 30
        while run.pk in runner._handles and time.time() < deadline:
            time.sleep(0.2)
        self.assertNotIn(run.pk, runner._handles, "worker thread did not exit after Stop")
        self.assertLess(time.time() - began, 30)
        self.assertIsNotNone(handle.spark)


class MergeKeyFormTests(TestCase):
    def form(self, **kw):
        from .forms import TableNameForm

        data = dict(
            name="t", query="q", source_db="a", source_table="b", destination_db="c",
            destination_table="d", parallel_connections=1, update_type="merge", wait_hours="1",
        )
        data.update(kw)
        return TableNameForm(data, system=System.objects.get_or_create(name="s")[0])

    def test_merge_requires_key_columns(self):
        f = self.form()
        self.assertFalse(f.is_valid())
        self.assertIn("merge_keys", f.errors)
        f = self.form(merge_keys="  ")
        self.assertFalse(f.is_valid())

    def test_keys_are_cleaned_and_saved(self):
        f = self.form(merge_keys=" id ; Grp,  day ")
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data["merge_keys"], "id, Grp, day")

    def test_bad_key_names_are_rejected(self):
        self.assertFalse(self.form(merge_keys="id; DROP TABLE x").is_valid())
        f = self.form(merge_keys="id, bad name")
        self.assertFalse(f.is_valid())
        self.assertFalse(self.form(merge_keys="id, ID").is_valid())  # listed twice

    def test_other_update_types_do_not_need_keys(self):
        for kind in ("append", "overwrite"):
            f = self.form(update_type=kind)
            self.assertTrue(f.is_valid(), f.errors)
