"""Supervise analysis pipelines and the media proxy between them.

The decoder already retries an RTSP socket on its own. This watchdog covers
the failures above that loop: a child process exits, the runtime restarts, the
decoder is wedged for a long time, or ZLM loses the pull proxy. The operator's
intent is persisted in ``StreamModel.analysis_enabled`` so recovery does not
depend on a browser tab being open.

Three distinct actions are kept apart on purpose:

* ``restore proxy`` - the camera is offline, rebuild the ZLM pull proxy only.
  A pipeline that never decoded a frame must not be killed every pass; the
  upstream source may simply be down for hours.
* ``restart``      - the pipeline stopped decoding although it used to work,
  or its status heartbeat went stale. Rebuild the pipeline in place.
* ``start``        - no pipeline object exists at all (runtime restart, crash).

All restarts preserve ``analysis_enabled``; only an explicit operator stop may
clear it.
"""
import logging
import threading
import time

logger = logging.getLogger("analysis.watchdog")

_THREAD = None
_LOCK = threading.Lock()
_STOP = threading.Event()
_STATUS = {
    "running": False,
    "started_at": None,
    "last_pass": None,
    "passes": 0,
    "recovered": 0,
    "restarted": 0,
    "proxy_restored": 0,
    "forward_repaired": 0,
    "errors": 0,
    "streams": {},
}


def _config(name, default):
    try:
        from app.utils.GlobalUtils import g_config
        return type(default)(getattr(g_config, name, default) or default)
    except Exception:
        return default


def _recovery_thresholds():
    # Keep these conservative: a normal reconnect can take 30-60s with
    # exponential backoff. Only rebuild once the source has clearly stalled.
    return (
        max(30, int(_config("analysisWatchdogStallSec", 90))),
        max(10, int(_config("analysisWatchdogRetrySec", 30))),
    )


def _bounded_backoff(base, failures, ceiling):
    return min(ceiling, base * (2 ** min(max(0, int(failures)), 4)))


_MEDIA_TTL_SEC = 2.0
_MEDIA_CACHE = {"at": 0.0, "items": None}


def _media_entries(force=False):
    """One ZLM media-list call per pass.

    At 50 cameras the watchdog used to issue 50 identical HTTP requests every
    interval.  The cache is short and only used inside a single pass plus the
    forward-proxy scan, so it cannot hide a proxy that was just recreated.
    """
    now = time.monotonic()
    if not force and _MEDIA_CACHE["items"] is not None and now - _MEDIA_CACHE["at"] < _MEDIA_TTL_SEC:
        return _MEDIA_CACHE["items"]
    from app.utils.GlobalUtils import g_zlm
    items = g_zlm.getMediaList(strict=False) or []
    _MEDIA_CACHE["at"] = now
    _MEDIA_CACHE["items"] = items
    return items


def _invalidate_media_cache():
    _MEDIA_CACHE["items"] = None
    _MEDIA_CACHE["at"] = 0.0


def _ensure_proxy(stream):
    """Recreate a ZLM pull proxy when it disappeared but the camera is desired."""
    if int(stream.pull_stream_type or 0) not in (1, 2, 3, 4):
        return False, "not a pull stream"
    try:
        media = _media_entries()
        entries = [item for item in (media or [])
                   if item.get("app") == stream.app and item.get("name") == stream.name]
        present = bool(entries)
        stale = present and (_entry_offline(entries) or _proxy_stale(stream))
        if present and not stale:
            return False, "proxy present"
        if present:
            readers = max([int(item.get("clients") or 0) for item in entries] or [0])
            if readers > 0 and not stale:
                # Somebody (preview or recording) is reading this proxy; leave
                # it alone so we do not interrupt a live view.
                return False, "proxy busy"
            # ``stale`` means ZLM lists the proxy but cannot serve media info:
            # every reader is watching a dead stream, so rebuilding is the only
            # action that restores the preview as well as analysis.
            # ZLM can keep a dead proxy entry after the upstream dropped. The
            # only way to force a fresh DESCRIBE is del + add.
            try:
                from app.utils.GlobalUtils import g_zlm
                g_zlm.delStreamProxy(app=stream.app, name=stream.name)
            except Exception:
                pass
            _invalidate_media_cache()
    except Exception as exc:
        return False, "media list: %s" % exc
    try:
        from app.utils.GlobalUtils import GlobalUtils
        ok, message = GlobalUtils.addStreamProxy(stream)
        if ok:
            _invalidate_media_cache()
            try:
                from app.models import StreamModel
                StreamModel.objects.filter(pk=stream.pk).update(forward_state=1)
            except Exception:
                pass
        return bool(ok), ("proxy restored" if ok else ("proxy add failed: %s" % message))
    except Exception as exc:
        return False, str(exc)


def _proxy_stale(stream):
    """True when ZLM still lists the proxy but cannot serve its media info."""
    try:
        from app.utils.GlobalUtils import g_zlm
        info = g_zlm.getMediaInfo(app=stream.app, name=stream.name, schema="rtsp")
        return not bool(info)
    except Exception:
        return False


def _entry_offline(entries):
    """A listed proxy whose own media report says it is offline.

    ``getMediaList`` already carries ``is_online``, so detecting a dead proxy
    costs no extra ZLM request. At 50 cameras the per-stream ``getMediaInfo``
    probe is only used when this cheap signal is inconclusive.
    """
    if not entries:
        return False
    return all(int(item.get("is_online", 1) or 0) == 0 for item in entries)


def _forward_streams():
    """Cameras the operator keeps forwarding to the media server for viewing."""
    from app.models import StreamModel
    return list(StreamModel.objects.filter(forward_state=1, pull_stream_type__in=(1, 2, 3, 4))
                .order_by("id"))


def _forward_scan_enabled():
    try:
        from app.utils.GlobalUtils import g_config
        return bool(getattr(g_config, "analysisWatchdogForwardScan", True))
    except Exception:
        return True


def _reconcile_forward_proxies(now, retry_seconds, record_proxy_attempt):
    """Rebuild ZLM proxies for cameras that should stay viewable.

    Analysis uses its own proxy check, but an NVR also needs the proxy when a
    camera is merely being watched or recorded.  A media-server restart wipes
    all proxies; without this pass the live view stays black until an operator
    presses "start forwarding" again.
    """
    if not _forward_scan_enabled():
        return 0
    repaired = 0
    try:
        media = _media_entries()
    except Exception as exc:
        logger.warning("watchdog media list unavailable: %s", exc)
        return 0
    present = {(item.get("app"), item.get("name")) for item in media}
    offline = {}
    for item in media:
        key = (item.get("app"), item.get("name"))
        offline.setdefault(key, []).append(item)
    for stream in _forward_streams():
        key = (stream.app, stream.name)
        listed = key in present
        dead = listed and _entry_offline(offline.get(key) or [])
        if listed and not dead:
            continue
        sid = int(stream.pk)
        last = record_proxy_attempt.get(sid, 0.0)
        if now - last < retry_seconds:
            continue
        record_proxy_attempt[sid] = now
        try:
            from app.utils.GlobalUtils import GlobalUtils, g_zlm
            if dead:
                # ``addStreamProxy`` is a no-op when ZLM still lists a dead
                # entry, so force a fresh DESCRIBE by removing it first.
                try:
                    g_zlm.delStreamProxy(app=stream.app, name=stream.name)
                except Exception:
                    pass
                _invalidate_media_cache()
            ok, message = GlobalUtils.addStreamProxy(stream)
        except Exception as exc:
            ok, message = False, str(exc)
        if ok:
            repaired += 1
            _invalidate_media_cache()
            try:
                from app.models import StreamModel
                StreamModel.objects.filter(pk=sid).update(forward_state=1)
            except Exception:
                pass
            logger.warning("watchdog repaired forward proxy stream=%s (%s)", sid, message)
        else:
            logger.info("watchdog forward proxy stream=%s failed: %s", sid, message)
    return repaired


_PROXY_ATTEMPTS = {}


def _still_desired(stream_id):
    """Re-read intent right before acting so an operator stop always wins."""
    from app.models import StreamModel
    return StreamModel.objects.filter(pk=stream_id, analysis_enabled=1).exists()


def _should_rebuild(info, stall_seconds):
    """Decide whether an alive pipeline is actually wedged.

    ``disconnected`` with zero decoded frames is a camera/upstream problem, not
    a pipeline problem. Restarting it would loop forever without ever getting a
    frame, so only the media proxy is repaired in that case.
    """
    health = str(info.get("stream_health") or "")
    stalled = float(info.get("stalled_sec") or 0)
    decoded = int(info.get("decoded_count") or 0)
    heartbeat_age = info.get("heartbeat_age_sec")
    try:
        heartbeat_age = float(heartbeat_age) if heartbeat_age is not None else None
    except (TypeError, ValueError):
        heartbeat_age = None
    if heartbeat_age is not None and heartbeat_age > max(30.0, stall_seconds * 2):
        return True, "heartbeat_stale"
    if health == "stalled" and stalled >= stall_seconds:
        return True, "stalled"
    if health in ("disconnected", "reconnecting") and decoded > 0 and stalled >= stall_seconds:
        return True, "disconnected_after_frames"
    return False, ""


def _prepare_proxy(stream, retry_seconds, record, now):
    """Make sure the local ZLM proxy exists before a cold start.

    After a runtime or machine restart ZLM may be empty.  Starting a pipeline
    against a missing local proxy exits immediately, which used to look like a
    permanent failure.  Pull streams are repaired first; push/GB28181 types are
    left untouched because their proxy is created by the camera side.
    """
    if int(stream.pull_stream_type or 0) not in (1, 2, 3, 4):
        return True, False
    if _proxy_repair_blocked(record, now):
        return False, False
    delay = _bounded_backoff(retry_seconds, record.get("proxy_failures", 0), 300)
    if now - record.get("last_proxy_attempt", 0) < delay:
        return False, False
    record["last_proxy_attempt"] = now
    added, message = _ensure_proxy(stream)
    if added:
        record["proxy_failures"] = 0
        _note_proxy_repair(record)
        record["action"] = "proxy_restored"
        record["action_at"] = time.time()
        logger.warning("watchdog restored media proxy stream=%s (%s)", stream.pk, message)
        # Give ZLM one retry window to establish the pull before the analysis
        # process opens its local RTSP URL.
        return False, True
    if message == "proxy present":
        record["proxy_failures"] = 0
        return True, False
    if message == "proxy busy":
        # A live reader (preview or recording) is the strongest possible
        # signal that the proxy is healthy; no need to wait another round.
        record["proxy_failures"] = 0
        return True, False
    record["proxy_failures"] = record.get("proxy_failures", 0) + 1
    record["action"] = "waiting_proxy"
    record["action_at"] = time.time()
    return False, False


def _note_proxy_repair(record):
    """Circuit breaker for a flapping media server.

    If ZLM keeps losing the same proxy, repairs would repeatedly kill the
    analysis stream. After several repairs inside the window, back off for a
    while and let the analysis decoder's own RTSP retry handle it.
    """
    record["proxy_repairs"] = int(record.get("proxy_repairs", 0) or 0) + 1
    if record["proxy_repairs"] >= 5:
        record["proxy_repairs"] = 0
        record["proxy_repair_blocked_until"] = time.monotonic() + 300


def _proxy_repair_blocked(record, now):
    blocked_until = float(record.get("proxy_repair_blocked_until") or 0.0)
    if blocked_until and now < blocked_until:
        record["action"] = "proxy_backoff"
        return True
    if blocked_until and now >= blocked_until:
        record["proxy_repair_blocked_until"] = 0.0
    return False


def _bump(counters, counter_lock, key, amount=1):
    with counter_lock:
        counters[key] = counters.get(key, 0) + amount


def _reconcile_stream(manager, stream, state, now, stall_seconds, retry_seconds,
                      counters, counter_lock, workflow_stamp=None):
    """Reconcile one camera: restart, repair proxy, or leave it alone."""
    sid = int(stream.pk)
    record = state.setdefault(sid, {
        "last_start_attempt": 0.0,
        "start_failures": 0,
        "last_rebuild": 0.0,
        "rebuild_failures": 0,
        "last_proxy_attempt": 0.0,
        "proxy_failures": 0,
        "proxy_repairs": 0,
        "proxy_repair_blocked_until": 0.0,
        "health": "unknown",
        "action": "",
        "action_at": None,
    })
    try:
        if not manager.is_running(sid):
            delay = _bounded_backoff(retry_seconds, record["start_failures"], 300)
            if now - record["last_start_attempt"] < delay:
                record["action"] = "waiting_start"
                return
            ready, proxy_added = _prepare_proxy(stream, retry_seconds, record, now)
            if proxy_added:
                _bump(counters, counter_lock, "proxied")
            if not ready:
                record["action"] = "waiting_proxy"
                return
            if not _still_desired(sid):
                record["action"] = "operator_stopped"
                return
            record["last_start_attempt"] = now
            ok, info = manager.start(stream)
            if ok:
                record["start_failures"] = 0
                record["action"] = "started"
                record["action_at"] = time.time()
                _bump(counters, counter_lock, "recovered")
                logger.warning("watchdog recovered stream=%s (%s)", sid, info)
            else:
                record["start_failures"] += 1
                record["action"] = "start_failed"
                record["action_at"] = time.time()
                _bump(counters, counter_lock, "errors")
                logger.warning("watchdog start failed stream=%s: %s", sid, info)
            return

        info = manager.get_pipeline_info(sid) or {}
        runtime_stamp = info.get("workflows", {}).get("stamp")
        if workflow_stamp and runtime_stamp and workflow_stamp != runtime_stamp:
            manager.reload_zones(sid)
        health = str(info.get("stream_health") or "unknown")
        record["health"] = health
        rebuild, _reason = _should_rebuild(info, stall_seconds)
        if rebuild:
            delay = stall_seconds + _bounded_backoff(retry_seconds, record["rebuild_failures"], 300)
            if now - record["last_rebuild"] >= delay:
                record["last_rebuild"] = now
                if not _still_desired(sid):
                    record["action"] = "operator_stopped"
                    return
                # The ZLM proxy may have died together with the media server
                # restart. Repair it before rebuilding the pipeline, otherwise
                # the new process exits instantly.
                if int(stream.pull_stream_type or 0) in (1, 2, 3, 4):
                    if not _proxy_repair_blocked(record, now):
                        added, message = _ensure_proxy(stream)
                        if added:
                            _note_proxy_repair(record)
                            _bump(counters, counter_lock, "proxied")
                            logger.warning("watchdog restored media proxy stream=%s (%s)", sid, message)
                manager.stop(sid, keep_desired=True)
                ok, message = manager.start(stream)
                record["action"] = "restarted" if ok else "restart_failed"
                record["action_at"] = time.time()
                if ok:
                    record["rebuild_failures"] = 0
                    _bump(counters, counter_lock, "restarted")
                    logger.warning("watchdog rebuilt stream=%s health=%s stalled=%.1fs (%s)",
                                   sid, health, float(info.get("stalled_sec") or 0), message)
                else:
                    record["rebuild_failures"] += 1
                    _bump(counters, counter_lock, "errors")
                    logger.warning("watchdog rebuild failed stream=%s: %s", sid, message)
            return

        # The analysis consumes ZLM's local RTSP output. If the proxy is gone,
        # no amount of pipeline restarts can produce a frame.
        if health in ("disconnected", "reconnecting", "stalled"):
            proxy_delay = _bounded_backoff(retry_seconds, record.get("proxy_failures", 0), 300)
            if (now - record["last_proxy_attempt"] >= proxy_delay
                    and not _proxy_repair_blocked(record, now)):
                record["last_proxy_attempt"] = now
                added, message = _ensure_proxy(stream)
                if added:
                    record["proxy_failures"] = 0
                    _note_proxy_repair(record)
                    _bump(counters, counter_lock, "proxied")
                    record["action"] = "proxy_restored"
                    record["action_at"] = time.time()
                    logger.warning("watchdog restored media proxy stream=%s (%s)", sid, message)
                elif message in ("proxy present", "proxy busy"):
                    record["proxy_failures"] = 0
                elif health in ("disconnected", "reconnecting"):
                    record["proxy_failures"] = record.get("proxy_failures", 0) + 1
                    record["action"] = "waiting_upstream"
    except Exception as exc:
        _bump(counters, counter_lock, "errors")
        record["action"] = "error"
        record["action_at"] = time.time()
        logger.warning("watchdog stream=%s: %s", sid, exc)


def _close_idle_connections():
    """Kept as a local alias so existing call sites stay unchanged."""
    from app.utils.Database import close_idle_connections

    close_idle_connections()


def run_once(manager, now=None):
    """One reconciliation pass. Safe to call from tests or a manual probe."""
    from app.models import StreamModel

    _close_idle_connections()
    now = time.monotonic() if now is None else now
    stall_seconds, retry_seconds = _recovery_thresholds()
    state = _STATUS["streams"]
    desired = list(StreamModel.objects.filter(analysis_enabled=1).order_by("id"))
    from app.workflows.service import binding_stamps

    stamps = binding_stamps([stream.pk for stream in desired])
    desired_ids = set()
    counters = {"recovered": 0, "restarted": 0, "proxied": 0, "errors": 0}
    counter_lock = threading.Lock()
    forward_repaired = 0

    try:
        for stream in desired:
            sid = int(stream.pk)
            desired_ids.add(sid)
            _reconcile_stream(manager, stream, state, now, stall_seconds, retry_seconds,
                              counters, counter_lock, stamps.get(sid))
    finally:
        # A camera whose last zone/binding was removed is no longer desired.
        # Reconciliation only walks desired streams, so stop leftovers here;
        # otherwise a deleted deployment keeps pulling the RTSP stream and
        # producing alarms until the process restarts.
        try:
            running = list(manager.list_running())
        except Exception:
            running = []
        for sid in running:
            if sid in desired_ids:
                continue
            try:
                manager.stop(sid, keep_desired=True)
            except Exception:
                logger.exception("watchdog could not stop undesired stream=%s", sid)
        try:
            forward_repaired = _reconcile_forward_proxies(now, retry_seconds, _PROXY_ATTEMPTS)
        except Exception:
            forward_repaired = 0
            logger.exception("watchdog forward proxy pass failed")
        for sid in list(state):
            if sid not in desired_ids:
                state.pop(sid, None)
        _STATUS.update({
            "running": bool(_THREAD and _THREAD.is_alive()),
            "last_pass": time.time(),
            "passes": _STATUS["passes"] + 1,
            "recovered": _STATUS["recovered"] + counters["recovered"],
            "restarted": _STATUS["restarted"] + counters["restarted"],
            "proxy_restored": _STATUS["proxy_restored"] + counters["proxied"],
            "forward_repaired": _STATUS["forward_repaired"] + forward_repaired,
            "errors": _STATUS["errors"] + counters["errors"],
        })
        _close_idle_connections()
    return {"desired": len(desired), "recovered": counters["recovered"],
            "restarted": counters["restarted"], "proxy_restored": counters["proxied"],
            "forward_repaired": forward_repaired, "errors": counters["errors"]}


def status():
    snap = dict(_STATUS)
    snap["streams"] = {str(key): dict(value) for key, value in _STATUS["streams"].items()}
    return snap


def reset_status():
    """Test helper: clear counters without touching the running thread."""
    with _LOCK:
        _STATUS.update({
            "recovered": 0,
            "restarted": 0,
            "proxy_restored": 0,
            "forward_repaired": 0,
            "errors": 0,
            "passes": 0,
            "streams": {},
        })
        _PROXY_ATTEMPTS.clear()


def _loop(manager, interval):
    while not _STOP.is_set():
        try:
            run_once(manager)
        except Exception:
            _STATUS["errors"] += 1
            logger.exception("watchdog pass failed")
        _STOP.wait(interval)
    _STATUS["running"] = False


def start(manager=None, interval=None):
    """Start the process-local supervisor once per analysis owner."""
    global _THREAD
    if manager is None:
        return False
    interval = interval or max(10, int(_config("analysisWatchdogIntervalSec", 15)))
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, args=(manager, interval),
                                   name="analysis-watchdog", daemon=True)
        _STATUS["running"] = True
        _STATUS["started_at"] = time.time()
        _THREAD.start()
        return True


def stop(timeout=2.0):
    """Ask the supervisor loop to finish; used on process shutdown."""
    global _THREAD
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    _STATUS["running"] = False
    return True


def ensure_started(manager, interval=None):
    try:
        return start(manager, interval=interval)
    except Exception:
        logger.exception("watchdog start failed")
        return False
