"""通知中心：把推流/拉流/解码/推理/服务异常汇总成右上角提醒。

只做"当前仍然异常"的实时聚合，不落库；前端按 id 去重并记住已读状态。
"""
import logging
import threading
import time
from datetime import datetime

logger = logging.getLogger("services.notice_center")

_SEEN = {}
_LOCK = threading.Lock()


def _since(key, now):
    with _LOCK:
        if key not in _SEEN:
            _SEEN[key] = now
        return _SEEN[key]


def _prune(active_keys, now):
    with _LOCK:
        for key in list(_SEEN):
            if key not in active_keys and now - _SEEN[key] > 3600:
                _SEEN.pop(key, None)


def _item(key, kind, level, title, detail, link="", action="", stream_id=None,
          now=None):
    now = now or time.time()
    first = _since(key, now)
    return {
        "id": key,
        "kind": kind,
        "level": level,
        "title": title,
        "detail": detail,
        "link": link,
        "action": action,
        "stream_id": stream_id,
        "first_seen": datetime.fromtimestamp(first).strftime("%Y-%m-%d %H:%M:%S"),
        "duration_sec": int(max(0, now - first)),
    }


def _media_notice(notices, now):
    try:
        from app.utils.MediaServerManager import get_media_server_manager
        alive = bool(get_media_server_manager().api_alive())
    except Exception:
        alive = True
    if not alive:
        notices.append(_item(
            "service:media", "service", "critical", "流媒体服务不可用",
            "ZLM 无响应，所有推流/拉流与预览都会中断；请检查媒体服务进程与端口。",
            link="/system/logs", action="查看日志", now=now))


def _inference_notices(notices, status_items, now):
    try:
        from app.analysis.manager import AnalysisManager
        pool = AnalysisManager().inference_status() or {}
    except Exception as exc:
        logger.debug("读取推理状态失败: %s", exc)
        return
    running = sum(1 for item in status_items if item.get("analysis_running"))
    workers = int(pool.get("workers_alive") or 0)
    configured = int(pool.get("workers") or pool.get("workers_effective") or 0)
    if running and configured and workers <= 0:
        notices.append(_item(
            "service:inference", "service", "critical", "推理服务不可用",
            "有 %d 路布控在跑，但推理 worker 全部离线，告警将不会产生。" % running,
            link="/workflow/bindings", action="查看布控", now=now))
    backlog = int(pool.get("request_backlog") or 0)
    limit = max(30, workers * 8)
    if backlog >= limit:
        notices.append(_item(
            "service:inference_backlog", "inference", "warning", "推理排队积压",
            "当前排队 %d 个请求（worker %d），部分布控会延迟出结果。" % (backlog, workers),
            link="/workflow/bindings", action="查看布控", now=now))
    if pool.get("inference_degraded"):
        notices.append(_item(
            "service:inference_degraded", "inference", "warning", "推理结果超时",
            "部分布控最近没有推理结果（last response age: %s）。" %
            (pool.get("last_response_age") or "--"),
            link="/workflow/bindings", action="查看布控", now=now))


_STREAM_NOTICES = {
    "stalled": ("decode", "critical", "解码断流", "超过 %(stalled).0f 秒没有解码出帧，画面已卡死。"),
    "limited": ("inference", "warning", "推理限流", "推理资源不足，该路已自动降频。"),
    "degraded": ("inference", "warning", "推理异常", "%(reason)s"),
    "stopped": ("analysis", "warning", "分析未运行", "已配置布控，但分析进程没有启动。"),
}


def _stream_notice(item, now):
    state = item.get("state")
    name = item.get("name") or ("摄像头 #%s" % item.get("stream_id"))
    online = bool(item.get("online"))
    if state == "offline" or (not online and state in ("stalled", "degraded")):
        passive = int(item.get("pull_stream_type") or 0) in (31, 32)
        if passive:
            return _item(
                "stream:%s:push" % item.get("stream_id"), "push", "critical",
                "推流中断 · %s" % name,
                "设备没有向平台推流（GB28181 被动接入），请检查设备注册与网络。",
                link="/stream/index?stream_id=%s" % item.get("stream_id"),
                action="查看摄像头", stream_id=item.get("stream_id"), now=now)
        return _item(
            "stream:%s:pull" % item.get("stream_id"), "pull", "critical",
            "拉流失败 · %s" % name,
            "摄像头不可达或取流地址失效，转发已中断。",
            link="/stream/index?stream_id=%s" % item.get("stream_id"),
            action="查看摄像头", stream_id=item.get("stream_id"), now=now)
    spec = _STREAM_NOTICES.get(state)
    if not spec:
        return None
    kind, level, title, template = spec
    detail = template % {
        "stalled": float(item.get("stalled_sec") or 0),
        "reason": item.get("reason") or "",
    }
    return _item(
        "stream:%s:%s" % (item.get("stream_id"), kind), kind, level,
        "%s · %s" % (title, name), detail,
        link="/stream/index?stream_id=%s" % item.get("stream_id"),
        action="查看摄像头", stream_id=item.get("stream_id"), now=now)


def collect(limit=60):
    """返回当前活动通知，按严重程度排序（严重 → 警告）。"""
    now = time.time()
    notices = []
    _demo_notice(notices, now)
    status_items = []
    try:
        from app.services.runtime_status import all_status
        status_items = all_status()
    except Exception as exc:
        logger.warning("读取摄像头状态失败: %s", exc)
    _media_notice(notices, now)
    _inference_notices(notices, status_items, now)
    for item in status_items:
        notice = _stream_notice(item, now)
        if notice:
            notices.append(notice)
    _prune({notice["id"] for notice in notices}, now)
    notices.sort(key=lambda row: (0 if row["level"] == "critical" else 1,
                                  row["kind"], row["id"]))
    counts = {
        "total": len(notices),
        "critical": sum(1 for row in notices if row["level"] == "critical"),
        "warning": sum(1 for row in notices if row["level"] == "warning"),
        "push": sum(1 for row in notices if row["kind"] == "push"),
        "pull": sum(1 for row in notices if row["kind"] == "pull"),
        "inference": sum(1 for row in notices if row["kind"] in ("inference", "decode")),
    }
    return {"items": notices[:limit], "counts": counts,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def _demo_notice(notices, now):
    """QA 开关：CHAOXI_NOTICE_DEMO=1 时每 10 秒生成一条新通知，用于自检弹窗。"""
    import os
    if os.environ.get("CHAOXI_NOTICE_DEMO") != "1":
        return
    notices.append(_item(
        "demo:%d" % int(now // 10), "service", "warning", "演示通知 · 弹窗自检",
        "这条通知每 10 秒换一次 ID，用于验证右上角弹窗与自动消失。",
        now=now))
