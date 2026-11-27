"""AMD accelerator probing for Ryzen AI MAX+ 395 class appliances.

The appliance ships a Radeon integrated GPU (RDNA, driven through ROCm/HIP)
and an XDNA NPU (``amdxdna``).  Neither is a NVIDIA device, so the generic
CUDA checks used elsewhere in the codebase cannot answer "is this usable?".

This module only *reports* availability.  It never imports torch, ROCm or
VitisAI, so calling it from the Django web process stays cheap and cannot
crash when the runtime is missing.  Engines still decide how to fall back.
"""
import glob
import json
import logging
import os
import subprocess
import tempfile
import time

logger = logging.getLogger("analysis.engines.amd")

_ACCEL_ROOT = "/sys/class/accel"
_DRM_ROOT = "/sys/class/drm"
_KFD_PATH = "/dev/kfd"
_AMD_VENDOR_ID = "0x1002"
_NPU_TELEMETRY_TTL = 8.0
_NPU_TELEMETRY = {"ts": 0.0, "data": None}

# Prebuilt onnxruntime-rocm wheels carry kernels for a fixed architecture
# list.  1.22.2 (the newest published build) was compiled from ROCm 7.0
# sources that stop at gfx110x/gfx120x, so a gfx1151 iGPU fails the very
# first node with ``hipErrorInvalidDeviceFunction``.  Verified on this
# appliance: overriding to gfx1100 instead breaks rocBLAS, whose local
# kernel library only ships gfx1151.  Recorded here so the UI can say
# "not applicable" instead of "not installed".
_ORT_ROCM_KERNEL_GFX = (
    "gfx900", "gfx906", "gfx908", "gfx90a", "gfx942",
    "gfx1030", "gfx1100", "gfx1101", "gfx1102", "gfx1200", "gfx1201",
)


def _first_line(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.readline().strip()
    except OSError:
        return ""


def _amd_drm_cards():
    cards = []
    if not os.path.isdir(_DRM_ROOT):
        return cards
    for entry in sorted(os.listdir(_DRM_ROOT)):
        if not entry.startswith("card") or "-" in entry:
            continue
        device = os.path.join(_DRM_ROOT, entry, "device")
        if _first_line(os.path.join(device, "vendor")).lower() != _AMD_VENDOR_ID:
            continue
        cards.append({
            "node": entry,
            "device_id": _first_line(os.path.join(device, "device")),
            "driver": os.path.basename(os.path.realpath(os.path.join(device, "driver"))),
        })
    return cards


def _xdna_accels():
    accels = []
    if not os.path.isdir(_ACCEL_ROOT):
        return accels
    for entry in sorted(os.listdir(_ACCEL_ROOT)):
        device = os.path.join(_ACCEL_ROOT, entry, "device")
        driver = os.path.basename(os.path.realpath(os.path.join(device, "driver")))
        if driver == "amdxdna":
            accels.append({"node": entry, "driver": driver})
    return accels


def gfx_name(version):
    """Turn ``gfx_target_version`` (110501) into ``gfx1151``."""
    try:
        version = int(version)
    except (TypeError, ValueError):
        return ""
    if version <= 0:
        return ""
    major, rest = divmod(version, 10000)
    minor, step = divmod(rest, 100)
    # KFD encodes the name as major*10000 + minor*100 + step, and the arch
    # string concatenates the three numbers without padding
    # (110501 -> gfx1151, 110000 -> gfx1100).
    return "gfx%d%d%d" % (major, minor, step)


def _gfx_target():
    """KFD topology reports the GPU architecture as an integer.

    ``gfx_target_version`` 110501 means gfx11 / major 5 / stepping 01, i.e.
    ``gfx1151``.  Reading it beats parsing ``rocminfo`` output, and it answers
    the question the UI actually asks: does the installed runtime carry
    kernels for *this* GPU?
    """
    candidates = (glob.glob("/sys/class/kfd/kfd/topology/nodes/*/gfx_target_version")
                  + glob.glob("/sys/class/kfd/kfd/topology/nodes/*/properties"))
    for path in candidates:
        if path.endswith("/properties"):
            # CPU nodes are listed first and carry no gfx_target_version; the
            # GPU node exposes it as a ``key value`` line.
            version = ""
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                    for line in handle:
                        fields = line.split()
                        if len(fields) >= 2 and fields[0] == "gfx_target_version":
                            version = fields[1]
                            break
            except OSError:
                continue
        else:
            version = _first_line(path)
        name = gfx_name(version)
        if name:
            return name
    return ""


def ort_rocm_kernels_for_host():
    """Whether the prebuilt ORT ROCm EP can execute on this GPU arch."""
    gfx = _gfx_target()
    if not gfx:
        return True
    return gfx in _ORT_ROCM_KERNEL_GFX


def torch_rocm_build():
    """True when the importable torch is a ROCm wheel (``+rocmX.Y``).

    Metadata only: the web process must not import torch just to colour a
    badge, and a ROCm wheel also runs CPU inference so nothing else changes.
    """
    try:
        from importlib import metadata
        return "rocm" in metadata.version("torch").lower()
    except Exception:
        return False


def _amd_render_node():
    """First render node that actually belongs to an AMD GPU.

    ``renderD128`` is not AMD-specific: NVIDIA and Intel hosts expose one too.
    Returning it unconditionally made the panel claim "VAAPI 解码 可用" on
    every machine, so resolve each node against its DRM sysfs vendor instead.
    """
    for node in sorted(glob.glob("/dev/dri/renderD*")):
        name = os.path.basename(node)
        vendor = _first_line(os.path.join(
            "/sys/class/drm", name, "device", "vendor")).lower()
        if vendor == _AMD_VENDOR_ID:
            return node
    return ""


def _npu_device_node():
    """The char device XRT actually opens, not just the sysfs class entry."""
    nodes = sorted(glob.glob("/dev/accel/accel*"))
    return nodes[0] if nodes else ""


def _runtime_libraries():
    found = {}
    for name, pattern in (
        ("hip", "libamdhip64.so*"),
        ("hsa", "libhsa-runtime64.so*"),
        ("migraphx", "libmigraphx*.so*"),
        ("xrt", "libxrt_*.so*"),
    ):
        roots = ("/lib/x86_64-linux-gnu", "/usr/local/lib", "/opt/rocm/lib",
                 "/opt/xilinx/xrt/lib")
        if any(glob.glob(os.path.join(root, pattern)) for root in roots):
            found[name] = True
    return found


def _vaapi_present():
    """True when the host can decode through VAAPI on the AMD render node.

    Video decode does not go through ROCm, so it keeps working on hosts where
    the ROCm ONNX Runtime plugin is missing.  The UI needs that distinction:
    otherwise a healthy GPU looks broken.
    """
    if not _amd_render_node():
        return False
    libva = any(
        glob.glob(os.path.join(root, "libva.so*"))
        for root in ("/usr/lib/x86_64-linux-gnu", "/usr/lib", "/usr/local/lib")
    )
    driver = any(
        glob.glob(os.path.join(root, "radeonsi_drv_video.so"))
        for root in ("/usr/lib/x86_64-linux-gnu/dri", "/usr/lib/dri",
                     "/usr/local/lib/dri")
    )
    return bool(libva and driver)


def npu_telemetry():
    """Live XDNA activity from ``xrt-smi``.

    The amdxdna driver exposes no utilisation percentage, so the UI must not
    invent one.  XRT does report the hardware contexts and their command
    counters; those tell an operator whether the NPU is busy and which PIDs
    hold it.  Cached because the command spawns a process.
    """
    now = time.monotonic()
    cached = _NPU_TELEMETRY.get("data")
    if cached is not None and now - _NPU_TELEMETRY["ts"] < _NPU_TELEMETRY_TTL:
        return cached
    previous = cached if isinstance(cached, dict) else {}
    previous_ts = float(_NPU_TELEMETRY.get("ts") or now)
    result = {"available": False, "util_percent": None}
    if not _npu_device_node():
        _NPU_TELEMETRY.update({"ts": now, "data": result})
        return result
    try:
        # xrt-smi refuses to overwrite an existing output file, so hand it a
        # fresh directory instead of a pre-created temp file.
        with tempfile.TemporaryDirectory(prefix="xrt-npu-") as tmpdir:
            output = os.path.join(tmpdir, "aie-partitions.json")
            proc = subprocess.run(
                ["xrt-smi", "--batch", "examine", "--report", "aie-partitions",
                 "--format", "JSON", "--output", output],
                capture_output=True, text=True, timeout=4,
            )
            if proc.returncode != 0:
                raise OSError((proc.stderr or proc.stdout or "").strip()[:200])
            with open(output, "r", encoding="utf-8") as stream:
                payload = json.load(stream)
            contexts = []
            for device in payload.get("devices") or []:
                partitions = (device.get("aie_partitions") or {}).get("partitions") or []
                for partition in partitions:
                    contexts.extend(partition.get("hw_contexts") or [])
            active = [ctx for ctx in contexts
                      if str(ctx.get("status") or "").strip().lower() == "active"]
            pids = sorted({str(ctx.get("pid")) for ctx in active
                           if str(ctx.get("pid") or "").strip() not in ("", "N/A")})
            process_names = {}
            for pid in pids:
                try:
                    with open("/proc/%s/comm" % pid, "r", encoding="utf-8") as handle:
                        process_names[pid] = handle.readline().strip()
                except OSError:
                    continue
            submissions = 0
            for ctx in contexts:
                try:
                    submissions += int(ctx.get("command_submissions") or 0)
                except (TypeError, ValueError):
                    pass
            rate = None
            if previous.get("submissions") is not None and now > previous_ts:
                delta = submissions - int(previous["submissions"])
                if delta >= 0:
                    rate = round(delta / (now - previous_ts), 1)
            result = {
                "available": True,
                "util_percent": None,
                "source": "xrt-smi",
                "active_contexts": len(active),
                "contexts": len(contexts),
                "processes": pids,
                "process_names": process_names,
                "submissions": submissions,
                "submission_rate": rate,
            }
    except Exception as error:
        logger.debug("NPU 遥测不可用: %s", error)
        result = {"available": False, "util_percent": None,
                  "reason": str(error)[:120]}
    _NPU_TELEMETRY.update({"ts": now, "data": result})
    return result


def _ort_provider_libraries():
    """Check provider shared objects without importing onnxruntime."""
    from app.analysis.engines.ort_devices import provider_library_present
    return {
        "rocm": provider_library_present("ROCMExecutionProvider"),
        "migraphx": provider_library_present("MIGraphXExecutionProvider"),
        "vitis": provider_library_present("VitisAIExecutionProvider"),
        "ryzenai": provider_library_present("RyzenAIExecutionProvider"),
    }


def _vitisai_provider_present():
    """Detect the VitisAI ONNX Runtime plugin without importing onnxruntime.

    Importing ``onnxruntime`` from the Django web process costs tens of MB and
    is never released, which is exactly why ``list_engines()`` avoids it.  The
    provider ships as a shared library, so a file check answers the same
    question cheaply.
    """
    libraries = _ort_provider_libraries()
    return bool(libraries["vitis"] or libraries["ryzenai"])


def vitisai_ready():
    """NPU inference needs both the ORT plugin and its vaip config."""
    from app.analysis.engines.ort_devices import vitis_config_path
    if not vitis_config_path():
        return False
    return _vitisai_provider_present()


def _npu_ready(present, provider, config):
    return bool(present and provider and config)


def _rocm_ready(present, kfd, rocm_library):
    # /dev/kfd is the compute node.  A host can expose the card for VAAPI
    # without it (as in this container), and ROCm inference then fails.
    return bool(present and kfd and rocm_library)


def probe_amd_accelerators():
    """Return a capability snapshot of the AMD GPU and NPU on this host."""
    cards = _amd_drm_cards()
    accels = _xdna_accels()
    libraries = _runtime_libraries()
    providers = _ort_provider_libraries()
    gpu_present = bool(cards)
    npu_present = bool(accels)
    gpu = {
        "present": gpu_present,
        "cards": cards,
        "gfx": _gfx_target(),
        "kfd": os.path.exists(_KFD_PATH),
        "render": _amd_render_node(),
        "vaapi": _vaapi_present(),
        "hip": libraries.get("hip", False),
        "hsa": libraries.get("hsa", False),
        "rocm": libraries.get("hip", False) and libraries.get("hsa", False),
        "migraphx": libraries.get("migraphx", False),
        "ratings": {},
    }
    gpu["ort_rocm"] = providers["rocm"]
    gpu["ort_rocm_kernels"] = ort_rocm_kernels_for_host()
    gpu["torch_rocm"] = torch_rocm_build()
    gpu["ort_migraphx"] = providers["migraphx"]
    gpu["ratings"]["rocm"] = _rocm_ready(gpu_present, gpu["kfd"], providers["rocm"])
    gpu["ratings"]["migraphx"] = (
        gpu_present and providers["migraphx"] and (gpu["kfd"] or gpu["rocm"])
    )
    # Hardware-level: the GPU can host general compute.  Engine availability
    # (torch ROCm wheel, ORT provider library) is layered on top by callers.
    gpu["ratings"]["compute"] = _rocm_ready(gpu_present, gpu["kfd"], gpu["rocm"])
    npu = {
        "present": npu_present,
        "accels": accels,
        "node": _npu_device_node(),
        "xrt": libraries.get("xrt", False),
        "provider": _vitisai_provider_present(),
        "vitis": vitisai_ready(),
        "telemetry": npu_telemetry() if npu_present else {
            "available": False, "util_percent": None},
    }
    from app.analysis.engines.ort_devices import vitis_config_path
    npu["vitis_config"] = bool(vitis_config_path())
    npu["ratings"] = {"npu": _npu_ready(npu_present, npu["vitis"], npu["vitis_config"])}
    snapshot = {
        "gpu": gpu,
        "npu": npu,
        "ratings": {"rocm": gpu["ratings"]["rocm"], "migraphx": gpu["ratings"]["migraphx"],
                    "compute": gpu["ratings"]["compute"], "npu": npu["ratings"]["npu"]},
    }
    if gpu_present or npu_present:
        logger.debug("AMD 能力快照: %s", snapshot)
    return snapshot


def device_available(device):
    name = (device or "").lower()
    if name not in ("rocm", "migraphx", "npu", "amd", "amd_npu"):
        return None
    snapshot = probe_amd_accelerators()
    if name in ("npu", "amd_npu"):
        return snapshot["npu"]["ratings"]["npu"]
    return snapshot["gpu"]["ratings"].get("migraphx" if name == "migraphx" else "rocm", False)


def describe_device(device):
    """Return a short Chinese reason why an AMD device is unavailable."""
    name = (device or "").lower()
    snapshot = probe_amd_accelerators()
    if name in ("npu", "amd_npu"):
        if not snapshot["npu"]["present"]:
            return "未检测到 XDNA NPU（/dev/accel）"
        if not snapshot["npu"]["xrt"]:
            return "缺少 XRT 用户态驱动"
        if not snapshot["npu"]["vitis"]:
            return "ONNX Runtime 未提供 VitisAI/RyzenAI provider"
        return "缺少 vaip_config.json"
    if not snapshot["gpu"]["present"]:
        return "未检测到 AMD 显卡（/dev/dri）"
    if name == "migraphx":
        if not snapshot["gpu"]["ort_migraphx"]:
            return "ONNX Runtime 未提供 MIGraphXExecutionProvider"
        return "缺少 /dev/kfd，ROCm 不可用"
    if not snapshot["gpu"]["kfd"]:
        return "缺少 /dev/kfd，ROCm 不可用"
    if not snapshot["gpu"]["ort_rocm"]:
        return "ONNX Runtime 未提供 ROCMExecutionProvider"
    return "ROCm 不可用"
