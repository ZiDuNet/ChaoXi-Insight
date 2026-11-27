"""Alarm handoff.

``AlarmSpool.submit`` commits the event and evidence before returning.  The
optional ``AsyncAlarmSink`` moves that work to a bounded background queue, so
its return value only means "accepted", never "already durable".
"""
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger("analysis.alarm_spool")


class AsyncAlarmSink(object):
    """Move JPEG encoding and SQLite commit off the camera analysis thread.

    The pipeline only needs a cheap admission decision.  A bounded queue keeps
    a burst of alarms from growing without limit; when the writer cannot keep
    up the caller gets ``False`` and the pipeline can keep processing frames.
    """

    durable = False

    def __init__(self, submit, capacity=32, name="alarm-writer"):
        self._submit = submit
        self._capacity = max(1, int(capacity))
        self._name = name
        self._queue = queue.Queue(maxsize=self._capacity)
        self._thread = None
        self._lock = threading.Lock()
        self._closed = False
        self.accepted = 0
        self.committed = 0
        self.dropped = 0
        self.failed = 0
        self.dead_letter = 0

    def start(self):
        with self._lock:
            if self._thread is not None or self._closed:
                return
            self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
            self._thread.start()

    def submit(self, event, frame, coords, track):
        if self._closed:
            return False
        self.start()
        try:
            self._queue.put_nowait((event, frame, coords, track))
        except queue.Full:
            self.dropped += 1
            return False
        self.accepted += 1
        return True

    __call__ = submit

    def _loop(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                # The writer is the durable spool.  A False result normally
                # means the lane is momentarily full, so retry with a bounded
                # backoff before declaring the item dead.  Never acknowledge
                # an alarm that was not actually committed.
                delays = (0, 0.25, 0.5, 1.0, 2.0)
                for attempt, delay in enumerate(delays):
                    if delay:
                        time.sleep(delay)
                    try:
                        if self._submit(*item):
                            self.committed += 1
                            break
                    except Exception:
                        logger.exception("异步报警落盘失败（第 %d 次）", attempt + 1)
                else:
                    self.failed += 1
                    self.dead_letter += 1
                    event = item[0] if isinstance(item[0], dict) else {}
                    logger.error("异步报警写入死信：key=%s lane=%s stream=%s",
                                 event.get("key"), event.get("lane"), event.get("stream"))
            finally:
                self._queue.task_done()

    def close(self, timeout=5.0):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is None:
            return
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            logger.warning("异步报警队列关闭时仍满，剩余 %d 条可能丢失", self._queue.qsize())
            return
        thread.join(timeout=timeout)

    def status(self):
        return {
            "accepted": self.accepted,
            "committed": self.committed,
            "dropped": self.dropped,
            "failed": self.failed,
            "dead_letter": self.dead_letter,
            "queued": self._queue.qsize(),
            "capacity": self._capacity,
            "async": True,
            "durable": False,
            "accepted_uncommitted": max(0, self.accepted - self.committed - self.failed - self.dropped),
        }


class AlarmSpool:
    def __init__(self, path, capacity=512):
        self.path = path
        self.capacity = capacity
        self._initialized = False

    def _connect(self):
        return sqlite3.connect(self.path, timeout=0.25)

    def _db(self):
        if not self._initialized:
            self.initialize()
        return self._connect()

    def initialize(self):
        if self._initialized and Path(self.path).exists():
            return
        folder = Path(self.path).parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.stat().st_mode & 0o077:
            raise PermissionError("Alarm runtime directory must have mode 0700")
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                id TEXT PRIMARY KEY, event TEXT NOT NULL, image BLOB NOT NULL,
                visual INTEGER NOT NULL, available REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS pending_available ON pending (visual, available)")
            db.execute("""CREATE TABLE IF NOT EXISTS notifications (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, available REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)""")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._initialized = True

    def submit(self, event, frame, coords, track):
        event = dict(event, evidence_coords=coords, evidence_track=dict(track))
        image = b""
        if frame is not None:
            import cv2
            height, width = frame.shape[:2]
            scale = min(1.0, 1280 / max(height, width))
            if scale < 1:
                frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))),
                                   interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if ok and buf.nbytes <= 1024 * 1024:
                image = buf.tobytes()
                target_h, target_w = frame.shape[:2]
                if track.get("box"):
                    event["evidence_track"]["box"] = [
                        round(value * (target_w / width if index % 2 == 0 else target_h / height))
                        for index, value in enumerate(track["box"])]
        encoded = json.dumps(event, ensure_ascii=False)
        with closing(self._db()) as db, db:
            cursor = db.execute("""INSERT OR IGNORE INTO pending (id, event, image, visual, available)
                SELECT ?, ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM pending) < ?""",
                (event["event_id"], encoded, image, int(event["verification_status"] == "pending"),
                 time.time(), self.capacity))
            return cursor.rowcount == 1

    def ready(self, visual, limit):
        with closing(self._db()) as db:
            return db.execute("SELECT id FROM pending WHERE visual=? AND available<=? ORDER BY available LIMIT ?",
                              (visual, time.time(), limit)).fetchall()

    def load(self, event_id):
        with closing(self._db()) as db:
            event, image, attempts = db.execute("SELECT event, image, attempts FROM pending WHERE id=?",
                                                (event_id,)).fetchone()
        return json.loads(event), image, attempts

    def finish(self, event_id):
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM pending WHERE id=?", (event_id,))

    def next_notification(self):
        with closing(self._db()) as db:
            row = db.execute("SELECT id, payload, attempts FROM notifications WHERE available <= ? ORDER BY available LIMIT 1",
                             (time.time(),)).fetchone()
        return (row[0], json.loads(row[1]), row[2]) if row else None

    def finish_notification(self, event_id, delivered):
        with closing(self._db()) as db, db:
            if delivered:
                db.execute("DELETE FROM notifications WHERE id=?", (event_id,))
            else:
                db.execute("UPDATE notifications SET attempts=attempts+1, available=?+MIN(3600, 2 << MIN(attempts, 11)) WHERE id=?",
                           (time.time(), event_id))

    def checkpoint(self, event_id, event):
        with closing(self._db()) as db, db:
            db.execute("UPDATE pending SET event=?, visual=0 WHERE id=?", (json.dumps(event, ensure_ascii=False), event_id))

    def retry(self, event_id):
        with closing(self._db()) as db, db:
            db.execute("UPDATE pending SET attempts=attempts+1, available=?+MIN(300, 1 << MIN(attempts, 9)) WHERE id=?",
                       (time.time(), event_id))

    def status(self):
        with closing(self._db()) as db:
            pending, retrying = db.execute("SELECT count(*), count(CASE WHEN attempts>0 THEN 1 END) FROM pending").fetchone()
            notifications, retrying_notifications = db.execute(
                "SELECT count(*), count(CASE WHEN attempts>0 THEN 1 END) FROM notifications").fetchone()
        return {"pending": pending, "retrying": retrying, "capacity": self.capacity,
                "notifications": notifications, "retrying_notifications": retrying_notifications}
