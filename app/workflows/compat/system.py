"""Device / system endpoints for the vendored console.

Most of these endpoints feed the lightweight top bar and the system settings
page.  ``QueryDeviceStatus`` is deliberately cache-backed (5 s) and performs no
database work: the console polls it while a device is rebooting.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import threading
import time
from datetime import datetime

try:
    import psutil
except Exception:  # pragma: no cover - psutil is an existing dependency
    psutil = None

from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError

PREFIXES = ("System/", "system/", "Audio/", "audio/", "Network/", "Wifi/", "File/", "Auth/")

_STATUS_TTL = 5.0
_STATUS_LOCK = threading.Lock()
# The test suite clears this between cases; keeping it module-level makes the
# cache shared by every worker thread in the console process.
_STATUS_CACHE = {"expires": 0.0, "data": None}

_ACCEL_TTL = 10.0
_ACCEL_LOCK = threading.Lock()
_ACCEL_CACHE = {"expires": 0.0, "data": None}

_VEHICLE_DICTS = {
    "vehiclecolor": [
        ("黑色", "1"), ("白色", "2"), ("灰色", "3"), ("红色", "4"),
        ("蓝色", "5"), ("黄色", "6"), ("橙色", "7"), ("棕色", "8"),
        ("绿色", "9"), ("紫色", "10"), ("青色", "11"), ("粉色", "12"),
        ("混色", "90"), ("多辆车", "91"), ("无法判断", "92"), ("其他", "99"),
    ],
    "vehicleplatecolor": [("蓝色", "5"), ("绿色", "9"), ("黄色", "6"),
                          ("白色", "2"), ("黑色", "1")],
    "vehicleclass": [
        ("轿车", "K33"), ("越野车", "K32"), ("客车", "K20"), ("面包车", "K40"),
        ("货车", "H"), ("专项作业车", "Z"), ("运煤车类型1", "Z501"),
        ("运煤车类型2", "Z502"), ("运煤车类型3", "Z503"), ("电动三轮车", "N"),
        ("摩托车", "M"), ("其他", "X"),
    ],
    "vehicleorientation": [("朝前", "1"), ("朝后", "2"), ("侧面", "3"), ("无法判断", "9")],
}

_WRITE_PREFIXES = (
    "set", "modify", "add", "update", "delete", "switch", "reset", "connect",
    "disconnect", "forget", "confirm", "scan", "test", "import", "export",
    "upgrade", "install", "start", "stop", "clear", "reboot", "restore",
    "ntp", "debug",
)


def _session_user(request):
    session = getattr(request, "session", None) or {}
    try:
        return session.get(g_session_key_user) or None
    except AttributeError:
        return None


def _require_login(request):
    if not _session_user(request):
        raise CompatError("登录已过期")


def _staff(request):
    user = _session_user(request)
    if not isinstance(user, dict):
        return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
    return bool(user.get("is_staff") or user.get("is_superuser"))


def _is_write(action):
    return str(action or "").lower().startswith(_WRITE_PREFIXES)


def _require_write(request, action):
    if _is_write(action) and not _staff(request):
        raise CompatError("需要管理员权限")


def _params(request, payload):
    data = dict(payload or {})
    try:
        for key in request.GET:
            data.setdefault(key, request.GET.get(key))
    except AttributeError:
        pass
    return data


def _software_version():
    try:
        from django.conf import settings

        return str(getattr(settings, "PROJECT_VERSION", "") or "")
    except Exception:
        return ""


def _read_boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return ""


def _read_uptime():
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as handle:
            return max(0, int(float(handle.read().split()[0])))
    except (OSError, ValueError, IndexError):
        return max(0, int(time.monotonic()))


def _status_snapshot():
    return {"bootId": _read_boot_id(), "softwareVersion": _software_version()}


def _device_status():
    """Return the cached device status used by the top-bar/upgrade probes."""
    now = time.monotonic()
    with _STATUS_LOCK:
        cached = _STATUS_CACHE["data"]
        if cached is not None and now < _STATUS_CACHE["expires"]:
            return dict(cached)
    data = _status_snapshot()
    with _STATUS_LOCK:
        _STATUS_CACHE["data"] = data
        _STATUS_CACHE["expires"] = time.monotonic() + _STATUS_TTL
    return dict(data)


def _machine_id():
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                return value
        except (OSError, ValueError):
            continue
    return "%012x" % (os.getpid() & 0xFFFFFFFFFFFF)


def _device_type():
    try:
        with open("/proc/device-tree/model", "r", encoding="utf-8") as handle:
            value = handle.read().replace("\x00", "").strip()
        if value:
            return value
    except (OSError, ValueError):
        pass
    processor = platform.processor() or platform.machine() or "unknown"
    return processor[:120]


def _accelerator_backend():
    explicit = str(os.environ.get("COSMO_ACCELERATOR_BACKEND", "")).strip()
    if explicit:
        return explicit
    if os.path.isdir("/dev/dri") or os.path.exists("/dev/nvidia0"):
        return "gpu"
    if os.path.isdir("/dev/rknpu") or os.path.exists("/dev/npu"):
        return "npu"
    return "cpu"


def _device_info():
    return {
        "devInfoList": [
            {"key": "deviceType", "name": "设备型号", "value": _device_type()},
            {"key": "acceleratorBackend", "name": "推理后端", "value": _accelerator_backend()},
            {"key": "hardwareVersion", "name": "固件版本",
             "value": "%s %s" % (platform.system(), platform.release())},
            {"key": "softwareVersion", "name": "软件版本", "value": _software_version()},
            {"key": "deviceSn", "name": "设备SN", "value": _machine_id()},
            {"key": "devRunTimeSec", "name": "运行时间", "value": str(_read_uptime())},
        ]
    }


def _format_bytes(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(number) < 1024.0 or unit == "TB":
            if unit == "B":
                return "%d %s" % (int(number), unit)
            return "%.1f %s" % (number, unit)
        number /= 1024.0
    return "0 B"


def _accelerator_info():
    """Collect a compact accelerator snapshot, cached to avoid probe storms."""
    now = time.monotonic()
    with _ACCEL_LOCK:
        cached = _ACCEL_CACHE["data"]
        if cached is not None and now < _ACCEL_CACHE["expires"]:
            return dict(cached)

    data = {
        "gpuusage": 0.0,
        "gpuusageAvailable": False,
        "utilizationMetric": "",
        "coreUtilizations": [],
        "memoryDomain": "",
        "gpumemusage": 0.0,
        "gpumemtotal": 0,
        "gpumemavailable": 0,
        "gpuCapacity": "",
        "gpudevusage": [],
        "videoEncoderAvailable": False,
        "videoDecoderAvailable": False,
    }
    try:
        from app.utils.GpuInfo import get_gpu_info

        gpus = get_gpu_info() or []
    except Exception:
        gpus = []
    if gpus:
        devices = []
        utilization = []
        mem_total = 0
        mem_used = 0
        for gpu in gpus:
            util = gpu.get("util_percent")
            if util is not None:
                utilization.append(float(util))
            total = int(gpu.get("mem_total_mb") or 0) * 1024 * 1024
            used = int(gpu.get("mem_used_mb") or 0) * 1024 * 1024
            mem_total += total
            mem_used += used
            devices.append({
                "gpuusage": float(util or 0.0),
                "gpumemusage": float(gpu.get("mem_used_rate") or 0.0) * 100,
                "gpumem": used,
                "gpumemtotal": total,
                "gpumemavailable": max(0, total - used),
            })
        data.update({
            "gpuusage": round(max(utilization), 1) if utilization else 0.0,
            "gpuusageAvailable": bool(utilization),
            "utilizationMetric": "percent",
            "coreUtilizations": [round(value, 1) for value in utilization],
            "memoryDomain": "gpu",
            "gpumemusage": round(mem_used / mem_total * 100, 1) if mem_total else 0.0,
            "gpumemtotal": mem_total,
            "gpumemavailable": max(0, mem_total - mem_used),
            "gpuCapacity": ", ".join(str(gpu.get("name") or "GPU") for gpu in gpus)[:200],
            "gpudevusage": devices,
        })

    with _ACCEL_LOCK:
        _ACCEL_CACHE["data"] = data
        _ACCEL_CACHE["expires"] = time.monotonic() + _ACCEL_TTL
    return dict(data)


def _hardware_resources():
    accelerator = _accelerator_info()
    items = []

    cpu_percent = 0
    cpu_name = platform.processor() or platform.machine() or "CPU"
    if psutil is not None:
        try:
            cpu_percent = int(round(psutil.cpu_percent(interval=None)))
        except Exception:
            cpu_percent = 0
    items.append({
        "key": "cpuUtilization",
        "name": "CPU",
        "usedPercent": max(0, min(100, cpu_percent)),
        "usedSize": "%d 核" % (psutil.cpu_count(logical=True) if psutil else 1),
        "unusedSize": cpu_name[:80],
        "available": 1,
        "memoryDomain": "cpu",
    })

    base = os.getcwd()
    try:
        from django.conf import settings

        base = str(getattr(settings, "BASE_DIR", base) or base)
    except Exception:
        pass

    if psutil is not None:
        try:
            memory = psutil.virtual_memory()
            items.append({
                "key": "generalMemoryUtilization",
                "name": "内存",
                "usedPercent": int(round(memory.percent)),
                "usedSize": _format_bytes(memory.used),
                "unusedSize": _format_bytes(memory.available),
                "available": 1,
                "memoryDomain": "system",
            })
        except Exception:
            pass
        try:
            disk = psutil.disk_usage(base)
            items.append({
                "key": "eMMCUtilization",
                "name": "磁盘",
                "usedPercent": int(round(disk.percent)),
                "usedSize": _format_bytes(disk.used),
                "unusedSize": _format_bytes(disk.free),
                "available": 1,
                "memoryDomain": "disk",
            })
        except Exception:
            pass

    gpu_available = bool(accelerator.get("gpuusageAvailable"))
    items.append({
        "key": "npuUtilization",
        "name": "加速卡",
        "usedPercent": int(round(accelerator.get("gpuusage") or 0)),
        "usedSize": _format_bytes(accelerator.get("gpumemtotal", 0) - accelerator.get("gpumemavailable", 0)),
        "unusedSize": _format_bytes(accelerator.get("gpumemavailable", 0)),
        "available": 1 if gpu_available else 0,
        "memoryDomain": accelerator.get("memoryDomain") or "accelerator",
    })
    items.append({
        "key": "packetDiscardUtilization",
        "name": "丢包",
        "usedPercent": 0,
        "usedSize": "0",
        "unusedSize": "0",
        "available": 1,
        "memoryDomain": "network",
    })

    values = [item["usedPercent"] for item in items if item.get("available") and item["key"] != "packetDiscardUtilization"]
    score = sum(values) / len(values) if values else 0.0
    return {
        "customScore": "%.4f" % score,
        "itemList": items,
        "accelerator": accelerator,
    }


def _zone_payload():
    now = datetime.now().astimezone()
    raw_offset = now.strftime("%z") or "+0000"
    offset = "%s:%s" % (raw_offset[:3], raw_offset[3:])
    local_name = platform.node() or now.tzname() or "Local"
    zones = [
        {"name": "(UTC%s) 本地时间" % offset, "value": offset, "id": 75 if offset == "+08:00" else 1},
        {"name": "(UTC+08:00) 中国标准时间", "value": "+08:00", "id": 75},
        {"name": "(UTC+00:00) 协调世界时", "value": "+00:00", "id": 1},
        {"name": "(UTC+09:00) 日本标准时间", "value": "+09:00", "id": 80},
        {"name": "(UTC-05:00) 美国东部时间", "value": "-05:00", "id": 20},
    ]
    dedup = []
    seen = set()
    for zone in zones:
        key = (zone["name"], zone["value"])
        if key not in seen:
            seen.add(key)
            dedup.append(zone)
    current_id = 75 if offset == "+08:00" else 1
    ntp_server = str(os.environ.get("CHAOXI_NTP_SERVER", "") or "")
    return {
        "timeStatus": {
            "timestamp": int(now.timestamp() * 1000),
            "timeString": now.strftime("%Y-%m-%d %H:%M:%S"),
            "timeZoneValue": offset,
            "timeZoneId": current_id,
            "ntp": {
                "enable": 1 if ntp_server else 0,
                "server": ntp_server,
                "interval": 60,
                "port": 123,
            },
        },
        "zoneInfoList": dedup,
    }


def _system_logo():
    try:
        from django.conf import settings

        name = str(getattr(settings, "PROJECT_UA", "") or "ChaoXi Insight")
    except Exception:
        name = "ChaoXi Insight"
    return {
        "systemName": name,
        "logoUrl": "/static/images/logo.png",
        "bigScreenName": name,
    }


def _picture_quality():
    return {
        "fullPictureQuality": 75,
        "areaOverlay": 1,
        "targetBoxOverlay": 1,
        "targetSizeOverlay": 1,
        "alarmNameOverlay": 1,
    }


def _dict_payload(data):
    keys = data.get("keys")
    if isinstance(keys, str):
        try:
            keys = json.loads(keys)
        except (TypeError, ValueError):
            keys = [item.strip() for item in keys.split(",") if item.strip()]
    if not isinstance(keys, (list, tuple)):
        keys = []
    if len(keys) > 32:
        raise CompatError("字典键不能超过 32 个")
    infos = []
    for raw_key in keys:
        key = str(raw_key or "").strip()
        if not key or len(key) > 64 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in key):
            raise CompatError("字典键不合法")
        entries = _VEHICLE_DICTS.get(key.lower())
        if entries is None:
            continue
        infos.append({
            "key": key,
            "infos": [{"key": label, "value": value} for label, value in entries],
        })
    return {"infos": infos}


def _system_action(request, action, data):
    if action == "querydevicestatus":
        return _device_status()
    if action == "querydeviceinfo":
        return _device_info()
    if action == "queryhardwareresource":
        return _hardware_resources()
    if action == "dict":
        return _dict_payload(data)
    if action == "querytime":
        return _zone_payload()
    if action == "querysystemlogo":
        return _system_logo()
    if action == "querypicturequality":
        return _picture_quality()
    if action == "querydevrestartparam":
        return {"isTimingRestart": 0, "weekDay": 0, "restartTime": ""}
    if action == "queryalarmvideoduration":
        return {"enable": True, "videoPreTime": 5, "videoPostTime": 5}
    if action == "querydocumenturl":
        return {"documentUrl": ""}
    if action.startswith("query"):
        return {}
    if _is_write(action):
        _require_write(request, action)
        raise CompatError("该功能暂未接入：System/%s" % action)
    raise CompatError("该功能尚未接入：System/%s" % action)


def _empty_network(action):
    if action == "querynetworkstatus":
        return {
            "available": False,
            "serviceReady": False,
            "state": "unavailable",
            "interfaceName": "",
            "currentInterface": "",
            "currentAddress": "",
            "interfaces": [],
            "netCardList": [],
            "savedConfig": {},
            "hasCredentials": False,
        }
    if action == "querynetcard":
        return {"netCardList": []}
    if action == "querynetdns":
        return {"dns1": "", "dns2": ""}
    if action == "ipaccessiblecheck":
        return {"accessible": False}
    if action == "networkqualitycheck":
        return {"lostRate": 0, "averageLatency": 0}
    if action in {"scanwifi", "querywifioperation", "connectwifi", "confirmwifioperation",
                  "confirmwificonfig", "disconnectwifi", "forgetwifi"}:
        return {
            "operationId": "",
            "type": "",
            "stage": "done",
            "done": True,
            "success": False,
            "statusMsg": "当前设备未提供无线网络能力",
            "scanResults": [],
        }
    return {"list": [], "totalCount": 0}


def _empty_audio(action):
    if action == "querylocalaudioout":
        return {"enabled": False, "available": False, "fileId": "", "volume": 0}
    if action == "queryaudiofile":
        return {"audioFileList": [], "totalCount": 0}
    if action == "queryaudiodevice":
        return {"audioDeviceList": [], "totalCount": 0}
    return {"list": [], "totalCount": 0}


def _empty_file(action):
    if action == "queryimportstatus":
        return {
            "importStatus": {
                "status": "idle",
                "statusMsg": "当前设备未提供文件导入能力",
                "total": 0,
                "processed": 0,
                "success": 0,
                "failed": 0,
            }
        }
    return {"list": [], "totalCount": 0}


def handle(request, endpoint, payload):
    _require_login(request)
    data = _params(request, payload)
    path = str(endpoint or "").strip().strip("/")
    group, _, action = path.partition("/")
    group = group.lower()
    action = action.strip("/").lower()

    if group == "system":
        return _system_action(request, action, data)
    if group in {"network", "wifi"}:
        _require_write(request, action)
        return _empty_network(action)
    if group == "audio":
        _require_write(request, action)
        return _empty_audio(action)
    if group == "file":
        _require_write(request, action)
        return _empty_file(action)
    if group == "auth":
        return {}
    raise CompatError("该功能尚未接入：%s" % endpoint)
