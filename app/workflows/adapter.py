"""Workflow deferred node handlers. Provider I/O is isolated from live decode/inference."""

from datetime import datetime, timedelta
import logging
import os
import threading
import time
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from app.models import AlarmModel, StreamModel
from app.workflows.annotation import annotate_image
from app.workflows.datasets import annotations_from_objects, materialize_sample
from app.workflows.engine import Packet, read_path, stable_id
from app.workflows.graph import EXTENSIONS
from app.workflows import metrics
from app.workflows.models import (WorkflowAsset, WorkflowBinding, WorkflowCount, WorkflowCountBucket,
                                  WorkflowCountSeen, WorkflowDataset, WorkflowEvent, WorkflowJob, WorkflowKnowledge,
                                  WorkflowSample, WorkflowVersion)
from app.workflows.providers import (ProviderError, analyze_vision, object_json, read_connector,
                                     vision_mode, vision_requests)
from app.workflows.resources import image_path, root

logger = logging.getLogger("workflows.adapter")

_RETRYABLE_PROVIDER = {"connector_unavailable", "connector_response_limit", "incomplete_response",
                       "invalid_json", "invalid_number", "response_too_large", "expected_object"}
_RETRYABLE_EXCEPTIONS = {"APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError",
                         "ConnectTimeout", "ReadTimeout", "ConnectionError", "Timeout", "TimeoutError",
                         "RemoteDisconnected"}


class RetryableExternal(RuntimeError):
    """The provider failed transiently; preserve the job for a later retry."""


class _Gate:
    """Bound concurrent provider calls without blocking the frame pipeline.

    A vision model is the only stage whose latency is outside our control, so
    overload has to be rejected quickly instead of letting every queued job
    hold a worker thread for the full HTTP timeout.
    """

    def __init__(self, limit, wait):
        self.limit = max(1, limit)
        self.wait = max(0.0, wait)
        self._slots = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self._inflight = 0

    def acquire(self):
        if not self._slots.acquire(timeout=self.wait):
            return False
        with self._lock:
            self._inflight += 1
            value = self._inflight
        metrics.gauge("vlm_inflight", value)
        return True

    def release(self):
        with self._lock:
            self._inflight = max(0, self._inflight - 1)
            value = self._inflight
        metrics.gauge("vlm_inflight", value)
        try:
            self._slots.release()
        except ValueError:
            pass


def _env_number(name, default, cast=float):
    try:
        return cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        return cast(default)


VLM_GATE = _Gate(int(_env_number("WORKFLOW_VLM_CONCURRENCY", 4)), _env_number("WORKFLOW_VLM_WAIT_SEC", 8.0))


def _retryable_external(exc):
    if isinstance(exc, ProviderError):
        return str(exc) in _RETRYABLE_PROVIDER
    names = {type(exc).__name__}
    names.update(base.__name__ for base in type(exc).__mro__)
    return bool(names & _RETRYABLE_EXCEPTIONS)


def image_size(image):
    import cv2
    import numpy as np

    decoded = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    return (decoded.shape[1], decoded.shape[0]) if decoded is not None else (1, 1)


class Adapter:
    def __init__(self, job, *, dry_run=False, detector_pool=None):
        self.job = job
        self.payload = job.payload
        self.dry_run = dry_run
        self.detector_pool = detector_pool
        self.image = None
        self.raw_image = None
        if job.asset_id:
            asset_path = root() / job.asset.path
            if asset_path.is_file() and asset_path.stat().st_size <= 8 << 20:
                self.raw_image = asset_path.read_bytes()
        if self.raw_image is None:
            path = root() / "inbound.sqlite3"
            import sqlite3

            with sqlite3.connect(path) as db:
                row = db.execute("SELECT jpeg FROM inbound WHERE key=?", (job.id,)).fetchone()
            if row and row[0]:
                self.raw_image = row[0]
        if self.raw_image:
            import cv2
            import numpy as np

            self.image = cv2.imdecode(np.frombuffer(self.raw_image, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.binding = WorkflowBinding.objects.filter(pk=self.payload["binding"]).first()
        self.version = WorkflowVersion.objects.get(pk=self.payload["version"])
        self.stream = StreamModel.objects.filter(pk=self.payload["stream"]).first()
        self.outputs = {}
        self.events = {}
        self.cursor = {}
        self.assets = {}
        self.adapter_cache = {}
        from app.workflows.engine import Evaluator, Frame

        self.evaluator = Evaluator(self.payload["graph"], self.payload["geometry"], self.payload.get("models", {}),
                                   self.infer, fps=self.payload["fps"],
                                   overrides=self.payload.get("overrides") or {})
        self.frame = Frame(self.payload["frame"], self.payload["at"], self.payload["width"], self.payload["height"],
                           self.image)

    def infer(self, spec, pixels):
        from app.analysis.worker_pool import DetectorWorkerPool

        if self.detector_pool is None:
            self.detector_pool = self.adapter_cache.get("detectors")
            if self.detector_pool is None:
                self.detector_pool = self.adapter_cache["detectors"] = DetectorWorkerPool()
        pool = self.detector_pool
        detector = pool.get_detector(spec)
        if detector is None or not detector.ready():
            return {"status": "model_unavailable"}
        runner = getattr(detector, "infer_frame", None) or detector.detect
        return {"status": "ok", "detections": runner(pixels)}

    def infer_many(self, specs, pixels):
        """Run one inference per distinct model profile and share the result."""
        from app.workflows.engine import inference_profile

        results = {}
        for spec in specs or ():
            profile = inference_profile(spec)
            if profile in results:
                continue
            try:
                results[profile] = self.infer(spec, pixels)
            except Exception:
                logger.exception("Workflow batched inference failed")
                results[profile] = {"status": "inference_error"}
        return results

    def execute(self, ident, name, config, packet, frame):
        extension = EXTENSIONS.get(name)
        if extension:
            if self.dry_run:
                return {"out": [packet.alter("data", dry_run=True)]}
            return extension["handler"](self.evaluator, ident, config, packet, frame, self)
        if self.dry_run:
            return self._dry_run(ident, name, config, packet)
        if name == "vlm":
            fields_requested, scenes_requested = vision_requests(config)
            signature = (config["model"], config["prompt"], vision_mode(config),
                         tuple(tuple(sorted(scene.items())) for scene in scenes_requested),
                         tuple(fields_requested), packet.crop if config["image"] == "input" else None)
            if signature in self.adapter_cache:
                return self.adapter_cache[signature]
            result = self.vlm(ident, config, packet)
            self.adapter_cache[signature] = result
            return result
        method = getattr(self, name)
        if name == "count":
            return method(ident, config, packet)
        cache_key = (ident, packet.key)
        if cache_key not in self.adapter_cache:
            self.adapter_cache[cache_key] = method(ident, config, packet)
        return self.adapter_cache[cache_key]

    def _dry_run(self, ident, name, config, packet):
        if name == "vlm":
            fields_requested, scenes_requested = vision_requests(config)
            vision = {"summary": "演练数据：未调用大模型", "scenes": {
                scene["key"]: {"status": "unknown", "score": 0.0, "reason": "安全演练未访问外部服务"}
                for scene in scenes_requested}, "fields": {key: None for key in fields_requested},
                "mode": vision_mode(config)}
            return {"out": [packet.alter("data", vision=vision)]}
        if name == "lookup":
            value = read_path(packet.data, config["path"])
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "dry_run",
                                                                  config["query"]: value})]}
        if name == "knowledge":
            return {"out": [packet.alter("data", knowledge={"references": [], "dry_run": True})]}
        marker = dict(node=name, id=ident, config=config)
        self.outputs.setdefault(ident, []).append(marker)
        if name == "record":
            return {"out": [packet.alter("event", event={"dry_run": True, "kind": config["kind"]})]}
        if name == "alarm":
            return {"out": [packet.alter("alarm", action={"dry_run": True, "kind": config["kind"]})]}
        if name == "review":
            return {"out": [packet.alter(action={"dry_run": True})]}
        if name == "notify":
            return {}
        if name == "count":
            return {"out": [packet.alter("data", count={"dry_run": True, "metric": config["metric"]})]}
        if name == "sample":
            return {}
        return {"out": [packet]}

    def vlm(self, ident, config, packet):
        from app.models import LLMModel

        model = LLMModel.objects.filter(pk=config["model"], state=1, inference_tool="OpenAI").first()
        from app.workflows.service import vlm_signature
        if model and self.payload.get("vlms", {}).get(str(model.pk)) != vlm_signature(model):
            model = None
        image = self.image_for(config["image"], packet)
        if not model or not image:
            return self._unknown_vision(packet, config, "image_or_model_unavailable")
        if not VLM_GATE.acquire():
            metrics.inc("vlm_rejected_busy")
            return self._unknown_vision(packet, config, "vlm_busy")
        references = list((packet.data.get("knowledge") or {}).get("references") or [])[:8]
        started = time.monotonic()
        try:
            vision = analyze_vision(model, config, image, references[:8])
        except Exception as exc:
            metrics.inc("vlm_failed")
            if _retryable_external(exc):
                raise RetryableExternal(f"vlm:{type(exc).__name__}:{str(exc)[:120]}") from exc
            return self._unknown_vision(packet, config, type(exc).__name__[:48])
        finally:
            metrics.observe("vlm_ms", (time.monotonic() - started) * 1000)
            VLM_GATE.release()
        metrics.inc("vlm_ok")
        return {"out": [packet.alter("data", vision=vision, references=references[:8])]}

    @staticmethod
    def _unknown_vision(packet, config, error):
        fields_requested, scenes_requested = vision_requests(config)
        return {"error": [packet.alter("data", error={"source": "vlm", "reason": error}, vision={
            "summary": "", "scenes": {scene["key"]: {"status": "unknown", "score": 0, "reason": "无法分析"}
                                       for scene in scenes_requested},
            "fields": {key: None for key in fields_requested}, "mode": vision_mode(config)})]}

    def lookup(self, _ident, config, packet):
        from app.workflows.models import WorkflowConnector

        item = packet.data.copy()
        value = read_path(item, config["path"])
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "invalid_code",
                                                               config["query"]: value})]}
        connector = WorkflowConnector.objects.filter(pk=config["connector"], enabled=True).first()
        if not connector:
            return {"unknown": [packet.alter("data", lookup={"status": "unknown", "reason": "connector_disabled"})]}
        try:
            reference = self.payload.get("connectors", {}).get(str(connector.pk))
            from app.workflows.service import connector_signature
            if reference != connector_signature(connector):
                raise ProviderError("connector_changed")
            result = read_connector(connector, config["query"], value.strip())
            flag = read_path(result, config["flag"])
            if type(flag) is not bool:
                raise ProviderError("invalid_business_response")
            if flag:
                selected = {key: read_path(result, key) for key in config["select"] if read_path(result, key) is not None}
                return {"found": [packet.alter("data", lookup={"status": "found", config["query"]: value,
                                                                  "record": selected})]}
            return {"missing": [packet.alter("data", lookup={"status": "missing", config["query"]: value})]}
        except Exception as exc:
            if _retryable_external(exc):
                raise RetryableExternal(f"lookup:{type(exc).__name__}:{str(exc)[:120]}") from exc
            return {"unknown": [packet.alter("data", lookup={"status": "unknown",
                                                                 "reason": type(exc).__name__[:48]})]}

    def knowledge(self, _ident, config, packet):
        query = config["query"] or self._knowledge_query(packet)
        if config["path"]:
            query = read_path(packet.data, config["path"], "") or query
        items = self._knowledge(config["collection"], str(query)[:300], config["limit"])
        if not items:
            return {"empty": [packet.alter("data", knowledge={"query": query, "references": []})]}
        return {"out": [packet.alter("data", knowledge={"query": query, "references": items})]}

    def _knowledge(self, collection, query, limit):
        words = list(dict.fromkeys(word.casefold() for word in str(query).split() if len(word) > 1))
        if not words:
            return []
        from django.db.models import Q

        condition = Q()
        for word in words[:8]:
            condition |= Q(title__icontains=word) | Q(text__icontains=word)
        return list(WorkflowKnowledge.objects.filter(collection=collection, enabled=True).filter(condition)
                    .order_by("-updated_at").values("title", "text")[:limit])

    @staticmethod
    def _knowledge_query(packet):
        return str(packet.data.get("vision", {}).get("summary") or packet.data.get("fact", {}).get("kind")
                   or packet.data.get("subject", {}).get("label") or packet.data.get("label") or "")[:300]

    def record(self, ident, config, packet):
        key = stable_id(self.job.id, ident, packet.key)
        asset = self._asset(config["evidence"] or self._sampled(ident, config)) if config["evidence"] else None
        event, _ = WorkflowEvent.objects.get_or_create(id=key, defaults={
            "stream_id": self.stream.pk if self.stream else None, "version": self.version,
            "binding_id": self.binding.pk if self.binding else None, "asset": asset,
            "kind": config["kind"], "title": config["title"], "status": config["status"],
            "severity": "info", "occurred_at": datetime.fromtimestamp(self.payload["at"]),
            "review_policy": self.payload.get("review_policies", {}).get(ident, ""),
            "notify_policy": self.payload.get("notify_policies", {}).get(ident, ""),
            "data": self._record_data(packet)})
        self.events[ident, packet.key] = event
        return {"out": [packet.alter("event", event={"id": event.pk, "kind": event.kind, "title": event.title,
                                                       "status": event.status})]}

    @staticmethod
    def _sampled(_ident, _config):
        return False

    def alarm(self, ident, config, packet):
        key = stable_id(self.job.id, ident, packet.key)
        exists = WorkflowEvent.objects.filter(pk=key).exists()
        if not exists:
            asset = self._asset(True)
            pending = config["require_review"]
            description = str(packet.data.get("vision", {}).get("summary") or packet.data.get("fact", {}).get("kind")
                              or packet.data.get("event", {}).get("title") or config["title"])[:300]
            subject = packet.data.get("subject") or {}
            objects = packet.data.get("objects") or []
            label = str(subject.get("label") or (objects[0].get("label") if objects else "") or "")[:80]
            meta = dict(workflow_event_id=key, workflow_id=self.version.workflow_id, workflow_version=self.version.number,
                        workflow_binding_id=self.binding.pk if self.binding else None,
                        workflow_name=self.version.workflow.name,
                        zone_name=self.binding.name if self.binding else "",
                        workflow_asset_id=str(asset.pk) if asset else None,
                        workflow_asset_path=asset.path if asset else "", alarm_reason=description,
                        label=label,
                        vision=packet.data.get("vision", {}), fact=packet.data.get("fact", {}),
                        lookup=packet.data.get("lookup", {}), subject=subject)
            with transaction.atomic():
                vision = packet.data.get("vision") or {}
                scenes = vision.get("scenes") if isinstance(vision, dict) else {}
                verified = bool(scenes) and any(
                    isinstance(scene, dict) and scene.get("status") in ("hit", "miss")
                    for scene in scenes.values())
                alarm, _ = AlarmModel.objects.get_or_create(event_id=key, defaults={
                    "stream_id": self.stream.pk if self.stream else None,
                    "event_type": config["kind"], "description": config["title"][:300],
                    "timestamp": datetime.fromtimestamp(self.payload["at"]),
                    "metadata": __import__("json").dumps(meta, ensure_ascii=False),
                    "verification_status": "verified" if verified else "not_required",
                    "evidence_status": "ready" if asset else "failed",
                        "notification_mode": "after_review",
                    "review_status": "pending" if pending else "confirmed"})
                event, _ = WorkflowEvent.objects.get_or_create(id=key, defaults={
                    "stream_id": self.stream.pk if self.stream else None, "version": self.version,
                    "binding_id": self.binding.pk if self.binding else None, "asset": asset, "alarm": alarm,
                    "kind": config["kind"], "title": config["title"],
                    "status": "pending" if pending else "confirmed", "severity": config["severity"],
                    "review_policy": self.payload.get("review_policies", {}).get(ident, ""),
                    "notify_policy": self.payload.get("notify_policies", {}).get(ident, ""),
                    "occurred_at": datetime.fromtimestamp(self.payload["at"]), "data": self._record_data(packet)})
        else:
            event = WorkflowEvent.objects.get(pk=key)
        self.events[ident, packet.key] = event
        return {"out": [packet.alter("alarm", event={"id": event.pk, "alarm_id": event.alarm_id,
                                                        "kind": event.kind, "status": event.status})]}

    def notify(self, _ident, config, packet):
        event_id = packet.data.get("event", {}).get("id")
        if not event_id:
            return {}
        event = WorkflowEvent.objects.select_related("alarm").filter(pk=event_id, alarm__isnull=False).first()
        if not event:
            return {}
        policy = "reviewed" if config["policy"] == "reviewed" else "confirmed"
        WorkflowEvent.objects.filter(pk=event_id, notify_policy__in=("", policy)).update(notify_policy=policy)
        event.refresh_from_db(fields=["notify_policy"])
        if policy == "reviewed" and event.status != "rejected":
            WorkflowEvent.objects.filter(pk=event_id).update(status="pending", review_policy="required")
            AlarmModel.objects.filter(pk=event.alarm_id).update(review_status="pending", notification_mode="after_review")
            return {}
        if (policy == "confirmed" and event.status in ("confirmed", "observed")
                and not event.review_policy and event.alarm.review_status == "confirmed"):
            self._enqueue(event)
        return {}

    @staticmethod
    def _enqueue(event):
        if (not event.alarm_id or event.notify_policy not in ("confirmed", "reviewed")
                or event.status != "confirmed" or event.alarm.review_status != "confirmed"):
            return
        from app.services.notification_service import enqueue_alarm_notifications
        from app.services.alarm_delivery import enqueue_delivery
        import os

        enqueue_alarm_notifications(event.alarm)
        if os.environ.get("CHAOXI_ALARM_WEBHOOK"):
            enqueue_delivery(event.alarm)

    def review(self, ident, _config, packet):
        event_id = packet.data.get("event", {}).get("id")
        alarm_id = packet.data.get("event", {}).get("alarm_id") or event_id
        if alarm_id:
            if packet.data.get("event", {}).get("alarm_id") is not None:
                event_id = packet.data.get("event", {}).get("id")
                alarm_id = packet.data["event"]["alarm_id"]
            else:
                linked = WorkflowEvent.objects.filter(pk=event_id).values_list("alarm_id", flat=True).first()
                alarm_id = linked
            if event_id:
                WorkflowEvent.objects.filter(pk=event_id).update(status="pending")
        if alarm_id:
            required = self.payload.get("review_policies", {}).get(ident) == "required"
            AlarmModel.objects.filter(pk=alarm_id).update(review_status="pending", notification_mode="after_review")
            if event_id and not required:
                WorkflowEvent.objects.filter(pk=event_id).update(review_policy="required", status="pending")
        return {"out": [packet]}

    def count(self, ident, config, packet):
        objects = packet.data.get("objects", [])
        fact = packet.data.get("fact", {})
        direction = str(fact.get("direction") or packet.data.get("direction") or "")
        labels = {label.casefold() for label in config["labels"]}
        if config["direction"] != "both" and direction and direction != config["direction"]:
            return {"out": [packet.alter("data", count={"metric": config["metric"], "total": 0,
                                                             "direction": direction})]}
        if fact:
            fact_label = fact.get("label", "")
            candidates = [] if labels and fact_label.casefold() not in labels else [
                (str(fact.get("track_id") or packet.scope), fact_label, 1)]
        else:
            candidates = [(str(item.get("track_id") or stable_id(packet.key, index)), item.get("label", ""), 1)
                          for index, item in enumerate(objects[:256])
                          if not labels or item.get("label", "").casefold() in labels]
            if packet.kind == "tracks" and not objects:
                return {"out": [packet.alter("data", count={"metric": config["metric"], "total": 0,
                                                                 "direction": direction})]}
        if not candidates:
            return {"out": [packet.alter("data", count={"metric": config["metric"], "total": 0,
                                                             "direction": direction})]}
        totals, threshold_hit = 0, False
        label_counts = {}
        for track_key, label, amount in candidates:
            stamp = datetime.fromtimestamp(self.payload["at"])
            start, window_type = self._window(stamp, config)
            identifier = stable_id(self.job.id, ident, packet.key, track_key, label, direction)
            bucket_key = stable_id(self.stream.pk if self.stream else 0, self.binding.pk, self.version.pk,
                                   config["metric"], direction, label, start.isoformat(), window_type)
            created = False
            with transaction.atomic():
                if config["once"]:
                    seen_id = stable_id(self.binding.pk, ident, track_key, direction)
                    try:
                        WorkflowCountSeen.objects.create(id=seen_id, binding_id=self.binding.pk, counter=ident,
                                                         track_key=track_key, direction=direction,
                                                         first_seen=stamp)
                    except Exception as exc:
                        from django.db import IntegrityError

                        if not isinstance(exc, IntegrityError):
                            raise
                        continue
                entry, created = WorkflowCount.objects.get_or_create(id=identifier, defaults={
                    "stream_id": self.stream.pk if self.stream else None, "version": self.version,
                    "binding_id": self.binding.pk if self.binding else None, "counter": ident,
                    "metric": config["metric"], "direction": direction, "label": label,
                    "occurred_at": stamp, "window": start, "total": amount})
                old_total = 0
                if created:
                    bucket, fresh_bucket = WorkflowCountBucket.objects.get_or_create(key=bucket_key, defaults={
                        "stream_id": self.stream.pk if self.stream else 0, "binding_id": self.binding.pk,
                        "version_id": self.version.pk, "counter": ident, "metric": config["metric"],
                        "direction": direction, "label": label, "start": start, "window_type": window_type,
                        "total": amount})
                    if not fresh_bucket:
                        old_total = bucket.total
                        WorkflowCountBucket.objects.filter(key=bucket_key).update(total=F("total") + amount)
                    bucket = WorkflowCountBucket.objects.filter(key=bucket_key).first()
                    if bucket:
                        threshold = config["reverse"] if direction == "reverse" else config["forward"]
                        threshold_hit |= bool(threshold and old_total < threshold <= bucket.total)
            if created:
                totals += amount
                label_counts[label] = label_counts.get(label, 0) + amount
        result = {"metric": config["metric"], "total": totals, "direction": direction, "labels": label_counts}
        data = packet.alter("data", count=result)
        return {"out": [data], **({"threshold": [data]} if threshold_hit else {})}

    @staticmethod
    def _window(stamp, config):
        period = config["period"]
        if period == "hour":
            start = stamp.replace(minute=0, second=0, microsecond=0)
        elif period == "shift":
            start = stamp.replace(hour=config["shift_hour"], minute=0, second=0, microsecond=0)
            if stamp < start:
                start -= timedelta(days=1)
        elif period == "all":
            return datetime(1970, 1, 1), "all"
        else:
            start = stamp.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, period

    def sample(self, ident, config, packet):
        image = self.raw_image
        if not image:
            return {}
        asset = self._asset(True, image, packet)
        if not asset:
            return {}
        event_id = packet.data.get("event", {}).get("id")
        event = WorkflowEvent.objects.filter(pk=event_id).first() if event_id else None
        key = stable_id(self.job.id, ident, packet.key)
        if WorkflowSample.objects.filter(pk=key).exists():
            return {}
        metadata = {name: read_path(packet.data, path) for name, path in (config.get("metadata") or {}).items()}
        objects = packet.data.get("objects")
        if not isinstance(objects, list) or not objects:
            objects = packet.data.get("predictions") or []
        annotations = annotations_from_objects(objects, self.payload["width"], self.payload["height"])
        with transaction.atomic():
            dataset = WorkflowDataset.objects.select_for_update().filter(pk=config["dataset"]).first()
            if not dataset:
                return {}
            labels = list(dataset.labels or [])
            for annotation in annotations:
                if annotation["label"] not in labels:
                    labels.append(annotation["label"])
            if labels != (dataset.labels or []):
                dataset.labels = labels
                dataset.save(update_fields=("labels",))
            sample, created = WorkflowSample.objects.get_or_create(id=key, defaults={
                "dataset": dataset, "version": self.version, "asset": asset, "event": event,
                "predictions": packet.data.get("predictions", []), "annotations": annotations,
                "provenance": {"binding": self.binding.pk, "reason": config["reason"],
                               "model_revisions": {key: value.get("revision") for key, value in
                                                   self.payload.get("models", {}).items()},
                               "frame_at": self.payload["at"], "subject": packet.data.get("subject", {}),
                               "metadata": metadata},
                "status": "accepted"})
        if not created:
            return {}
        stored = materialize_sample(sample, image)
        WorkflowSample.objects.filter(pk=sample.pk).update(
            provenance={**(sample.provenance or {}), "dataset_files": stored})
        return {"out": [packet.alter("data", sample={
            "id": sample.pk, "status": sample.status, "annotations": annotations, "stored": stored})]}

    def _asset(self, enabled, image=None, packet=None):
        if not enabled:
            return None
        if not image:
            _, _, image = self._current_image()
        if not image:
            return None
        frame_id = self.payload["frame"]
        cache = self.assets.setdefault(frame_id, {})
        cache_key = "asset" if packet is None or not packet.crop else "crop-" + stable_id(packet.crop)
        if cache_key in cache:
            return cache[cache_key]
        asset_id = uuid4()
        path = image_path(asset_id)
        from app.workflows.resources import atomic_file
        atomic_file(path, lambda output: output.write(image))
        width, height = self.payload["width"], self.payload["height"]
        asset = WorkflowAsset.objects.create(id=asset_id, stream=self.stream, path=str(path.relative_to(root())),
                                             width=width if packet is None or not packet.crop else image_size(image)[0],
                                             height=height if packet is None or not packet.crop else image_size(image)[1],
                                             size=len(image),
                                             captured_at=datetime.fromtimestamp(self.payload["at"]))
        cache[cache_key] = asset
        return asset

    def image_for(self, source, packet):
        if source in {"annotated", "annotated_input"}:
            return self._annotated_image(packet, crop=source == "annotated_input")
        if source == "original" or not packet.crop:
            return self.raw_image
        import cv2
        import numpy as np

        if self.image is None:
            return None
        left, top, right, bottom = packet.crop
        cropped = self.image[top:bottom, left:right]
        ok, encoded = cv2.imencode(".jpg", cropped, [cv2.IMWRITE_JPEG_QUALITY, 94])
        return encoded.tobytes() if ok else None

    def _annotated_image(self, packet, *, crop):
        import cv2

        if self.image is None:
            return None
        presence = packet.data.get("presence") or {}
        fact = packet.data.get("fact") or {}
        region_slot = presence.get("region") or fact.get("region")
        regions = self.evaluator._shapes(region_slot) if region_slot else []
        line_slot = fact.get("line")
        lines = self.evaluator._shapes(line_slot) if line_slot else []
        try:
            canvas = annotate_image(self.image, packet.data.get("objects") or [], regions, lines)
        except Exception:
            logger.exception("Workflow annotated image failed")
            return self.raw_image
        if crop and packet.crop:
            left, top, right, bottom = packet.crop
            canvas = canvas[top:bottom, left:right]
        if not canvas.size:
            return None
        ok, encoded = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 94])
        return encoded.tobytes() if ok else None

    def _current_image(self):
        if not self.raw_image:
            return None, None, None
        return self.payload["width"], self.payload["height"], self.raw_image

    def _record_data(self, packet):
        return {key: packet.data[key] for key in ("fact", "vision", "lookup", "count", "event", "subject", "objects",
                                                   "branches", "error") if key in packet.data}
