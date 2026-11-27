"""轻量 SQLite 列升级（无 Django migrations 时使用）"""
import logging

logger = logging.getLogger("app.schema")


def _table_columns(cursor, table):
    cursor.execute("PRAGMA table_info(%s)" % table)
    return {row[1] for row in cursor.fetchall()}


def _set_schema_marker(cursor, name, value="1"):
    """Upsert a row in ``av_schema_meta`` on both SQLite and PostgreSQL."""
    from django.db import connection

    if connection.vendor == "sqlite":
        cursor.execute(
            "INSERT OR REPLACE INTO av_schema_meta(name, value) VALUES (%s, %s)",
            (name, value),
        )
        return
    cursor.execute(
        "INSERT INTO av_schema_meta(name, value) VALUES (%s, %s) "
        "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
        (name, value),
    )


def prune_orphan_alarm_children():
    """Drop delivery rows whose alarm was deleted by an older cleanup pass.

    SQLite keeps orphan rows when foreign keys were disabled during a bulk
    dedupe.  Django's ``schema_editor`` validates them on exit, so leaving
    them behind makes an otherwise harmless restart fail.  Only tables that
    already exist are touched; the operation is idempotent.
    """
    from django.db import connection, transaction

    if connection.vendor != "sqlite":
        return 0
    tables = set(connection.introspection.table_names())
    if "av_alarm" not in tables:
        return 0
    removed = 0
    with transaction.atomic(), connection.cursor() as cursor:
        for table in ("av_alarm_delivery", "av_notification_delivery"):
            if table not in tables:
                continue
            cursor.execute(
                f"DELETE FROM {table} WHERE alarm_id NOT IN (SELECT id FROM av_alarm)"
            )
            removed += max(0, cursor.rowcount)
    if removed:
        logger.warning("schema repair: removed %d orphan delivery rows", removed)
    return removed


def ensure_biz_algorithm_line_count_columns():
    from django.db import connection

    # PostgreSQL schema is owned by migrations; these column patches only
    # exist for pre-migration SQLite installs.
    if connection.vendor != "sqlite":
        return
    table = "av_biz_algorithm"
    adds = (
        ("forward_count_threshold", "INTEGER NOT NULL DEFAULT 0"),
        ("reverse_count_threshold", "INTEGER NOT NULL DEFAULT 0"),
        ("detector_model_id", "INTEGER NULL"),
        ("notification_mode", "VARCHAR(16) NOT NULL DEFAULT 'auto'"),
    )
    with connection.cursor() as cur:
        existing = _table_columns(cur, table)
        for col, decl in adds:
            if col in existing:
                continue
            sql = "ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl)
            cur.execute(sql)
            logger.info("schema upgrade: %s", sql)


def ensure_biz_algorithm_domain_column():
    """v1.020：av_biz_algorithm 增加业务域，并按名称回填老数据。"""
    from django.db import connection

    if connection.vendor != "sqlite":
        return
    from app.utils.biz_domain import infer_domain

    table = "av_biz_algorithm"
    with connection.cursor() as cur:
        existing = _table_columns(cur, table)
        if "domain" not in existing:
            cur.execute(
                "ALTER TABLE %s ADD COLUMN domain VARCHAR(20) NOT NULL DEFAULT 'general'" % table
            )
            logger.info("schema upgrade: %s.domain", table)
        cur.execute("SELECT id, name, post_process FROM %s WHERE domain IS NULL OR domain = 'general'" % table)
        rows = cur.fetchall()
        for row_id, name, post_process in rows:
            domain = infer_domain(name, post_process)
            if domain != "general":
                cur.execute("UPDATE %s SET domain = %%s WHERE id = %%s" % table, (domain, row_id))


def ensure_zone_absence_threshold_column():
    """v1.005：av_zone 增加 absence_threshold（离岗检测阈值，秒），老库自动补列"""
    from django.db import connection

    if connection.vendor != "sqlite":
        return
    table = "av_zone"
    adds = (
        ("absence_threshold", "INTEGER NOT NULL DEFAULT 0"),
    )
    with connection.cursor() as cur:
        existing = _table_columns(cur, table)
        for col, decl in adds:
            if col in existing:
                continue
            sql = "ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl)
            cur.execute(sql)
            logger.info("schema upgrade: %s", sql)


def ensure_counting_schema():
    """v1.015：计数业务 + 运行状态采样。SQLite 老库自动补列/建表。"""
    from django.db import connection

    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cur:
        existing = _table_columns(cur, "av_biz_algorithm")
        adds = (
            ("count_mode", "INTEGER NOT NULL DEFAULT 0"),
            ("count_direction", "VARCHAR(8) NOT NULL DEFAULT 'both'"),
            ("count_period", "VARCHAR(8) NOT NULL DEFAULT 'day'"),
            ("count_shift_start", "INTEGER NOT NULL DEFAULT 8"),
            ("cooldown_sec", "INTEGER NOT NULL DEFAULT 0"),
            ("dwell_threshold", "INTEGER NOT NULL DEFAULT 0"),
            ("density_threshold", "INTEGER NOT NULL DEFAULT 0"),
            ("absence_threshold", "INTEGER NOT NULL DEFAULT 0"),
            ("min_displacement_ratio", "REAL NOT NULL DEFAULT 0.02"),
        )
        for col, decl in adds:
            if col in existing:
                continue
            sql = "ALTER TABLE av_biz_algorithm ADD COLUMN %s %s" % (col, decl)
            cur.execute(sql)
            logger.info("schema upgrade: %s", sql)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS av_count_event (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id INTEGER NULL,
                zone_id INTEGER NOT NULL DEFAULT 0,
                biz_id INTEGER NOT NULL DEFAULT 0,
                direction VARCHAR(8) NOT NULL DEFAULT 'forward',
                label VARCHAR(32) NOT NULL DEFAULT '',
                track_id INTEGER NOT NULL DEFAULT 0,
                timestamp DATETIME NOT NULL,
                meta TEXT NOT NULL DEFAULT '{}'
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_count_event_stream_ts ON av_count_event (stream_id, timestamp)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_count_event_zone_ts ON av_count_event (zone_id, timestamp)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS av_count_bucket (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id INTEGER NOT NULL DEFAULT 0,
                zone_id INTEGER NOT NULL DEFAULT 0,
                biz_id INTEGER NOT NULL DEFAULT 0,
                direction VARCHAR(8) NOT NULL DEFAULT 'forward',
                label VARCHAR(32) NOT NULL DEFAULT '',
                bucket_start DATETIME NOT NULL,
                count INTEGER NOT NULL DEFAULT 0
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_count_bucket_unique "
                    "ON av_count_bucket (stream_id, zone_id, biz_id, direction, label, bucket_start)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_count_bucket_ts ON av_count_bucket (bucket_start, zone_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS av_stream_runtime (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id INTEGER NOT NULL DEFAULT 0,
                sampled_at DATETIME NOT NULL,
                online INTEGER NOT NULL DEFAULT 0,
                analysis_running INTEGER NOT NULL DEFAULT 0,
                inference_state VARCHAR(24) NOT NULL DEFAULT '',
                analysis_fps REAL NOT NULL DEFAULT 0,
                decode_fps REAL NOT NULL DEFAULT 0,
                stalled_sec REAL NOT NULL DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_stream_runtime_ts ON av_stream_runtime (stream_id, sampled_at)")


def ensure_alarm_columns():
    from django.db import connection, transaction

    if connection.vendor != "sqlite":
        return
    columns = {
        "event_id": "VARCHAR(32) NULL",
        "search_text": "TEXT NOT NULL DEFAULT ''",
        "verification_status": "VARCHAR(16) NOT NULL DEFAULT 'not_required'",
        "evidence_status": "VARCHAR(16) NOT NULL DEFAULT 'legacy'",
        "review_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
        "reviewed_at": "DATETIME NULL",
        "reviewed_by": "VARCHAR(100) NOT NULL DEFAULT ''",
        "notification_mode": "VARCHAR(16) NOT NULL DEFAULT 'auto'",
    }
    with transaction.atomic(), connection.cursor() as cursor:
        existing = _table_columns(cursor, "av_alarm")
        if not existing:
            return
        for column, declaration in columns.items():
            if column not in existing:
                cursor.execute(f"ALTER TABLE av_alarm ADD COLUMN {column} {declaration}")
        if "event_id" not in existing:
            cursor.execute("CREATE UNIQUE INDEX av_alarm_event_id_uniq ON av_alarm(event_id)")
    _backfill_alarm_search_text()


def _backfill_alarm_search_text():
    """Fill ``search_text`` once so escaped JSON metadata is searchable.

    The column may have been created by an earlier build without the backfill,
    so this is guarded by a version marker instead of column presence.
    """
    import json
    from django.db import connection, transaction

    marker = "alarm_search_text_v1"
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS av_schema_meta "
            "(name VARCHAR(64) PRIMARY KEY, value VARCHAR(200) NOT NULL DEFAULT '')"
        )
        cursor.execute("SELECT value FROM av_schema_meta WHERE name = %s", (marker,))
        if cursor.fetchone():
            return
        cursor.execute(
            "SELECT id, description, metadata FROM av_alarm WHERE search_text = ''"
        )
        updates = []
        for alarm_id, description, metadata in cursor.fetchall():
            parts = [description or ""]
            try:
                meta = json.loads(metadata or "{}")
            except (TypeError, ValueError):
                meta = {}
            if isinstance(meta, dict):
                parts.extend(str(meta.get(key) or "") for key in
                             ("alarm_reason", "zone_name", "biz_algorithm_name", "label", "flow_type"))
            updates.append((" ".join(part for part in parts if part)[:2000], alarm_id))
        if updates:
            cursor.executemany("UPDATE av_alarm SET search_text = %s WHERE id = %s", updates)
        _set_schema_marker(cursor, marker)
        logger.info("schema backfill: %d alarms gained search text", len(updates))

def ensure_alarm_delivery():
    from django.db import connection
    from app.models import AlarmDelivery

    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        missing = bool(_table_columns(cursor, "av_alarm")) and not _table_columns(cursor, "av_alarm_delivery")
    if missing:
        with connection.schema_editor() as editor:
            if "av_alarm_delivery" not in connection.introspection.table_names():
                editor.create_model(AlarmDelivery)


def ensure_stream_analysis_columns():
    from django.db import connection, transaction

    if connection.vendor != "sqlite":
        return
    additions = {
        "analysis_stream_url": "VARCHAR(500) NOT NULL DEFAULT ''",
        "analysis_decoder": "VARCHAR(16) NOT NULL DEFAULT 'auto'",
        "analysis_max_side": "INTEGER NOT NULL DEFAULT 0",
        "analysis_enabled": "INTEGER NOT NULL DEFAULT 0",
    }
    existing = set()
    with transaction.atomic(), connection.cursor() as cursor:
        existing = _table_columns(cursor, "av_stream")
        if existing:
            for name, datatype in additions.items():
                if name not in existing:
                    cursor.execute(f"ALTER TABLE av_stream ADD COLUMN {name} {datatype}")
    if existing and "analysis_enabled" in additions and "analysis_enabled" not in existing:
        _backfill_analysis_enabled()


def ensure_guangtie_columns():
    """v7.7：av_stream 增加 gt_guard_enabled，用于广铁短命 token 自动换流守护。"""
    from django.db import connection, transaction

    if connection.vendor != "sqlite":
        return
    additions = {
        "gt_guard_enabled": "INTEGER NOT NULL DEFAULT 0",
    }
    with transaction.atomic(), connection.cursor() as cursor:
        existing = _table_columns(cursor, "av_stream")
        if not existing:
            return
        for name, datatype in additions.items():
            if name not in existing:
                cursor.execute(f"ALTER TABLE av_stream ADD COLUMN {name} {datatype}")
        cursor.execute(
            "UPDATE av_stream SET gt_guard_enabled = 1 "
            "WHERE pull_stream_type = 41 AND forward_state = 1"
        )


def _backfill_analysis_enabled():
    """Adopt cameras that already had enabled zones as desired-running.

    Older builds did not persist whether analysis was manually started.  On
    upgrade, an enabled zone is the strongest available intent signal, so the
    watchdog can recover those cameras after a crash without operator action.
    """
    from django.db import connection, transaction

    tables = set(connection.introspection.table_names())
    if "av_stream" not in tables or "av_zone" not in tables:
        return
    marker = "stream_analysis_enabled_v1"
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS av_schema_meta "
            "(name VARCHAR(64) PRIMARY KEY, value VARCHAR(200) NOT NULL DEFAULT '')"
        )
        cursor.execute("SELECT value FROM av_schema_meta WHERE name = %s", (marker,))
        if cursor.fetchone():
            return
        cursor.execute(
            "UPDATE av_stream SET analysis_enabled = 1 "
            "WHERE id IN (SELECT DISTINCT stream_id FROM av_zone WHERE state = 1)"
        )
        _set_schema_marker(cursor, marker)
        logger.info("schema backfill: %d streams marked for auto recovery", cursor.rowcount)

def ensure_camera_group_schema():
    """Create operator camera groups and add the optional stream reference safely."""
    from django.db import connection
    from app.models import CameraGroup, StreamModel

    table_names = set(connection.introspection.table_names())
    if "av_stream" not in table_names:
        return
    if "av_camera_group" not in table_names:
        with connection.schema_editor() as editor:
            editor.create_model(CameraGroup)
    columns = _table_columns_for_connection(connection, "av_stream")
    field = StreamModel._meta.get_field("camera_group")
    if field.column not in columns:
        with connection.schema_editor() as editor:
            editor.add_field(StreamModel, field)


def ensure_stream_notification_channels():
    """Add the per-camera alert channel selection to existing SQLite installs."""
    from django.db import connection
    from app.models import StreamModel

    if "av_stream" not in connection.introspection.table_names():
        return
    columns = _table_columns_for_connection(connection, "av_stream")
    field = StreamModel._meta.get_field("notification_channel_ids")
    if field.column not in columns:
        with connection.schema_editor() as editor:
            editor.add_field(StreamModel, field)


def _table_columns_for_connection(connection, table):
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table)}


def ensure_notification_schema():
    """Create notification channels and per-channel delivery rows on existing installs."""
    from django.db import connection
    from app.models import NotificationChannel, NotificationDelivery

    table_names = set(connection.introspection.table_names())
    # Before the first migration the database is intentionally empty; every
    # model (including these) is created by ``0001_initial``.  Creating them
    # here would fail because their foreign keys point at tables that do not
    # exist yet -- e.g. a brand-new PostgreSQL database or a test database.
    if "av_stream" not in table_names or "av_alarm" not in table_names:
        return
    if "av_notification_channel" not in table_names:
        with connection.schema_editor() as editor:
            editor.create_model(NotificationChannel)
    if "av_notification_delivery" not in table_names:
        with connection.schema_editor() as editor:
            editor.create_model(NotificationDelivery)


def ensure_model_revisions():
    from django.db import connection
    from app.models import ModelRevision

    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        existing = _table_columns(cursor, "av_algorithm")
        if not existing:
            return
        if "active_revision" not in existing:
            cursor.execute("ALTER TABLE av_algorithm ADD COLUMN active_revision BIGINT NULL")
        missing = not _table_columns(cursor, "av_model_revision")
    if missing:
        with connection.schema_editor() as editor:
            editor.create_model(ModelRevision)
