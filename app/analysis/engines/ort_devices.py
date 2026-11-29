import ctypes
import glob
import logging
import os
import site
import sys
import sysconfig

logger = logging.getLogger("analysis.engines.ort_devices")

DEVICE_PROVIDERS = {
    "cuda": ("CUDAExecutionProvider",),
    "gpu": ("CUDAExecutionProvider",),
    "0": ("CUDAExecutionProvider",),
    "tensorrt": ("TensorrtExecutionProvider", "CUDAExecutionProvider"),
    "amd": ("MIGraphXExecutionProvider", "ROCMExecutionProvider"),
    "amd_gpu": ("MIGraphXExecutionProvider", "ROCMExecutionProvider"),
    "migraphx": ("MIGraphXExecutionProvider",),
    "rocm": ("ROCMExecutionProvider",),
    "npu": ("RyzenAIExecutionProvider", "VitisAIExecutionProvider"),
    "amd_npu": ("VitisAIExecutionProvider", "RyzenAIExecutionProvider"),
    "dml": ("DmlExecutionProvider",),
}

DEVICE_LABELS = {
    "cpu": "CPU",
    "cuda": "CUDA",
    "gpu": "GPU",
    "tensorrt": "TensorRT",
    "amd": "AMD GPU",
    "amd_gpu": "AMD GPU",
    "rocm": "AMD GPU (ROCm)",
    "migraphx": "AMD GPU (MIGraphX)",
    "npu": "NPU (AMD XDNA)",
    "amd_npu": "NPU (AMD XDNA)",
    "dml": "DirectML",
}

_ORT_RUNTIME_PRELOADED = None
_AVAILABLE_PROVIDERS = None
_VITIS_CONFIG = None
_VITIS_CONFIG_CHECKED = False
_VITIS_WARNED = False
_NVIDIA_LIBRARY_PREFIXES = (
    "libcudart.so",
    "libnvrtc.so",
    "libcublasLt.so",
    "libcublas.so",
    "libcurand.so",
    "libcufft.so",
    "libcusparse.so",
    "libcusolver.so",
    "libcudnn.so",
)


def available_providers():
    """Providers compiled into the installed ONNX Runtime build."""
    global _AVAILABLE_PROVIDERS
    if _AVAILABLE_PROVIDERS is not None:
        return _AVAILABLE_PROVIDERS
    try:
        import onnxruntime
        _AVAILABLE_PROVIDERS = tuple(onnxruntime.get_available_providers())
    except Exception:
        _AVAILABLE_PROVIDERS = ()
    return _AVAILABLE_PROVIDERS


_PROVIDER_LIBRARIES = {
    "CUDAExecutionProvider": ("libonnxruntime_providers_cuda.so",),
    "TensorrtExecutionProvider": ("libonnxruntime_providers_tensorrt.so",),
    "ROCMExecutionProvider": ("libonnxruntime_providers_rocm.so",),
    "MIGraphXExecutionProvider": ("libonnxruntime_providers_migraphx.so",),
    # Names differ between Ryzen AI releases.
    "VitisAIExecutionProvider": ("libvitisai_provider.so",
                                 "libonnxruntime_providers_vitisai.so"),
    "RyzenAIExecutionProvider": ("libryzenai_provider.so",
                                 "libonnxruntime_providers_ryzenai.so"),
}


def provider_library_present(provider):
    """Check a provider's shared object without importing onnxruntime.

    The web process must not pay the ORT import just to colour a dropdown.
    Provider plugins are separate ``.so`` files, so their presence answers
    "is this backend installed" accurately enough for the UI.
    """
    filenames = _PROVIDER_LIBRARIES.get(provider)
    if not filenames:
        return False
    roots = [
        "/usr/lib",
        "/usr/local/lib",
        "/lib/x86_64-linux-gnu",
        # Ryzen AI installers use versioned prefixes on Linux.
        "/opt/ryzen_ai/lib",
        "/opt/xilinx/xrt/lib",
    ]
    try:
        import importlib.util
        spec = importlib.util.find_spec("onnxruntime")
        if spec and spec.origin:
            roots.insert(0, os.path.join(os.path.dirname(spec.origin), "capi"))
    except Exception:
        pass
    npu_provider = provider in ("VitisAIExecutionProvider", "RyzenAIExecutionProvider")
    if npu_provider:
        config = vitis_config_path()
        if config:
            config_dir = os.path.dirname(config)
            roots.extend([config_dir, os.path.dirname(config_dir),
                          os.path.dirname(os.path.dirname(config_dir))])
    if any(glob.glob(os.path.join(root, filename + "*"))
           for filename in filenames for root in roots):
        return True
    # Versioned Ryzen AI trees (e.g. /opt/ryzen_ai/1.4.0/...) only need a
    # shallow walk; cap it so a huge /opt cannot stall the web request.
    if npu_provider:
        for filename in filenames:
            for pattern in ("/opt/ryzen_ai*/**/" + filename + "*",
                            "/opt/xilinx/**/" + filename + "*"):
                if glob.glob(pattern, recursive=True):
                    return True
    return False


def providers_for_device(device):
    """Provider chain for a device, without asking for an unbuilt provider.

    Passing an unavailable provider to ``InferenceSession`` raises instead of
    falling back, so an AMD appliance that requests ``rocm`` on a CPU-only
    ONNX Runtime wheel would fail to load the model at all.  Keep CPU last and
    drop anything this build cannot provide.
    """
    name = (device or "cpu").lower()
    available = available_providers()
    wanted = DEVICE_PROVIDERS.get(name, ())
    if not available:
        return ["CPUExecutionProvider"]
    if name in ("npu", "amd_npu"):
        npu_provider = next((provider for provider in
                             ("VitisAIExecutionProvider", "RyzenAIExecutionProvider")
                             if provider in available), None)
        if not npu_provider:
            _warn_vitis_missing("ONNX Runtime 未提供 VitisAI/RyzenAI provider")
        else:
            config = vitis_config_path()
            if not config:
                _warn_vitis_missing("未找到 vaip_config.json")
            else:
                npu_options = {
                    "config_file": config,
                    # VitisAI EP requires a writable cache_dir; without it the
                    # session fails instead of falling back to CPU.
                    "cache_dir": vitis_cache_dir(),
                }
                return [(npu_provider, npu_options),
                        "CPUExecutionProvider"]
        wanted = ()
    chain = [provider for provider in wanted if provider in available]
    if "CPUExecutionProvider" in available:
        chain.append("CPUExecutionProvider")
    return chain or list(available)


def vitis_config_path():
    """Locate the VitisAI EP config file shipped by the Ryzen AI stack."""
    global _VITIS_CONFIG, _VITIS_CONFIG_CHECKED
    if _VITIS_CONFIG_CHECKED:
        return _VITIS_CONFIG
    _VITIS_CONFIG_CHECKED = True
    candidates = []
    configured = str(os.environ.get("CHAOXI_VITIS_CONFIG") or "").strip()
    if configured:
        candidates.append(configured)
    # Appliance installs keep the config next to the project instead of
    # polluting /opt, so prefer a local copy when one was staged.
    for root in _project_roots():
        candidates.append(os.path.join(root, ".runtime", "vaip_config.json"))
        candidates.append(os.path.join(root, "static", "upload", "vaip_config.json"))
    candidates.extend([
        "/opt/ryzen_ai/vaip_config.json",
        "/opt/ryzen_ai/lib/vaip_config.json",
        "/usr/share/ryzen_ai/vaip_config.json",
        "/usr/local/share/vaip_config.json",
    ])
    for pattern in (
        "/opt/ryzen_ai*/**/vaip_config.json",
        "/opt/xilinx/**/vaip_config.json",
        "/usr/local/lib/**/vaip_config.json",
        "/usr/local/share/**/vaip_config.json",
    ):
        candidates.extend(glob.glob(pattern, recursive=True))
    _VITIS_CONFIG = next((path for path in candidates if os.path.isfile(path)), None)
    return _VITIS_CONFIG


def _project_roots():
    """Candidate project directories, cheapest first."""
    roots = []
    try:
        from django.conf import settings
        base_dir = getattr(settings, "BASE_DIR", None)
        if base_dir:
            roots.append(str(base_dir))
    except Exception:
        pass
    roots.append(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))))
    roots.append(os.getcwd())
    result = []
    for root in roots:
        normalized = os.path.abspath(root)
        if normalized not in result:
            result.append(normalized)
    return result


def vitis_cache_dir():
    """Directory where the VitisAI EP stores compiled xclbins.

    The provider refuses to create a session without ``cache_dir`` and the
    first model load triggers a long offline compile, so the cache must
    survive restarts.  ``CHAOXI_NPU_CACHE_DIR`` overrides the default.
    """
    configured = str(os.environ.get("CHAOXI_NPU_CACHE_DIR") or "").strip()
    if configured:
        directory = configured
    else:
        directory = os.path.join(_project_roots()[0], ".runtime", "npu_cache")
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as error:
        logger.warning("无法创建 NPU 缓存目录 %s: %s", directory, error)
    return directory


def _warn_vitis_missing(reason):
    global _VITIS_WARNED
    if _VITIS_WARNED:
        return
    _VITIS_WARNED = True
    logger.warning("NPU 请求已降级到 CPU：%s。请安装 AMD Ryzen AI 软件栈"
                   "（含 VitisAI provider 与 vaip_config.json），"
                   "或设置 CHAOXI_VITIS_CONFIG 指向配置文件。", reason)


def provider_chain_effective(device, providers):
    """True when the requested accelerator actually ended up in the session."""
    wanted = DEVICE_PROVIDERS.get((device or "cpu").lower(), ())
    if not wanted:
        return True
    active = [item[0] if isinstance(item, (tuple, list)) else item for item in (providers or ())]
    return any(provider in active for provider in wanted)


def device_label(device):
    return DEVICE_LABELS.get((device or "cpu").lower(), device or "CPU")


def is_amd_device(device):
    return (device or "").lower() in ("amd", "amd_gpu", "rocm", "migraphx", "npu", "amd_npu")


def session_options_for_device(options, device):
    if device == "dml":
        options.enable_mem_pattern = False
    return options


def _site_package_roots():
    roots = []
    try:
        roots.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        purelib = sysconfig.get_paths().get("purelib")
        if purelib:
            roots.append(purelib)
    except Exception:
        pass
    roots.extend(path for path in sys.path if path)
    result = []
    for root in roots:
        normalized = os.path.abspath(root)
        if normalized not in result:
            result.append(normalized)
    return result


def _nvidia_library_dirs():
    dirs = []
    for root in _site_package_roots():
        pattern = os.path.join(root, "nvidia", "*", "lib")
        for directory in glob.glob(pattern):
            if os.path.isdir(directory) and directory not in dirs:
                dirs.append(directory)
    return dirs


def _pick_versioned_library(directory, prefix):
    candidates = [
        path for path in glob.glob(os.path.join(directory, prefix + "*"))
        if os.path.isfile(path)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda path: (len(os.path.basename(path)), path), reverse=True)
    return candidates[0]


def _amd_library_dirs():
    dirs = []
    for directory in ("/opt/rocm/lib", "/opt/rocm/lib64", "/opt/rocm/hip/lib"):
        if os.path.isdir(directory) and directory not in dirs:
            dirs.append(directory)
    return dirs


_AMD_LIBRARY_PREFIXES = (
    "libhsa-runtime64.so",
    "libamdhip64.so",
    "libamd_comgr.so",
    "libhiprtc.so",
    "libmigraphx.so",
)


def _prepare_amd_runtime(dirs):
    """Make ROCm libraries visible before ORT dlopens its provider.

    ``LD_LIBRARY_PATH`` is captured by glibc when the process starts, so
    setting it after the interpreter is running does not affect ``dlopen``.
    The libraries must be loaded with ``RTLD_GLOBAL`` as well; otherwise the
    ROCM/MIGraphX provider fails to resolve its dependencies and ORT silently
    falls back to CPU.
    """
    existing = [path for path in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if path]
    merged = [path for path in dirs if path not in existing] + existing
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(merged)

    loaded, errors = [], []
    for directory in dirs:
        for prefix in _AMD_LIBRARY_PREFIXES:
            library = _pick_versioned_library(directory, prefix)
            if not library or library in loaded:
                continue
            try:
                ctypes.CDLL(library, mode=ctypes.RTLD_GLOBAL)
                loaded.append(library)
            except OSError as error:
                errors.append("%s: %s" % (library, error))
    result = {
        "prepared": bool(loaded),
        "reason": "loaded" if loaded else "rocm_library_preload_failed",
        "dirs": dirs,
        "loaded": [os.path.basename(path) for path in loaded],
        "errors": errors,
    }
    if loaded:
        logger.info("ONNX Runtime ROCm 运行时已预加载: %s", ", ".join(result["loaded"]))
    elif errors:
        logger.warning("ONNX Runtime ROCm 运行时预加载失败: %s", "; ".join(errors[:3]))
    return result


def prepare_ort_runtime(device=None, force=False):
    """Make CUDA/cuDNN libraries shipped in the Python environment visible to ORT.

    NVIDIA wheel packages place shared libraries under ``site-packages/nvidia``.
    The dynamic loader does not search those directories by default, which makes
    ``onnxruntime-gpu`` silently fall back to CPU even when CUDA works for
    PyTorch. Preloading with ``RTLD_GLOBAL`` keeps the fix effective in worker
    subprocesses without requiring callers to regenerate their shell startup.

    AMD packages live in ``/opt/rocm/lib`` instead.  ROCm does not need the
    CUDA preload, but its libraries still have to be on the loader path or the
    ROCM/MIGraphX provider disappears even though the GPU is healthy.
    """
    global _ORT_RUNTIME_PRELOADED
    device_name = (device or "").lower()
    if device_name not in ("cuda", "gpu", "0", "cuda:0", "tensorrt") and not force:
        if device_name in ("amd", "amd_gpu", "rocm", "migraphx", "npu", "amd_npu"):
            dirs = _amd_library_dirs()
            if not dirs:
                return {"prepared": False, "reason": "rocm_libraries_not_found"}
            return _prepare_amd_runtime(dirs)
        return {"prepared": False, "reason": "cpu"}
    if _ORT_RUNTIME_PRELOADED is not None and not force:
        return _ORT_RUNTIME_PRELOADED

    dirs = _nvidia_library_dirs()
    loaded = []
    errors = []
    if not dirs:
        result = {"prepared": False, "reason": "nvidia_libraries_not_found", "dirs": [], "loaded": []}
        if device_name in ("cuda", "gpu", "0", "cuda:0", "tensorrt"):
            _ORT_RUNTIME_PRELOADED = result
        return result

    try:
        existing = [path for path in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if path]
        merged = [path for path in dirs if path not in existing] + existing
        os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(merged)
    except Exception:
        pass

    for directory in dirs:
        if os.name == "nt":
            try:
                os.add_dll_directory(directory)
            except (AttributeError, OSError):
                pass
            continue
        for prefix in _NVIDIA_LIBRARY_PREFIXES:
            library = _pick_versioned_library(directory, prefix)
            if not library or library in loaded:
                continue
            try:
                ctypes.CDLL(library, mode=ctypes.RTLD_GLOBAL)
                loaded.append(library)
            except OSError as error:
                errors.append("%s: %s" % (library, error))

    result = {
        "prepared": bool(loaded),
        "reason": "loaded" if loaded else "no_library_loaded",
        "dirs": dirs,
        "loaded": [os.path.basename(path) for path in loaded],
        "errors": errors,
    }
    _ORT_RUNTIME_PRELOADED = result
    if loaded:
        logger.info("ONNX Runtime CUDA 运行时已预加载: %s", ", ".join(result["loaded"]))
    elif errors:
        logger.warning("ONNX Runtime CUDA 运行时预加载失败: %s", "; ".join(errors[:3]))
    return result
