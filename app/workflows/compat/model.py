"""Atomic-model repository endpoints for the vendored console.

The console calls these endpoints with ``atomic/model/...`` (the skeleton also
lists ``Atomic/`` and ``Algorithm/version/`` prefixes).  Read operations are
mapped to :class:`AlgorithmModel` and :class:`LLMModel`; upload/import flows are
not implemented by this project's workflow layer and return a clear Chinese
"not connected" error.
"""

from __future__ import annotations

import json

from django.db.models import Q

from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError

PREFIXES = ("atomic/", "Atomic/", "Algorithm/version/")

_PAGE_MAX = 500
_LLM_TYPES = {"llm", "vlm", "qwen3vl", "qwen3_5", "qwen3.5", "laya_v",
              "foundation", "generation", "bigmodel"}
_TASK_TYPE_MAP = {
    "detector": ("detect", "segment", "pose", "obb"),
    "detect": ("detect",),
    "detection": ("detect",),
    "segment": ("segment",),
    "segmentation": ("segment",),
    "classify": ("classify",),
    "classification": ("classify",),
    "keypoints": ("pose",),
    "pose": ("pose",),
    "obb": ("obb",),
    "feature": ("reid",),
    "reid": ("reid",),
}
_UPLOAD_WRITES = {"add", "importmodel", "uploadtemp", "upload", "cancelupload"}
_WRITE_ACTIONS = {"add", "update", "delete", "saveconfig", "importmodel",
                  "uploadtemp", "upload", "cancelupload", "exportconfig"}


def _claim_model_list_route():
    """Keep ``atomic/model/list`` in the model repository module.

    The task compat module also lists this path to feed the workflow editor
    catalog.  Console clients send ``modelType`` and expect repository rows,
    while editor clients send ``actionId`` and expect the editor catalog; the
    two shapes are merged below instead of letting one module hide the other.
    """
    try:
        from app.workflows.compat import task as task_module

        task_module.PREFIXES = tuple(
            prefix for prefix in getattr(task_module, "PREFIXES", ())
            if prefix.lower() != "atomic/model/list"
        )
    except Exception:
        pass


_claim_model_list_route()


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


def _require_staff(request):
    _require_login(request)
    if not _staff(request):
        raise CompatError("需要管理员权限")


def _params(request, payload):
    data = dict(payload or {})
    try:
        for key in request.GET:
            data.setdefault(key, request.GET.get(key))
    except AttributeError:
        pass
    return data


def _int_value(value, default, *, minimum=None, maximum=None, label="参数"):
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CompatError("%s必须是整数" % label) from None
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def _algorithm_code(model):
    return "am_%s" % model.pk


def _llm_code(model):
    return "llm_%s" % model.pk


def _parse_labels(raw):
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        try:
            values = json.loads(raw or "[]")
        except (TypeError, ValueError):
            values = [item.strip() for item in str(raw or "").split(",") if item.strip()]
    if not isinstance(values, list):
        return []
    labels = []
    for item in values:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("label") or item.get("class_name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            labels.append(name)
    return labels


def _algorithm_model_type(model):
    task = str(getattr(model, "task_type", "") or "").lower()
    if task == "classify":
        return "classify"
    if task == "pose":
        return "keypoints"
    if task == "reid":
        return "feature"
    if task == "segment":
        return "detect"
    return "detect"


def _input_size(model):
    return {
        "width": int(getattr(model, "input_width", 0) or 640),
        "height": int(getattr(model, "input_height", 0) or 640),
    }


def _label_list(model, labels):
    threshold = float(getattr(model, "conf_threshold", 0.4) or 0.4)
    return [{
        "label": label,
        "nameCN": label,
        "threshold": threshold,
        "class_name": label,
        "used": True,
    } for label in labels]


def _atomic_algorithm_row(model):
    labels = _parse_labels(model.labels)
    size = _input_size(model)
    label_text = json.dumps(labels, ensure_ascii=False)
    categories = json.dumps(
        [{"label": label, "name": label, "value": label} for label in labels],
        ensure_ascii=False,
    )
    code = _algorithm_code(model)
    updated = getattr(model, "last_update_time", None) or getattr(model, "create_time", None)
    return {
        # Atomic model list shape.
        "atomicCode": code,
        "atomicName": model.name,
        "label": label_text,
        "labelList": _label_list(model, labels),
        "inputSizes": [size],
        "defaultInputSize": size,
        "behaviorScores": [],
        "categories": categories,
        "description": "",
        # Repository page shape.
        "id": code,
        "modelCode": code,
        "modelName": model.name,
        "modelType": _algorithm_model_type(model),
        "gpuCode": model.device,
        "updateTime": updated.strftime("%Y-%m-%d %H:%M:%S") if updated else "",
        "version": "1",
        "fileAddr": model.model_file,
        "remark": model.algorithm_type,
        "sequenceNumber": model.pk,
        "isDelete": 0,
        "algorithmNum": 0,
        "status": model.state,
        "algorithmList": [],
        "inputCount": 1,
        "inputDim": str(size["width"]),
        "outputCount": 1,
        "outputDim": "5",
        "isExportable": True,
    }


def _atomic_llm_row(model):
    code = _llm_code(model)
    name = model.name or model.model_name or code
    updated = getattr(model, "last_update_time", None) or getattr(model, "create_time", None)
    return {
        "atomicCode": code,
        "atomicName": name,
        "label": "[]",
        "labelList": [],
        "inputSizes": [],
        "defaultInputSize": {},
        "behaviorScores": [],
        "categories": "[]",
        "description": model.remark or "",
        "id": code,
        "modelCode": code,
        "modelName": name,
        "modelType": "foundation",
        "gpuCode": "cpu",
        "updateTime": updated.strftime("%Y-%m-%d %H:%M:%S") if updated else "",
        "version": "1",
        "fileAddr": "",
        "remark": model.inference_tool or "",
        "sequenceNumber": model.pk,
        "isDelete": 0,
        "algorithmNum": 0,
        "status": model.state,
        "algorithmList": [],
        "inputCount": 1,
        "inputDim": "1",
        "outputCount": 1,
        "outputDim": "1",
        "isExportable": True,
    }


def _algorithm_queryset(model_name="", model_type=""):
    from app.models import AlgorithmModel

    query = AlgorithmModel.objects.order_by("id")
    if model_name:
        query = query.filter(name__icontains=model_name)
    task_types = _TASK_TYPE_MAP.get(model_type)
    if task_types:
        query = query.filter(task_type__in=task_types)
    elif model_type in _LLM_TYPES:
        return query.none()
    elif model_type:
        # Unknown/explicit non-small-model type (e.g. ocr) has no local mapping.
        return query.none()
    return query


def _llm_queryset(model_name="", model_type=""):
    from app.models import LLMModel

    if model_type and model_type not in _LLM_TYPES:
        return LLMModel.objects.none()
    query = LLMModel.objects.order_by("id")
    if model_name:
        query = query.filter(Q(name__icontains=model_name) | Q(model_name__icontains=model_name))
    return query


def _atomic_list(data):
    model_name = str(data.get("modelName") or "").strip()
    model_type = str(data.get("modelType") or "").strip().lower()
    if "actionId" in data and not model_type:
        from app.workflows import edge_api

        return edge_api._models(str(data.get("actionId") or ""))
    rows = [_atomic_algorithm_row(model) for model in _algorithm_queryset(model_name, model_type)]
    rows.extend(_atomic_llm_row(model) for model in _llm_queryset(model_name, model_type))
    return {"list": rows}


def _atomic_page(data):
    page = _int_value(data.get("pageNum", data.get("page", 1)), 1, minimum=1, label="页码")
    size = _int_value(data.get("pageSize", data.get("limit", 10)), 10,
                      minimum=1, maximum=_PAGE_MAX, label="每页数量")
    model_name = str(data.get("modelName") or "").strip()
    model_code = str(data.get("modelCode") or "").strip()
    rows = [_atomic_algorithm_row(model) for model in _algorithm_queryset(model_name, "")]
    rows.extend(_atomic_llm_row(model) for model in _llm_queryset(model_name, ""))
    if model_code:
        rows = [row for row in rows if model_code in row["modelCode"] or model_code in row["modelName"]]
    total = len(rows)
    start = (page - 1) * size
    items = rows[start:start + size]
    return {"total": total, "rows": items, "list": items}


def _find_model(code):
    from app.models import AlgorithmModel, LLMModel

    value = str(code or "").strip()
    if not value:
        raise CompatError("模型编号不能为空")
    if value.startswith("llm_"):
        pk = _int_value(value[4:], 0, minimum=0, label="模型编号")
        model = LLMModel.objects.filter(pk=pk).first()
        if model is None:
            raise CompatError("模型不存在或已被删除")
        return "llm", model
    if value.startswith("am_"):
        value = value[3:]
    pk = _int_value(value, 0, minimum=0, label="模型编号")
    model = AlgorithmModel.objects.filter(pk=pk).first()
    if model is None:
        raise CompatError("模型不存在或已被删除")
    return "algorithm", model


def _algorithm_config(model):
    labels = _parse_labels(model.labels)
    code = _algorithm_code(model)
    threshold = float(model.conf_threshold or 0.4)
    size = _input_size(model)
    return {
        "algorithm_code": code,
        "model_type": _algorithm_model_type(model),
        "chip_type": model.inference_engine,
        "version": "1",
        "models": [{
            "name": model.name,
            "description": "",
            "params": {
                "confThreshold": threshold,
                "iouThreshold": float(model.iou_threshold or 0.5),
                "device": model.device,
                "engine": model.inference_engine,
                "inputWidth": size["width"],
                "inputHeight": size["height"],
            },
            "inputs": [{
                "name": "images",
                "shape": [1, 3, size["height"], size["width"]],
                "dtype": "float32",
            }],
            "outputs": [{
                "name": "output0",
                "shape": [1, 84, 8400],
                "dtype": "float32",
            }],
        }],
        "labels": [{
            "id": str(index + 1),
            "name": label,
            "threshold": [threshold, threshold],
        } for index, label in enumerate(labels)],
        "config": {},
    }


def _llm_config(model):
    code = _llm_code(model)
    name = model.name or model.model_name or code
    return {
        "algorithm_code": code,
        "model_type": "qwen3vl",
        "chip_type": "cpu",
        "version": "1",
        "models": [{
            "name": name,
            "description": model.remark or "",
            "params": {},
            "inputs": [],
            "outputs": [],
        }],
        "labels": [],
        "config": {
            "generation": {
                "model_name": model.model_name,
                "api_url": model.api_url,
                "timeout": model.timeout,
                "inference_tool": model.inference_tool,
            }
        },
    }


def _get_config(data):
    kind, model = _find_model(data.get("modelCode"))
    config = _algorithm_config(model) if kind == "algorithm" else _llm_config(model)
    config_json = json.dumps(config, ensure_ascii=False)
    return {"configJson": config_json, "isExportable": True, "defaultConfigJson": ""}


def _update_model(data):
    kind, model = _find_model(data.get("modelCode"))
    name = str(data.get("modelName") or "").strip()
    if not name:
        raise CompatError("模型名称不能为空")
    if len(name) > (100 if kind == "algorithm" else 50):
        raise CompatError("模型名称过长")
    model.name = name
    model.save(update_fields=("name", "last_update_time"))
    return {}


def _delete_model(data):
    from app.models import AlgorithmModel, BizAlgorithmModel, StreamModel

    kind, model = _find_model(data.get("modelCode"))
    if kind == "algorithm":
        references = (StreamModel.objects.filter(algorithm_id=model.pk).exists()
                      or BizAlgorithmModel.objects.filter(
                          Q(small_model_id=model.pk) | Q(detector_model_id=model.pk)
                      ).exists())
        if references:
            raise CompatError("模型仍被摄像头或业务算法引用，无法删除")
    else:
        if BizAlgorithmModel.objects.filter(llm_id=model.pk).exists():
            raise CompatError("大模型仍被业务算法引用，无法删除")
    model.delete()
    return {}


def _version_row(model):
    row = _atomic_algorithm_row(model)
    return {
        "algorithmCode": row["atomicCode"],
        "algorithmId": row["atomicCode"],
        "algorithmName": row["atomicName"],
        "algorithmVersion": row["version"],
        "version": row["version"],
        "modelCode": row["modelCode"],
        "modelName": row["modelName"],
        "status": row["status"],
    }


def _algorithm_version(action, data):
    from app.models import AlgorithmModel

    if action in ("list", "page"):
        rows = [_version_row(model) for model in AlgorithmModel.objects.order_by("id")]
        if action == "list":
            return {"list": rows}
        page = _int_value(data.get("pageNum", 1), 1, minimum=1, label="页码")
        size = _int_value(data.get("pageSize", 10), 10, minimum=1, maximum=_PAGE_MAX,
                          label="每页数量")
        start = (page - 1) * size
        items = rows[start:start + size]
        return {"total": len(rows), "rows": items, "list": items}
    raise CompatError("该功能尚未接入：Algorithm/version/%s" % action)


def _not_connected(action):
    if action in _UPLOAD_WRITES or action == "uploadcapabilities":
        raise CompatError("模型上传/导入暂未接入，请使用模型管理页面维护模型文件")
    if action == "saveconfig":
        raise CompatError("模型参数保存暂未接入，请使用工作流编辑器保存运行参数")
    if action == "exportconfig":
        raise CompatError("模型配置导出暂未接入")
    raise CompatError("该功能尚未接入：atomic/model/%s" % action)


def handle(request, endpoint, payload):
    _require_login(request)
    data = _params(request, payload)
    path = str(endpoint or "").strip().strip("/")
    low = path.lower()
    action = low.rsplit("/", 1)[-1]

    if low.startswith("algorithm/version/"):
        if action in _WRITE_ACTIONS:
            _require_staff(request)
        return _algorithm_version(action, data)

    if not low.startswith(("atomic/model/", "atomic\\model\\")):
        raise CompatError("该功能尚未接入：%s" % endpoint)

    if action in _WRITE_ACTIONS:
        _require_staff(request)
    if action == "list":
        return _atomic_list(data)
    if action == "page":
        return _atomic_page(data)
    if action == "getconfig":
        return _get_config(data)
    if action == "getmodelcomponents":
        return {"list": []}
    if action == "update":
        return _update_model(data)
    if action == "delete":
        return _delete_model(data)
    _not_connected(action)


def _delegate_algorithm_versions():
    """Let the task module forward ``Algorithm/version/*`` to this module.

    ``task.PREFIXES`` intentionally owns the broad ``Algorithm/`` namespace,
    but it has no version query implementation.  Wrapping only that namespace
    keeps the existing task handlers untouched.
    """
    try:
        from app.workflows.compat import task as task_module

        original = getattr(task_module, "handle", None)
        if original is None or getattr(original, "_compat_version_delegate", False):
            return

        def delegated(request, endpoint, payload):
            if str(endpoint or "").lower().startswith("algorithm/version/"):
                return handle(request, endpoint, payload)
            return original(request, endpoint, payload)

        delegated._compat_version_delegate = True
        task_module.handle = delegated
    except Exception:
        pass


_delegate_algorithm_versions()
