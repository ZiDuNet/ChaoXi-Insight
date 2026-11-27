from django.db import connection
from django.db import OperationalError
import os
import time


class _NoopLock(object):
    """Backward-compatible context manager.

    SQLite WAL plus ``busy_timeout`` already serializes writers at the
    database level.  A process-wide Python lock made every web read wait for
    an unrelated alarm write, so it must not be used as a throughput knob.
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


g_dbLock = _NoopLock()


def close_idle_connections():
    """Drop stale database handles without breaking an enclosing transaction.

    Background threads call this between work items so a connection lost to a
    network blip or an idle timeout is re-established.  ``django.db``'s
    ``close_old_connections()`` cannot be used directly: it closes connections
    whose autocommit is temporarily disabled, which breaks tests running inside
    ``TestCase``'s atomic block with "the connection is closed" on PostgreSQL.
    """
    from django.db import connections

    for connection in connections.all(initialized_only=True):
        if connection.in_atomic_block:
            continue
        connection.close_if_unusable_or_obsolete()


class Database(object):
    def __init__(self, logger):
        self.logger = logger

    def select(self, sql):
        data = []
        with g_dbLock:
            cursor = connection.cursor()
            cursor.execute(sql)
            try:
                rawData = cursor.fetchall()
                col_names = [desc[0] for desc in cursor.description]
                for row in rawData:
                    d = {}
                    for index, value in enumerate(row):
                        d[col_names[index]] = value
                    data.append(d)
            except Exception as e:
                self.logger.error("Database.select() error:%s,sql:%s" % (str(e),sql))

        return data

    def execute(self, sql):
        for attempt in range(3):
            with g_dbLock:
                try:
                    cursor = connection.cursor()
                    cursor.execute(sql)
                    return True
                except OperationalError as e:
                    if "locked" in str(e).lower() and attempt < 2:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    self.logger.error("Database.execute() error:%s,sql:%s" % (str(e), sql))
                    return False
                except Exception as e:
                    self.logger.error("Database.execute() error:%s,sql:%s" % (str(e), sql))
                    return False
        return False

