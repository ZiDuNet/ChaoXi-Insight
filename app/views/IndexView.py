from app.views.ViewsBase import *
from app.models import *
from django.shortcuts import redirect, render
from app.utils.OSSystem import OSSystem
from framework.settings import (
    PROJECT_UA,
    PROJECT_VERSION,
    PROJECT_FLAG,
    PROJECT_BUILT,
    PROJECT_ADMIN_START_TIMESTAMP,
)


def _gpu_util(field):
    """Read one utilisation counter from the OS GPU list.

    The AMD snapshot carries capability flags, not live usage, so the numbers
    come from GpuInfo (sysfs/rocm-smi) which is refreshed on every poll.
    """
    try:
        from app.utils.GpuInfo import get_gpu_info
        for item in get_gpu_info() or []:
            value = item.get(field)
            if value is not None:
                return round(float(value), 1)
    except Exception:
        pass
    return None



def index(request):
    """The vendored console is the only dashboard.

    ``/`` used to render the legacy dashboard with a second navigation tree.
    Keeping both entry points made the product look like two systems, so the
    root now hands users to the console and the legacy page stays available
    only through its direct compatibility URL.
    """
    return redirect("/console#/home")


def api_openIndex(request):
    # highcharts 例子 https://www.highcharts.com.cn/demo/highcharts/dynamic-update
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")

    appInfo = {}
    osInfo = {}

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            # params = f_parseGetParams(request)
            appInfo = {
                "project_ua": PROJECT_UA,
                "project_version": PROJECT_VERSION,
                "project_flag": PROJECT_FLAG,
                "project_built": PROJECT_BUILT,
                "start_timestamp": PROJECT_ADMIN_START_TIMESTAMP
            }
            osSystem = OSSystem()
            osInfo = osSystem.getOSInfo(
                spend_date_fmt=LANG_VIEWS_T(request, "syscfg_spend_date_fmt"),
                include_gpu=False,
            )

            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "osInfo": osInfo,
        "appInfo": appInfo
    }
    return f_responseJson(res)


def api_openGpuInfo(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    os_gpus = []
    amd = {}

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.utils.GpuInfo import get_gpu_info
                from app.analysis.engines.amd_capabilities import probe_amd_accelerators
                os_gpus = get_gpu_info()
                amd = probe_amd_accelerators()
            except Exception:
                os_gpus = []
            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    return f_responseJson({
        "code": 1000 if ret else 0,
        "msg": msg,
        "os_gpus": os_gpus,
        "amd": amd,
    })


def api_openMediaStatus(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.utils.MediaServerManager import get_media_server_manager
                data = get_media_server_manager().status()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openMediaControl(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            action = str(params.get("action", "")).strip().lower()
            try:
                from app.utils.MediaServerManager import get_media_server_manager
                mgr = get_media_server_manager()
                if action == "start":
                    ret, msg = mgr.start()
                elif action == "stop":
                    ret, msg = mgr.stop()
                elif action == "restart":
                    ret, msg = mgr.restart()
                else:
                    msg = LANG_VIEWS_T(request, "msg_invalid_parameter")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


_DECODER_LABELS = {
    "vaapi": "VAAPI（GPU 硬解）",
    "cuda": "NVDEC（GPU 硬解）",
    "v4l2m2m": "V4L2 M2M（硬解）",
    "cpu": "软件解码（CPU）",
    "": "未解码",
}

_DEVICE_LABELS = {
    "cpu": "CPU",
    "cuda": "CUDA",
    "rocm": "AMD GPU (ROCm)",
    "migraphx": "AMD GPU (MIGraphX)",
    "npu": "NPU (AMD XDNA)",
    "dml": "DirectML",
    "tensorrt": "TensorRT",
    "gpu": "GPU",
}

_ENGINE_LABELS = {
    "yolo_pytorch": "Yolo-PyTorch",
    "onnxruntime": "OnnxRuntime",
    "openvino": "OpenVINO",
    "dfine": "D-FINE",
    "reid_onnx": "ReID",
}


def api_openLoad(request):
    """首页「谁在用什么」：每路视频的解码方式与每个模型的推理设备。

    首页原来只有 CPU/GPU 百分比，运维看不出「显卡忙」是解码占的还是推理占的、
    NPU 又被谁占着。这里按归属拆开：解码按流给出实际解码器，推理按模型给出
    引擎与设备，并且和 /index/openGpuInfo 的占用率配合看。
    """
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg})

    data = {"decode": {"summary": {}, "streams": []},
            "inference": {"summary": {}, "models": []},
            "accelerators": {}}
    try:
        from app.views.ControlView import build_analysis_status_data
        from app.analysis.engines.amd_capabilities import probe_amd_accelerators

        analysis = build_analysis_status_data(lite=True)
        running = list(analysis.get("running_streams") or [])
        inference_config = analysis.get("inference_config") or {}
        scheduler = analysis.get("inference_scheduler") or {}
        outcomes = scheduler.get("outcomes") or {}

        stream_ids = []
        for item in running:
            try:
                stream_ids.append(int(item.get("stream_id")))
            except (TypeError, ValueError):
                continue
        names = {}
        if stream_ids:
            # 现场给流起的是 nickname（如"办公室"），name 往往是设备 ID；
            # 首页要能一眼认出是哪路，优先用昵称。
            names = {row["id"]: (row.get("camera_name") or row.get("nickname")
                                 or row.get("name") or str(row["id"]))
                     for row in StreamModel.objects.filter(id__in=stream_ids).values(
                         "id", "name", "nickname", "camera_name")}

        decode_counts = {"vaapi": 0, "cuda": 0, "v4l2m2m": 0, "cpu": 0, "": 0}
        analysis_fps_total = 0.0
        for item in running:
            decoder_info = item.get("decoder") or {}
            decoder = str(decoder_info.get("decoder_active")
                          or decoder_info.get("decoder_resolved") or "").lower()
            if decoder not in decode_counts:
                decoder = "cpu" if decoder else ""
            decode_counts[decoder] += 1
            sid = item.get("stream_id")
            try:
                analysis_fps = float(item.get("analysis_fps") or 0)
            except (TypeError, ValueError):
                analysis_fps = 0.0
            analysis_fps_total += analysis_fps
            size = decoder_info.get("source_size") or item.get("source_size") or []
            data["decode"]["streams"].append({
                "stream_id": sid,
                "name": names.get(int(sid)) if sid is not None else "",
                "size": size,
                "decoder": decoder,
                "decoder_label": _DECODER_LABELS.get(decoder, decoder or "-"),
                "decode_fps": item.get("decode_fps"),
                "source_fps": item.get("source_fps"),
                "analysis_fps": round(analysis_fps, 2),
                "health": item.get("stream_health"),
            })
        data["decode"]["summary"] = {
            "total": len(running),
            "analysis_fps": round(analysis_fps_total, 2),
            **decode_counts,
        }

        # 模型归属：从每路的 detectors 反查模型配置，避免再猜一遍绑定关系。
        model_streams = {}
        for item in running:
            sid = item.get("stream_id")
            for detector in (item.get("detectors") or []):
                algorithm_id = detector.get("algorithm_id")
                if algorithm_id is None:
                    continue
                model_streams.setdefault(int(algorithm_id), []).append(
                    names.get(int(sid)) if sid is not None else str(sid))

        algorithms = {}
        if model_streams:
            algorithms = {row["id"]: row for row in AlgorithmModel.objects.filter(
                id__in=list(model_streams)).values(
                    "id", "name", "inference_engine", "device", "task_type")}

        snapshot = probe_amd_accelerators() or {}
        gpu = snapshot.get("gpu") or {}
        torch_rocm = bool(gpu.get("torch_rocm"))
        for algorithm_id, stream_names in sorted(model_streams.items()):
            row = algorithms.get(algorithm_id)
            if not row:
                continue
            engine = (row.get("inference_engine") or "").lower()
            device = (row.get("device") or "cpu").lower()
            device_label = _DEVICE_LABELS.get(device, device or "-")
            # ROCm 版 PyTorch 把 HIP 暴露成 CUDA，历史 cuda 配置实际在 AMD GPU 上。
            if device == "cuda" and engine == "yolo_pytorch" and torch_rocm:
                device_label = "AMD GPU (ROCm)"
                device = "rocm"
            data["inference"]["models"].append({
                "id": algorithm_id,
                "name": row.get("name") or "",
                "engine": engine,
                "engine_label": _ENGINE_LABELS.get(engine, engine or "-"),
                "device": device,
                "device_label": device_label,
                "task_type": row.get("task_type") or "detect",
                "streams": stream_names,
                "stream_count": len(stream_names),
            })
        data["inference"]["summary"] = {
            "models": len(data["inference"]["models"]),
            "workers": int(inference_config.get("workers") or 0),
            "workers_alive": int(analysis.get("inference_workers_alive") or 0),
            "backlog": (int(analysis.get("inference_request_backlog") or 0)
                        + int(analysis.get("inference_response_backlog") or 0)),
            "batch_size": int(inference_config.get("batch_size") or 0),
            # 累计成功次数，前端按两次轮询的差值算"次/秒"，
            # 让运维能看出推理确实在跑（大模型 2fps 时 GPU 利用率只有几个百分点）。
            "ok_total": int((outcomes or {}).get("ok") or 0),
        }
        data["accelerators"] = {
            "gpu": {"present": bool(gpu.get("present")), "gfx": gpu.get("gfx") or "",
                    "torch_rocm": torch_rocm,
                    "ort_rocm": bool(gpu.get("ort_rocm")),
                    # GFX (compute) and VCN (video decode) are separate blocks;
                    # decode-heavy sites show ~2% on GFX while VCN is saturated.
                    "gfx_util_percent": _gpu_util("util_percent"),
                    "vcn_util_percent": _gpu_util("vcn_util_percent")},
            "npu": {"present": bool((snapshot.get("npu") or {}).get("present"))},
        }
        return f_responseJson({"code": 1000, "msg": LANG_VIEWS_T(request, "msg_success"),
                               "data": data})
    except Exception as exc:
        import logging
        logging.getLogger("app").exception("openLoad failed: %s", exc)
        return f_responseJson({"code": 0, "msg": str(exc), "data": data})


def api_openTopMetrics(request):
    """顶栏实时指标：主机网速、解码帧率、推理吞吐（图片/秒）。

    轻量接口，前端每 2 秒轮询一次；聚合结果在 services.top_metrics 内缓存 1.5 秒。
    """
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg})
    try:
        from app.services.top_metrics import collect

        data = collect()
        return f_responseJson({"code": 1000, "msg": LANG_VIEWS_T(request, "msg_success"),
                               "data": data})
    except Exception as exc:
        import logging
        logging.getLogger("app").exception("openTopMetrics failed: %s", exc)
        return f_responseJson({
            "code": 0,
            "msg": str(exc),
            "data": {
                "net": {"rx_bps": None, "tx_bps": None, "available": False},
                "decode": {"fps": 0.0, "streams": 0},
                "analysis": {"fps": 0.0},
                "inference": {"img_per_sec": None, "source": "analysis", "models": 0,
                              "workers": 0, "workers_alive": 0, "backlog": 0,
                              "degraded": False},
            },
        })


def _resolve_engines(instances):
    """把分析实例折算成引擎名：优先真实引擎，共享池场景回退到设备类型。"""
    engines = set()
    for item in instances:
        name = str((item or {}).get("engine") or "").strip().upper()
        if name and name not in ("REMOTE_POOL", "REMOTE"):
            engines.add(name)
    if not engines:
        for item in instances:
            device = str((item or {}).get("device") or "").strip().upper()
            if device:
                engines.add(device.split(":")[0])
    # cuda / gpu 是同一类加速器，避免出现「CUDA / GPU」
    if "CUDA" in engines:
        engines.discard("GPU")
    return sorted(engines)


def api_openHealth(request):
    """首页 AI 运行健康度：聚合分析、队列、报警、通知和录像保留。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg})

    try:
        from datetime import timedelta
        from django.db.models import Count, Max, Sum
        from django.utils import timezone
        from app.models import AlarmModel, RecordingModel
        from app.views.ControlView import build_analysis_status_data
        from app.services.alarm_delivery import delivery_counts
        from app.services.alarm_retention import retention_status

        analysis = build_analysis_status_data(lite=True)
        running = list(analysis.get("running_streams") or [])
        healthy = sum(1 for item in running if item.get("healthy"))
        scheduler = analysis.get("inference_scheduler") or {}
        engines = _resolve_engines(analysis.get("engine_instances") or [])
        if not engines:
            # Workflow-only deployments have no legacy detector instances; the
            # shared inference scheduler still knows which backend is resident.
            engines = sorted({str(item.get("backend") or "").strip().upper()
                              for item in (scheduler.get("models") or [])
                              if str(item.get("backend") or "").strip()})
        request_backlog = int(analysis.get("inference_request_backlog") or 0)
        response_backlog = int(analysis.get("inference_response_backlog") or 0)
        model_backlog = int(scheduler.get("pending_models") or 0)
        deliveries = delivery_counts()

        now = timezone.now()
        local_now = timezone.localtime(now) if timezone.is_aware(now) else now
        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        if timezone.is_aware(today_start) and not timezone.is_aware(now):
            today_start = today_start.replace(tzinfo=None)
        alarm_base = AlarmModel.objects.exclude(verification_status="rejected")
        today_alarms = alarm_base.filter(timestamp__gte=today_start).count()
        last_24h_alarms = alarm_base.filter(timestamp__gte=now - timedelta(hours=24)).count()
        last_hour_alarms = alarm_base.filter(timestamp__gte=now - timedelta(hours=1)).count()

        recent_alarms = []
        for item in alarm_base.select_related("stream").order_by("-timestamp")[:5]:
            meta = {}
            try:
                import json as _json
                meta = _json.loads(item.metadata or "{}")
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            stamp = item.timestamp
            try:
                stamp = timezone.localtime(stamp)
            except Exception:
                pass
            recent_alarms.append({
                "id": item.pk,
                "time": stamp.strftime("%H:%M:%S") if hasattr(stamp, "strftime") else "",
                "stream": (item.stream.nickname if item.stream else "") or "",
                "label": meta.get("label") or meta.get("biz_algorithm_name") or "",
                "zone": meta.get("zone_name") or "",
                "type": item.event_type or "",
            })

        recording = RecordingModel.objects.aggregate(
            total_bytes=Sum("file_size"), segments=Count("pk"), latest=Max("end_time"),
        )
        retention = retention_status()
        watchdog = analysis.get("watchdog") or {}
        try:
            from app.services.runtime_status import all_status as runtime_all_status
            runtime_items = runtime_all_status()
        except Exception:
            runtime_items = []
        runtime_summary = {
            "total": len(runtime_items),
            "online": sum(1 for item in runtime_items if item.get("online")),
            "offline": sum(1 for item in runtime_items if not item.get("online")),
            "analysing": sum(1 for item in runtime_items if item.get("analysis_running")),
            "configured": sum(1 for item in runtime_items if item.get("zone_count")),
            "degraded": sum(1 for item in runtime_items
                            if item.get("state") in ("degraded", "limited", "stalled")),
            "unconfigured": sum(1 for item in runtime_items
                                if item.get("state") == "unconfigured"),
        }
        runtime_issues = [
            {
                "stream_id": item.get("stream_id"),
                "name": item.get("name"),
                "state": item.get("state"),
                "state_label": item.get("state_label"),
                "reason": item.get("reason"),
                "stalled_sec": item.get("stalled_sec"),
                "zone_count": item.get("zone_count"),
            }
            for item in runtime_items
            if item.get("state") in ("stalled", "degraded", "limited", "offline")
            or (item.get("state") == "stopped" and item.get("zone_count"))
        ][:12]
        data = {
            "generated_at": now.isoformat(),
            "runtime": runtime_summary,
            "runtime_issues": runtime_issues,
            "analysis": {
                "running": len(running),
                "healthy": healthy,
                "unhealthy": max(0, len(running) - healthy),
                "total_streams": int(analysis.get("total_streams") or 0),
                "degraded": bool(analysis.get("inference_degraded")),
                "runtime_error": analysis.get("runtime_error") or "",
                "fps_avg": analysis.get("analysis_fps_avg") or 0,
            },
            "inference": {
                "workers": int(analysis.get("inference_workers_config")
                               or (analysis.get("inference_config") or {}).get("workers") or 0),
                "workers_alive": int(analysis.get("inference_workers_alive") or 0),
                "workers_effective": analysis.get("inference_workers_effective"),
                "backlog": model_backlog + request_backlog + response_backlog,
                "model_backlog": model_backlog,
                "shed": int(analysis.get("inference_shed") or 0),
                "memory_mb": analysis.get("inference_memory_mb"),
                "vram_free_mb": analysis.get("inference_vram_free_mb"),
                "models": int(analysis.get("engine_instance_total") or 0),
                "engines": engines,
                "fps_total": round(sum(float(r.get("analysis_fps") or 0) for r in running), 1),
                "timeout": int(analysis.get("inference_timeout_count") or 0),
                "stalled": len(analysis.get("inference_stalled_models") or []),
            },
            "recovery": {
                "watchdog_running": bool(watchdog.get("running")),
                "last_pass": watchdog.get("last_pass"),
                "started": int(watchdog.get("recovered") or 0),
                "restarted": int(watchdog.get("restarted") or 0),
                "proxy_restored": int(watchdog.get("proxy_restored") or 0),
                "errors": int(watchdog.get("errors") or 0),
                "reconnecting": sum(
                    1 for item in running
                    if str(item.get("stream_health") or "") in ("disconnected", "reconnecting")
                ),
            },
            "alarms": {
                "today": today_alarms,
                "last_24h": last_24h_alarms,
                "last_hour": last_hour_alarms,
                "delivery": deliveries,
                "failed": int(deliveries.get("failed") or 0),
                "retrying": int(deliveries.get("retrying") or 0)
                            + int(deliveries.get("pending") or 0),
                "recent": recent_alarms,
            },
            "recording": {
                "segments": int(recording.get("segments") or 0),
                "bytes": int(recording.get("total_bytes") or 0),
                "latest": recording.get("latest").isoformat() if recording.get("latest") else None,
                "enabled": bool(getattr(g_config, "recordingEnabled", False)),
            },
            "alarm_retention": retention,
        }
        ret = True
        msg = LANG_VIEWS_T(request, "msg_success")
    except Exception as exc:
        msg = str(exc)
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def forbidden(request):
    context = {}
    return render(request, 'app/forbidden.html', context)

def api_openSwitchLang(request):
    from app.utils.LanguageUtils import LANG_UI_DICT

    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            lang = params.get('lang')
            
            if not lang:
                msg = LANG_VIEWS_T(request, "index_lang_param_required")
            elif lang not in LANG_UI_DICT:
                available = list(LANG_UI_DICT.keys())
                msg = LANG_VIEWS_T(request, "index_lang_not_supported") % (lang, str(available))
            else:
                request.session['lang'] = lang
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    return f_responseJson(res)
