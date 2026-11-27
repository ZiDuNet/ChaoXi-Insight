"""On-demand live AI preview API."""
import json
import os
import time

from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import render

from app.models import AlgorithmModel, BizAlgorithmModel, CameraGroup, StreamModel
from app.services.live_preview_service import DEFAULT_MAX_FPS, get_preview_manager
from app.utils.RequestUtils import request_scheme as _request_scheme
from app.views.ViewsBase import *

TASK_NAMES = {
    "detect": "目标检测",
    "segment": "实例分割",
    "pose": "姿态估计",
    "obb": "旋转框检测",
}
DEVICE_NAMES = {
    "cpu": "CPU",
    "cuda": "CUDA",
    "gpu": "GPU",
    "rocm": "AMD GPU (ROCm)",
    "migraphx": "AMD GPU (MIGraphX)",
    "npu": "NPU (AMD XDNA)",
    "tensorrt": "TensorRT",
    "dml": "DirectML",
}


def _parse_id(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if 0 <= number <= 999999999999999999 else 0


def _model_usable(model):
    if not (model and model.state == 1 and model.model_file
            and (model.task_type or "detect") not in ("reid", "classify")):
        return False
    try:
        from app.analysis.worker_pool import resolve_model_path
        model_path = resolve_model_path(model.model_file)
    except Exception:
        model_path = model.model_file
    return bool(model_path and os.path.isfile(model_path))


def _model_option(model, source, suffix=""):
    labels = []
    try:
        value = json.loads(model.labels or "[]")
        if isinstance(value, list):
            labels = [str(item) for item in value[:12]]
    except (TypeError, ValueError):
        pass
    return {
        "value": "%s:%s" % (source, model.pk),
        "model_id": model.pk,
        "name": model.name + suffix,
        "engine": model.inference_engine,
        "device": model.device,
        "device_name": DEVICE_NAMES.get(model.device, model.device),
        "task_type": model.task_type or "detect",
        "task_name": TASK_NAMES.get(model.task_type, model.task_type or "目标检测"),
        "labels": labels,
    }


def _preview_options():
    streams = []
    for stream in StreamModel.objects.select_related("camera_group").order_by(
            "camera_group__sort", "camera_group_id", "nickname", "id"):
        streams.append({
            "id": stream.pk,
            "code": stream.code,
            "name": stream.nickname or stream.name or stream.code,
            "app": stream.app,
            "stream_name": stream.name,
            "camera_group_id": stream.camera_group_id,
            "camera_group_name": stream.camera_group.name if stream.camera_group else "",
            "forward_state": int(stream.forward_state or 0),
            "analysis_decoder": stream.analysis_decoder or "auto",
        })

    direct = []
    for model in AlgorithmModel.objects.filter(state=1).order_by("name", "id"):
        if _model_usable(model):
            direct.append(_model_option(model, "model"))

    business = []
    for rule in BizAlgorithmModel.objects.select_related(
            "small_model", "detector_model").filter(state=1).order_by("name", "id"):
        if int(rule.flow_type or 0) == 2:
            continue
        model = rule.detector_model if int(rule.flow_type or 0) == 4 else rule.small_model
        if _model_usable(model):
            option = _model_option(model, "biz", " · %s" % rule.name)
            option["value"] = "biz:%s" % rule.pk
            option["biz_algorithm_id"] = rule.pk
            option["flow_type"] = int(rule.flow_type or 0)
            business.append(option)

    groups = list(CameraGroup.objects.filter(state=1).order_by("sort", "id").values("id", "name"))
    return {
        "streams": streams,
        "models": direct,
        "business_algorithms": business,
        "groups": groups,
        "limits": {
            "max_sessions": get_preview_manager().max_sessions,
            "max_per_user": get_preview_manager().max_per_user,
            "max_seconds": get_preview_manager().max_duration,
            "max_fps": DEFAULT_MAX_FPS,
        },
    }


def preview_page(request):
    embed = str(request.GET.get("embed") or "").strip().lower() in ("1", "true", "yes")
    context = {
        "preselected_stream_id": _parse_id(request.GET.get("stream_id")),
        "embed": embed,
    }
    return render(request, "app/stream/live.html", context)


def api_openPreviewOptions(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后使用实时 AI 预览"})
    try:
        return f_responseJson({
            "code": 1000,
            "msg": LANG_VIEWS_T(request, "msg_success"),
            "data": _preview_options(),
        })
    except Exception as error:
        return f_responseJson({"code": 0, "msg": str(error)})


def _resolve_preview_model(value):
    source, separator, raw_id = str(value or "").partition(":")
    if not separator:
        raise ValueError("请选择预览算法")
    source_id = _parse_id(raw_id)
    if source == "model":
        model = AlgorithmModel.objects.filter(pk=source_id).first()
        if model is None:
            raise ValueError("检测模型不存在")
    elif source == "biz":
        rule = BizAlgorithmModel.objects.select_related(
            "small_model", "detector_model").filter(pk=source_id).first()
        if rule is None:
            raise ValueError("业务算法不存在")
        if int(rule.flow_type or 0) == 2:
            raise ValueError("纯大模型算法没有可预览的检测框，请选择含检测小模型的算法")
        model = rule.detector_model if int(rule.flow_type or 0) == 4 else rule.small_model
        if model is None:
            raise ValueError("该业务算法未绑定检测模型")
    else:
        raise ValueError("不支持的预览算法类型")
    if not _model_usable(model):
        raise ValueError("所选模型未启用，或不是可输出检测框的任务")
    return model


def _play_urls(request, stream):
    request_ip = f_parseRequestIp(request)
    scheme = _request_scheme(request)
    host = request.get_host()
    return {
        "wsMp4Url": g_zlm.get_wsMp4Url(
            app=stream.app, name=stream.name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "wsFlvUrl": g_zlm.get_wsFlvUrl(
            app=stream.app, name=stream.name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "httpMp4Url": g_zlm.get_httpMp4Url(
            app=stream.app, name=stream.name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "httpFlvUrl": g_zlm.get_httpFlvUrl(
            app=stream.app, name=stream.name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
    }


def _preview_play_urls(request, name):
    """Playback addresses for the server-side H.264 preview stream."""
    request_ip = f_parseRequestIp(request)
    scheme = _request_scheme(request)
    host = request.get_host()
    return {
        "wsMp4Url": g_zlm.get_wsMp4Url(
            app="preview", name=name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "wsFlvUrl": g_zlm.get_wsFlvUrl(
            app="preview", name=name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "httpMp4Url": g_zlm.get_httpMp4Url(
            app="preview", name=name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
        "httpFlvUrl": g_zlm.get_httpFlvUrl(
            app="preview", name=name, request_ip=request_ip,
            request_scheme=scheme, request_host=host,
        ),
    }


def _ensure_stream_online(stream):
    media = g_zlm.getMediaInfo(app=stream.app, name=stream.name)
    if media:
        if stream.forward_state != 1:
            stream.forward_state = 1
            stream.save(update_fields=["forward_state"])
        return True, ""
    if stream.pull_stream_type in (31, 32):
        return False, "被动推流摄像头尚未推流，请先让设备开始推流"
    try:
        from app.utils.GlobalUtils import GlobalUtils
        ok, message = GlobalUtils.addStreamProxy(stream)
    except Exception as error:
        return False, str(error)
    if ok:
        stream.forward_state = 1
        stream.save(update_fields=["forward_state"])
        time.sleep(0.35)
        return True, "正在打开摄像头视频流"
    # addStreamProxy 返回“已存在”时，getMediaInfo 可能正处在代理刚创建、
    # 媒体信息尚未就绪的短暂窗口。再核对一次，避免把已在线的摄像头误判为离线。
    for _ in range(3):
        time.sleep(0.2)
        if g_zlm.getMediaInfo(app=stream.app, name=stream.name):
            stream.forward_state = 1
            stream.save(update_fields=["forward_state"])
            return True, "摄像头视频流已就绪"
    return False, message or "摄像头拉流失败"


def api_openPreviewStart(request):
    if request.method != "POST" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后使用实时 AI 预览"})
    params = f_parsePostParams(request)
    try:
        stream_id = _parse_id(params.get("stream_id"))
        stream = StreamModel.objects.select_related("camera_group").filter(pk=stream_id).first()
        if stream is None:
            raise ValueError("摄像头不存在")
        model = _resolve_preview_model(params.get("algorithm"))
        model_path = None
        try:
            from app.analysis.worker_pool import resolve_model_path
            model_path = resolve_model_path(model.model_file)
        except Exception:
            model_path = model.model_file
        if not model_path or not os.path.isfile(model_path):
            raise ValueError("模型文件不存在，请先重新上传模型")

        online, message = _ensure_stream_online(stream)
        if not online:
            raise ValueError("摄像头不在线：%s" % message)
        from app.services.live_preview_service import algorithm_spec
        manager = get_preview_manager()
        session = manager.start(
            f_sessionReadUserId(request), stream, algorithm_spec(model),
            fps=params.get("fps", 2), duration=params.get("duration", 120),
        )
        publish = dict(session.get("publish") or {})
        play = {"mode": publish.get("mode") or "mjpeg", "url": "", "urls": {}}
        if play["mode"] == "h264" and publish.get("name"):
            urls = _preview_play_urls(request, publish["name"])
            play["urls"] = urls
            play["url"] = (urls["wsMp4Url"] or urls["httpMp4Url"]
                           or urls["wsFlvUrl"] or urls["httpFlvUrl"] or "")
            if not play["url"]:
                # No browser-reachable ZLM address: fall back to MJPEG instead
                # of showing a black player forever.
                play["mode"] = "mjpeg"
                publish["mode"] = "mjpeg"
                publish["reason"] = "未获取到可播放的 ZLM 地址，已回退 MJPEG"
                manager.set_publish_mode(
                    session.get("session_id"), "mjpeg", publish["reason"])
        session["publish"] = publish
        session["play"] = play
        session["stream"] = {
            "id": stream.pk,
            "code": stream.code,
            "name": stream.nickname or stream.name,
            "app": stream.app,
            "stream_name": stream.name,
            "camera_group_name": stream.camera_group.name if stream.camera_group else "",
        }
        return f_responseJson({
            "code": 1000,
            "msg": message or "实时预览已启动",
            "data": session,
        })
    except ValueError as error:
        return f_responseJson({"code": 0, "msg": str(error)})
    except Exception as error:
        g_logger.exception("PreviewView.start() failed: %s", error)
        return f_responseJson({"code": 0, "msg": "实时预览启动失败：%s" % error})


def api_openPreviewPoll(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后使用实时 AI 预览"})
    session_id = str(request.GET.get("session_id", "")).strip()
    if not session_id:
        return f_responseJson({"code": 0, "msg": "缺少预览会话 ID"})
    data = get_preview_manager().poll(f_sessionReadUserId(request), session_id)
    if data is None:
        return f_responseJson({"code": 0, "msg": "预览会话不存在或已结束", "ended": True})
    return f_responseJson({"code": 1000, "msg": "", "data": data})


def api_openPreviewStop(request):
    if request.method != "POST" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后使用实时 AI 预览"})
    params = f_parsePostParams(request)
    session_id = str(params.get("session_id", "")).strip()
    ok = get_preview_manager().stop(f_sessionReadUserId(request), session_id)
    return f_responseJson({"code": 1000 if ok else 0, "msg": "预览已停止" if ok else "预览会话不存在"})


def api_openPreviewStream(request):
    """Serve the annotated preview as a single-clock MJPEG stream.

    Boxes are painted onto the decoded frame before encoding, so the browser
    shows picture and detections from the same instant instead of overlaying
    fresh results onto a video that is still buffering.
    """
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse("forbidden", status=403, content_type="text/plain; charset=utf-8")
    session_id = str(request.GET.get("session_id", "")).strip()
    if not session_id:
        return HttpResponse("missing session", status=400, content_type="text/plain; charset=utf-8")
    boundary = "chaoxipreview"
    response = StreamingHttpResponse(
        get_preview_manager().jpeg_feed(f_sessionReadUserId(request), session_id, boundary),
        content_type="multipart/x-mixed-replace; boundary=%s" % boundary,
    )
    response["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response["Pragma"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    # Declaring identity also stops GZipMiddleware from compressing every
    # frame separately, which buffers the stream and burns CPU per frame.
    response["Content-Encoding"] = "identity"
    return response
