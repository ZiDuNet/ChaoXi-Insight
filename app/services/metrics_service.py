"""Prometheus text exposition for the single-node analysis runtime.

The endpoint deliberately reuses the control-plane status that the dashboard
already polls instead of adding a second source of truth.  Labels stay bounded
(stream id, outcome, worker id): never put camera names or file paths here.
"""

import time


def _line(name, value, labels=None, kind="gauge", help_text=""):
    parts = []
    if labels:
        encoded = ",".join('%s="%s"' % (key, str(item).replace("\\", "\\\\").replace('"', '\\"'))
                           for key, item in sorted(labels.items()))
        parts.append("{%s}" % encoded)
    body = "%s%s %s" % (name, "".join(parts), value)
    return body


def _number(value, default=0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def collect_metrics():
    from app.analysis.manager import AnalysisManager
    from app.utils.GlobalUtils import g_config

    manager = AnalysisManager()
    runtime = manager.runtime_config()
    streams = manager.pipeline_statuses()
    inference = manager.inference_status() if runtime.get("shared") else {}
    scheduler = inference.get("scheduler") or {}
    work = scheduler.get("executions") or {}
    outcomes = scheduler.get("outcomes") or {}

    lines = [
        "# HELP chaoxi_up 1 when the analysis runtime answered this scrape.",
        "# TYPE chaoxi_up gauge",
        _line("chaoxi_up", 1),
        "# HELP chaoxi_scrape_timestamp_seconds Unix time of this scrape.",
        "# TYPE chaoxi_scrape_timestamp_seconds gauge",
        _line("chaoxi_scrape_timestamp_seconds", int(time.time())),
        "# HELP chaoxi_analysis_streams Number of running camera pipelines.",
        "# TYPE chaoxi_analysis_streams gauge",
        _line("chaoxi_analysis_streams", len(streams)),
        "# HELP chaoxi_inference_workers Configured and live inference workers.",
        "# TYPE chaoxi_inference_workers gauge",
        _line("chaoxi_inference_workers", _number(inference.get("workers", 0)), {"state": "configured"}),
        _line("chaoxi_inference_workers", _number(inference.get("workers_alive", 0)), {"state": "alive"}),
        "# HELP chaoxi_inference_batch_size Configured dynamic batch limit.",
        "# TYPE chaoxi_inference_batch_size gauge",
        _line("chaoxi_inference_batch_size", _number(inference.get("batch_size", 0))),
        "# HELP chaoxi_inference_pending_tasks Model tasks waiting for a worker.",
        "# TYPE chaoxi_inference_pending_tasks gauge",
        _line("chaoxi_inference_pending_tasks", _number(scheduler.get("pending_models", 0))),
        "# HELP chaoxi_inference_busy_workers Workers currently executing a forward.",
        "# TYPE chaoxi_inference_busy_workers gauge",
        _line("chaoxi_inference_busy_workers", _number(scheduler.get("busy_workers", 0))),
        "# HELP chaoxi_inference_queue_depth IPC request and response backlog.",
        "# TYPE chaoxi_inference_queue_depth gauge",
        _line("chaoxi_inference_queue_depth", _number(inference.get("request_backlog", 0)), {"queue": "request"}),
        _line("chaoxi_inference_queue_depth", _number(inference.get("response_backlog", 0)), {"queue": "response"}),
        "# HELP chaoxi_inference_memory_bytes Sum of worker RSS.",
        "# TYPE chaoxi_inference_memory_bytes gauge",
        _line("chaoxi_inference_memory_bytes", _number(inference.get("worker_memory_total_mb", 0)) * 1024 * 1024),
        "# HELP chaoxi_inference_vram_free_bytes Free device memory reported by NVML.",
        "# TYPE chaoxi_inference_vram_free_bytes gauge",
        _line("chaoxi_inference_vram_free_bytes", _number(inference.get("vram_free_mb", 0)) * 1024 * 1024),
        "# HELP chaoxi_inference_vram_blocked_total Admission refusals caused by low VRAM.",
        "# TYPE chaoxi_inference_vram_blocked_total counter",
        _line("chaoxi_inference_vram_blocked_total", _number(inference.get("vram_blocked", 0))),
        "# HELP chaoxi_inference_shed_total Frames dropped because analysis capacity was exhausted.",
        "# TYPE chaoxi_inference_shed_total counter",
        _line("chaoxi_inference_shed_total", _number(inference.get("shed", 0))),
        "# HELP chaoxi_inference_outcomes_total Model task outcomes.",
        "# TYPE chaoxi_inference_outcomes_total counter",
    ]
    for status, count in sorted(outcomes.items()):
        lines.append(_line("chaoxi_inference_outcomes_total", count, {"status": status}))

    lines.extend([
        "# HELP chaoxi_batch_forwards_total Forward calls that carried more than one frame.",
        "# TYPE chaoxi_batch_forwards_total counter",
        _line("chaoxi_batch_forwards_total", _number(work.get("batch_forwards", 0))),
        "# HELP chaoxi_batch_frames_total Frames delivered inside batched forwards.",
        "# TYPE chaoxi_batch_frames_total counter",
        _line("chaoxi_batch_frames_total", _number(work.get("batch_frames", 0))),
        "# HELP chaoxi_batch_disabled_total Artifacts whose batching was disabled after a failed forward.",
        "# TYPE chaoxi_batch_disabled_total counter",
        _line("chaoxi_batch_disabled_total", _number(work.get("batch_disabled", 0))),
        "# HELP chaoxi_inference_degraded 1 when the pool should not be trusted for alarms.",
        "# TYPE chaoxi_inference_degraded gauge",
        _line("chaoxi_inference_degraded", 1 if inference.get("inference_degraded") else 0),
    ])

    for item in inference.get("worker_memory") or []:
        worker = item.get("worker_id")
        lines.append(_line("chaoxi_inference_worker_memory_bytes",
                           _number(item.get("rss_mb", 0)) * 1024 * 1024, {"worker": worker}))

    lines.extend([
        "# HELP chaoxi_stream_healthy 1 when a camera is decoding, inferring and configured.",
        "# TYPE chaoxi_stream_healthy gauge",
        "# HELP chaoxi_stream_analysis_fps Recent analyzed frames per second.",
        "# TYPE chaoxi_stream_analysis_fps gauge",
        "# HELP chaoxi_stream_heartbeat_age_seconds Seconds since the pipeline last published status.",
        "# TYPE chaoxi_stream_heartbeat_age_seconds gauge",
        "# HELP chaoxi_stream_shed_total Frames this camera dropped under load.",
        "# TYPE chaoxi_stream_shed_total counter",
        "# HELP chaoxi_stream_frame_ring_alloc_total Shared-memory slots allocated for this camera.",
        "# TYPE chaoxi_stream_frame_ring_alloc_total counter",
        "# HELP chaoxi_stream_frame_ephemeral_total Frames that could not reuse a ring slot.",
        "# TYPE chaoxi_stream_frame_ephemeral_total counter",
    ])
    for stream in streams:
        labels = {"stream": stream.get("stream_id")}
        lines.append(_line("chaoxi_stream_healthy", 1 if stream.get("healthy") else 0, labels))
        lines.append(_line("chaoxi_stream_analysis_fps", _number(stream.get("analysis_fps", 0)), labels))
        lines.append(_line("chaoxi_stream_heartbeat_age_seconds",
                           _number(stream.get("heartbeat_age_sec", 0)), labels))
        lines.append(_line("chaoxi_stream_shed_total", _number(stream.get("shed_count", 0)), labels))
        transport = stream.get("frame_transport_stats") or {}
        lines.append(_line("chaoxi_stream_frame_ring_alloc_total",
                           _number(transport.get("ring_alloc", 0)), labels))
        lines.append(_line("chaoxi_stream_frame_ephemeral_total",
                           _number(transport.get("ephemeral", 0)), labels))

    spool = runtime.get("alarm_spool") or {}
    lines.extend([
        "# HELP chaoxi_alarm_spool_pending Durable alarm events awaiting the consumer.",
        "# TYPE chaoxi_alarm_spool_pending gauge",
        _line("chaoxi_alarm_spool_pending", _number(spool.get("pending", 0))),
        "# HELP chaoxi_alarm_spool_retrying Alarm events and notifications scheduled for retry.",
        "# TYPE chaoxi_alarm_spool_retrying gauge",
        _line("chaoxi_alarm_spool_retrying", _number(spool.get("retrying", 0)), {"kind": "event"}),
        _line("chaoxi_alarm_spool_retrying", _number(spool.get("retrying_notifications", 0)),
              {"kind": "notification"}),
    ])
    for stream in streams:
        async_status = stream.get("alarm_async") or {}
        if not async_status:
            continue
        labels = {"stream": stream.get("stream_id")}
        for key in ("accepted", "committed", "dropped", "failed"):
            lines.append(_line("chaoxi_alarm_handoff_total", _number(async_status.get(key, 0)),
                               dict(labels, state=key)))
        lines.append(_line("chaoxi_alarm_handoff_queue", _number(async_status.get("queued", 0)), labels))

    analysis_enabled = 1 if getattr(g_config, "analysisDurableAlarms", False) else 0
    watchdog = runtime.get("watchdog") or {}
    lines.extend([
        "# HELP chaoxi_watchdog_running 1 when the pipeline supervisor thread is alive.",
        "# TYPE chaoxi_watchdog_running gauge",
        _line("chaoxi_watchdog_running", 1 if watchdog.get("running") else 0),
        "# HELP chaoxi_watchdog_actions_total Automatic recovery actions performed.",
        "# TYPE chaoxi_watchdog_actions_total counter",
        _line("chaoxi_watchdog_actions_total", _number(watchdog.get("recovered", 0)), {"action": "start"}),
        _line("chaoxi_watchdog_actions_total", _number(watchdog.get("restarted", 0)), {"action": "restart"}),
        _line("chaoxi_watchdog_actions_total", _number(watchdog.get("proxy_restored", 0)),
              {"action": "proxy"}),
        "# HELP chaoxi_durable_alarms_enabled 1 when alarm events are committed before handoff.",
        "# TYPE chaoxi_durable_alarms_enabled gauge",
        _line("chaoxi_durable_alarms_enabled", analysis_enabled),
    ])
    return "\n".join(lines) + "\n"
