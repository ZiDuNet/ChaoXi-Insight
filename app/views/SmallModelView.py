"""小模型管理 Web 层

页面：/smallmodel/index
API：
- /smallmodel/openIndex            GET 列表
- /smallmodel/openAdd              POST 新增
- /smallmodel/openEdit             POST 编辑
- /smallmodel/openDel              POST 删除
- /smallmodel/openUploadModel      POST(multipart) 上传模型文件
- /smallmodel/openProbe            POST 探测模型 shape/labels
- /smallmodel/openEngines          GET 本机可用引擎列表
- /smallmodel/openDetectors        GET ReID 测试可选检测小模型列表
- /smallmodel/openSetActive        POST 设为默认算法
- /smallmodel/openAssignStreams    POST 把算法分配给多个摄像头
"""
import os
import json
import uuid
import logging

from app.views.ViewsBase import *
from app.utils.Utils import buildPageLabels
from django.shortcuts import render
from django.http import HttpResponse
from django.db import transaction

from app.models import StreamModel, AlgorithmModel, ModelRevision
from app.services.model_revisions import capture_revision, rollback_revision

logger = logging.getLogger(__name__)


_PROVIDER_LABELS = {
    "CUDAExecutionProvider": "CUDA",
    "ROCMExecutionProvider": "ROCm",
    "VitisAIExecutionProvider": "NPU",
    "RyzenAIExecutionProvider": "NPU",
    "MIGraphXExecutionProvider": "MIGraphX",
    "OpenVINOExecutionProvider": "OpenVINO",
    "DmlExecutionProvider": "DirectML",
    "TensorrtExecutionProvider": "TensorRT",
    "CPUExecutionProvider": "CPU",
}


def _runtime_effective_device(providers):
    """Which accelerator actually executes the model, given its ORT providers.

    A requested NPU still reports ``VitisAIExecutionProvider`` in the provider
    list even when the FP32 graph is partitioned entirely back to CPU, so the
    provider name alone is not proof of acceleration.  Report the first
    non-CPU provider, else CPU.
    """
    for provider in providers or ():
        name = provider[0] if isinstance(provider, (tuple, list)) else provider
        if name and name != "CPUExecutionProvider":
            return name, _PROVIDER_LABELS.get(name, name)
    if providers:
        return "CPUExecutionProvider", "CPU"
    return "", ""


def _engine_effective_device(backend, requested):
    """Resolve the device a non-ORT model really executes on.

    Two traps this covers: a ROCm PyTorch build surfaces HIP as ``cuda``, so a
    historical ``cuda`` config does run on the AMD GPU; and OpenVINO's GPU/NPU
    plugins are enumerated by the runtime itself, so a GPU that OpenVINO did
    not detect must report a CPU fallback instead of pretending to accelerate.
    """
    backend = (backend or "").lower()
    requested = (requested or "cpu").lower()
    if requested in ("cpu", ""):
        return "cpu", "CPU", False
    if backend == "openvino":
        # Ask the installed runtime which devices it can actually target;
        # recent releases drive non-Intel GPUs, so a host-vendor rule is wrong.
        try:
            from app.analysis.engines.factory import _openvino_devices
            available = _openvino_devices()
        except Exception:
            available = None
        if available is None:
            available = ["CPU"]
        wanted = "NPU" if requested == "npu" else "GPU"
        if any(item == wanted or item.startswith(wanted + ".")
               for item in available):
            return requested, wanted, False
        return "cpu", "CPU", True
    try:
        from app.analysis.engines.factory import _torch_rocm_build, _torch_cuda_build
        if _torch_rocm_build():
            # HIP is presented as ``cuda`` by the ROCm wheel, so both names
            # address the same AMD GPU.
            label = "AMD GPU (ROCm)" if requested in ("cuda", "rocm") else requested.upper()
            return requested, label, False
        if _torch_cuda_build() and requested in ("cuda", "tensorrt"):
            return requested, requested.upper(), False
    except Exception:
        pass
    return "cpu", "CPU", True


def _runtime_device_map():
    """Model file -> what the inference pool actually resolved at runtime.

    Best effort: when the shared pool is disabled or still warming up this
    returns nothing, and the caller falls back to the configured device.
    """
    mapping = {}
    try:
        from app.analysis.manager import AnalysisManager
        from app.utils.GlobalUtils import g_config
        if not getattr(g_config, "analysisSharedInference", False):
            return mapping
        manager = AnalysisManager()
        status = manager.inference_status() or {}
        scheduler = status.get("scheduler") or {}
        for worker_id, models in (scheduler.get("placements") or {}).items():
            for model in models or ():
                artifact = model.get("artifact") or ""
                if not artifact:
                    continue
                providers = model.get("providers") or []
                backend = (model.get("backend") or "").lower()
                requested = model.get("requested_device") or ""
                if providers:
                    provider, label = _runtime_effective_device(providers)
                    fallback = bool(model.get("provider_fallback"))
                else:
                    # PyTorch / OpenVINO engines do not report ORT providers.
                    provider, label, fallback = _engine_effective_device(backend, requested)
                mapping.setdefault(artifact, {
                    "backend": backend,
                    "requested_device": requested,
                    "providers": providers,
                    "effective_provider": provider,
                    "effective_label": label,
                    "provider_fallback": fallback,
                })
    except Exception as exc:
        logger.debug("读取推理运行时设备失败: %s", exc)
    return mapping


def _algo_to_dict(a, include_streams=False, runtime_devices=None):
    labels = a.labels or '[]'
    try:
        labels_list = json.loads(labels) if isinstance(labels, str) else labels
    except Exception:
        labels_list = []
    d = {
        "id": a.id,
        "name": a.name,
        "algorithm_type": a.algorithm_type,
        "task_type": a.task_type,
        "inference_engine": a.inference_engine,
        "device": a.device,
        "model_file": a.model_file,
        "model_file_size": a.model_file_size,
        "input_width": a.input_width,
        "input_height": a.input_height,
        "conf_threshold": a.conf_threshold,
        "iou_threshold": a.iou_threshold,
        "labels": labels_list,
        "is_default": a.is_default,
        "state": a.state,
        "create_time": str(a.create_time),
        "stream_count": a.streams.count() if include_streams else 0,
    }
    # 配置的设备和实际执行的设备可能不一致：VitisAI 会接管 FP32 图的
    # provider 列表，但整图仍被切回 CPU。把运行时结果单独暴露，前端才能
    # 区分「选了 NPU」和「真的在 NPU 上跑」。
    if runtime_devices:
        runtime = runtime_devices.get(os.path.basename(a.model_file or ""))
        if runtime:
            d["runtime"] = runtime
    return d


def _algo_parse_page_params(request, default_ps=10):
    page = request.GET.get('p', 1)
    page_size = request.GET.get('ps', default_ps)
    try:
        page = int(page)
        if page < 1:
            page = 1
    except Exception:
        page = 1
    try:
        page_size = int(page_size)
        if page_size < 1:
            page_size = default_ps
        elif page_size > 100:
            page_size = 100
    except Exception:
        page_size = default_ps
    return page, page_size


def _algo_build_page_data(request, page, page_size, count):
    page_num = int(count / page_size)
    if count % page_size > 0:
        page_num += 1
    if page_num < 1:
        page_num = 1
    if page > page_num:
        page = page_num
    page_labels = buildPageLabels(page=page, page_num=page_num, lang=f_parseRequestLang(request))
    return {
        "page": page,
        "page_size": page_size,
        "page_num": page_num,
        "count": count,
        "pageLabels": page_labels,
    }


def smallmodel_openIndex(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    page_data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            page, page_size = _algo_parse_page_params(request, default_ps=10)
            qs = AlgorithmModel.objects.all().order_by('-id')
            engine = params.get('engine', '').strip()
            if engine:
                qs = qs.filter(inference_engine=engine)
            state = params.get('state', '').strip()
            if state != '':
                qs = qs.filter(state=int(state))
            count = qs.count()
            skip = (page - 1) * page_size
            runtime_devices = _runtime_device_map()
            data = [_algo_to_dict(a, include_streams=True, runtime_devices=runtime_devices)
                    for a in qs[skip:skip + page_size]]
            page_data = _algo_build_page_data(request, page, page_size, count)
            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data, "pageData": page_data})


def _apply_algo_rules(fields):
    """按任务类型规范化字段（ReID 仅 OnnxRuntime + OSNet）。"""
    task = (fields.get("task_type") or "detect").lower()
    if task == "reid":
        fields["inference_engine"] = "onnxruntime"
        fields["algorithm_type"] = "osnet"
        fields["labels"] = "[]"
        if not fields.get("input_width"):
            fields["input_width"] = 128
        if not fields.get("input_height"):
            fields["input_height"] = 256
    return fields


def _validate_algo_fields(request, fields):
    task = (fields.get("task_type") or "detect").lower()
    if task == "reid":
        eng = (fields.get("inference_engine") or "").lower()
        if eng not in ("onnxruntime", "onnx"):
            return False, LANG_VIEWS_T(request, "alg_reid_onnx_only")
        if (fields.get("algorithm_type") or "").lower() != "osnet":
            return False, LANG_VIEWS_T(request, "alg_reid_osnet_only")
    # Reject cross-vendor devices server-side as well: an AMD appliance must
    # not store ``cuda`` and then silently fall back to CPU at inference time.
    engine = (fields.get("inference_engine") or "").lower()
    device = (fields.get("device") or "cpu").lower()
    # ROCm PyTorch exposes the HIP device through ``torch.cuda``, so a model
    # stored as ``cuda`` on an NVIDIA box means the same thing here.  Rewrite
    # it to ``rocm`` instead of rejecting, otherwise every legacy row becomes
    # unsaveable the moment the appliance is AMD.
    if engine == "yolo_pytorch" and device in ("cuda", "tensorrt"):
        try:
            from app.analysis.engines.amd_capabilities import (
                probe_amd_accelerators, torch_rocm_build)
            if torch_rocm_build() and (probe_amd_accelerators().get("gpu") or {}).get("present"):
                fields["device"] = "rocm"
                device = "rocm"
        except Exception:
            pass
    if engine and device != "cpu":
        try:
            from app.analysis.engines.factory import list_engines
            for item in list_engines():
                if item.get("name") != engine:
                    continue
                status = (item.get("device_status") or {}).get(device) or {}
                if status.get("applicable") is False:
                    return False, status.get("note") or LANG_VIEWS_T(
                        request, "device_select_unavailable")
                break
        except Exception:
            pass
    return True, ""


def _parse_algo_params(params):
    """从 POST 参数构造 AlgorithmModel 字段 dict"""
    out = {}
    if "name" in params:
        out["name"] = (params.get("name") or "").strip()
    if "algorithm_type" in params:
        out["algorithm_type"] = (params.get("algorithm_type") or "yolo8").strip()
    if "task_type" in params:
        out["task_type"] = (params.get("task_type") or "detect").strip()
    if "inference_engine" in params:
        out["inference_engine"] = (params.get("inference_engine") or "yolo_pytorch").strip()
    if "device" in params:
        out["device"] = (params.get("device") or "cpu").strip()
    if "model_file" in params:
        out["model_file"] = (params.get("model_file") or "").strip()
    if "input_width" in params:
        try:
            out["input_width"] = int(params.get("input_width", 640))
        except Exception:
            pass
    if "input_height" in params:
        try:
            out["input_height"] = int(params.get("input_height", 640))
        except Exception:
            pass
    if "conf_threshold" in params:
        try:
            out["conf_threshold"] = float(params.get("conf_threshold", 0.4))
        except Exception:
            pass
    if "iou_threshold" in params:
        try:
            out["iou_threshold"] = float(params.get("iou_threshold", 0.5))
        except Exception:
            pass
    if "labels" in params:
        lb = params.get("labels")
        if isinstance(lb, list):
            out["labels"] = json.dumps([str(x).strip() for x in lb if str(x).strip()], ensure_ascii=False)
        elif isinstance(lb, str):
            # 英文逗号分隔：支持中文类别（只要用英文逗号隔开就是一个类别）
            try:
                arr = json.loads(lb)
                if isinstance(arr, list):
                    out["labels"] = json.dumps([str(x).strip() for x in arr if str(x).strip()], ensure_ascii=False)
                else:
                    out["labels"] = "[]"
            except Exception:
                items = [s.strip() for s in lb.split(",") if s.strip()]
                if items:
                    out["labels"] = json.dumps(items, ensure_ascii=False)
                else:
                    out["labels"] = "[]"
    if "state" in params:
        try:
            out["state"] = int(params.get("state", 1))
        except Exception:
            pass
    if "is_default" in params:
        try:
            out["is_default"] = int(params.get("is_default", 0))
        except Exception:
            pass
    if "model_file_size" in params:
        try:
            out["model_file_size"] = int(params.get("model_file_size", 0))
        except Exception:
            pass
    return out


def smallmodel_index(request):
    return render(request, 'app/smallmodel/index.html', {})


def smallmodel_test(request):
    return render(request, 'app/smallmodel/test.html', {})


def smallmodel_openDetail(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            try:
                aid = int(params.get("id", 0))
                a = AlgorithmModel.objects.get(id=aid)
                data = _algo_to_dict(a, include_streams=True)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def _test_upload_dir():
    from app.services.algorithm_test_service import upload_dir
    return upload_dir()


def smallmodel_openTestStart(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                aid = int(request.POST.get("algorithm_id", 0) or 0)
                a = AlgorithmModel.objects.get(id=aid)
                f = request.FILES.get("file")
                if not f:
                    msg = LANG_VIEWS_T(request, "alg_no_file")
                elif not a.model_file:
                    msg = LANG_VIEWS_T(request, "alg_no_model_file")
                else:
                    ext = os.path.splitext(f.name)[1].lower()
                    allowed = (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v")
                    if ext not in allowed:
                        msg = LANG_VIEWS_T(request, "alg_unsupported_ext") + ": " + ext
                    else:
                        detector_algo = None
                        task_type = (a.task_type or "detect").lower()
                        start_ok = True
                        if task_type == "reid":
                            detector_id = int(request.POST.get("detector_algorithm_id", 0) or 0)
                            if not detector_id:
                                start_ok = False
                                msg = LANG_VIEWS_T(request, "alg_reid_need_detector")
                            else:
                                try:
                                    detector_algo = AlgorithmModel.objects.get(id=detector_id)
                                except AlgorithmModel.DoesNotExist:
                                    start_ok = False
                                    msg = LANG_VIEWS_T(request, "alg_reid_need_detector")
                                else:
                                    if (detector_algo.task_type or "detect").lower() != "detect":
                                        start_ok = False
                                        msg = LANG_VIEWS_T(request, "alg_reid_detector_must_detect")
                                    elif detector_algo.state != 1:
                                        start_ok = False
                                        msg = LANG_VIEWS_T(request, "alg_reid_detector_disabled")
                                    elif not detector_algo.model_file:
                                        start_ok = False
                                        msg = LANG_VIEWS_T(request, "alg_no_model_file")
                        if start_ok:
                            fname = "%s_%s%s" % (uuid.uuid4().hex[:12], aid, ext)
                            dest = os.path.join(_test_upload_dir(), fname)
                            with open(dest, "wb") as out:
                                for chunk in f.chunks():
                                    out.write(chunk)
                            from app.services.algorithm_test_service import start_test
                            task_id = start_test(a, dest, f.name, detector_algo=detector_algo)
                            data = {"task_id": task_id}
                            ret = True
                            msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openTestStatus(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            task_id = (params.get("task_id") or "").strip()
            if not task_id:
                msg = "missing task_id"
            else:
                from app.services.algorithm_test_service import get_task
                t = get_task(task_id)
                if not t:
                    msg = "task not found"
                else:
                    data = {
                        "task_id": t.get("id"),
                        "status": t.get("status"),
                        "progress": t.get("progress", 0),
                        "message": t.get("message", ""),
                        "report": t.get("report"),
                        "output_url": t.get("output_url", ""),
                        "output_type": t.get("output_type", ""),
                        "error": t.get("error", ""),
                    }
                    ret = True
                    msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openTestOutput(request):
    """返回算法测试渲染结果（图片/视频），避免运行时生成的 static 文件无法通过 /static/ 访问。"""
    if request.method != 'GET':
        return HttpResponse(b"method not allowed", status=405)
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return HttpResponse(__check_msg.encode("utf-8"), status=403)
    params = f_parseGetParams(request)
    task_id = (params.get("task_id") or "").strip()
    from app.services.algorithm_test_service import resolve_output_file
    fp, ctype = resolve_output_file(task_id)
    if not fp:
        return HttpResponse(b"not found", status=404)
    try:
        with open(fp, "rb") as f:
            data = f.read()
    except Exception:
        return HttpResponse(b"read error", status=500)
    resp = HttpResponse(data, content_type=ctype)
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp["Content-Disposition"] = 'inline; filename="%s"' % os.path.basename(fp)
    return resp


def smallmodel_openTestClearTemp(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.services.algorithm_test_service import clear_temp_files
                data = clear_temp_files()
                ret = True
                msg = LANG_VIEWS_T(request, "alg_test_clear_ok")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openAdd(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                fields = _parse_algo_params(params)
                fields = _apply_algo_rules(fields)
                ok, err = _validate_algo_fields(request, fields)
                if not ok:
                    msg = err
                elif not fields.get("name"):
                    msg = LANG_VIEWS_T(request, "alg_name_required")
                else:
                    with transaction.atomic():
                        a = AlgorithmModel.objects.create(**fields)
                        capture_revision(a)
                        if fields.get("is_default") == 1:
                            AlgorithmModel.objects.exclude(id=a.id).update(is_default=0)
                    ret = True
                    msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def smallmodel_openEdit(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("id", 0))
                a = AlgorithmModel.objects.get(id=aid)
                fields = _parse_algo_params(params)
                fields = _apply_algo_rules(fields)
                ok, err = _validate_algo_fields(request, fields)
                if not ok:
                    msg = err
                else:
                    with transaction.atomic():
                        if a.active_revision is None and a.model_file:
                            from app.analysis.worker_pool import resolve_model_path
                            if resolve_model_path(a.model_file):
                                capture_revision(a)
                        for key, value in fields.items():
                            setattr(a, key, value)
                        a.save()
                        capture_revision(a)
                        if a.is_default == 1:
                            AlgorithmModel.objects.exclude(id=a.id).update(is_default=0)
                    # 热更新：若该算法被某路正在跑的摄像头使用，重载其 pipeline
                    try:
                        from app.analysis.manager import AnalysisManager
                        mgr = AnalysisManager()
                        mgr.restart_algo_instance(a.id)
                    except Exception:
                        pass
                    ret = True
                    msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def smallmodel_openDel(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("id", 0))
                a = AlgorithmModel.objects.get(id=aid)
                # 先收集使用该算法的摄像头（解绑前查询，否则 update 后反向关系为空）
                affected_streams = list(a.streams.values_list('id', flat=True))
                # 检查是否有业务算法引用此小模型
                from app.models import BizAlgorithmModel
                from django.db.models import Q
                ref_count = BizAlgorithmModel.objects.filter(
                    Q(small_model_id=aid) | Q(detector_model_id=aid)
                ).count()
                if ref_count > 0:
                    raise ValueError(LANG_VIEWS_T(request, "smallmodel_in_use_by_biz"))
                # 停止使用该算法的 pipeline（必须在解绑前完成）
                try:
                    from app.analysis.manager import AnalysisManager
                    mgr = AnalysisManager()
                    for sid in affected_streams:
                        if mgr.is_running(sid):
                            mgr.stop(sid)
                except Exception:
                    pass
                # 解绑摄像头
                StreamModel.objects.filter(algorithm_id=aid).update(algorithm=None)
                a.delete()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def smallmodel_openRevisions(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    value = request.GET.get("id", "")
    if not value.isdecimal() or len(value) > 18:
        return f_responseJson({"code": 0, "msg": "无效的模型 ID"})
    algo = AlgorithmModel.objects.filter(pk=int(value)).first()
    if not algo:
        return f_responseJson({"code": 0, "msg": "模型不存在"})
    revisions = ModelRevision.objects.filter(algorithm=algo).order_by("-pk")[:50]
    data = [{"id": revision.pk, "created_at": revision.created_at, "manifest": revision.payload,
             "checksums": revision.checksums, "active": revision.pk == algo.active_revision} for revision in revisions]
    return f_responseJson({"code": 1000, "data": data})


def smallmodel_openRollback(request):
    if request.method != "POST" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    params = f_parsePostParams(request)
    try:
        algorithm_id = int(params.get("id", 0))
        revision = rollback_revision(algorithm_id, int(params.get("revision_id", 0)))
    except (ModelRevision.DoesNotExist, ValueError, OSError) as exc:
        return f_responseJson({"code": 0, "msg": str(exc)})
    from app.analysis.manager import AnalysisManager
    try:
        ok, message = AnalysisManager().restart_algo_instance(algorithm_id)
    except (OSError, RuntimeError):
        ok, message = False, "分析运行服务不可用"
    return f_responseJson({"code": 1000, "msg": message, "data": {"revision_id": revision.pk, "reloaded": ok}})


def _models_dir():
    from app.analysis.worker_pool import get_weight_dir
    return get_weight_dir()


def smallmodel_openUploadModel(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                f = request.FILES.get("file")
                if not f:
                    msg = LANG_VIEWS_T(request, "alg_no_file")
                else:
                    ext = os.path.splitext(f.name)[1].lower()
                    allowed = (".onnx", ".pt", ".xml", ".bin", ".engine", ".model", ".rknn", ".yaml", ".labels", ".names")
                    weights = request.FILES.get("weights")
                    if ext not in allowed:
                        msg = LANG_VIEWS_T(request, "alg_unsupported_ext") + ": " + ext
                    elif ext == ".xml" and (weights is None or not weights.name.lower().endswith(".bin")):
                        msg = "OpenVINO 请同时上传 .xml 和配套 .bin 文件"
                    else:
                        from datetime import datetime
                        ts = datetime.now().strftime("%Y%m%d%H%M%S")
                        raw_name = os.path.basename(f.name.replace("\\", "/"))
                        name_part = os.path.splitext(raw_name)[0]
                        if len(name_part) > 60:
                            name_part = name_part[:60]
                        fname = "%s_%s_%s%s" % (ts, uuid.uuid4().hex[:8], name_part, ext)
                        model_dir = _models_dir()
                        os.makedirs(model_dir, exist_ok=True)
                        dest = os.path.join(model_dir, fname)
                        token = uuid.uuid4().hex
                        paths = [(dest, f)]
                        if ext == ".xml":
                            paths.append((os.path.splitext(dest)[0] + ".bin", weights))
                        temporary_paths = []
                        committed_paths = []
                        try:
                            for path, upload in paths:
                                temporary_path = path + ".uploading-" + token
                                temporary_paths.append(temporary_path)
                                with open(temporary_path, "xb") as out:
                                    for chunk in upload.chunks():
                                        out.write(chunk)
                            for (path, _upload), temporary_path in zip(paths, temporary_paths):
                                os.replace(temporary_path, path)
                                committed_paths.append(path)
                        except Exception:
                            for path in temporary_paths + committed_paths:
                                try:
                                    os.unlink(path)
                                except FileNotFoundError:
                                    pass
                            raise
                        size = os.path.getsize(dest)
                        # 相对路径
                        data = {
                            "model_file": fname,
                            "model_file_size": size,
                            "filename": f.name,
                        }
                        ret = True
                        msg = LANG_VIEWS_T(request, "msg_success")
            except ValueError as e:
                msg = str(e)
            except Exception:
                logger.exception("Model upload failed")
                msg = "模型上传失败，请检查磁盘空间和模型存储目录权限"
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openProbe(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                engine_name = (params.get("engine") or "onnxruntime").strip()
                model_file = (params.get("model_file") or "").strip()
                if not model_file:
                    msg = LANG_VIEWS_T(request, "alg_no_model_file")
                else:
                    from app.analysis.worker_pool import resolve_model_path
                    abs_path = resolve_model_path(model_file)
                    if not abs_path:
                        msg = LANG_VIEWS_T(request, "alg_no_model_file")
                    else:
                        from app.analysis.engines.factory import EngineFactory, list_engines
                        from app.analysis.engines.base import EngineNotAvailableError
                        try:
                            task_type = (params.get("task_type") or "detect").strip().lower()
                            algorithm_type = (params.get("algorithm_type") or "yolo8").strip()
                            if task_type == "reid":
                                engine_name = "onnxruntime"
                            eng = EngineFactory.create(
                                engine_name,
                                model_file=abs_path,
                                task_type=task_type,
                                algorithm_type=algorithm_type,
                            )
                            data = eng.probe()
                            ret = True
                            msg = LANG_VIEWS_T(request, "msg_success")
                        except EngineNotAvailableError as e:
                            from app.analysis.engines.factory import _engine_compatible
                            key = "engine_not_installed" if _engine_compatible(engine_name) else "engine_not_compatible"
                            msg = LANG_VIEWS_T(request, key) + ": " + str(e)
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openEngines(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    amd = {}
    gpus = []
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.analysis.engines.factory import list_engines, device_options
                from app.analysis.engines.amd_capabilities import probe_amd_accelerators
                from app.utils.GpuInfo import get_gpu_info
                data = list_engines()
                # 附带 device_options 便于前端直接渲染
                for item in data:
                    # list_engines() already attaches vendor-aware options with
                    # a ``selectable`` flag; only fall back for old engines.
                    item["device_options"] = item.get("device_options") or \
                        device_options(item["name"])
                amd = probe_amd_accelerators()
                gpus = get_gpu_info()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data,
                           "amd_hardware": amd, "gpus": gpus})


def smallmodel_openDetectors(request):
    """列出可用于 ReID 测试的检测小模型（task_type=detect 且启用）。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                qs = AlgorithmModel.objects.filter(state=1, task_type="detect").order_by("-is_default", "-id")
                data = [{
                    "id": a.id,
                    "name": a.name,
                    "model_file": a.model_file,
                    "inference_engine": a.inference_engine,
                    "algorithm_type": a.algorithm_type,
                    "is_default": a.is_default,
                } for a in qs]
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openExportDynamic(request):
    """Re-export an uploaded PyTorch detector so one forward can carry N cameras."""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'POST':
        check_ret, check_msg = f_checkRequestSafe(request)
        if not check_ret:
            msg = check_msg
        else:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("id", 0))
                algo = AlgorithmModel.objects.get(id=aid)
                from app.analysis.worker_pool import resolve_model_path
                source = resolve_model_path(algo.model_file)
                if not source:
                    raise ValueError("模型文件不存在")
                from app.services.dynamic_export import export_dynamic_onnx
                from app.services.model_revisions import capture_revision
                exported = export_dynamic_onnx(source, _models_dir(),
                                               imgsz=max(algo.input_width, algo.input_height))
                try:
                    with transaction.atomic():
                        capture_revision(algo)
                        algo.model_file = exported["model_file"]
                        algo.model_file_size = exported["model_file_size"]
                        algo.inference_engine = AlgorithmModel.ENGINE_ONNXRUNTIME
                        algo.save()
                        capture_revision(algo)
                except Exception:
                    try:
                        os.unlink(exported["path"])
                    except OSError:
                        pass
                    raise
                try:
                    from app.analysis.manager import AnalysisManager
                    AnalysisManager().restart_algo_instance(algo.id)
                except Exception:
                    pass
                data = dict(exported, id=algo.id, inference_engine=algo.inference_engine)
                ret = True
                msg = "已导出动态 batch ONNX"
            except Exception as exc:
                logger.exception("Dynamic ONNX export failed")
                msg = str(exc) or "动态 batch 导出失败"
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def smallmodel_openSetActive(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("id", 0))
                a = AlgorithmModel.objects.get(id=aid)
                AlgorithmModel.objects.exclude(id=aid).update(is_default=0)
                a.is_default = 1
                a.save()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def smallmodel_openAssignStreams(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("algorithm_id", 0))
                a = AlgorithmModel.objects.get(id=aid)
                stream_ids = params.get("stream_ids") or []
                if isinstance(stream_ids, str):
                    try:
                        stream_ids = json.loads(stream_ids)
                    except Exception:
                        stream_ids = [s for s in stream_ids.split(",") if s]
                # 先解绑所有当前使用该算法的摄像头
                StreamModel.objects.filter(algorithm_id=aid).update(algorithm=None)
                # 再绑新选的
                restarted = []
                for sid in stream_ids:
                    try:
                        s = StreamModel.objects.get(id=int(sid))
                        # 若该路正在跑，需重启以应用新算法
                        try:
                            from app.analysis.manager import AnalysisManager
                            if AnalysisManager().is_running(s.id):
                                AnalysisManager().stop(s.id, keep_desired=True)
                                restarted.append(s.id)
                        except Exception:
                            pass
                        s.algorithm = a
                        s.save()
                    except Exception:
                        pass
                # 重启刚才停掉的
                for sid in restarted:
                    try:
                        s = StreamModel.objects.get(id=sid)
                        AnalysisManager().start(s)
                    except Exception:
                        pass
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})
