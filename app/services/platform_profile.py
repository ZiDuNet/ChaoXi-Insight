"""Cross-platform deployment profiling.

One Linux image must run on NVIDIA (CUDA/NVDEC), AMD (ROCm/VAAPI/XDNA),
Rockchip (RKNN/MPP) and plain x86/ARM hosts.  Hardware detection used to be
spread across FFmpeg probing, GPU metrics and the engine factory; deployment
scripts need the same answer before Python dependencies are installed.

This module deliberately avoids Django imports so ``python -m`` can run it in
a fresh checkout and a management command can wrap it later.
"""
from __future__ import annotations

import glob
import json
import os
import platform
import shutil
import stat
import subprocess
from pathlib import Path


ZLM_PATHS = {
    "x86_64": "zlm/bin.x86.gcc9.4",
    "amd64": "zlm/bin.x86.gcc9.4",
    "aarch64": "zlm/bin.arm.gcc9.4",
    "arm64": "zlm/bin.arm.gcc9.4",
}

REQUIREMENTS = {
    "nvidia": "requirements-linux.txt",
    "amd": "requirements-linux.txt",
    "rockchip": "requirements-linux-arm64.txt",
    "cpu": "requirements-cpu.txt",
}


def project_root():
    return Path(__file__).resolve().parents[2]


def zlm_dir(arch=None):
    key = str(arch or platform.machine()).lower()
    return ZLM_PATHS.get(key, "")


def zlm_binary(arch=None):
    directory = zlm_dir(arch)
    return "%s/chaoxi_insight_zlm" % directory if directory else ""


def _exists(path):
    try:
        return Path(path).exists()
    except OSError:
        return False


def _first_glob(pattern):
    try:
        matches = sorted(glob.glob(pattern))
    except OSError:
        return ""
    return matches[0] if matches else ""


def _run(argv, timeout=4):
    try:
        result = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=timeout,
        )
        if result.returncode != 0:
            return ""
        return (result.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _inside_container():
    if _exists("/.dockerenv"):
        return True
    try:
        text = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in ("docker", "kubepods", "containerd", "podman"))


def _distro():
    values = {}
    try:
        for line in Path("/etc/os-release").read_text(
                encoding="utf-8", errors="ignore").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"')
    except OSError:
        pass
    return {
        "id": values.get("ID", ""),
        "version": values.get("VERSION_ID", ""),
        "pretty": values.get("PRETTY_NAME", ""),
    }


def _nvidia_info():
    if not shutil.which("nvidia-smi"):
        return {}
    output = _run([
        "nvidia-smi",
        "--query-gpu=name,driver_version,memory.total",
        "--format=csv,noheader,nounits",
    ])
    if not output:
        return {"present": True}
    first = [part.strip() for part in output.splitlines()[0].split(",")]
    return {
        "present": True,
        "name": first[0] if first else "",
        "driver": first[1] if len(first) > 1 else "",
        "memory_mb": first[2] if len(first) > 2 else "",
    }


def _amd_info():
    info = {"present": bool(_exists("/dev/kfd") or shutil.which("rocm-smi"))}
    if not info["present"]:
        return info
    info["kfd"] = _exists("/dev/kfd")
    output = _run(["rocm-smi", "--showproductname"], timeout=4)
    if output:
        for line in output.splitlines():
            if "Card series" in line or "Card model" in line:
                info["name"] = line.split(":", 1)[-1].strip()
                break
    render = _first_glob("/dev/dri/renderD*")
    if render:
        info["render_node"] = render
    try:
        vendor = Path("/sys/class/drm/%s/device/vendor" % os.path.basename(render)).read_text(
            encoding="utf-8", errors="ignore").strip().lower()
        if vendor:
            info["vendor_id"] = vendor
    except OSError:
        pass
    return info


def _rockchip_info():
    nodes = [
        node for node in (
            "/dev/rknpu", "/dev/rknpu0", "/dev/mpp_service",
        ) if _exists(node)
    ]
    return {
        "present": bool(nodes),
        "nodes": nodes,
        "librknnrt": bool(
            _first_glob("/usr/lib/librknnrt.so*")
            or _first_glob("/usr/local/lib/librknnrt.so*")
        ),
    }


def _intel_npu():
    return {
        "present": bool(_exists("/dev/accel/accel0") and not _exists("/dev/kfd")),
        "node": "/dev/accel/accel0" if _exists("/dev/accel/accel0") else "",
    }


def _detect_accelerator(nvidia, amd, rockchip):
    # Rockchip boards can expose a Mali GPU through /dev/dri; the RKNPU/MPP
    # nodes are the authoritative signal for the appliance profile.
    if rockchip.get("present"):
        return "rockchip"
    if nvidia.get("present"):
        return "nvidia"
    if amd.get("present"):
        return "amd"
    return "cpu"


def _ffmpeg_profile(ffmpeg_path, probe_ffmpeg):
    from app.analysis import ffmpeg_capabilities

    resolved = ffmpeg_capabilities.resolve_ffmpeg(ffmpeg_path)
    result = {
        "path": resolved,
        "probe": None,
    }
    if probe_ffmpeg:
        result["probe"] = ffmpeg_capabilities.probe(resolved, refresh=True)
    return result


def _decoder_for(accelerator, ffmpeg):
    probe = ffmpeg.get("probe") or {}
    preferred = str(probe.get("preferred") or "")
    if preferred:
        return preferred
    return {
        "nvidia": "nvidia-nvdec（未探测，需确认 FFmpeg 含 h264_cuvid）",
        "amd": "vaapi（未探测，需确认 /dev/dri/renderD*）",
        "rockchip": "rkmpp（未探测，需确认 h264_rkmpp）",
    }.get(accelerator, "cpu")


def detect_platform(ffmpeg_path=None, probe_ffmpeg=False, root=None):
    """Return a JSON-serialisable deployment profile."""
    root = Path(root) if root else project_root()
    arch = platform.machine().lower()
    nvidia = _nvidia_info()
    amd = _amd_info()
    rockchip = _rockchip_info()
    intel_npu = _intel_npu()
    accelerator = _detect_accelerator(nvidia, amd, rockchip)
    ffmpeg = _ffmpeg_profile(ffmpeg_path, probe_ffmpeg)

    npu = "none"
    npu_node = ""
    if rockchip.get("present"):
        npu = "rockchip-rknpu"
        npu_node = rockchip["nodes"][0] if rockchip.get("nodes") else ""
    elif accelerator == "amd" and _exists("/dev/accel/accel0"):
        npu = "amd-xdna"
        npu_node = "/dev/accel/accel0"
    elif intel_npu.get("present"):
        npu = "intel-npu"
        npu_node = intel_npu.get("node", "")

    profile = {
        "schema": 1,
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": arch,
            "distro": _distro(),
            "container": _inside_container(),
        },
        "accelerator": accelerator,
        "npu": npu,
        "npu_node": npu_node,
        "gpu": {
            "nvidia": nvidia,
            "amd": amd,
            "rockchip": rockchip,
        },
        "video": {
            "decoder": _decoder_for(accelerator, ffmpeg),
            "ffmpeg": ffmpeg,
            "vaapi_device": amd.get("render_node", ""),
        },
        "zlm": {
            "dir": zlm_dir(arch),
            "binary": zlm_binary(arch),
            "available": bool(zlm_binary(arch)
                              and (root / zlm_binary(arch)).exists()),
        },
        "requirements": REQUIREMENTS.get(accelerator, "requirements-linux.txt"),
        "docker_target": accelerator,
        "warnings": [],
    }
    if not profile["zlm"]["available"]:
        profile["warnings"].append(
            "当前架构没有内置 ZLM 二进制，请确认 zlm/ 目录或使用外部媒体服务"
        )
    if accelerator == "nvidia" and not nvidia.get("present"):
        profile["warnings"].append("命中 NVIDIA 配置但未检测到 nvidia-smi")
    if accelerator == "amd" and not amd.get("present"):
        profile["warnings"].append("命中 AMD 配置但未检测到 /dev/kfd 或 rocm-smi")
    if probe_ffmpeg and not (ffmpeg.get("probe") or {}).get("available"):
        profile["warnings"].append("FFmpeg 不可用或不可执行")
    return profile


def apply_config_profile(config_path, profile, root=None):
    """Normalise machine-specific paths in ``config.json``.

    Ports, secrets and user settings are left untouched.  Only paths that are
    known to be architecture-specific are rewritten.
    """
    root = Path(root) if root else project_root()
    path = Path(config_path).expanduser()
    if not path.is_absolute():
        path = root / path
    if not path.exists():
        raise FileNotFoundError(str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    zlm = zlm_dir(profile.get("os", {}).get("machine"))
    if zlm:
        data["mediaStartPath"] = "%s/chaoxi_insight_zlm" % zlm
        data["mediaStartConfigPath"] = "%s/config.ini" % zlm
    data["fontPath"] = "static/fonts/tsimhei.ttf"
    data["uploadDir"] = "static/upload"
    data["storageDir"] = "static/storage"
    if profile.get("accelerator") == "amd":
        gpu = (profile.get("gpu") or {}).get("amd") or {}
        if gpu.get("render_node") and not data.get("analysisVaapiDevice"):
            data["analysisVaapiDevice"] = gpu["render_node"]
    mode = stat.S_IMODE(path.stat().st_mode)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, mode)
    os.replace(temporary, path)
    return data


def env_values(profile):
    """Return deployment variables that are safe to persist."""
    return {
        "CHAOXI_PLATFORM": profile.get("accelerator", "cpu"),
        "CHAOXI_ARCH": profile.get("os", {}).get("machine", ""),
        "CHAOXI_NPU": profile.get("npu", "none"),
        "CHAOXI_VIDEO_DECODER": profile.get("video", {}).get("decoder", ""),
        "CHAOXI_ZLM_BINARY": profile.get("zlm", {}).get("binary", ""),
    }


if __name__ == "__main__":
    print(json.dumps(detect_platform(probe_ffmpeg=True), ensure_ascii=False, indent=2))
