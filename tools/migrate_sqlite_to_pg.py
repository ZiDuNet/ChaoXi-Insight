#!/usr/bin/env python
"""One-off SQLite -> PostgreSQL data migration.

This is a development/deployment helper, not a runtime dependency.  It copies
the business tables in foreign-key order, keeps primary keys, rebuilds the
sequences and then compares row counts per table.

    CHAOXI_DB_ENGINE=postgresql CHAOXI_DB_NAME=chaoxi \
    CHAOXI_DB_USER=chaoxi CHAOXI_DB_PASSWORD=secret \
    .venv/bin/python tools/migrate_sqlite_to_pg.py --source chaoxi_insight.sqlite3

The schema must already exist (run ``manage.py db_bootstrap`` first).  By
default the target app tables are truncated, so this is a full refresh.
"""
import argparse
import csv
import io
import os
import sqlite3
import sys
import urllib.parse

APP_TABLES = [
    "av_camera_group", "av_algorithm", "av_llm", "av_biz_algorithm",
    "av_stream", "av_zone", "av_zone_algorithms", "av_model_revision",
    "av_notification_channel", "av_alarm", "av_alarm_delivery",
    "av_notification_delivery", "av_log", "av_recording", "av_schema_meta",
]

INT_TYPES = {"smallint", "integer", "bigint", "numeric", "double precision", "real"}
TIME_TYPES = {"timestamp with time zone", "timestamp without time zone", "date", "time"}
BOOL_TYPES = {"boolean"}


def pg_params():
    url = str(os.environ.get("CHAOXI_DB_URL") or "").strip()
    if url:
        parsed = urllib.parse.urlsplit(url)
        return {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 5432,
            "user": urllib.parse.unquote(parsed.username or ""),
            "password": urllib.parse.unquote(parsed.password or ""),
            "dbname": (parsed.path or "").lstrip("/"),
        }
    return {
        "host": os.environ.get("CHAOXI_DB_HOST") or "127.0.0.1",
        "port": int(os.environ.get("CHAOXI_DB_PORT") or 5432),
        "user": os.environ.get("CHAOXI_DB_USER") or "",
        "password": os.environ.get("CHAOXI_DB_PASSWORD") or "",
        "dbname": os.environ.get("CHAOXI_DB_NAME") or "",
    }


def convert(value, pg_type):
    if value is None:
        return None
    if pg_type in BOOL_TYPES:
        if isinstance(value, (bytes, bytearray)):
            value = value.decode()
        text = str(value).strip().lower()
        return text in ("1", "t", "true", "yes", "on")
    if pg_type in TIME_TYPES:
        text = str(value).strip()
        return text or None
    if pg_type in INT_TYPES:
        if value == "":
            return None
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def topo_order(conn, tables):
    """Order tables so every referenced table is copied before its children."""
    rows = conn.execute("""
        SELECT tc.table_name, ccu.table_name AS ref
        FROM information_schema.table_constraints tc
        JOIN information_schema.constraint_column_usage ccu
          ON ccu.constraint_name = tc.constraint_name
         AND ccu.table_schema = tc.table_schema
        WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public'
    """).fetchall()
    deps = {table: {ref for child, ref in rows if child == table and ref in tables and ref != table}
            for table in tables}
    ordered, seen = [], set()

    def visit(table, trail=()):
        if table in seen:
            return
        if table in trail:
            raise SystemExit("检测到循环外键: %s" % " -> ".join(trail + (table,)))
        for ref in sorted(deps.get(table, ())):
            visit(ref, trail + (table,))
        seen.add(table)
        ordered.append(table)

    for table in tables:
        visit(table)
    return ordered


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="chaoxi_insight.sqlite3")
    parser.add_argument("--keep-users", action="store_true",
                        help="保留目标库已有用户，不导入 auth_user")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    import psycopg

    source = sqlite3.connect("file:%s?mode=ro" % args.source, uri=True)
    source.row_factory = sqlite3.Row
    # autocommit=True is required: with psycopg's default (autocommit=False),
    # the ``SET TIME ZONE`` below opens an implicit transaction, and the
    # ``pg.transaction()`` blocks further down become savepoints inside it.
    # Closing the connection then rolls the whole copy back while the row-count
    # check still reads its own uncommitted rows -- a silent no-op migration.
    pg = psycopg.connect(**pg_params(), autocommit=True)
    pg.execute("SET TIME ZONE 'Asia/Shanghai'")

    pg_types = {}
    for table, column, data_type in pg.execute("""
            SELECT table_name, column_name, data_type
            FROM information_schema.columns WHERE table_schema = 'public'
    """).fetchall():
        pg_types.setdefault(table, {})[column] = data_type

    source_tables = {row[0] for row in source.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    tables = [t for t in APP_TABLES if t in source_tables and t in pg_types]
    tables = topo_order(pg, tables)

    report = []
    # One transaction for truncate + copy + sequence reset: a failure halfway
    # must not leave a half-migrated database behind.
    with pg.transaction():
        if not args.dry_run:
            pg.execute("SET CONSTRAINTS ALL DEFERRED")
            pg.execute("TRUNCATE %s RESTART IDENTITY CASCADE" % ", ".join(
                '"%s"' % table for table in tables))
            if not args.keep_users:
                pg.execute("TRUNCATE auth_user RESTART IDENTITY CASCADE")

        for table in tables:
            columns = [row[1] for row in source.execute("PRAGMA table_info(%s)" % table)]
            columns = [c for c in columns if c in pg_types.get(table, {})]
            if not columns:
                continue
            rows = source.execute('SELECT %s FROM "%s"' % (
                ", ".join('"%s"' % c for c in columns), table))

            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            count = 0
            for row in rows:
                writer.writerow([
                    "\\N" if converted is None else converted
                    for converted in (convert(row[c], pg_types[table][c]) for c in columns)
                ])
                count += 1
                if buffer.tell() > 4 * 1024 * 1024:
                    _copy(pg, table, columns, buffer, args.dry_run)
                    buffer = io.StringIO()
                    writer = csv.writer(buffer, lineterminator="\n")
            _copy(pg, table, columns, buffer, args.dry_run)

            if not args.dry_run:
                with pg.cursor() as cursor:
                    cursor.execute(
                        "SELECT setval(seq, GREATEST(COALESCE((SELECT MAX(id) FROM \"%s\"), 1), 1))"
                        " FROM (SELECT pg_get_serial_sequence('%s', 'id') AS seq) s"
                        " WHERE seq IS NOT NULL" % (table, table))
            report.append((table, count))

        if not args.keep_users:
            _copy_users(source, pg, args.dry_run)

    print("%-32s %10s %10s" % ("table", "sqlite", "postgres"))
    failures = 0
    for table, expected in report:
        actual = pg.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()[0]
        flag = "" if actual == expected else "  <-- MISMATCH"
        if actual != expected:
            failures += 1
        print("%-32s %10d %10d%s" % (table, expected, actual, flag))

    _spot_check(source, pg)
    source.close()
    pg.close()
    if failures:
        raise SystemExit("有 %d 张表行数不一致" % failures)
    print("已提交。")
    print("done.")


def _copy(pg, table, columns, buffer, dry_run):
    payload = buffer.getvalue()
    if not payload:
        return
    if dry_run:
        return
    with pg.cursor() as cursor:
        with cursor.copy("COPY \"%s\" (%s) FROM STDIN WITH (FORMAT csv, NULL '\\N')" % (
                table, ", ".join('"%s"' % c for c in columns))) as copy:
            copy.write(payload)


def _copy_users(source, pg, dry_run):
    columns = ["id", "password", "last_login", "is_superuser", "username",
               "first_name", "last_name", "email", "is_staff", "is_active", "date_joined"]
    rows = source.execute("SELECT %s FROM auth_user" % ", ".join(columns)).fetchall()
    if dry_run:
        print("users: %d (dry-run)" % len(rows))
        return
    with pg.transaction():
        with pg.cursor() as cursor:
            with cursor.copy("COPY auth_user (%s) FROM STDIN WITH (FORMAT csv, NULL '\\N')"
                             % ", ".join('"%s"' % c for c in columns)) as copy:
                for row in rows:
                    buffer = io.StringIO()
                    csv.writer(buffer, lineterminator="\n").writerow([
                        "\\N" if value is None else value for value in (
                            convert(row[c], "boolean")
                            if c in ("is_superuser", "is_staff", "is_active")
                            else convert(row[c], "timestamp with time zone")
                            if c in ("last_login", "date_joined")
                            else row[c]
                            for c in columns)
                    ])
                    copy.write(buffer.getvalue())
            cursor.execute(
                "SELECT setval(pg_get_serial_sequence('auth_user', 'id'),"
                " COALESCE((SELECT MAX(id) FROM auth_user), 1))")
    print("users: %d (imported)" % len(rows))


def _spot_check(source, pg):
    pairs = source.execute(
        "SELECT id, timestamp FROM av_alarm ORDER BY id DESC LIMIT 3").fetchall()
    for alarm_id, timestamp in pairs:
        row = pg.execute(
            "SELECT timestamp::timestamp(6) FROM av_alarm WHERE id = %s", (alarm_id,)).fetchone()
        same = row and str(row[0]) == str(timestamp).split("+")[0][:26]
        print("spot %s: %s -> %s %s" % (
            alarm_id, timestamp, row[0] if row else None, "OK" if same else "CHECK"))


if __name__ == "__main__":
    main()
