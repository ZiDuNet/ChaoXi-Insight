"""顶栏实时指标：主机网速、解码帧率、推理吞吐。

顶栏每 2 秒轮询一次，所以这里只做轻量聚合：

- 网速：Linux 读 /proc/net/dev，其它平台回退 psutil，按累计字节差分；
- 解码/分析帧率：复用 build_analysis_status_data(lite=True) 的流状态；
- 推理吞吐：推理池 executions 里的 batch_frames / batch_forwards 累计值差分，
  得到「每秒处理多少张图」。没有共享推理池时回退到各路 analysis_fps 之和。

模块级状态只用于差分，进程内共享；多进程下每个进程各算各的，前端只看
当前 Web 进程轮询值，误差可接受（指标只用于观察趋势）。
"""

from __future__ import annotations

import threading
import time

_CACHE_TTL = 1.5
_MIN_WINDOW = 0.25

_lock = threading.Lock()
_cache = {"t": 0.0, "data": None}

_net = {"t": None, "rx": None, "tx": None, "rx_bps": None, "tx_bps": None}
_infer = {
    "t": None,
    "snapshot": None,
    "frames": None,
    "forwards": None,
    "frames_per_sec": None,
    "forwards_per_sec": None,
}

# 容器 / 虚拟网卡会和物理网卡重复计流量，汇总时排除。
_VIRTUAL_PREFIXES = (
    "lo", "docker", "veth", "br-", "virbr", "zt", "tailscale",
    "tun", "tap", "wg", "cni", "flannel", "kube",
)


def _as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def read_network_bytes():
    """返回 (累计接收字节, 累计发送字节)；读不到返回 None。"""
    counters = _read_proc_net_dev()
    if counters is not None:
        return counters
    return _read_psutil()


def _read_proc_net_dev():
    try:
        with open("/proc/net/dev", "r", encoding="ascii", errors="ignore") as fh:
            lines = fh.readlines()[2:]
    except OSError:
        return None
    total_rx = total_tx = 0
    fallback_rx = fallback_tx = 0
    physical = 0
    for line in lines:
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        name = name.strip()
        if not name or name == "lo":
            continue
        parts = rest.split()
        if len(parts) < 9:
            continue
        try:
            rx, tx = int(parts[0]), int(parts[8])
        except ValueError:
            continue
        fallback_rx += rx
        fallback_tx += tx
        if name.startswith(_VIRTUAL_PREFIXES):
            continue
        total_rx += rx
        total_tx += tx
        physical += 1
    if not physical:
        # 全是虚拟网卡的机器（如仅容器网卡）也别显示 --。
        return fallback_rx, fallback_tx
    return total_rx, total_tx


def _read_psutil():
    try:
        import psutil

        counters = psutil.net_io_counters()
    except Exception:
        return None
    if not counters:
        return None
    return int(counters.bytes_recv or 0), int(counters.bytes_sent or 0)


def _rate(current, previous, elapsed):
    """差分转每秒速率；计数器回绕/重启时按 0 处理。"""
    if current is None or previous is None or elapsed <= 0:
        return None
    delta = current - previous
    if delta < 0:
        delta = 0
    return delta / elapsed


def _net_rates(now):
    counters = read_network_bytes()
    if counters is None:
        return {"rx_bps": None, "tx_bps": None, "available": False}
    rx, tx = counters
    if _net["t"] is None:
        _net.update(t=now, rx=rx, tx=tx)
    else:
        elapsed = now - _net["t"]
        if elapsed >= _MIN_WINDOW:
            _net["rx_bps"] = _rate(rx, _net["rx"], elapsed)
            _net["tx_bps"] = _rate(tx, _net["tx"], elapsed)
            _net.update(t=now, rx=rx, tx=tx)
    return {
        "rx_bps": _net["rx_bps"],
        "tx_bps": _net["tx_bps"],
        "available": True,
    }


def _infer_rates(now, executions, snapshot=None):
    """executions 缺失（未启用共享推理池）时返回 available=False。"""
    if not isinstance(executions, dict):
        return {
            "frames_per_sec": None,
            "forwards_per_sec": None,
            "available": False,
        }
    # executions 每次真正过一遍引擎都 +1（批量路径下每张图 +1），
    # 是「每秒处理多少张图」最准确的来源；batch_frames 只在批量路径累计，
    # 现场 batch 退化成 1 时会严重低估，仅作为旧数据兜底。
    if "executions" in executions:
        frames = _as_int(executions.get("executions"))
        frames_key = "executions"
    elif "batch_frames" in executions:
        frames = _as_int(executions.get("batch_frames"))
        frames_key = "batch_frames"
    else:
        return {
            "frames_per_sec": None,
            "forwards_per_sec": None,
            "available": False,
        }
    forwards = _as_int(executions.get("batch_forwards"))
    # 状态聚合有 2 秒缓存，顶栏可能两次拿到同一份快照。用快照时间判断：
    # 同一份快照沿用它自己的累计值做差分，长窗口会把速率算低；
    # 这里直接跳过，保留上一次的速率，避免顶栏在 0 和真实值之间跳。
    same_snapshot = snapshot is not None and snapshot == _infer["snapshot"]
    if _infer["t"] is None:
        _infer.update(t=now, snapshot=snapshot, frames=frames, forwards=forwards)
    elif snapshot is not None:
        if not same_snapshot:
            # 用快照生成时间算窗口，避免状态缓存让累计值跨越更长的时间段。
            try:
                elapsed = float(snapshot) - float(_infer["snapshot"])
            except (TypeError, ValueError):
                elapsed = now - _infer["t"]
            if elapsed <= 0:
                elapsed = now - _infer["t"]
            if elapsed >= _MIN_WINDOW:
                _infer["frames_per_sec"] = _rate(frames, _infer["frames"], elapsed)
                _infer["forwards_per_sec"] = _rate(forwards, _infer["forwards"], elapsed)
                _infer.update(t=now, snapshot=snapshot, frames=frames, forwards=forwards)
    else:
        elapsed = now - _infer["t"]
        if elapsed >= _MIN_WINDOW:
            _infer["frames_per_sec"] = _rate(frames, _infer["frames"], elapsed)
            _infer["forwards_per_sec"] = _rate(forwards, _infer["forwards"], elapsed)
            _infer.update(t=now, frames=frames, forwards=forwards)
    return {
        "frames_per_sec": _infer["frames_per_sec"],
        "forwards_per_sec": _infer["forwards_per_sec"],
        "frames_total": frames,
        "frames_key": frames_key,
        "available": True,
    }


def _round(value, digits=2):
    return round(value, digits) if isinstance(value, (int, float)) else value


def _build(now):
    analysis = {}
    try:
        from app.views.ControlView import build_analysis_status_data

        analysis = build_analysis_status_data(lite=True) or {}
    except Exception:
        analysis = {}

    running = analysis.get("running_streams") or []
    decode_fps = 0.0
    analysis_fps = 0.0
    for item in running:
        decode_fps += _as_float(item.get("decode_fps"))
        analysis_fps += _as_float(item.get("analysis_fps"))

    scheduler = analysis.get("inference_scheduler") or {}
    executions = scheduler.get("executions") or {}
    infer = _infer_rates(now, executions, analysis.get("generated_at"))

    if infer["available"]:
        img_per_sec = infer["frames_per_sec"]
        source = "inference"
    else:
        img_per_sec = analysis_fps
        source = "analysis"

    infer_config = analysis.get("inference_config") or {}
    workers = _as_int(infer_config.get("workers"))
    workers_effective = _as_int(
        infer_config.get("workers_effective") or analysis.get("inference_workers_effective")
    )
    return {
        "ts": int(time.time()),
        "net": _net_rates(now),
        "decode": {
            "fps": _round(decode_fps, 1),
            "streams": len(running),
        },
        "analysis": {"fps": _round(analysis_fps, 1)},
        "inference": {
            "img_per_sec": _round(img_per_sec, 1) if img_per_sec is not None else None,
            "forward_per_sec": _round(infer["forwards_per_sec"]),
            "frames_total": infer.get("frames_total"),
            "frames_key": infer.get("frames_key"),
            "forwards_total": _as_int(executions.get("batch_forwards")) if infer["available"] else None,
            "snapshot": analysis.get("generated_at"),
            "source": source,
            "models": len(analysis.get("engine_instances") or []),
            "workers": workers,
            "workers_effective": workers_effective or workers,
            "workers_alive": _as_int(analysis.get("inference_workers_alive")),
            "backlog": (_as_int(analysis.get("inference_request_backlog"))
                        + _as_int(analysis.get("inference_response_backlog"))),
            "degraded": bool(analysis.get("inference_degraded")),
        },
    }


def collect():
    """返回顶栏指标；1.5 秒内复用上次结果，避免频繁轮询打满状态聚合。"""
    now = time.monotonic()
    with _lock:
        cached = _cache["data"]
        if cached is not None and (now - _cache["t"]) < _CACHE_TTL:
            return cached
        data = _build(now)
        _cache["data"] = data
        _cache["t"] = now
        return data


def reset_state():
    """测试用：清空差分基线与缓存。"""
    with _lock:
        _cache.update(t=0.0, data=None)
        _net.update(t=None, rx=None, tx=None, rx_bps=None, tx_bps=None)
        _infer.update(t=None, snapshot=None, frames=None, forwards=None,
                      frames_per_sec=None, forwards_per_sec=None)
