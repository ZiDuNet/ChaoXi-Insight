"""Lease-based workers for durable workflow actions and offline trials."""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5

from django.db.models import F

from app.analysis.alarm_spool import AsyncAlarmSink
from app.workflows.models import WorkflowJob, WorkflowTrial
from app.workflows.spool import Spool

logger = logging.getLogger("workflows.workers")
_RUNNER = None
_RUNNER_LOCK = threading.Lock()
MAX_ATTEMPTS = 12
MAX_RUNTIME_JOBS = 256
MAX_RUNTIME_BYTES = 192 << 20
JOIN_TIMEOUT = timedelta(minutes=15)


def enqueue(batch, jpeg):
    try:
        return bool(_RUNNER and _RUNNER.spool.put(batch, jpeg, None, None))
    except Exception:
        logger.exception("Workflow job admission failed")
        return False


def _claim_model(lane):
    now = datetime.now()
    # A worker that dies leaves its job "running" until the lease expires.  The
    # reaper must count that as an attempt, otherwise a deterministic crash can
    # retry forever and never surface as a failed job in the operations view.
    expired = WorkflowJob.objects.filter(lane=lane, status="running", available_at__lte=now)
    expired.filter(attempts__gte=MAX_ATTEMPTS - 1).update(
        status="failed", attempts=MAX_ATTEMPTS, claim="", error="worker_lease_expired",
        available_at=now)
    expired.filter(attempts__lt=MAX_ATTEMPTS - 1).update(
        status="retry", attempts=F("attempts") + 1, claim="", error="worker_lease_expired",
        available_at=now)
    eligible = WorkflowJob.objects.filter(lane=lane, status__in=("queued", "retry"), available_at__lte=now)
    job_id = eligible.order_by("available_at", "created_at").values_list("pk", flat=True).first()
    if not job_id:
        return None
    claim = uuid4().hex
    changed = eligible.filter(pk=job_id).update(status="running", claim=claim, available_at=now + timedelta(seconds=180))
    return WorkflowJob.objects.filter(pk=job_id, claim=claim).first() if changed else None


class Runner:
    def __init__(self):
        from app.workflows.resources import root

        self.spool = Spool(root() / "inbound.sqlite3")
        self.stop_event = threading.Event()
        self.threads = []
        self.writers = {}
        from app.analysis.worker_pool import DetectorWorkerPool

        self.detector_pool = DetectorWorkerPool()

    def start(self):
        if self.threads:
            return
        self.spool.initialize()
        self.threads = [threading.Thread(target=self._loop, args=(lane,), name=f"workflow-worker-{lane}", daemon=True)
                        for lane in ("coverage", "local")]
        # External calls are network-bound and can wait tens of seconds.  One
        # slow VLM must not serialize every camera's alarm pipeline.
        self.threads.extend(threading.Thread(target=self._loop, args=("external",),
                                             name=f"workflow-worker-external-{index}", daemon=True)
                            for index in range(4))
        self.threads.append(threading.Thread(target=self._trial_loop, name="workflow-trial-worker", daemon=True))
        self.threads.append(threading.Thread(target=self._report_loop, name="workflow-report-worker", daemon=True))
        for thread in self.threads:
            thread.start()

    def _loop(self, lane):
        from django.db import close_old_connections

        while not self.stop_event.is_set():
            try:
                close_old_connections()
                self._expire_waiting()
                self._transfer(lane)
                self._process(lane)
            except Exception:
                logger.exception("Workflow %s worker failed", lane)
                time.sleep(0.25)
            finally:
                close_old_connections()
            self.stop_event.wait(0.08 if lane != "coverage" else 0.4)

    @staticmethod
    def _expire_waiting():
        now = datetime.now()
        WorkflowJob.objects.filter(status="waiting", available_at__lte=now).update(
            status="failed", error="branch_join_timeout")

    def _report_loop(self):
        from django.db import close_old_connections

        while not self.stop_event.is_set():
            try:
                close_old_connections()
                from app.workflows.reports import run_due_reports
                run_due_reports()
            except Exception:
                logger.exception("Workflow report worker failed")
            finally:
                close_old_connections()
            self.stop_event.wait(30)

    def _transfer(self, lane):
        queued = WorkflowJob.objects.filter(lane=lane, status__in=("queued", "retry", "running")).count()
        if queued >= MAX_RUNTIME_JOBS:
            return False
        item = self.spool.claim(lane)
        if not item:
            return False
        key, payload, jpeg, _ = item
        if lane == "coverage":
            self._store_coverage(key, payload["rows"])
            self.spool.finish(key)
            return True
        try:
            usage = WorkflowJob.objects.filter(lane=lane, status__in=("queued", "retry", "running")).count()
            if usage >= MAX_RUNTIME_JOBS:
                # Another worker filled the lane between the pre-check and the
                # claim.  Hand the payload back without burning a retry; the
                # next loop will pick it up once capacity frees.
                self.spool.release(key)
                logger.warning("workflow lane %s at capacity (%s), re-queued %s", lane, usage, key)
                return False
            from app.workflows.models import WorkflowAsset

            asset = None
            if jpeg:
                from app.workflows.resources import atomic_file, image_path, root

                asset_id = uuid5(NAMESPACE_URL, f"chaoxi:{key}:asset")
                path = image_path(asset_id)
                if not path.exists():
                    atomic_file(path, lambda output: output.write(jpeg))
                asset, _ = WorkflowAsset.objects.get_or_create(id=asset_id, defaults={
                    "stream_id": payload.get("stream"), "path": str(path.relative_to(root())),
                    "width": payload["width"], "height": payload["height"], "size": len(jpeg),
                    "captured_at": datetime.fromtimestamp(payload["at"])})
            job_payload = {key: value for key, value in payload.items() if key not in ("models",)}
            job_payload["models"] = payload.get("models", {})
            job_payload["knowledge_collections"] = self._knowledge_collections(payload)
            job_payload["models"] = payload.get("models", {})
            status = payload.get("status") if payload.get("status") in ("queued", "waiting") else "queued"
            WorkflowJob.objects.get_or_create(id=key, defaults={
                "stream_id": payload.get("stream"), "version_id": payload.get("version"),
                "binding_id": payload.get("binding"), "asset": asset,
                "occurred_at": datetime.fromtimestamp(payload["at"]),
                "payload": job_payload, "trace": [], "lane": lane,
                "available_at": datetime.now() + (JOIN_TIMEOUT if status == "waiting" else timedelta()),
                "status": status})
            self.spool.finish(key)
            return True
        except Exception:
            logger.exception("Workflow durable transfer failed")
            try:
                self.spool.retry(key, 10)
            except Exception:
                pass
            return False

    @staticmethod
    def _store_coverage(key, rows):
        from django.db import transaction
        from app.workflows.models import WorkflowBinding, WorkflowCoverage, WorkflowVersion

        with transaction.atomic():
            for binding_id, version_id, minute, observed_mask, failed_mask in rows:
                binding = WorkflowBinding.objects.filter(pk=binding_id).first()
                version = WorkflowVersion.objects.filter(pk=version_id).first()
                if not binding or not version:
                    continue
                started = datetime.fromtimestamp(minute)
                item = WorkflowCoverage.objects.filter(binding=binding, version=version, started_at=started).first()
                if item:
                    item.observed_mask |= observed_mask
                    item.failed_mask |= failed_mask
                    item.observed = item.observed_mask.bit_count()
                    item.failed = item.failed_mask.bit_count()
                    item.ended_at = started + timedelta(minutes=1)
                    item.save(update_fields=("observed_mask", "failed_mask", "observed", "failed", "ended_at"))
                else:
                    WorkflowCoverage.objects.create(binding=binding, version=version, started_at=started,
                                                    ended_at=started + timedelta(minutes=1),
                                                    observed_mask=observed_mask, failed_mask=failed_mask,
                                                    observed=observed_mask.bit_count(), failed=failed_mask.bit_count())

    @staticmethod
    def _knowledge_collections(payload):
        from app.workflows.graph import compile_graph

        graph = payload["graph"]
        return sorted({item["config"]["collection"] for item in compile_graph(graph).nodes.values()
                       if item["type"] == "knowledge"})

    def _process(self, lane):
        job = _claim_model(lane)
        if not job:
            return False
        from app.workflows import metrics

        claim = job.claim
        started = time.monotonic()
        metrics.inc(f"jobs_claimed.{lane}")
        try:
            result = self._execute(job, claim)
            metrics.inc(f"jobs_succeeded.{lane}")
            return result
        except Exception as exc:
            metrics.inc(f"jobs_failed.{lane}")
            logger.exception("Workflow job %s failed", job.pk)
            attempts = job.attempts + 1
            error = f"{type(exc).__name__}: {str(exc)[:180]}"[:240]
            if attempts >= MAX_ATTEMPTS:
                status, delay = "failed", 0
            else:
                status, delay = "retry", min(900, 2 ** attempts)
            return bool(WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").update(
                attempts=attempts, error=error, status=status, claim="",
                available_at=datetime.now() + timedelta(seconds=delay)))
        finally:
            metrics.observe(f"job_ms.{lane}", (time.monotonic() - started) * 1000)

    def _execute(self, job, claim):
        from django.db import close_old_connections
        from app.workflows.adapter import Adapter
        from app.workflows.engine import Frame

        job.payload.update(models=job.payload.get("models") or self._load_models(job))
        adapter = Adapter(job, detector_pool=self.detector_pool)
        adapter.heartbeat = lambda: WorkflowJob.objects.filter(pk=job.pk, claim=claim,
                                                                status="running").update(
                                                                    available_at=datetime.now() + timedelta(seconds=180))
        if adapter.image is None and adapter.raw_image:
            return self._fail(job, "image_decode_failed")
        groups = job.payload.get("groups") or []
        outputs, traces = {}, list(job.trace or [])
        failures = list(job.payload.get("failures") or [])
        from app.workflows.graph import compile_graph

        compiled_edges = compile_graph(job.payload["graph"]).graph.get("edges", [])
        handled_errors = {edge["source"] for edge in compiled_edges if edge.get("output") == "error"}
        completed = set(job.payload.get("completed") or [])
        skipped = {}
        image = adapter.image
        frame = Frame(job.payload["frame"], job.payload["at"], job.payload["width"], job.payload["height"], image)
        from app.workflows.engine import Packet

        roots = set(job.payload.get("roots") or [])
        pending_groups = groups if not roots else [group for group in groups if group["id"] in roots]
        for group in pending_groups:
            if not WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").exists():
                return False
            if group["id"] in completed:
                self._handoff_next(job, group, job.payload.get("cursor_outputs", {}).get(group["id"], []))
                continue
            carry = group.get("carry") or job.payload.get("carry_by_root", {}).get(group["id"]) or job.payload.get("carry") or []
            result = adapter.evaluator.slow(frame, carry, adapter, trace=True, members=set(group["nodes"]))
            packet_values = []
            for (source, port), packets in result.outputs.items():
                packet_values.append(dict(source=source, port=port, packets=[packet.dump() for packet in packets]))
            outputs[group["id"]] = packet_values
            traces.extend(result.trace)
            for entry in result.trace:
                if (entry.get("state") == "error" and entry.get("error")
                        and entry.get("node") not in handled_errors):
                    failures.append({"node": entry["node"], "message": str(entry["error"])[:200],
                                     "group": group["id"]})
            completed.add(group["id"])
            for node in group["nodes"]:
                if node in adapter.outputs:
                    skipped[node] = adapter.outputs[node]
            job.payload.update(completed=sorted(completed), cursor_outputs=outputs, cursor_actions=skipped,
                               failures=failures[-20:])
            job.trace = traces[-256:]
            job.error = ""
            job.status = "running"
            job.claim = claim
            job.available_at = datetime.now() + timedelta(seconds=180)
            changed = WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").update(
                payload=job.payload, trace=job.trace, error="", available_at=job.available_at)
            if not changed:
                return False
            self._handoff_next(job, group, packet_values)

        remaining = [group for group in groups if group["id"] not in completed]
        if roots:
            return bool(WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").update(
                status="done", claim="", error=self._failure_summary(failures),
                failures=failures[-20:], payload=job.payload, trace=job.trace))
        if remaining:
            return bool(WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").update(
                status="retry", claim="", error="worker_interrupted", attempts=job.attempts + 1,
                available_at=datetime.now() + timedelta(seconds=5)))
        return bool(WorkflowJob.objects.filter(pk=job.pk, claim=claim, status="running").update(
            status="done", claim="", error=self._failure_summary(failures),
            failures=failures[-20:], payload=job.payload, trace=job.trace))

    @staticmethod
    def _failure_summary(failures):
        if not failures:
            return ""
        first = failures[-1]
        return f"partial_failure: {first.get('node', '?')} {first.get('message', '')}"[:240]

    @staticmethod
    def _load_models(job):
        from app.workflows.resources import runtime_models
        from app.workflows.models import WorkflowVersion

        version = WorkflowVersion.objects.get(pk=job.version_id)
        job.payload["models"] = runtime_models(version.models_snapshot)
        return job.payload["models"]

    @staticmethod
    def _handoff_next(job, group, output):
        if not group["next"]:
            return
        from django.db import transaction
        from app.workflows.engine import stable_id
        from app.workflows.graph import compile_graph

        compiled = compile_graph(job.payload["graph"])
        by_id = {item["id"]: item for item in compiled.groups}
        node_groups = {node: item["id"] for item in compiled.groups for node in item["nodes"]}
        for target_id in group["next"]:
            target = by_id[target_id]
            parents = sorted({node_groups[source] for source, _, _ in target["entries"] if source in node_groups})
            expected = set(parents)
            target_entries = {(source, port) for source, port, _ in target["entries"]}
            received_output = [item for item in output if (item["source"], item["port"]) in target_entries]
            reachable, pending = {target_id}, [target_id]
            while pending:
                current = pending.pop()
                for next_id in by_id[current]["next"]:
                    if next_id not in reachable:
                        reachable.add(next_id)
                        pending.append(next_id)
            groups = [dict(item, image=item["needs_image"])
                      for item in compiled.groups if item["id"] in reachable]
            preserve_image = any(item["image"] for item in groups)
            batch_id = stable_id(job.payload["frame"], job.binding_id, job.version_id, target_id)
            with transaction.atomic():
                payload = {**job.payload, "completed": [], "groups": groups, "roots": [target_id],
                           "carry_by_root": {target_id: []},
                           "join": {target_id: {"expected": sorted(expected), "received": {}}},
                           "cursor_outputs": {}, "cursor_actions": {}}
                WorkflowJob.objects.get_or_create(id=batch_id, defaults={"stream_id": job.stream_id,
                    "version_id": job.version_id, "binding_id": job.binding_id, "asset_id": job.asset_id,
                    "occurred_at": job.occurred_at, "payload": payload, "trace": [], "lane": target["lane"],
                    "available_at": datetime.now() + JOIN_TIMEOUT, "status": "waiting"})
                next_job = WorkflowJob.objects.select_for_update().filter(pk=batch_id).first()
                if not next_job or next_job.status not in ("queued", "retry", "waiting"):
                    continue
                current = next_job.payload
                state = current.setdefault("join", {}).setdefault(target_id,
                    {"expected": sorted(expected), "received": {}})
                from app.workflows.models import WorkflowJoinReceipt

                WorkflowJoinReceipt.objects.get_or_create(batch_id=batch_id, group_id=group["id"],
                                                           defaults={"output": received_output})
                receipts = dict(WorkflowJoinReceipt.objects.filter(batch_id=batch_id).values_list("group_id", "output"))
                fast_entries = {(item["source"], item["port"]): item["packets"]
                                for item in current.get("fast_entries", [])}
                fast_input = [dict(source=source, port=port, packets=fast_entries.get((source, port), []))
                              for source, port, _ in target["entries"] if source not in node_groups]
                if fast_input:
                    receipts["@fast"] = fast_input
                    state["expected"] = sorted(set(expected) | {"@fast"})
                else:
                    state["expected"] = sorted(expected)
                state["received"] = {parent: receipts[parent] for parent in state["expected"] if parent in receipts}
                ready = (bool(state["received"]) if target.get("join_mode") == "any"
                         else set(state["expected"]).issubset(state["received"]))
                current.setdefault("carry_by_root", {})[target_id] = [
                    item for parent in sorted(state["received"]) for item in state["received"][parent]]
                next_job.payload = current
                if preserve_image and job.asset_id and not next_job.asset_id:
                    next_job.asset_id = job.asset_id
                next_job.status = "queued" if ready else "waiting"
                next_job.available_at = (datetime.now() if ready else datetime.now() + JOIN_TIMEOUT)
                next_job.save(update_fields=("payload", "asset", "status", "available_at"))

    @staticmethod
    def _fail(job, reason):
        job.status, job.error, job.claim = "failed", reason, ""
        job.save(update_fields=("status", "error", "claim"))
        return False

    def _trial_loop(self):
        from django.db import close_old_connections

        while not self.stop_event.is_set():
            try:
                close_old_connections()
                trial_id = WorkflowTrial.objects.filter(status__in=("queued", "retry"),
                                                         available_at__lte=datetime.now()
                                                         ).order_by("available_at", "created_at").values_list("pk", flat=True).first()
                if not trial_id:
                    self.stop_event.wait(0.5)
                    continue
                claim = uuid4().hex
                changed = WorkflowTrial.objects.filter(pk=trial_id, status__in=("queued", "retry")).update(
                    status="running", claim=claim, available_at=datetime.now() + timedelta(minutes=10))
                trial = WorkflowTrial.objects.filter(pk=trial_id, claim=claim).first() if changed else None
                if trial:
                    self._trial(trial)
            except Exception:
                logger.exception("Workflow dry-run worker failed")
                self.stop_event.wait(0.5)
            finally:
                close_old_connections()

    def _trial(self, trial):
        from django.db import close_old_connections
        import cv2
        from app.workflows.adapter import Adapter
        from app.workflows.engine import Evaluator, Frame, inference_profile
        from app.workflows.resources import trial_path

        video_path = trial_path(trial.pk)
        capture = cv2.VideoCapture(str(video_path))
        try:
            fps = max(0.1, min(30, float(capture.get(cv2.CAP_PROP_FPS) or 5)))
            total = max(0, int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0))
            duration = total / fps
            if duration > 90 or not capture.isOpened():
                raise ValueError("trial_video_limits")
            adapter = Adapter.__new__(Adapter)
            adapter.dry_run = True
            adapter.payload = trial.payload
            adapter.outputs, adapter.events, adapter.cursor, adapter.assets, adapter.adapter_cache = {}, {}, {}, {}, {}
            adapter.image, adapter.raw_image = None, None
            adapter.detector_pool = self.detector_pool
            adapter.infer = lambda spec, pixels: self._trial_infer(spec, pixels)
            adapter.evaluator = Evaluator(trial.payload["graph"], trial.payload["geometry"],
                                          trial.payload.get("models", {}), adapter.infer, fps=trial.payload["fps"],
                                          overrides=trial.payload.get("overrides") or {})
            evaluator = Evaluator(trial.payload["graph"], trial.payload["geometry"], trial.payload.get("models", {}),
                                  adapter.infer, fps=trial.payload["fps"],
                                  overrides=trial.payload.get("overrides") or {})
            step = max(1, int(fps / trial.payload["fps"]))
            samples, selected = [], set()
            index = 0
            while len(samples) < 540:
                ok, pixels = capture.read()
                if not ok:
                    break
                if index % step == 0:
                    at = trial.payload["start"] + index / fps
                    frame = Frame(str(index), at, pixels.shape[1], pixels.shape[0], pixels)
                    profiles, specs = set(), []
                    for node in evaluator.compiled.nodes.values():
                        if node["type"] not in {"detect", "detect_async"}:
                            continue
                        # 使用 Evaluator 归一化后的模型规格（低解码阈值），
                        # 这样预推理的缓存键和节点实际使用的键一致。
                        spec = evaluator.models.get(str(node["config"]["model"]))
                        if not spec:
                            continue
                        profile = inference_profile(spec)
                        if profile not in profiles:
                            profiles.add(profile)
                            specs.append(spec)
                    for profile, outcome in adapter.infer_many(specs, pixels).items() if specs else ():
                        frame.cache[("raw_inference", profile, None)] = outcome
                    fast = evaluator.fast(frame, trace=True)
                    slow = evaluator.slow(frame, fast.carry, adapter, trace=True)
                    samples.append({"frame": index, "at": round(at, 3), "trace": (fast.trace + slow.trace)[-64:],
                                    "outputs": {key: values[-8:] for key, values in adapter.outputs.items()}})
                    selected.add(index)
                index += 1
            if not samples:
                raise ValueError("trial_no_frames")
            trial.result = {"frames": len(samples), "duration": round(duration, 2), "samples": samples}
            trial.status, trial.claim, trial.error = "done", "", ""
        except Exception as exc:
            trial.status, trial.claim, trial.error = "failed", "", type(exc).__name__[:240]
        finally:
            capture.release()
            video_path.unlink(missing_ok=True)
            trial.save(update_fields=("status", "claim", "error", "result"))
            close_old_connections()

    def _trial_infer(self, spec, pixels):
        detector = self.detector_pool.get_detector(spec)
        if detector is None or not detector.ready():
            return {"status": "model_unavailable"}
        runner = getattr(detector, "infer_frame", None) or detector.detect
        try:
            return {"status": "ok", "detections": runner(pixels)}
        except Exception:
            logger.exception("Workflow trial YOLO inference failed")
            return {"status": "inference_error"}

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=2)
        self.detector_pool.clear()


def start():
    global _RUNNER
    with _RUNNER_LOCK:
        if _RUNNER and any(thread.is_alive() for thread in _RUNNER.threads):
            return _RUNNER
        _RUNNER = Runner()
        _RUNNER.start()
        return _RUNNER


def stop():
    global _RUNNER
    with _RUNNER_LOCK:
        if _RUNNER:
            _RUNNER.stop()
            _RUNNER = None
