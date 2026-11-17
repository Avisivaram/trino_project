"""Data movement for a table run: condition check, Spark copy, and merge.

Source and destination databases are MySQL schemas on the server configured in
settings.TRANSFER_DB. `source_db` / `destination_db` on a table are schema names.
"""

import hashlib
import os
import re
import shutil
import sys
import threading
import urllib.request
from pathlib import Path

import MySQLdb
from django.conf import settings

from .models import TableName, TableRun

_IDENT = re.compile(r"^[A-Za-z0-9_$]+$")
_TRUE_STRINGS = {"1", "true", "t", "yes", "y"}

_spark_lock = threading.Lock()


# ---- helpers ---------------------------------------------------------------


def ident(name, what):
    """Validate a schema/table name before it is placed in DDL/DML."""
    if not name or not _IDENT.match(name):
        raise ValueError(f"Invalid {what} name: {name!r}")
    return name


def quote(name):
    return "`" + name.replace("`", "``") + "`"


def clean_query(query):
    return (query or "").strip().rstrip(";").strip()


def connect(db=None):
    cfg = settings.TRANSFER_DB
    kwargs = dict(
        host=cfg["HOST"],
        port=int(cfg["PORT"]),
        user=cfg["USER"],
        passwd=cfg["PASSWORD"],
        charset="utf8mb4",
        connect_timeout=10,
    )
    if db:
        kwargs["db"] = db
    return MySQLdb.connect(**kwargs)


def _truthy(value):
    if value is None:
        return False
    if isinstance(value, (bytes, bytearray)):
        value = value.decode(errors="ignore")
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return bool(value)


# ---- step 2: condition -----------------------------------------------------


def check_condition(table):
    """Run the table's conditions query on the source DB.

    Returns True when the first row's 'Condition' column is truthy.
    """
    query = clean_query(table.conditions)
    conn = connect(table.source_db)
    try:
        cur = conn.cursor()
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        cur.execute(query)
        columns = [d[0].lower() for d in (cur.description or [])]
        if "condition" not in columns:
            raise ValueError("Conditions query must return a column named 'Condition'.")
        row = cur.fetchone()
        return False if row is None else _truthy(row[columns.index("condition")])
    finally:
        conn.close()


# ---- step 4: Spark copy ----------------------------------------------------


def _find_java_home():
    if os.environ.get("JAVA_HOME") or shutil.which("java"):
        return
    raise RuntimeError(
        "Java was not found. Install JDK 17+ and set JAVA_HOME (for example in .env)."
    )


def jdbc_jar_path():
    """Path to the MySQL JDBC driver jar, downloading it from Maven Central once.

    The jar goes on Spark's classpath directly. (spark.jars.packages would make
    Spark copy it through Hadoop, which needs winutils.exe on Windows.)
    """
    if settings.SPARK_JDBC_JAR:
        return settings.SPARK_JDBC_JAR
    version = settings.SPARK_JDBC_JAR_VERSION
    target = Path(settings.SPARK_JDBC_JAR_DIR) / f"mysql-connector-j-{version}.jar"
    if target.exists():
        return str(target)
    base = f"https://repo1.maven.org/maven2/com/mysql/mysql-connector-j/{version}/mysql-connector-j-{version}.jar"
    target.parent.mkdir(parents=True, exist_ok=True)
    data = urllib.request.urlopen(base, timeout=60).read()
    expected = urllib.request.urlopen(base + ".sha1", timeout=60).read().decode().split()[0]
    if hashlib.sha1(data).hexdigest() != expected:
        raise RuntimeError("Downloaded MySQL JDBC driver failed its checksum; not using it.")
    tmp = target.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(target)
    return str(target)


def get_spark():
    _find_java_home()
    os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
    from pyspark.sql import SparkSession

    jar = jdbc_jar_path()
    with _spark_lock:
        return (
            SparkSession.builder.appName("trino_project")
            .master(os.environ.get("SPARK_MASTER", "local[*]"))
            .config("spark.driver.extraClassPath", jar)
            .config("spark.executor.extraClassPath", jar)
            .config("spark.ui.enabled", "false")
            .getOrCreate()
        )


def _jdbc_options(db):
    cfg = settings.TRANSFER_DB
    params = settings.TRANSFER_JDBC_PARAMS
    return {
        "url": f"jdbc:mysql://{cfg['HOST']}:{cfg['PORT']}/{db}" + (f"?{params}" if params else ""),
        "user": cfg["USER"],
        "password": cfg["PASSWORD"],
        "driver": "com.mysql.cj.jdbc.Driver",
    }


def _write(df, db, table_name, mode, partitions):
    (
        df.write.format("jdbc")
        .options(**_jdbc_options(db))
        .option("dbtable", table_name)
        .option("numPartitions", partitions)
        .mode(mode)
        .save()
    )


def run_transfer(table, handle):
    """Read the table's query from the source DB with Spark and write it to the
    destination according to the table's update type.

    `handle` provides check_stop(), job_group, and a `spark` slot so a stop
    request can cancel the running Spark job.
    """
    dest_db = ident(table.destination_db, "destination database")
    dest_table = ident(table.destination_table, "destination table")
    partitions = max(1, int(table.parallel_connections))

    spark = get_spark()
    handle.spark = spark
    spark.sparkContext.setJobGroup(handle.job_group, f"TableRun {handle.run_id}", True)
    handle.phase = "counting"
    handle.check_stop()

    # Cached so the count and the write share one read of the source.
    from pyspark import StorageLevel

    df = (
        spark.read.format("jdbc")
        .options(**_jdbc_options(table.source_db))
        .option("query", clean_query(table.query))
        .load()
        .repartition(partitions)
        .persist(StorageLevel.MEMORY_AND_DISK)
    )
    try:
        count = df.count()
        TableRun.objects.filter(pk=handle.run_id).update(source_count=count)
        handle.check_stop()
        handle.phase = "spark"  # progress is read from the Spark job from here on (see runner.progress)
        _load(df, table, handle, dest_db, dest_table, partitions)
    finally:
        df.unpersist()


def _load(df, table, handle, dest_db, dest_table, partitions):
    update_type = table.update_type
    if update_type == TableName.UpdateType.OVERWRITE:
        _write(df, dest_db, dest_table, "overwrite", partitions)
    elif update_type == TableName.UpdateType.APPEND:
        _write(df, dest_db, dest_table, "append", partitions)
    elif update_type == TableName.UpdateType.MERGE:
        staging = ident(dest_table + "_staging", "staging table")
        _write(df, dest_db, staging, "overwrite", partitions)
        handle.check_stop()
        handle.phase = "merging"
        merge_staging_into_destination(dest_db, dest_table, staging, table.merge_key_list)
    else:
        raise ValueError(f"Unknown update type: {update_type!r}")


def merge_staging_into_destination(db, dest, staging, keys):
    """Merge every row of `staging` into `dest` (both in schema `db`).

    Rows are matched on the user-chosen key columns `keys` (compared NULL-safely):
    matching rows get their other columns updated, rows with no match are
    inserted. Rows only present in the destination are left alone. No
    primary/unique key is needed on the destination table. Everything happens in
    one transaction.
    """
    if not keys:
        raise ValueError("Merge needs at least one key column to match rows on.")
    conn = connect(db)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema=%s AND table_name=%s",
            (db, dest),
        )
        if cur.fetchone()[0] == 0:
            raise ValueError(f"Merge needs destination table {db}.{dest} to exist.")

        def columns_of(table):
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (db, table),
            )
            return [r[0] for r in cur.fetchall()]

        staging_cols = columns_of(staging)
        dest_cols = {c.lower() for c in columns_of(dest)}
        if not staging_cols:
            raise ValueError(f"Staging table {db}.{staging} has no columns.")
        by_lower = {c.lower(): c for c in staging_cols}

        key_cols = []
        for key in keys:
            actual = by_lower.get(key.lower())
            if actual is None:
                raise ValueError(f"Merge key column {key!r} is not in the query result.")
            if actual.lower() not in dest_cols:
                raise ValueError(f"Merge key column {key!r} is not in {db}.{dest}.")
            key_cols.append(actual)
        missing = [c for c in staging_cols if c.lower() not in dest_cols]
        if missing:
            raise ValueError(f"Columns not in {db}.{dest}: {', '.join(missing)}")
        value_cols = [c for c in staging_cols if c not in key_cols]

        d, s = quote(dest), quote(staging)
        key_list = ", ".join(quote(c) for c in key_cols)
        cur.execute(
            f"SELECT {key_list}, COUNT(*) FROM {s} GROUP BY {key_list} HAVING COUNT(*) > 1 LIMIT 1"
        )
        dup = cur.fetchone()
        if dup:
            raise ValueError(
                f"The query returns more than one row for merge key ({', '.join(key_cols)}) "
                f"= {dup[:-1]!r}; cannot tell which one to keep."
            )

        match = " AND ".join(f"d.{quote(c)} <=> s.{quote(c)}" for c in key_cols)
        if value_cols:
            assignments = ", ".join(f"d.{quote(c)} = s.{quote(c)}" for c in value_cols)
            cur.execute(f"UPDATE {d} AS d JOIN {s} AS s ON {match} SET {assignments}")
        col_list = ", ".join(quote(c) for c in staging_cols)
        s_cols = ", ".join(f"s.{quote(c)}" for c in staging_cols)
        cur.execute(
            f"INSERT INTO {d} ({col_list}) SELECT {s_cols} FROM {s} AS s "
            f"WHERE NOT EXISTS (SELECT 1 FROM {d} AS d WHERE {match})"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
