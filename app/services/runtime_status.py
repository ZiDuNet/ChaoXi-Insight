"""统一的摄像头运行状态：接入 / 解码 / 推理 / 产出 四段链路。"""
import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger("services.runtime_status")

_CACHE = {"t": 0, "data": None}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 2.0
_SAMPLER = None

STATE_LABELS = {
    "ok": "正常",
    "degraded": "推理降级",
    "stalled": "断流/卡死",
    "offline": "离线",
    "idle": "空闲",
    "unconfigured": "未布控",
    "limited": "限流",
    "stopped": "未运行",
}


def _classify(info, online, zone_count):
    """用实测数据判定总状态，配置了 fps 不等于在推理。"""
    stalled = float((info or {}).get("stalled_sec") or 0)
    fps = float((info or {}).get("analysis_fps") or 0)
    inf_state = (info or {}).get("inference_state") or ""
    shed_pause = float((info or {}).get("shed_pause_sec") or 0)
    if not online:
        return "offline", "摄像头离线或未转发"
    if not info:
        if zone_count:
            return "stopped", "分析进程未上报该摄像头"
        return "unconfigured", "已接入，但还没有布控规则"
    if zone_count <= 0:
        return "unconfigured", "已接入，但还没有布控规则"
    if stalled >= 15:
        return "stalled", "超过 %.0f 秒没有解码出帧" % stalled
    if shed_pause > 0 or inf_state == "throttled":
        return "limited", "推理资源不足，正在降频"
    if inf_state in ("idle",):
        return "idle", "画面静止，按需分析"
    if info.get("inference_degraded") or inf_state in ("degraded", "heartbeat_stale"):
        return "degraded", "部分布控最近没有推理结果"
    if fps <= 0.01 and stalled >= 5:
        return "degraded", "有解码但推理帧率为 0"
    return "ok", "接入、解码、推理均正常"


def _zone_summary(info):
    zones = (info or {}).get("inference_zones") or {}
    ok = bad = 0
    issues = []
    for zone_id, record in zones.items():
        status = (record or {}).get("status")
        if status in ("ok", "idle", "disabled"):
            ok += 1
        elif status in ("unobserved", "stale", "error"):
            bad += 1
            issues.append({"zone_id": zone_id, "status": status,
                           "fps": record.get("target_fps")})
    return {"ok": ok, "bad": bad, "issues": issues[:10]}


def _build():
    from app.models import StreamModel, ZoneModel
    from app.views.ControlView import build_analysis_status_data

    streams = list(StreamModel.objects.values(
        "id", "code", "app", "name", "nickname", "camera_name", "forward_state",
        "pull_stream_type"))
    zone_counts = {}
    for row in ZoneModel.objects.filter(state=1).values("stream_id"):
        zone_counts[row["stream_id"]] = zone_counts.get(row["stream_id"], 0) + 1
    # 流程布控同样会驱动分析；只统计旧版 ZoneModel 会把纯流程摄像头误判成“未布控”。
    try:
        from app.workflows.models import WorkflowBinding

        for row in WorkflowBinding.objects.filter(enabled=True, version__workflow__archived=False).values("stream_id"):
            zone_counts[row["stream_id"]] = zone_counts.get(row["stream_id"], 0) + 1
    except Exception:
        logger.warning("读取流程布控数量失败", exc_info=True)

    online_keys = None
    try:
        from app.utils.GlobalUtils import g_zlm
        medias = g_zlm.getMediaList()
        online_keys = {"%s_%s" % (m.get("app", ""), m.get("name", "")) for m in medias}
    except Exception as exc:
        logger.warning("读取 ZLM 在线流失败: %s", exc)

    analysis = build_analysis_status_data(lite=True)
    running = {int(item["stream_id"]): item for item in (analysis.get("running_streams") or [])
               if item.get("stream_id") is not None}

    try:
        from app.services.counting_service import today_totals
        counts = today_totals([row["id"] for row in streams])
    except Exception:
        counts = {}

    result = []
    for row in streams:
        sid = int(row["id"])
        key = "%s_%s" % (row["app"], row["name"])
        online = (key in online_keys) if online_keys is not None else bool(row["forward_state"])
        info = running.get(sid)
        zone_count = zone_counts.get(sid, 0)
        state, reason = _classify(info, online, zone_count)
        zones = _zone_summary(info)
        decoder = (info or {}).get("decoder") or {}
        last_frame_at = (info or {}).get("last_frame_at")
        last_frame_age = round(time.time() - last_frame_at, 1) if last_frame_at else None
        # 「未运行」单独看会让人以为是摄像头掉线；按原因说清楚是没布控还是分析没起来。
        label = STATE_LABELS.get(state, state)
        if state == "stopped" and zone_count <= 0:
            label = "未布控"
        elif state == "stopped":
            label = "分析未启动"
        item = {
            "stream_id": sid,
            "code": row["code"],
            "name": row["nickname"] or row["camera_name"] or row["name"] or ("#%s" % sid),
            "state": state,
            "state_label": label,
            "reason": reason,
            "online": bool(online),
            "pull_stream_type": int(row.get("pull_stream_type") or 0),
            "analysis_running": bool(info and info.get("running")),
            "zone_count": zone_count,
            "zones": zones,
            "last_frame_age": last_frame_age,
            "stalled_sec": round(float((info or {}).get("stalled_sec") or 0), 1),
            "decode_fps": round(float((info or {}).get("decode_fps") or 0), 1),
            "analysis_fps": round(float((info or {}).get("analysis_fps") or 0), 1),
            "inference_state": (info or {}).get("inference_state") or "",
            "decoder": decoder.get("decoder_active") or decoder.get("decoder_resolved") or "",
            "decoder_fallback": decoder.get("decoder_fallback") or "",
            "source_size": (info or {}).get("source_size") or [],
            "inference_models": (info or {}).get("inference_models") or {},
            "inference_zones": (info or {}).get("inference_zones") or {},
            "alarm_handoff": (info or {}).get("alarm_handoff") or {},
            "heartbeat_age_sec": (info or {}).get("heartbeat_age_sec"),
            "config_applied": (info or {}).get("config_applied"),
            "counts": counts.get(sid) or {"in": 0, "out": 0},
        }
        result.append(item)
    result.sort(key=lambda item: (item["state"] == "ok", item["stream_id"]))
    return result


def all_status(force=False):
    now = time.time()
    with _CACHE_LOCK:
        if not force and _CACHE["data"] is not None and now - _CACHE["t"] < _CACHE_TTL:
            return _CACHE["data"]
    try:
        data = _build()
    except Exception:
        logger.exception("构建运行状态失败")
        data = _CACHE["data"] or []
    with _CACHE_LOCK:
        _CACHE["t"] = now
        _CACHE["data"] = data
    return data


def get_status(stream_id):
    for item in all_status(force=True):
        if int(item["stream_id"]) == int(stream_id):
            return item
    return None


def summary():
    items = all_status()
    data = {
        "total": len(items),
        "online": sum(1 for item in items if item["online"]),
        "offline": sum(1 for item in items if not item["online"]),
        "analysing": sum(1 for item in items if item["analysis_running"]),
        "configured": sum(1 for item in items if item.get("zone_count")),
        "degraded": sum(1 for item in items if item["state"] in ("degraded", "limited", "stalled")),
        "unconfigured": sum(1 for item in items if item["state"] == "unconfigured"),
        "states": {},
    }
    for item in items:
        data["states"][item["state"]] = data["states"].get(item["state"], 0) + 1
    return data


def _sample_loop():
    from django.db import close_old_connections
    from app.models import StreamRuntimeSampleModel
    while True:
        try:
            close_old_connections()
            items = all_status(force=True)
            now = datetime.now()
            rows = [StreamRuntimeSampleModel(
                stream_id=item["stream_id"], sampled_at=now,
                online=1 if item["online"] else 0,
                analysis_running=1 if item["analysis_running"] else 0,
                inference_state=item["inference_state"][:24],
                analysis_fps=item["analysis_fps"], decode_fps=item["decode_fps"],
                stalled_sec=item["stalled_sec"],
            ) for item in items]
            if rows:
                StreamRuntimeSampleModel.objects.bulk_create(rows, batch_size=200)
            StreamRuntimeSampleModel.objects.filter(
                sampled_at__lt=now - timedelta(days=7)).delete()
        except Exception:
            logger.exception("运行状态采样失败")
        time.sleep(300)


def start_sampler():
    global _SAMPLER
    if _SAMPLER is not None and _SAMPLER.is_alive():
        return _SAMPLER
    _SAMPLER = threading.Thread(target=_sample_loop, name="runtime-sampler", daemon=True)
    _SAMPLER.start()
    logger.info("运行状态采样线程已启动")
    return _SAMPLER


def stability(stream_id, hours=24):
    from app.models import StreamRuntimeSampleModel
    since = datetime.now() - timedelta(hours=hours)
    rows = list(StreamRuntimeSampleModel.objects.filter(
        stream_id=int(stream_id), sampled_at__gte=since).order_by("sampled_at").values(
        "sampled_at", "online", "analysis_fps", "stalled_sec"))
    if not rows:
        return {"samples": 0, "dropouts": 0, "longest_stall_sec": 0, "avg_fps": 0}
    dropouts = 0
    longest = 0.0
    fps_values = []
    previous_online = None
    for row in rows:
        if previous_online is True and not row["online"]:
            dropouts += 1
        previous_online = bool(row["online"])
        longest = max(longest, float(row["stalled_sec"] or 0))
        fps_values.append(float(row["analysis_fps"] or 0))
    return {
        "samples": len(rows),
        "dropouts": dropouts,
        "longest_stall_sec": round(longest, 1),
        "avg_fps": round(sum(fps_values) / len(fps_values), 2),
    }
