"""Workflow bindings share the existing camera decoder and frame cache."""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import time
from uuid import uuid4

from app.analysis.alarm_spool import AsyncAlarmSink
from app.workflows import metrics
from app.workflows.engine import Evaluator, Frame, bindings_stamp, inference_profile, stable_id
from app.workflows.spool import Spool
from app.workflows.state_store import RuntimeStateStore, timer_state

# Both roots hand the current camera frame to the detector unchanged.  Keeping
# them on the batched pre-inference path matters for "连续视频输入" flows:
# otherwise the first YOLO node would run synchronously on the pipeline thread.
FRAME_ROOTS = {"frame", "observe"}


class CameraInfer:
    def __init__(self, *, local_pool=None, request=None, response=None, stream_id=0, timeout=2, transport="jpeg"):
        self.pool = local_pool
        self.request, self.response = request, response
        self.stream_id, self.timeout, self.transport = stream_id, timeout, transport
        self.remote = None
        self.remotes = {}
        self.captured_at = None

    def __call__(self, spec, pixels):
        if self.request is not None and self.response is not None:
            from app.analysis.remote_detector import RemoteDetector

            key = (spec["id"], spec.get("artifact_digest"), spec.get("model_file"))
            detector = self.remotes.get(key)
            if detector is None:
                detector = RemoteDetector(spec, self.request, self.response, timeout=self.timeout,
                                          stream_id=self.stream_id, transport=self.transport)
                self.remotes[key] = detector
            self.remote = detector
            return detector.detect_frame(pixels, [detector], self.captured_at or time.monotonic())[spec["id"]]
        if self.pool is None:
            from app.analysis.worker_pool import DetectorWorkerPool

            self.pool = DetectorWorkerPool()
        detector = self.pool.get_detector(spec)
        if detector is None or not detector.ready():
            return {"status": "model_unavailable"}
        infer = getattr(detector, "infer_frame", None) or detector.detect
        return {"status": "ok", "detections": infer(pixels)}

    def infer_many(self, specs, pixels):
        results = {}
        for spec in specs:
            profile = inference_profile(spec)
            started = time.monotonic()
            try:
                results[profile] = self(spec, pixels)
            finally:
                metrics.observe("infer_ms", (time.monotonic() - started) * 1000)
        return results


@dataclass
class Active:
    row: dict
    evaluator: Evaluator
    due: float | None = None


class CameraWorkflows:
    def __init__(self, stream_id, spool_path, infer, rows):
        self.infer = infer
        self.stream_id = stream_id
        self.state_store = RuntimeStateStore(Path(spool_path).parent / "runtime", stream_id)
        spool = Spool(spool_path)
        self.spool = spool
        self.writers = {lane: AsyncAlarmSink(spool.put, capacity=16 if lane == "local" else 8,
                                           name=f"workflow-{stream_id}-{lane}") for lane in Spool.LIMITS}
        self.trackers = {}
        self.active = {}
        self.states = {}
        self.coverage = {}
        self.last_flush = 0.0
        self.last_state_save = 0.0
        self.counters = Counter()
        self.configure(rows)

    def configure(self, rows):
        if self.active:
            self.flush()
            self.save_state(force=True)
        active, states = {}, {}
        for row in rows:
            binding_id = row["id"]
            old = self.active.get(binding_id)
            if old and all(old.row.get(key) == row.get(key) for key in ("version", "geometry", "fps", "overrides")):
                old.row = row
                active[binding_id] = old
                if binding_id in self.states:
                    states[binding_id] = self.states[binding_id]
            else:
                evaluator = Evaluator(row["graph"], row["geometry"], row["models"], self.infer,
                                      fps=row["fps"], trackers=self.trackers,
                                      overrides=row.get("overrides") or {})
                stamp = stable_id(row.get("geometry") or {}, row.get("overrides") or {})
                # Keep time gates across a publish/geometry edit, but reset
                # trajectory and motion state that belongs to the old graph.
                preserved = (timer_state(old.evaluator.state) if old
                             else self.state_store.load_timers(binding_id))
                evaluator.state.update(preserved)
                evaluator.state.update(self.state_store.load(binding_id, row["version"], stamp))
                active[binding_id] = Active(row, evaluator)
        self.active, self.states = active, states
        self.stamp = bindings_stamp(rows)
        self.expected_stamp = self.stamp

    @property
    def max_fps(self):
        return max((item.row["fps"] for item in self.active.values()), default=0)

    def models_due(self, captured_at):
        models = {}
        for item in self.active.values():
            if item.due is not None and captured_at + 1e-6 < item.due:
                continue
            compiled = item.evaluator.compiled
            for ident, node in compiled.nodes.items():
                if node["type"] != "detect" or ident in compiled.deferred:
                    continue
                if any(compiled.nodes[source]["type"] not in FRAME_ROOTS
                       for source, _ in compiled.inputs.get(ident, ())):
                    continue
                key = str(node["config"]["model"])
                spec = item.evaluator.models[key]
                profile = inference_profile(spec)
                models.setdefault(profile, dict(spec, workflow_local=self.infer.request is None))
        return list(models.values())

    def tick(self, pixels, captured_at, observed_at, legacy=()):
        if self.stamp != self.expected_stamp:
            return False
        due = [item for item in self.active.values() if item.due is None or captured_at + 1e-6 >= item.due]
        if not due:
            return False
        started = time.monotonic()
        metrics.inc("ticks")
        metrics.gauge("active_bindings", len(self.active))
        frame = Frame.capture(pixels, observed_at)
        for spec, outcome in legacy:
            frame.cache["raw_inference", inference_profile(spec), None] = outcome
        self.infer.captured_at = captured_at
        try:
            profiles, specs = set(), []
            for item in due:
                for ident, node in item.evaluator.compiled.nodes.items():
                    if node["type"] != "detect" or ident in item.evaluator.compiled.deferred:
                        continue
                    if any(item.evaluator.compiled.nodes[source]["type"] not in FRAME_ROOTS
                           for source, _ in item.evaluator.compiled.inputs.get(ident, ())):
                        continue
                    spec = item.evaluator.models[str(node["config"]["model"])]
                    profile = inference_profile(spec)
                    if profile not in profiles and ("raw_inference", profile, None) not in frame.cache:
                        profiles.add(profile)
                        specs.append(spec)
            if specs:
                infer_started = time.monotonic()
                frame.cache.update({("raw_inference", profile, None): outcome
                                    for profile, outcome in self.infer.infer_many(specs, pixels).items()})
                metrics.observe("infer_batch_ms", (time.monotonic() - infer_started) * 1000)
                metrics.inc("infer_batches")
                metrics.observe("infer_batch_size", len(specs))
            for item in due:
                row, evaluator = item.row, item.evaluator
                period = 1 / row["fps"]
                next_due = item.due if item.due is not None else captured_at
                slots = max(1, int((captured_at - next_due + 1e-6) / period) + 1)
                item.due = next_due + slots * period
                success = False
                try:
                    result = evaluator.fast(frame)
                    success = self._handoff(frame, item, result.carry) and not result.failed
                except Exception:
                    # A single bad tick must not erase cooldown/interval gates;
                    # otherwise the next frame can repeat the same alarm.
                    kept = timer_state(evaluator.state)
                    evaluator.state.clear()
                    evaluator.state.update(kept)
                    self._drop_trackers(evaluator)
                    self.counters["exceptions"] += 1
                second = int(observed_at)
                minute = second - second % 60
                key = row["id"], row["version"], minute
                record = self.coverage.setdefault(key, [0, 0])
                record[0 if success else 1] |= 1 << (second % 60)
                self.states[row["id"]] = dict(status="ok" if success else "unobserved", timestamp=observed_at,
                                              version=row["version"], fps=row["fps"])
        finally:
            self.infer.captured_at = None
        if captured_at - self.last_flush >= 5:
            self.flush()
            self.last_flush = captured_at
        self.save_state()
        metrics.observe("tick_ms", (time.monotonic() - started) * 1000)
        return True

    def gap(self, observed_at, reason):
        metrics.inc("gaps")
        for binding_id, item in self.active.items():
            self._drop_trackers(item.evaluator)
            self.states[binding_id] = dict(status="unobserved", timestamp=observed_at,
                                          version=item.row["version"], error=reason)
            minute = int(observed_at) - int(observed_at) % 60
            key = binding_id, item.row["version"], minute
            masks = self.coverage.setdefault(key, [0, 0])
            masks[1] |= 1 << (int(observed_at) % 60)

    def _drop_trackers(self, evaluator):
        """Drop only this evaluator's tracker instances from the shared map."""
        for signatures in evaluator.track_nodes.values():
            for signature in signatures.values():
                self.trackers.pop(signature, None)
        evaluator.track_nodes.clear()

    def _handoff(self, frame, active, carry):
        compiled = active.evaluator.compiled
        by_id = {item["id"]: item for item in compiled.groups}
        node_groups = {node: item["id"] for item in compiled.groups for node in item["nodes"]}
        carried = {(item["source"], item["port"]): item["packets"] for item in carry}
        row = active.row
        admitted = True
        for group in compiled.groups:
            fast_edges = [(source, port) for source, port, _ in group["entries"] if source not in compiled.deferred]
            if not fast_edges:
                continue
            available_edges = [(source, port) for source, port in fast_edges if (source, port) in carried]
            if not available_edges:
                continue
            inputs = [dict(source=source, port=port, packets=carried.get((source, port), []))
                      for source, port in available_edges]
            if not any(item["packets"] for item in inputs) and not group.get("join_required"):
                continue
            parents = sorted({node_groups[source] for source, _, _ in group["entries"] if source in node_groups})
            reachable, pending = {group["id"]}, [group["id"]]
            while pending:
                current = pending.pop()
                for next_id in by_id[current]["next"]:
                    if next_id not in reachable:
                        reachable.add(next_id)
                        pending.append(next_id)
            descendants = [dict(item, image=item["needs_image"]) for item in compiled.groups if item["id"] in reachable]
            batch = dict(key=stable_id(frame.id, row["id"], row["version"], group["id"]), lane=group["lane"],
                         frame=frame.id, width=frame.width, height=frame.height, at=frame.timestamp, fps=row["fps"],
                         stream=self.stream_id, binding=row["id"], version=row["version"], geometry=row["geometry"],
                         graph=compiled.graph, vlms=row.get("vlms", {}), connectors=row.get("connectors", {}),
                         review_policies={node["id"]: "required" for node in compiled.nodes.values()
                                          if node["type"] == "alarm" and node["config"]["require_review"]},
                         notify_policies={node["id"]: node["config"]["policy"] for node in compiled.nodes.values()
                                          if node["type"] == "notify"}, models=active.evaluator.models,
                         groups=descendants, roots=[group["id"]], carry_by_root={group["id"]: inputs},
                         fast_entries=carry,
                         join={group["id"]: {"expected": sorted(set(parents) | {"@fast"}),
                                              "received": {"@fast": inputs}}},
                         status="queued" if not parents else "waiting")
            needs_image = any(item["image"] for item in descendants)
            image = frame.pixels if needs_image else None
            if not self.writers[group["lane"]].submit(batch, image, None, None):
                # A bounded async queue protects the decoder from bursts, but a
                # full queue must not silently drop an alarm.  Fall back to the
                # durable spool synchronously; if even that is full, report the
                # loss through coverage/counters.
                try:
                    if self.spool.put(batch, image, None, None):
                        self.counters[f"{group['lane']}_durable_fallback"] += 1
                        continue
                except Exception:
                    pass
                self.counters[f"{group['lane']}_not_admitted"] += 1
                metrics.inc("batches_not_admitted")
                admitted = False
        return admitted

    def flush(self):
        if not self.coverage:
            return
        rows = [[*key, *masks] for key, masks in self.coverage.items()]
        if self.writers["coverage"].submit(dict(key=uuid4().hex, lane="coverage", rows=rows), None, None, None):
            self.coverage.clear()
        elif len(self.coverage) > 400:
            self.coverage.pop(next(iter(self.coverage)))

    def save_state(self, *, force=False, now=None):
        now = time.monotonic() if now is None else now
        if not force and now - self.last_state_save < 30:
            return False
        bindings = {binding_id: (item.row["version"],
                                 stable_id(item.row.get("geometry") or {}, item.row.get("overrides") or {}),
                                 item.evaluator.state)
                    for binding_id, item in self.active.items()}
        if self.state_store.save(bindings):
            self.last_state_save = now
            return True
        return False

    def status(self):
        bindings = {}
        for binding_id, item in self.active.items():
            state = self.states.get(binding_id, {})
            bindings[binding_id] = dict(state, id=binding_id, name=item.row.get("name", ""),
                                        workflow=item.row.get("workflow_name", ""),
                                        version=item.row.get("version"), fps=item.row.get("fps"),
                                        status=state.get("status", "pending"))
        return dict(stamp=self.stamp, bindings=bindings, counters=dict(self.counters),
                    queues={key: writer.status() for key, writer in self.writers.items()})

    def close(self):
        self.flush()
        self.save_state(force=True)
        for writer in self.writers.values():
            writer.close(timeout=1.5)
        for detector in self.infer.remotes.values():
            detector.close()
