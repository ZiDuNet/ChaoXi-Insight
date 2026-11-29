"""引擎工厂：按 inference_engine 名分发实例

注册引擎：
- yolo_pytorch : Yolo-PyTorch（ultralytics 原生，全版本全任务，主引擎）
- onnxruntime  : OnnxRuntime
- openvino     : OpenVINO
"""

import importlib
import importlib.util
import logging
import os
import platform
import shutil
from importlib import metadata as importlib_metadata

from app.analysis.engines.base import BaseEngine, EngineNotAvailableError

logger = logging.getLogger("analysis.engines.factory")

_ENGINE_MODULES = {
    "yolo_pytorch": ("app.analysis.engines.yolo_pytorch_engine", "YoloPytorchEngine"),
    "onnxruntime": ("app.analysis.engines.onnx_engine", "OnnxEngine"),
    "rknn": ("app.analysis.engines.rknn_engine", "RknnEngine"),
    "openvino": ("app.analysis.engines.openvino_engine", "OpenVinoEngine"),
    "dfine": ("app.analysis.engines.dfine_engine", "DfineEngine"),
    "reid_onnx": ("app.analysis.engines.reid_onnx_engine", "ReidOnnxEngine"),
}

_ENGINE_ALIASES = {
    "yolopytorch": "yolo_pytorch",
    "pytorch": "yolo_pytorch",
    "onnx": "onnxruntime",
}


def _load_engine_class(name):
    key = _ENGINE_ALIASES.get((name or "").lower(), (name or "").lower())
    module_name, class_name = _ENGINE_MODULES[key]
    module = importlib.import_module(module_name)
    return getattr(module, class_name)

# 设备选项按引擎分组（供前端动态下拉使用）
_DEVICE_OPTIONS = {
    "yolo_pytorch": [
        {"value": "cpu", "label": "CPU", "backend": "default", "vendor": "any"},
        {"value": "cuda", "label": "CUDA (GPU)", "backend": "nvidia", "vendor": "nvidia"},
        {"value": "rocm", "label": "AMD GPU (ROCm)", "backend": "rocm", "vendor": "amd"},
    ],
    "onnxruntime": [
        {"value": "cpu", "label": "CPU", "backend": "default", "vendor": "any"},
        {"value": "cuda", "label": "CUDA (GPU)", "backend": "nvidia", "vendor": "nvidia"},
        {"value": "tensorrt", "label": "TensorRT", "backend": "nvidia", "vendor": "nvidia"},
        {"value": "rocm", "label": "AMD GPU (ROCm)", "backend": "rocm", "vendor": "amd"},
        {"value": "migraphx", "label": "AMD GPU (MIGraphX)", "backend": "migraphx", "vendor": "amd"},
        {"value": "npu", "label": "NPU (AMD XDNA)", "backend": "npu", "vendor": "amd"},
        {"value": "dml", "label": "DirectML", "backend": "dml", "vendor": "microsoft"},
    ],
    "rknn": [
        {"value": "npu", "label": "NPU (Rockchip RKNN)", "backend": "npu", "vendor": "rockchip"},
    ],
    "openvino": [
        {"value": "cpu", "label": "CPU", "backend": "default", "vendor": "any"},
        # OpenVINO's GPU plugin also drives NVIDIA GPUs in recent releases;
        # availability comes from the runtime enumeration, not the vendor.
        {"value": "gpu", "label": "GPU (OpenVINO)", "backend": "openvino_gpu", "vendor": "any"},
        {"value": "npu", "label": "NPU (Intel OpenVINO 插件)", "backend": "openvino_npu", "vendor": "intel"},
    ],
}

_VENDOR_LABELS = {
    "nvidia": "NVIDIA",
    "amd": "AMD",
    "intel": "Intel",
    "rockchip": "Rockchip",
    "microsoft": "Microsoft",
}


def host_vendors(snapshot=None):
    """Which accelerator vendors this host actually exposes.

    Device menus are shared by NVIDIA and AMD installs, so the UI has to know
    which half of the list can work here.  Only hardware presence is checked;
    a missing runtime still leaves an option selectable and is reported as a
    dependency instead.
    """
    snapshot = snapshot or _amd_snapshot()
    gpu = snapshot.get("gpu") or {}
    npu = snapshot.get("npu") or {}
    return {
        "nvidia": bool(_nvidia_gpu_present()),
        "amd": bool(gpu.get("present") or npu.get("present")),
        "intel": bool(_intel_gpu_present() or _intel_npu_present()),
        "rockchip": bool(_rockchip_npu_present()),
    }


def _apply_vendor_gate(options, status, vendors):
    """Disable device options that cannot work on this host.

    An AMD appliance must not let an operator save ``cuda`` and silently fall
    back to CPU.  Two independent checks apply: the vendor must be present on
    this host, and the runtime/driver for that device must be installed.  CPU
    is always allowed; a CPU-only host keeps the historical behaviour of
    leaving options visible until a runtime is installed.
    """
    detected = [key for key, present in (vendors or {}).items() if present]
    for option in options:
        vendor = (option.get("vendor") or "any").lower()
        entry = (status or {}).get(option.get("value"))
        if not entry or entry.get("applicable") is False:
            continue
        if vendor == "microsoft" and os.name != "nt":
            entry["applicable"] = False
            entry["note"] = "DirectML 仅 Windows 支持"
            continue
        if vendor == "microsoft":
            # DirectML availability is decided by the OS, not by a Linux DRM
            # scan; do not run the generic hardware check against it.
            continue
        if vendor in ("nvidia", "amd", "intel", "rockchip") and not vendors.get(vendor) and detected:
            entry["applicable"] = False
            host_label = " / ".join(_VENDOR_LABELS.get(item, item) for item in detected)
            entry["note"] = "本机为 %s 平台，%s 专用" % (
                host_label, _VENDOR_LABELS.get(vendor, vendor))
            continue
        if vendor == "any":
            continue
        # Same-vendor but unusable: missing provider plugin, missing driver,
        # or no hardware at all.  Do not offer a device that can only fall
        # back to CPU behind the operator's back.
        reasons = []
        if entry.get("hardware") is False:
            reasons.append("本机未检测到")
        drivers = entry.get("driver") or []
        if drivers:
            reasons.append("缺少 " + "/".join(str(item) for item in drivers))
        dependencies = entry.get("dependencies") or []
        if dependencies:
            reasons.append("缺少依赖: " + "/".join(str(item) for item in dependencies))
        reasons.extend("缺少运行时 " + str(item)
                       for item in (entry.get("runtime") or []) if item)
        if reasons:
            entry["applicable"] = False
            entry["note"] = "；".join(reasons)
    return status


def _module_available(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _package_version(name):
    # Vendored builds ship under a suffixed distribution name (AMD's NPU wheel
    # is ``onnxruntime_vitisai``), so a missing dist-info for the import name
    # does not mean the runtime is absent.
    aliases = {
        "onnxruntime": ("onnxruntime", "onnxruntime_vitisai",
                        "onnxruntime-rocm", "onnxruntime-gpu"),
        "torch": ("torch",),
    }.get(name, (name,))
    for candidate in aliases:
        try:
            return importlib_metadata.version(candidate)
        except (importlib_metadata.PackageNotFoundError, ValueError, TypeError):
            continue
    return None


_MODULE_LABELS = {
    "cv2": "opencv-python",
    "numpy": "numpy",
    "torch": "torch",
    "ultralytics": "ultralytics",
    "onnxruntime": "onnxruntime",
    "openvino": "openvino",
}


def _missing_engine_modules(engine_name):
    modules = {
        "yolo_pytorch": ("torch", "ultralytics", "cv2", "numpy"),
        "onnxruntime": ("onnxruntime", "cv2", "numpy"),
        "rknn": ("rknnlite", "cv2", "numpy"),
        "openvino": ("openvino", "cv2", "numpy"),
    }.get(engine_name, ())
    return [_MODULE_LABELS.get(module, module) for module in modules
            if not _module_available(module)]


def _amd_snapshot():
    try:
        from app.analysis.engines.amd_capabilities import probe_amd_accelerators
        return probe_amd_accelerators() or {}
    except Exception as exc:
        logger.debug("AMD 能力探测失败: %s", exc)
        return {}


def _drm_vendor_present(vendor_id):
    """Cheap sysfs check; returns None where the platform has no sysfs."""
    if os.name == "nt":
        return None
    import glob
    for path in glob.glob("/sys/class/drm/card*/device/vendor"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                if handle.read().strip().lower() == vendor_id.lower():
                    return True
        except OSError:
            continue
    return False


def _nvidia_gpu_present():
    if os.name == "nt":
        return bool(shutil.which("nvidia-smi"))
    if any(os.path.exists(path) for path in ("/dev/nvidia0", "/dev/nvidiactl")):
        return True
    return bool(_drm_vendor_present("0x10de"))


def _intel_gpu_present():
    return _drm_vendor_present("0x8086")


def _intel_npu_present():
    """Intel NPU (ivpu) vs AMD XDNA; OpenVINO's NPU plugin is Intel-only."""
    if os.name == "nt":
        return None
    import glob
    for path in glob.glob("/sys/class/accel/accel*/device/driver"):
        try:
            driver = os.path.basename(os.path.realpath(path)).lower()
        except OSError:
            continue
        if driver in ("intel_vpu", "ivpu"):
            return True
    return False


def _rockchip_npu_present():
    return os.path.exists("/dev/rknpu") or os.path.exists("/dev/mpp_service")


def _first_dri_render():
    if os.name == "nt":
        return ""
    import glob
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else ""


# 同一个运行时有多个发行包名（onnxruntime-gpu / onnxruntime-directml ...），
# 只按 onnxruntime 查版本会查不到，前端就会显示成“装了但没版本号”。
_DIST_ALIASES = {
    "yolo_pytorch": ("ultralytics", "torch"),
    "onnxruntime": ("onnxruntime-gpu", "onnxruntime", "onnxruntime-directml",
                    "onnxruntime-openvino", "onnxruntime-silicon", "onnxruntime-rocm",
                    "onnxruntime_vitisai"),
    "rknn": ("rknn-toolkit-lite2", "rknnlite"),
    "openvino": ("openvino", "openvino-nightly"),
}


def _resolve_dist(engine_name):
    """返回 (发行包名, 版本号)，找不到返回 (None, None)。"""
    for dist in _DIST_ALIASES.get(engine_name, ()):
        ver = _package_version(dist)
        if ver:
            return dist, ver
    return None, None


def _engine_compatible(name):
    """平台适配性：与“是否安装”区分开。

    ARM 一体机（RK3568 等）只适配 RKNN / ONNX Runtime 推理栈；
    Yolo-PyTorch 与 OpenVINO 未适配本平台，前端应显示“不适配”而非“未安装”。
    OpenVINO 官方仅支持 x86。
    """
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64", "armv7l"):
        return name in ("rknn", "onnxruntime")
    if name == "rknn":
        # Rockchip NPU exists only on ARM SoCs; on x86 this is a platform
        # mismatch, not a missing Python package.
        return False
    if name == "openvino":
        return machine in ("x86_64", "amd64", "i386", "i686")
    return True


def _probe_engines():
    """Deep probe: imports each runtime to verify providers and CUDA."""
    snapshot = _amd_snapshot()
    out = []
    for name in ("yolo_pytorch", "onnxruntime", "rknn", "openvino"):
        try:
            cls = _load_engine_class(name)
            available = cls.is_available()
            version = cls.version() if available else None
        except Exception as e:
            available = False
            version = None
            logger.warning("list_engines %s err: %s", name, e)
        # 主引擎额外提供 ultralytics 版本与 CUDA 可用性
        item = _build_engine_item(name, available, version, snapshot, probed=True)
        if name == "yolo_pytorch" and available:
            try:
                from app.analysis.engines.yolo_pytorch_engine import YoloPytorchEngine
                item["ultralytics_version"] = YoloPytorchEngine.ultralytics_version()
                import torch
                item["cuda_available"] = bool(torch.cuda.is_available())
                # ROCm builds expose the GPU through torch.cuda, so the flag
                # above is true on AMD too. Report the runtime explicitly.
                item["rocm_available"] = bool(getattr(getattr(torch, "version", None), "hip", None))
            except Exception:
                pass
        out.append(item)
    return out


def _build_engine_item(name, available, version, snapshot=None, probed=False):
    missing = _missing_engine_modules(name)
    compatible = _engine_compatible(name)
    ratings = (snapshot or {}).get("ratings") or {}
    status = _device_status(name, ratings, snapshot or {}, missing)
    options = [dict(item) for item in
               _DEVICE_OPTIONS.get(name, _DEVICE_OPTIONS["yolo_pytorch"])]
    _apply_vendor_gate(options, status, host_vendors(snapshot))
    for option in options:
        entry = status.get(option["value"]) or {}
        option["selectable"] = bool(entry.get("applicable", True))
        option["reason"] = "" if option["selectable"] else (entry.get("note") or "")
    item = {
        "name": name,
        "available": bool(available and compatible),
        "compatible": compatible,
        "version": version,
        "devices": options,
        "device_options": options,
        "device_status": status,
        "missing_dependencies": missing,
        "runtimes": _runtime_summary(name, snapshot or {}),
        "probed": bool(probed),
    }
    if name == "yolo_pytorch":
        item["ultralytics_version"] = _package_version("ultralytics")
        item["cuda_available"] = None
        item["rocm_available"] = bool(available and compatible and _torch_rocm_build())
    elif name == "onnxruntime" and available:
        from app.analysis.engines.ort_devices import provider_library_present
        item["cuda_available"] = bool(_nvidia_gpu_present()
                                      and provider_library_present("CUDAExecutionProvider"))
        item["rocm_available"] = bool(
            ((snapshot or {}).get("gpu") or {}).get("present")
            and provider_library_present("ROCMExecutionProvider"))
        item["npu_available"] = bool(
            ((snapshot or {}).get("npu") or {}).get("present")
            and (provider_library_present("VitisAIExecutionProvider")
                 or provider_library_present("RyzenAIExecutionProvider")))
    return item


def _runtime_summary(engine_name, snapshot):
    gpu = snapshot.get("gpu") or {}
    npu = snapshot.get("npu") or {}
    if engine_name == "yolo_pytorch":
        torch_version = (_package_version("torch") or "").lower()
        return {
            "torch": _package_version("torch") or "",
            "torch_rocm": _torch_rocm_build(),
            # A CUDA wheel plus a visible NVIDIA GPU is enough to state that
            # the accelerator exists; importing torch here would add hundreds
            # of MB to the web process.
            "torch_cuda": ("+cpu" not in torch_version
                           and "rocm" not in torch_version
                           and bool(_nvidia_gpu_present())),
            "amd_gpu": bool(gpu.get("present")),
            "amd_gpu_ready": bool(gpu.get("present") and _torch_rocm_build()
                                   and gpu.get("kfd") and gpu.get("rocm")),
        }
    if engine_name == "onnxruntime":
        from app.analysis.engines.ort_devices import provider_library_present
        return {
            "onnxruntime": _package_version("onnxruntime") or "",
            "cpu": True,
            "cuda": provider_library_present("CUDAExecutionProvider"),
            "rocm": provider_library_present("ROCMExecutionProvider"),
            "migraphx": provider_library_present("MIGraphXExecutionProvider"),
            "npu": (provider_library_present("VitisAIExecutionProvider")
                    or provider_library_present("RyzenAIExecutionProvider")),
            "amd_gpu": bool(gpu.get("present")),
            "amd_npu": bool(npu.get("present")),
            # False when the prebuilt ROCm EP has no kernels for this GPU.
            "ort_rocm_kernels": bool(gpu.get("ort_rocm_kernels", True)),
            "gfx": gpu.get("gfx") or "",
        }
    if engine_name == "openvino":
        plugins = []
        for device in ("cpu", "gpu", "npu"):
            if _openvino_plugin(device):
                plugins.append(device.upper())
        runtime_devices = _openvino_devices()
        return {
            "openvino": _package_version("openvino") or "",
            "plugins": plugins,
            "devices": runtime_devices or [],
            "runtime_gpu": bool(runtime_devices and any(
                item == "GPU" or item.startswith("GPU.") for item in runtime_devices)),
            "runtime_npu": bool(runtime_devices and any(
                item == "NPU" or item.startswith("NPU.") for item in runtime_devices)),
            "intel_gpu": _intel_gpu_present(),
            "intel_npu": _intel_npu_present(),
        }
    if engine_name == "rknn":
        return {
            "rknnlite": _package_version("rknn-toolkit-lite2") or "",
            "rockchip_npu": _rockchip_npu_present(),
        }
    return {}


def list_engines(probe=False):
    """Return engine availability without importing PyTorch/ORT by default.

    The Django web process only needs names, versions and device options.  A
    deep probe imports torch and onnxruntime, which costs several hundred MB of
    RSS and is never released.  Keep the heavy path opt-in.
    """
    if probe:
        return _probe_engines()
    snapshot = _amd_snapshot()
    version_packages = {
        # The engine version is torch's; ultralytics is shown separately so the
        # chip does not print the same number twice.
        "yolo_pytorch": ("torch", "ultralytics"),
        "onnxruntime": ("onnxruntime",),
        "rknn": ("rknn-toolkit-lite2", "rknnlite"),
        "openvino": ("openvino",),
    }
    out = []
    for name in ("yolo_pytorch", "onnxruntime", "rknn", "openvino"):
        missing = _missing_engine_modules(name)
        available = not missing
        version = None
        if available:
            for package in version_packages[name]:
                version = _package_version(package)
                if version:
                    break
        item = _build_engine_item(name, available, version, snapshot)
        # 发行包名与缺失模块供 UI 精确定位“未安装”的原因
        item["package"], _ignored = _resolve_dist(name)
        item["missing"] = item.get("missing_dependencies") or []
        out.append(item)
    return out


def _torch_rocm_build():
    """Detect a ROCm PyTorch wheel without importing torch.

    ROCm wheels carry ``+rocmX.Y`` in their distribution version, so the
    metadata is enough and the web process does not pay a torch import.
    """
    try:
        from app.analysis.engines.amd_capabilities import torch_rocm_build
        return torch_rocm_build()
    except Exception:
        version = _package_version("torch") or ""
        return "rocm" in version.lower()


def _torch_cuda_build():
    """True for a CUDA-capable PyTorch wheel.

    Linux wheels from PyPI carry CUDA without a suffix (``2.9.0``), CPU
    wheels are marked ``+cpu`` and ROCm wheels ``+rocmX.Y``.  Treat only the
    latter two as non-CUDA instead of requiring a ``+cu`` suffix.
    """
    version = (_package_version("torch") or "").lower()
    if not version:
        return False
    return "+cpu" not in version and "rocm" not in version


def _openvino_plugin(device):
    import glob
    try:
        import importlib.util
        spec = importlib.util.find_spec("openvino")
        root = os.path.dirname(spec.origin) if spec and spec.origin else None
    except Exception:
        root = None
    if not root:
        return False
    patterns = []
    for directory in (os.path.join(root, "libs"), os.path.join(root, "runtime", "libs"),
                      "/usr/local/lib", "/usr/lib/x86_64-linux-gnu"):
        patterns.append(os.path.join(directory, "*%s*plugin*.so*" % device))
        patterns.append(os.path.join(directory, "*%s*plugin*.dll" % device))
    return any(glob.glob(pattern) for pattern in patterns)


def _openvino_devices():
    """Devices the installed OpenVINO runtime actually enumerates.

    Newer releases ship a GPU plugin that also drives non-Intel GPUs (NVIDIA
    via CUDA, for example), so a hard-coded "Intel only" rule would hide a
    working option.  Returns ``None`` when OpenVINO is not importable, which
    keeps the caller on the plugin-scan fallback.
    """
    if not _module_available("openvino"):
        return None
    try:
        import openvino as ov
        return [str(item).upper() for item in ov.Core().available_devices]
    except Exception as exc:
        logger.debug("openvino available_devices probe failed: %s", exc)
        return None


def _device_status(engine_name, amd_ratings, amd_snapshot=None, missing=None):
    """Only state what this engine can actually do on this host.

    ONNX Runtime needs a ROCm/VitisAI build, PyTorch needs a ROCm build that
    reports HIP, and OpenVINO needs a plugin exposed under its own device name.
    Emitting a status per engine avoids one shared "AMD ready" flag that would
    be wrong for at least two of the three engines.

    Each entry answers the same three questions the UI asks:
    ``hardware`` (card/NPU present), ``runtime`` (vendor stack) and
    ``dependencies`` (Python package missing).  A missing ORT plugin is a
    dependency, not a broken GPU, so the message can say which layer to fix.
    """
    migraphx_ready = bool((amd_ratings or {}).get("migraphx"))
    gpu = (amd_snapshot or {}).get("gpu") or {}
    npu_info = (amd_snapshot or {}).get("npu") or {}
    has_gpu = bool(gpu.get("present"))
    has_npu = bool(npu_info.get("present"))
    kfd_missing = [] if gpu.get("kfd") else ["/dev/kfd"]
    accel_missing = [] if npu_info.get("node") else ["/dev/accel/accel0"]
    nvidia = _nvidia_gpu_present()
    missing = list(missing or [])
    cpu = {"hardware": True, "runtime": [], "driver": [], "dependencies": missing,
           "applicable": True}
    if engine_name == "onnxruntime":
        from app.analysis.engines.ort_devices import provider_library_present
        npu_provider = (provider_library_present("VitisAIExecutionProvider")
                        or provider_library_present("RyzenAIExecutionProvider"))
        return {
            "cpu": dict(cpu),
            "cuda": {"hardware": bool(nvidia), "runtime": [], "driver": [],
                     "dependencies": missing + ([] if provider_library_present(
                         "CUDAExecutionProvider") else ["onnxruntime 的 CUDA 插件"]),
                     "applicable": True},
            "rocm": {"hardware": has_gpu, "runtime": [], "driver": kfd_missing,
                     "dependencies": missing + ([] if provider_library_present(
                         "ROCMExecutionProvider") else ["onnxruntime 的 ROCm 插件"]),
                     "applicable": True,
                     # A prebuilt provider that exists but was compiled for
                     # other GPU archs is not a missing package: say so, or an
                     # operator keeps reinstalling a runtime that cannot work.
                     **({} if gpu.get("ort_rocm_kernels", True) else {
                         "applicable": False,
                         "note": ("本机不适用：onnxruntime-rocm 未包含 %s 内核，"
                                  "GPU 推理请用 Yolo-PyTorch (ROCm)"
                                  % (gpu.get("gfx") or "本机 GPU"))})},
            "migraphx": {"hardware": has_gpu,
                         "runtime": [] if (gpu.get("migraphx") and migraphx_ready) else ["MIGraphX"],
                         "driver": kfd_missing,
                         "dependencies": missing + ([] if provider_library_present(
                             "MIGraphXExecutionProvider") else ["onnxruntime 的 MIGraphX 插件"]),
                         "applicable": True},
            "npu": {"hardware": has_npu,
                    "runtime": ([] if npu_info.get("vitis_config") else ["vaip_config.json"])
                               + ([] if npu_info.get("xrt") else ["XRT"]),
                    "driver": accel_missing,
                    "dependencies": missing + ([] if npu_provider else [
                        "onnxruntime 的 RyzenAI/VitisAI 插件"]),
                    "applicable": True},
            "tensorrt": {"hardware": bool(nvidia), "runtime": [], "driver": [],
                         "dependencies": missing + ([] if provider_library_present(
                             "TensorrtExecutionProvider") else ["onnxruntime 的 TensorRT 插件"]),
                         "applicable": True},
            "dml": {"hardware": os.name == "nt", "runtime": [], "driver": [],
                    "dependencies": [], "applicable": os.name == "nt",
                    "note": "" if os.name == "nt" else "DirectML 仅 Windows 支持"},
        }
    if engine_name == "yolo_pytorch":
        # ROCm wheels expose HIP through torch.cuda, so the wheel build - not
        # the probe's /dev/kfd check - is what decides device 0 is usable.
        rocm_torch = _torch_rocm_build()
        return {
            "cpu": dict(cpu),
            "cuda": {"hardware": bool(nvidia),
                     "runtime": [] if (not nvidia or _torch_cuda_build())
                                else ["CUDA 版 PyTorch"],
                     "driver": [],
                     "dependencies": missing, "applicable": True},
            "rocm": {"hardware": has_gpu, "driver": kfd_missing,
                     "runtime": [] if rocm_torch else ["ROCm 版 PyTorch"],
                     "dependencies": missing,
                     "applicable": True},
        }
    if engine_name == "openvino":
        intel_gpu = _intel_gpu_present()
        intel_npu = _intel_npu_present()
        runtime_devices = _openvino_devices()
        runtime_gpu = bool(runtime_devices and any(
            item == "GPU" or item.startswith("GPU.") for item in runtime_devices))
        runtime_npu = bool(runtime_devices and any(
            item == "NPU" or item.startswith("NPU.") for item in runtime_devices))
        gpu_known = bool(intel_gpu) if runtime_devices is None else True
        npu_known = bool(intel_npu) if runtime_devices is None else True
        gpu_applicable = runtime_gpu if runtime_devices is not None else bool(intel_gpu)
        npu_applicable = runtime_npu if runtime_devices is not None else bool(intel_npu)
        render = _first_dri_render()
        return {
            "cpu": dict(cpu),
            "gpu": {"hardware": gpu_applicable if gpu_known else True,
                    "driver": [] if render else ["/dev/dri/renderD*"],
                    "runtime": [] if _openvino_plugin("gpu") else ["OpenVINO GPU 插件"],
                    "dependencies": missing, "applicable": gpu_applicable,
                    "note": "" if gpu_applicable else "本机 OpenVINO 未枚举到 GPU；请检查 GPU 插件与驱动"},
            "npu": {"hardware": npu_applicable if npu_known else True,
                    "driver": [] if render else ["/dev/dri/renderD*"],
                    "runtime": [] if _openvino_plugin("npu") else ["OpenVINO NPU 插件"],
                    "dependencies": missing, "applicable": npu_applicable,
                    "note": "" if npu_applicable else "本机 OpenVINO 未枚举到 NPU（Intel NPU 专用）"},
        }
    if engine_name == "rknn":
        rockchip = _rockchip_npu_present()
        return {
            "cpu": {"hardware": False, "runtime": ["RKNN 仅支持 Rockchip NPU"],
                    "driver": [], "dependencies": missing, "applicable": False,
                    "note": "RKNN 不支持 CPU 推理，请改用 OnnxRuntime"},
            "npu": {"hardware": rockchip,
                    "driver": [] if rockchip else ["/dev/rknpu"],
                    "runtime": [] if _module_available("rknnlite") else ["rknn-toolkit-lite2"],
                    "dependencies": missing, "applicable": rockchip,
                    "note": "" if rockchip else "本机未检测到 Rockchip NPU"},
        }
    return {}


def device_options(engine_name):
    return _DEVICE_OPTIONS.get((engine_name or "").lower(), _DEVICE_OPTIONS["yolo_pytorch"])


class EngineFactory(object):

    @staticmethod
    def create(engine_name, **kwargs):
        task_type = (kwargs.get("task_type") or "detect").lower()
        algo_type = (kwargs.get("algorithm_type") or "yolo8").lower()
        # D-FINE：复用 onnxruntime / openvino 两个 Python 推理引擎名，按算法类型路由到专用引擎
        if algo_type == "dfine":
            eng = (engine_name or "").lower()
            if eng in ("onnxruntime", "onnx"):
                backend = "onnxruntime"
            elif eng in ("openvino",):
                backend = "openvino"
            else:
                raise EngineNotAvailableError(
                    "D-FINE 仅支持 onnxruntime / openvino 推理引擎，收到: %s" % engine_name)
            DfineEngine = _load_engine_class("dfine")
            return DfineEngine(backend=backend, **kwargs)
        if task_type == "reid":
            eng = (engine_name or "").lower()
            if eng not in ("onnxruntime", "onnx"):
                raise EngineNotAvailableError("ReID models only support onnxruntime")
            ReidOnnxEngine = _load_engine_class("reid_onnx")
            if not ReidOnnxEngine.is_available():
                raise EngineNotAvailableError("reid onnxruntime not installed")
            return ReidOnnxEngine(**kwargs)
        try:
            cls = _load_engine_class(engine_name)
        except KeyError:
            raise EngineNotAvailableError("unknown engine: %s" % engine_name)
        if not cls.is_available():
            raise EngineNotAvailableError("engine %s not installed" % engine_name)
        return cls(**kwargs)

    @staticmethod
    def is_available(engine_name):
        try:
            return bool(_load_engine_class(engine_name).is_available())
        except Exception:
            return False

    @staticmethod
    def list_engines(probe=False):
        return list_engines(probe=probe)

    @staticmethod
    def device_options(engine_name):
        return device_options(engine_name)
