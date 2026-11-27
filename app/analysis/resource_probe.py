"""Cross-platform host resource probing and inference worker budgeting.

The inference pool runs one process per parallel slot.  How many slots a
machine can really sustain depends on the machine, not on the development
host.  This module probes CPU, memory, cgroup limits and available
accelerators, then turns that into a conservative worker budget.

Every probe is best-effort: a missing driver, a container without sysfs or a
platform we do not know yet must never stop the analysis service.  Callers
fall back to configured values when a probe returns nothing useful.
"""
import glob
import json
import logging
import math
import os
import platform
import shutil
import socket
import subprocess
import time

logger = logging.getLogger("analysis.resource_probe")

_CACHE = {"ts": 0.0, "value": None}
_CACHE_TTL_SEC = 5.0
_PROCESS_GPU_CACHE = {"key": None, "ts": 0.0, "value": {}}


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return None


def _read_int(path):
    text = _read_text(path)
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _cgroup_candidates(name):
    """Yield cgroup v2 and v1 paths, including the container's own subtree."""
    roots = ["/sys/fs/cgroup"]
    relative = None
    for line in (_read_text("/proc/self/cgroup") or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3:
            relative = parts[2].lstrip("/")
            if relative:
                break
    if relative:
        roots.append(os.path.join("/sys/fs/cgroup", relative))
    suffixes = {
        "cpu.max": ("cpu.max",),
        "cpu.quota": ("cpu.max", "cpu/cpu.cfs_quota_us"),
        "cpu.period": ("cpu.max", "cpu/cpu.cfs_period_us"),
        "memory.max": ("memory.max", "memory/memory.limit_in_bytes"),
        "memory.current": ("memory.current", "memory/memory.usage_in_bytes"),
    }
    for root in roots:
        for suffix in suffixes.get(name, ()):
            yield os.path.join(root, suffix)


def _cgroup_cpu_cores():
    for path in _cgroup_candidates("cpu.quota"):
        if not path.endswith("cpu.max"):
            continue
        text = _read_text(path)
        if not text:
            continue
        fields = text.split()
        if len(fields) >= 2 and fields[0] != "max":
            try:
                quota, period = float(fields[0]), float(fields[1])
                if quota > 0 and period > 0:
                    return quota / period
            except ValueError:
                pass
    quota = _read_int("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    period = _read_int("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if quota and period and quota > 0 and period > 0:
        return float(quota) / float(period)
    return None


def _cgroup_memory_mb():
    for path in _cgroup_candidates("memory.max"):
        text = _read_text(path)
        if text is None:
            continue
        if text == "max":
            continue
        try:
            limit = int(text)
        except ValueError:
            continue
        if limit <= 0 or limit >= (1 << 60):
            continue
        current = None
        for usage_path in _cgroup_candidates("memory.current"):
            used = _read_int(usage_path)
            if used is not None:
                current = used
                break
        return {
            "limit_mb": round(limit / (1024.0 * 1024.0), 1),
            "available_mb": (round(max(0, limit - current) / (1024.0 * 1024.0), 1)
                             if current is not None else None),
        }
    return {"limit_mb": None, "available_mb": None}


def _proc_meminfo_mb():
    total = available = None
    for line in (_read_text("/proc/meminfo") or "").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        if fields[0] == "MemTotal:":
            total = float(fields[1]) / 1024.0
        elif fields[0] == "MemAvailable:":
            available = float(fields[1]) / 1024.0
    return total, available


def _cpu_snapshot():
    logical = os.cpu_count() or 1
    quota = _cgroup_cpu_cores()
    effective = min(float(logical), quota) if quota else float(logical)
    load = None
    try:
        load = float(os.getloadavg()[0])
    except (OSError, AttributeError, ValueError):
        pass
    return {
        "logical": logical,
        "quota_cores": round(quota, 2) if quota else None,
        "effective_cores": round(effective, 2),
        "load_1m": round(load, 2) if load is not None else None,
    }


def _memory_snapshot():
    total, available = _proc_meminfo_mb()
    cgroup = _cgroup_memory_mb()
    if cgroup["limit_mb"] is not None:
        total = min(total, cgroup["limit_mb"]) if total else cgroup["limit_mb"]
    if cgroup["available_mb"] is not None:
        available = min(available, cgroup["available_mb"]) if available else cgroup["available_mb"]
    return {
        "total_mb": round(total, 1) if total else None,
        "available_mb": round(available, 1) if available else None,
        "cgroup_limit_mb": cgroup["limit_mb"],
        "cgroup_available_mb": cgroup["available_mb"],
    }


def _run(command, timeout=2.0):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _nvidia_gpus():
    if not shutil.which("nvidia-smi"):
        return []
    result = _run(["nvidia-smi",
                   "--query-gpu=index,name,memory.total,memory.free,utilization.gpu",
                   "--format=csv,noheader,nounits"])
    if result is None or result.returncode != 0:
        return []
    gpus = []
    for line in result.stdout.splitlines():
        fields = [field.strip() for field in line.split(",")]
        if len(fields) < 5:
            continue
        try:
            index = int(fields[0])
            total = float(fields[2])
            free = float(fields[3])
            utilization = float(fields[4])
        except ValueError:
            continue
        name = fields[1]
        unified = any(token in name.lower() for token in
                      ("gb10", "jetson", "orin", "xavier", "thor", "grace"))
        gpus.append({
            "index": index,
            "kind": "nvidia",
            "name": name,
            "memory_total_mb": round(total, 1),
            "memory_free_mb": round(free, 1),
            "utilization_percent": round(utilization, 1),
            "unified_memory": unified,
        })
    return gpus


def _read_sysfs_number(path, divisor=1.0):
    value = _read_int(path)
    return round(value / divisor, 1) if value is not None else None


def _amd_gpus():
    gpus = []
    cards = sorted(glob.glob("/sys/class/drm/card[0-9]*"))
    for card in cards:
        device = os.path.join(card, "device")
        total = _read_sysfs_number(os.path.join(device, "mem_info_vram_total"), 1024.0 * 1024.0)
        if total is None:
            continue
        used = _read_sysfs_number(os.path.join(device, "mem_info_vram_used"), 1024.0 * 1024.0)
        # APUs carve out a tiny VRAM window and grow through GTT instead; the
        # VRAM window is permanently almost full and would look exhausted.
        gtt_total = _read_sysfs_number(os.path.join(device, "mem_info_gtt_total"),
                                       1024.0 * 1024.0)
        gtt_used = _read_sysfs_number(os.path.join(device, "mem_info_gtt_used"),
                                      1024.0 * 1024.0)
        unified = bool(gtt_total and total and gtt_total > total)
        if unified:
            total = gtt_total
            used = gtt_used or 0.0
        busy = _read_int(os.path.join(device, "gpu_busy_percent"))
        product = _read_text(os.path.join(device, "product_name"))
        name = product or "AMD GPU"
        gpus.append({
            "index": len(gpus),
            "kind": "amd",
            "name": name,
            "memory_total_mb": total,
            "memory_free_mb": round(max(0.0, total - (used or 0.0)), 1),
            "utilization_percent": float(busy) if busy is not None else None,
            "unified_memory": unified,
        })
    return gpus


def _npu_devices():
    npus = []
    if os.path.exists("/dev/rknpu"):
        load = _read_text("/sys/kernel/debug/rknpu/load")
        npus.append({
            "index": 0,
            "kind": "npu",
            "name": "Rockchip NPU",
            "memory_total_mb": None,
            "memory_free_mb": None,
            "utilization_percent": None,
            "unified_memory": True,
            "load": load,
        })
    if glob.glob("/dev/davinci[0-9]*"):
        npus.append({
            "index": len(npus),
            "kind": "npu",
            "name": "Ascend NPU",
            "memory_total_mb": None,
            "memory_free_mb": None,
            "utilization_percent": None,
            "unified_memory": False,
        })
    return npus


def probe_resources(force=False, ttl=None):
    """Return a cached snapshot of the host's usable compute resources."""
    now = time.monotonic()
    max_age = _CACHE_TTL_SEC if ttl is None else max(0.0, float(ttl))
    if not force and _CACHE["value"] is not None and now - _CACHE["ts"] < max_age:
        return _CACHE["value"]
    accelerators = []
    try:
        accelerators.extend(_nvidia_gpus())
    except Exception as exc:
        logger.debug("NVIDIA 探测失败: %s", exc)
    try:
        accelerators.extend(_amd_gpus())
    except Exception as exc:
        logger.debug("AMD 探测失败: %s", exc)
    try:
        accelerators.extend(_npu_devices())
    except Exception as exc:
        logger.debug("NPU 探测失败: %s", exc)
    snapshot = {
        "probed_at": time.time(),
        "platform": platform.system().lower(),
        "hostname": socket.gethostname(),
        "cpu": _cpu_snapshot(),
        "memory": _memory_snapshot(),
        "accelerators": accelerators,
        "unified_memory": any(item.get("unified_memory") for item in accelerators),
    }
    _CACHE["ts"] = now
    _CACHE["value"] = snapshot
    return snapshot


def process_gpu_memory_mb(pids, max_age=3.0):
    """Per-process GPU memory for the given PIDs, or ``{}`` when unsupported."""
    pids = tuple(sorted({int(pid) for pid in pids if pid}))
    if not pids or not shutil.which("nvidia-smi"):
        return {}
    now = time.monotonic()
    if (_PROCESS_GPU_CACHE["key"] == pids
            and now - _PROCESS_GPU_CACHE["ts"] < max_age):
        return _PROCESS_GPU_CACHE["value"]
    result = _run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                   "--format=csv,noheader,nounits"])
    values = {}
    if result is not None and result.returncode == 0:
        wanted = set(pids)
        for line in result.stdout.splitlines():
            fields = [field.strip() for field in line.split(",")]
            if len(fields) < 2:
                continue
            try:
                pid = int(fields[0])
                used = float(fields[1])
            except ValueError:
                continue
            if pid in wanted:
                values[pid] = round(used, 1)
    _PROCESS_GPU_CACHE.update({"key": pids, "ts": now, "value": values})
    return values


def _clamp_percent(value, default):
    try:
        return max(1.0, min(99.0, float(value)))
    except (TypeError, ValueError):
        return float(default)


def _slot_count(usable, per_slot, minimum=1):
    if per_slot <= 0:
        return None
    return max(int(minimum), int(math.floor(max(0.0, usable) / per_slot)))


def compute_budget(resources, configured_max=2, min_workers=1, per_worker_vram_mb=1024,
                   per_worker_rss_mb=0, intra_op_threads=2, vram_percent=80,
                   cpu_percent=70, memory_percent=80, measured_vram_mb=None,
                   measured_rss_mb=None, min_free_vram_mb=512, model_pool_mb=0,
                   live_workers=0, free_vram_mb=None):
    """Turn a probe snapshot into a conservative number of parallel workers.

    The configured worker count is always a hard ceiling.  A result of at
    least one worker is returned whenever the user configured at least one,
    so a broken probe can never make analysis permanently unavailable.
    """
    configured = max(1, int(configured_max or 1))
    vram_pct = _clamp_percent(vram_percent, 80)
    cpu_pct = _clamp_percent(cpu_percent, 70)
    mem_pct = _clamp_percent(memory_percent, 80)
    threads = max(1, int(intra_op_threads or 1))

    vram_cost = max(256, int(per_worker_vram_mb or 1024))
    if measured_vram_mb and measured_vram_mb >= 128:
        # A worker that has not loaded all of its artifacts reports a small
        # increment.  Never let calibration shrink the configured reserve by
        # more than half: the reserve is a planning value, not a measurement.
        calibrated = max(512, int(math.ceil(float(measured_vram_mb) * 1.25)))
        floor = max(256, int(per_worker_vram_mb or 1024) // 2)
        # Calibration may raise the planning cost (safer) but must not halve
        # the operator's reserve from a half-loaded sample.
        vram_cost = max(floor, calibrated, int(per_worker_vram_mb or 0))
    rss_cost = max(128, int(per_worker_rss_mb or 0))
    if measured_rss_mb and measured_rss_mb >= 128:
        rss_cost = max(256, int(math.ceil(float(measured_rss_mb) * 1.1)))
    if not per_worker_rss_mb and not measured_rss_mb:
        rss_cost = 768

    limits = {}
    reasons = {}

    gpu_slots = None
    free_slots = None
    usable_vram = None
    for accelerator in (resources.get("accelerators") or []):
        total = accelerator.get("memory_total_mb")
        if not total:
            continue
        usable = float(total) * vram_pct / 100.0
        if accelerator.get("kind") == "nvidia":
            usable -= max(0, int(min_free_vram_mb or 0))
        # A measured worker footprint already includes the weights that
        # process holds; subtracting the model pool again would double-count.
        if not measured_vram_mb:
            usable -= max(0.0, float(model_pool_mb or 0))
        # An APU shares system RAM, so its "VRAM" budget is not a separate
        # pool; the memory constraint below already accounts for it.
        if accelerator.get("unified_memory"):
            continue
        slots = _slot_count(usable, vram_cost)
        if slots is None:
            continue
        if gpu_slots is None or slots < gpu_slots:
            gpu_slots = slots
            usable_vram = round(usable, 1)
        # Free VRAM is the real admission constraint: decoding contexts,
        # desktop compositing and other tenants already took their share.
        # "How many more fit right now" is what matters, not what the card
        # could hold in an otherwise idle machine.
        free = accelerator.get("memory_free_mb")
        if free is None and free_vram_mb is not None and accelerator.get("kind") == "nvidia":
            free = free_vram_mb
        if free is not None:
            spare = float(free) - max(0, int(min_free_vram_mb or 0))
            more = int(math.floor(max(0.0, spare) / vram_cost))
            candidate = max(0, int(live_workers or 0)) + more
            if free_slots is None or candidate < free_slots:
                free_slots = candidate
    if gpu_slots is not None:
        limits["vram"] = gpu_slots
        reasons["vram"] = "显存"
    if free_slots is not None:
        limits["vram_free"] = free_slots
        reasons["vram_free"] = "显存（空闲）"

    cpu = resources.get("cpu") or {}
    cores = float(cpu.get("effective_cores") or cpu.get("logical") or 0)
    if cores > 0:
        cpu_budget = max(0.5, cores * cpu_pct / 100.0)
        reserve = 1.0 if cores >= 4 else 0.0
        cpu_slots = max(1, int(math.floor(max(0.5, cpu_budget - reserve) / threads)))
        limits["cpu"] = cpu_slots
        reasons["cpu"] = "CPU"

    memory = resources.get("memory") or {}
    total_mb = memory.get("total_mb")
    memory_slots = None
    usable_memory = None
    if total_mb:
        usable_memory = float(total_mb) * mem_pct / 100.0
        memory_slots = _slot_count(max(0.0, usable_memory - 1024.0), rss_cost)
        if memory_slots is not None:
            limits["memory"] = memory_slots
            reasons["memory"] = "内存"

    effective = configured
    limiting = "configured"
    for key in ("vram", "vram_free", "cpu", "memory"):
        if key in limits and limits[key] < effective:
            effective = limits[key]
            limiting = key
    if not limits:
        # Nothing could be probed (unknown platform, locked-down container).
        # Stay at the minimum until a real measurement arrives instead of
        # launching the full configured pool on faith.
        effective = 1
        limiting = "unknown"

    return {
        "configured_workers": configured,
        "effective_workers": max(1, min(configured, int(effective))),
        "min_workers": max(1, min(configured, int(min_workers or 1))),
        "limits": limits,
        "limiting": limiting,
        "limiting_label": reasons.get(limiting),
        "per_worker_vram_mb": vram_cost,
        "per_worker_rss_mb": rss_cost,
        "live_workers": max(0, int(live_workers or 0)),
        "free_vram_mb": round(float(free_vram_mb), 1) if free_vram_mb is not None else None,
        "usable_vram_mb": usable_vram,
        "model_pool_mb": round(max(0.0, float(model_pool_mb or 0)), 1),
        "usable_memory_mb": round(usable_memory, 1) if usable_memory else None,
        "cpu_cores": round(cores, 2) if cores else None,
        "cpu_threads_per_worker": threads,
        "percent": {"vram": vram_pct, "cpu": cpu_pct, "memory": mem_pct},
    }


def worker_snapshot(pids):
    """Combined measurement used to calibrate the next budget."""
    values = process_gpu_memory_mb(pids)
    return {
        "processes": len(values),
        "vram_mb_max": max(values.values()) if values else None,
        "vram_mb_total": round(sum(values.values()), 1) if values else None,
    }
