"""Bounded durable handoff without importing Django in camera processes."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time


class Spool:
    LIMITS = {"local": (1024, 160 << 20), "external": (256, 192 << 20), "coverage": (4096, 8 << 20)}
    MAX_ATTEMPTS = 5

    def __init__(self, path):
        self.path = Path(path)
        self.initialized = False

    def _connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def initialize(self):
        if self.initialized:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self._connect()) as database, database:
            database.execute("PRAGMA journal_mode=WAL")
            database.execute("""CREATE TABLE IF NOT EXISTS inbound (
                key TEXT PRIMARY KEY, lane TEXT NOT NULL, payload TEXT NOT NULL, jpeg BLOB NOT NULL,
                size INTEGER NOT NULL, available REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)""")
            database.execute("CREATE INDEX IF NOT EXISTS inbound_ready ON inbound (lane, available)")
            database.execute("""CREATE TABLE IF NOT EXISTS dead_letter (
                key TEXT PRIMARY KEY, lane TEXT NOT NULL, payload TEXT NOT NULL, jpeg BLOB NOT NULL,
                error TEXT NOT NULL, created_at REAL NOT NULL)""")
        if os.name == "posix":
            self.path.chmod(0o600)
        self.initialized = True

    def put(self, batch, pixels, _coords=None, _track=None):
        self.initialize()
        lane = batch["lane"]
        stored = json.dumps(batch, ensure_ascii=False, allow_nan=False)
        size = len(stored.encode())
        if size > 2 << 20:
            return False
        jpeg = b""
        if pixels is not None:
            import cv2

            # Evidence must never make the whole alarm unadmittable.  Keep the
            # original geometry and only relax JPEG quality: resizing the frame
            # here would make the slow-lane pixel coordinates disagree with the
            # fast-lane detections and the regions drawn by the operator.
            for quality in (94, 90, 85, 80, 75, 70, 65, 60):
                ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, quality])
                if not ok:
                    return False
                if encoded.nbytes <= 6 << 20:
                    break
            else:
                return False
            jpeg = encoded.tobytes()
        maximum, capacity = self.LIMITS[lane]
        with closing(self._connect()) as database, database:
            result = database.execute("""INSERT OR IGNORE INTO inbound (key, lane, payload, jpeg, size, available)
                SELECT ?, ?, ?, ?, ?, ? WHERE (SELECT count(*) FROM inbound WHERE lane=?) < ?
                AND (SELECT coalesce(sum(size), 0) FROM inbound WHERE lane=?) + ? <= ?""",
                (batch["key"], lane, stored, jpeg, size + len(jpeg), time.time(), lane, maximum, lane,
                 size + len(jpeg), capacity))
            return result.rowcount == 1

    def ready(self, lane):
        self.initialize()
        with closing(self._connect()) as database:
            row = database.execute("""SELECT key, payload, jpeg, attempts FROM inbound
                                    WHERE lane=? AND available<=? ORDER BY available, rowid LIMIT 1""",
                                   (lane, time.time())).fetchone()
        return (row[0], json.loads(row[1]), row[2], row[3]) if row else None

    def claim(self, lane):
        self.initialize()
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            for _ in range(8):
                row = database.execute("SELECT key, payload, jpeg, attempts FROM inbound "
                                       "WHERE lane=? AND available<=? ORDER BY available, rowid LIMIT 1",
                                       (lane, time.time())).fetchone()
                if not row:
                    return None
                key, payload, jpeg, attempts = row
                if attempts >= self.MAX_ATTEMPTS:
                    self._dead_letter(database, row, "retry_limit")
                    continue
                try:
                    decoded = json.loads(payload)
                except (TypeError, ValueError):
                    self._dead_letter(database, row, "invalid_json")
                    continue
                # Count every claim, not only explicit retries.  A worker that
                # dies after claiming leaves the row to be claimed again after
                # the 180 s lease; without this counter such a poison payload
                # could be reclaimed forever and never reach the dead-letter
                # queue.
                database.execute("UPDATE inbound SET attempts=attempts+1, available=? "
                                 "WHERE key=? AND available<=?",
                                 (time.time() + 180, key, time.time()))
                attempts += 1
                return key, decoded, jpeg, attempts
            return None

    @staticmethod
    def _dead_letter(database, row, error):
        key, payload, jpeg = row[0], row[1], row[2]
        database.execute("""INSERT OR REPLACE INTO dead_letter
            (key, lane, payload, jpeg, error, created_at)
            SELECT key, lane, payload, jpeg, ?, ? FROM inbound WHERE key=?""",
            (error, time.time(), key))
        database.execute("DELETE FROM inbound WHERE key=?", (key,))

    def dead_letter_count(self, lane=None):
        self.initialize()
        with closing(self._connect()) as database:
            if lane:
                return database.execute("SELECT count(*) FROM dead_letter WHERE lane=?", (lane,)).fetchone()[0]
            return database.execute("SELECT count(*) FROM dead_letter").fetchone()[0]

    def dead_letters(self, lane=None, limit=20):
        self.initialize()
        with closing(self._connect()) as database:
            if lane:
                rows = database.execute("SELECT key, lane, error, created_at FROM dead_letter "
                                        "WHERE lane=? ORDER BY created_at DESC LIMIT ?", (lane, limit)).fetchall()
            else:
                rows = database.execute("SELECT key, lane, error, created_at FROM dead_letter "
                                        "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(key=row[0], lane=row[1], error=row[2], created_at=row[3]) for row in rows]

    def purge_dead_letters(self, before):
        """Drop dead letters older than ``before`` (epoch seconds)."""
        self.initialize()
        with closing(self._connect()) as database, database:
            return database.execute("DELETE FROM dead_letter WHERE created_at < ?", (before,)).rowcount

    def finish(self, key):
        with closing(self._connect()) as database, database:
            database.execute("DELETE FROM inbound WHERE key=?", (key,))

    def retry(self, key, delay):
        with closing(self._connect()) as database, database:
            database.execute("UPDATE inbound SET available=? WHERE key=?", (time.time() + delay, key))

    def release(self, key):
        """Return a claimed item without consuming a retry (capacity backpressure)."""
        with closing(self._connect()) as database, database:
            database.execute("UPDATE inbound SET attempts=max(attempts-1,0), available=? WHERE key=?",
                             (time.time(), key))
