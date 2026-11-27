import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger("services.alarm_consumer")
_consumer = None
_lock = threading.Lock()


def get_alarm_consumer():
    global _consumer
    with _lock:
        if _consumer is None:
            from app.analysis.alarm_spool import AlarmSpool
            from framework.settings import BASE_DIR

            root = os.environ.get("CHAOXI_RUNTIME_DIR") or str(BASE_DIR / ".runtime")
            spool = AlarmSpool(os.path.join(root, "alarms.sqlite3"))
            consumer = AlarmConsumer(spool, os.path.join(root, "evidence"), root,
                                     os.environ.get("CHAOXI_ALARM_WEBHOOK", ""))
            consumer.start()
            _consumer = consumer
        return _consumer


def verify_visual(event, frame):
    import cv2
    from app.models import BizAlgorithmModel
    from app.utils.LLMUtils import LLMUtils

    if frame is None:
        return "unverified"
    rule = BizAlgorithmModel.objects.select_related("llm").filter(pk=event.get("biz_algorithm_id"), state=1).first()
    if (rule is None or not rule.llm or not rule.llm_prompt or not rule.llm_validate
            or str(rule.llm.last_update_time) != event.get("llm_version")
            or rule.flow_type != event.get("flow_type") or str(rule.last_update_time) != event.get("rule_version")):
        return "unverified"
    if rule.flow_type == 3 and event["evidence_track"].get("box"):
        height, width = frame.shape[:2]
        x_min, y_min, x_max, y_max = event["evidence_track"].get("box") or (0, 0, 0, 0)
        frame = frame[max(0, y_min):min(height, y_max), max(0, x_min):min(width, x_max)]
        if not frame.size:
            return "unverified"
    try:
        ok, image = cv2.imencode(".jpg", frame)
        if not ok:
            return "unverified"
        model = rule.llm
        client = LLMUtils(model.api_url, model.api_key, min(30, max(1, model.timeout)),
                          model.inference_tool, model.model_name, max_retries=0)
        answer = client.infer(rule.llm_prompt, image.tobytes())
        if not answer:
            return "unverified"
        return "verified" if LLMUtils.check_happen(answer, rule.llm_validate) else "rejected"
    except Exception as exc:
        logger.warning("Visual verification failed: %s", type(exc).__name__)
        return "unverified"


def save_evidence(event, frame, directory, storage_root):
    import cv2
    import numpy as np
    from app.utils.DrawUtils import draw_box_label

    code = "".join(char for char in str(event["stream_code"]) if char.isalnum() or char in "_-") or "camera"
    day = datetime.fromtimestamp(event["timestamp"]).strftime("%Y%m%d")
    target = Path(directory) / code / day / (event["event_id"] + ".jpg")
    relative = target.resolve().relative_to(Path(storage_root).resolve()).as_posix()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        height, width = frame.shape[:2]
        coords, track = event["evidence_coords"], event["evidence_track"]
        if len(coords) > 1:
            vertices = np.array([(round(px * width), round(py * height)) for px, py in coords], dtype=np.int32)
            cv2.polylines(frame, [vertices], len(coords) > 2, (22, 159, 133), 2)
        if track.get("box"):
            left, top, right, bottom = track["box"]
            cv2.rectangle(frame, (left, top), (right, bottom), (220, 38, 38), 2)
            frame = draw_box_label(frame, str(track.get("label") or ""), track["box"],
                                   color=(220, 38, 38), font_px=18)
        ok, encoded = cv2.imencode(".jpg", frame)
        if not ok:
            raise OSError("alarm evidence encoding failed")
        temporary = target.with_suffix(".%s.tmp" % uuid4().hex)
        try:
            with temporary.open("wb") as output:
                output.write(encoded.tobytes())
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return relative


def resolve_evidence_path(relative):
    from framework.settings import BASE_DIR

    if not relative:
        return None
    root = Path(os.environ.get("CHAOXI_RUNTIME_DIR") or BASE_DIR / ".runtime").resolve()
    path = (root / relative).resolve()
    return path if path.is_relative_to(root / "evidence") else None


class AlarmConsumer:
    def __init__(self, spool, directory, storage_root, webhook=""):
        self.spool = spool
        self.directory = directory
        self.storage_root = storage_root
        self.webhook = webhook
        self._active = set()
        self._condition = threading.Lock()

    def start(self):
        self.spool.initialize()
        for visual in (False, True):
            for index in range(2):
                threading.Thread(target=self._loop, args=(visual,), daemon=True,
                                 name="alarm-%s-%s" % ("visual" if visual else "evidence", index)).start()

    def _loop(self, visual):
        while True:
            try:
                with self._condition:
                    event_id = next((item for item, in self.spool.ready(visual, 5) if item not in self._active), None)
                    if event_id is not None:
                        self._active.add(event_id)
                if event_id is not None:
                    try:
                        self._consume(event_id)
                    finally:
                        with self._condition:
                            self._active.remove(event_id)
                    continue
            except Exception:
                logger.exception("Alarm queue polling failed")
            time.sleep(0.2)

    def _consume(self, event_id):
        import cv2
        import numpy as np
        from app.services.alarm_service import write_alarm
        from app.utils.Database import close_idle_connections

        close_idle_connections()
        try:
            event, image, attempts = self.spool.load(event_id)
            frame = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_COLOR) if image else None
            if event["verification_status"] == "pending":
                event["verification_status"] = verify_visual(event, frame)
                if event["verification_status"] == "unverified" and attempts < 2:
                    self.spool.retry(event_id)
                    return
                self.spool.checkpoint(event_id, event)
                return
            event["evidence_status"] = "missing"
            if frame is not None:
                try:
                    event["evidence_path"] = save_evidence(event, frame, self.directory, self.storage_root)
                    event["evidence_status"] = "ready"
                except Exception:
                    if attempts < 3:
                        raise
                    event["evidence_status"] = "failed"
            write_alarm(event)
            self.spool.finish(event_id)
        except Exception:
            logger.exception("Alarm persistence failed (event=%s)", event_id)
            self.spool.retry(event_id)
        finally:
            close_idle_connections()
