"""Task, scenario and algorithm endpoints for the vendored console.

The mapping is deliberately thin:

* camera = ``StreamModel``
* scenario task = ``Workflow`` + ``WorkflowVersion``
* running instance = ``WorkflowBinding``

Enabling a task creates/enables exactly one binding; disabling it flips the
same row.  No extra task-status table is introduced.
"""

from __future__ import annotations

import base64
import binascii
import json
import tempfile
from copy import deepcopy
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from app.models import StreamModel
from app.utils.GlobalUtils import g_session_key_user
from app.workflows import edge_api
from app.workflows.compat import CompatError, scope_streams, visible_stream_ids
from app.workflows.graph import NODES
from app.workflows.models import Workflow, WorkflowBinding, WorkflowVersion
from app.services.analysis_state import sync_stream_analysis_enabled

# ``atomic/action/list`` and ``atomic/model/list`` are handled here because the
# console editor asks for the same catalog/model payloads as ``edge_api``.
# Only the two exact paths are claimed so ``atomic/model/*`` CRUD can live in
# its own compat module.
PREFIXES = ("Task/", "task/", "Algorithm/", "algorithm/", "aihost/",
            "atomic/action/list", "atomic/model/list",
            "Atomic/action/list", "Atomic/model/list")

_WRITE_ACTIONS = {
    "saveorupdate", "switchtask", "batchswitchtask", "batchdelete", "delete",
    "applyparamsbatch", "syncalgparamtotaskconfig", "layout/save",
    "add", "update", "upload", "ptaskcreate", "ptaskcancle", "ptaskdetectpic",
}


# ---------------------------------------------------------------------------
# session / value helpers


def _user(request):
    session = getattr(request, "session", None) or {}
    try:
        return session.get(g_session_key_user)
    except AttributeError:
        return None


def _is_staff(request):
    user = _user(request)
    if isinstance(user, dict):
        return bool(user.get("is_staff") or user.get("is_superuser"))
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def _user_id(request):
    user = _user(request)
    value = user.get("id") if isinstance(user, dict) else getattr(user, "id", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _require_staff(request):
    if not _is_staff(request):
        raise CompatError("需要管理员权限")


def _text(value, label, limit=200, required=False):
    if value is None:
        value = ""
    if not isinstance(value, (str, int, float)):
        raise CompatError(f"{label}格式不正确")
    value = str(value).strip()
    if required and not value:
        raise CompatError(f"请填写{label}")
    if len(value) > limit:
        raise CompatError(f"{label}不能超过 {limit} 个字符")
    return value


def _int_value(value, label, *, default=None, minimum=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise CompatError(f"{label}必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CompatError(f"{label}必须是整数") from None
    if minimum is not None and number < minimum:
        raise CompatError(f"{label}不能小于 {minimum}")
    return number


def _switch_value(value, label="启停状态"):
    if value in (True, 1, "1", "true", "on", "开启"):
        return True
    if value in (False, 0, "0", "false", "off", "关闭", None, ""):
        return False
    raise CompatError(f"{label}只能是 0 或 1")


def _payload(request, payload):
    data = dict(payload or {})
    if request is not None and request.method == "GET":
        for key, value in request.GET.items():
            data.setdefault(key, value)
    return data


def _ids(value, label="任务"):
    if value is None or value == "":
        return []
    if isinstance(value, (str, int)):
        raw = [item for item in str(value).split(",") if item.strip()]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise CompatError(f"{label}编号格式不正确")
    result = []
    for item in raw:
        number = _int_value(item, f"{label}编号", minimum=1)
        if number not in result:
            result.append(number)
    return result


def _stream(request, stream_id):
    number = _int_value(stream_id, "通道编号", minimum=1)
    stream = StreamModel.objects.filter(pk=number).first()
    if stream is None:
        raise CompatError("通道不存在")
    visible = visible_stream_ids(request)
    if visible is not None and stream.pk not in visible:
        raise CompatError("无权操作该摄像头")
    return stream


def _workflow(workflow_id):
    number = _int_value(workflow_id, "场景任务编号", minimum=1)
    workflow = Workflow.objects.filter(pk=number, archived=False).first()
    if workflow is None:
        raise CompatError("场景任务不存在")
    return workflow


def _compat(workflow):
    draft = workflow.draft if isinstance(workflow.draft, dict) else {}
    value = draft.get("compat")
    return value if isinstance(value, dict) else {}


def _algorithm_usage(workflow):
    return str(_compat(workflow).get("algorithmUsage") or "1")


def _algorithm_category(workflow):
    return str(_compat(workflow).get("algorithmCategory") or "2")


def _graph(workflow):
    draft = workflow.draft
    if isinstance(draft, dict) and isinstance(draft.get("nodes"), list):
        return draft
    active = workflow.active_version
    if active is not None and isinstance(active.graph, dict) and isinstance(active.graph.get("nodes"), list):
        return active.graph
    return None


def _empty_graph():
    return {"schema": 1, "nodes": [], "edges": []}


def _default_metadata():
    return {
        "params": [],
        "region": {"heads": [{"name": "主区域", "value": "region", "type": "polygon"}]},
        "regionType": "hexagon",
        "scheduleSupport": True,
        "maxAreaCount": 4,
        "defaultFullScreen": False,
    }


def _metadata(workflow):
    try:
        data = edge_api._algorithm_data(workflow)
        metadata = json.loads(data.get("algorithmMetadata") or "{}")
    except Exception:
        data = None
        metadata = _default_metadata()
    if not isinstance(metadata, dict):
        metadata = _default_metadata()
    metadata.setdefault("params", [])
    metadata.setdefault("region", {"heads": [{"name": "主区域", "value": "region", "type": "polygon"}]})
    metadata.setdefault("regionType", "hexagon")
    metadata.setdefault("scheduleSupport", True)
    metadata.setdefault("maxAreaCount", 4)
    metadata.setdefault("defaultFullScreen", False)
    if data is None:
        data = {
            "algorithmCode": str(workflow.pk),
            "algorithmId": str(workflow.pk),
            "algorithmName": workflow.name,
            "algorithmUsage": _algorithm_usage(workflow),
            "algorithmCategory": _algorithm_category(workflow),
            "remark": workflow.description or "",
            "algorithmProcessdata": "[]",
            "algorithmMetadata": json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
            "atomicList": "[]",
        }
    data["algorithmMetadata"] = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    return data, metadata


# ---------------------------------------------------------------------------
# binding helpers


def _binding(stream_id, workflow_id):
    return (WorkflowBinding.objects
            .filter(stream_id=stream_id, version__workflow_id=workflow_id)
            .select_related("version__workflow", "stream")
            .order_by("-enabled", "id")
            .first())


def _snapshot_version(workflow, actor):
    graph = _graph(workflow) or _empty_graph()
    number = (WorkflowVersion.objects.filter(workflow=workflow)
              .aggregate(number=Max("number"))["number"] or 0) + 1
    return WorkflowVersion.objects.create(
        workflow=workflow,
        number=number,
        graph=edge_api._graph_only(graph),
        models_snapshot={},
        publisher_id=actor,
    )


def _version(workflow, actor, *, existing=None, prefer_active=False):
    if prefer_active and workflow.active_version_id:
        return workflow.active_version
    if existing is not None and existing.version_id:
        return existing.version
    if workflow.active_version_id:
        return workflow.active_version
    latest = workflow.versions.order_by("-number").first()
    if latest is not None:
        return latest
    try:
        return edge_api._publish_with_params(workflow.pk, actor)
    except Exception as exc:
        if _graph(workflow) is None:
            raise CompatError(f"该场景任务还没有编排内容，请先编排后再保存：{exc}") from None
        return _snapshot_version(workflow, actor)


def _binding_write(stream, workflow, *, geometry, overrides, enabled, fps, actor,
                   prefer_active=False):
    binding = _binding(stream.pk, workflow.pk)
    if binding is None:
        version = _version(workflow, actor, prefer_active=prefer_active)
        name = workflow.name
        candidate = name
        suffix = 2
        while WorkflowBinding.objects.filter(stream_id=stream.pk, name=candidate).exists():
            candidate = f"{name} ({suffix})"
            suffix += 1
        binding = WorkflowBinding(stream_id=stream.pk, name=candidate, version=version)
    else:
        binding.version = _version(
            workflow, actor, existing=binding, prefer_active=prefer_active)
    binding.geometry = deepcopy(geometry if isinstance(geometry, dict) else {})
    binding.overrides = deepcopy(overrides if isinstance(overrides, dict) else {})
    binding.enabled = bool(enabled)
    try:
        binding.fps = float(fps if fps not in (None, "") else 2)
    except (TypeError, ValueError):
        binding.fps = 2.0
    if not 0.2 <= binding.fps <= 12:
        binding.fps = 2.0
    try:
        binding.save()
    except IntegrityError:
        raise CompatError("该通道已有同名场景任务，请修改任务名称后重试") from None
    return binding


def _engine_geometry(workflow, geometry):
    """Keep the console's area list and the runtime's slot map in sync.

    The console stores ``{"areas": [{name, points}], "shieldedAreas": [...]}``
    while the evaluator reads ``{"region": [[[x, y], ...]], "line": [...]}``.
    Writing only the console shape would silently disable every region rule, so
    the first polygon/line is mirrored into each required slot.
    """
    from app.workflows.graph import compile_graph

    out = deepcopy(geometry) if isinstance(geometry, dict) else {}
    areas = out.get("areas") if isinstance(out.get("areas"), list) else []
    version = workflow.active_version
    graph = (version.graph if version and isinstance(version.graph, dict) else workflow.draft) or {}
    try:
        required = compile_graph(graph, strict=False).geometry
    except Exception:
        required = {}
    if not required:
        return out
    polygons = [list(item.get("points") or []) for item in areas
                if isinstance(item, dict) and len(item.get("points") or []) >= 3]
    lines = [list(item.get("points") or []) for item in areas
             if isinstance(item, dict) and len(item.get("points") or []) == 2]
    for slot, shape in required.items():
        if out.get(slot):
            continue
        pool = lines if shape == "line" else polygons
        if pool:
            out[slot] = [pool.pop(0)]
    return out


def _task_config(binding):
    geometry = binding.geometry if isinstance(binding.geometry, dict) else {}
    overrides = binding.overrides if isinstance(binding.overrides, dict) else {}
    areas = geometry.get("areas")
    shielded = geometry.get("shieldedAreas")
    if not isinstance(areas, list) or not areas:
        areas = []
        for slot, value in geometry.items():
            if slot in ("areas", "shieldedAreas") or not isinstance(value, list) or not value:
                continue
            shapes = value if isinstance(value[0], list) and value[0] and isinstance(value[0][0], list) else [value]
            for points in shapes:
                areas.append({"name": slot, "areaId": slot, "points": deepcopy(points)})
    params = overrides.get("params")
    return {
        "areas": deepcopy(areas) if isinstance(areas, list) else [],
        "shieldedAreas": deepcopy(shielded) if isinstance(shielded, list) else [],
        "params": deepcopy(params) if isinstance(params, list) else [],
    }


def _sync(stream_ids):
    for stream_id in sorted({int(value) for value in stream_ids if value}):
        sync_stream_analysis_enabled(stream_id)


def _task_response(workflow, binding):
    data, metadata = _metadata(workflow)
    overrides = binding.overrides if binding and isinstance(binding.overrides, dict) else {}
    compat = _compat(workflow)
    return {
        "algorithmId": str(workflow.pk),
        "algorithmCode": str(workflow.pk),
        "algorithmName": workflow.name,
        "algorithmUsage": _algorithm_usage(workflow),
        "algorithmCategory": _algorithm_category(workflow),
        "category": _int_value(overrides.get("category"), "任务分类", default=0),
        "remark": workflow.description or "",
        "algorithmMetadata": data["algorithmMetadata"],
        "algorithmProcessdata": data["algorithmProcessdata"],
        "taskConfig": _task_config(binding) if binding else {
            "areas": [], "shieldedAreas": [], "params": [],
        },
        "taskEnableStatus": 1 if binding and binding.enabled else 0,
        "taskId": str(binding.pk) if binding else "",
        "channelId": str(binding.stream_id) if binding else "",
        "scheduleId": overrides.get("scheduleId") or "",
        "pollingId": overrides.get("pollingId") or "",
        "analysisSpeed": overrides.get("analysisSpeed") or 2,
        "maxAreaCount": metadata.get("maxAreaCount", 4),
        "defaultFullScreen": metadata.get("defaultFullScreen", False),
        "supplier": compat.get("supplier") or "",
    }


# ---------------------------------------------------------------------------
# Task endpoints


def _task_select_all(request, payload):
    data = _payload(request, payload)
    channel_id = data.get("channelId")
    rows = Workflow.objects.filter(archived=False)
    if channel_id not in (None, ""):
        stream = _stream(request, channel_id)
        workflow_ids = (WorkflowBinding.objects
                        .filter(stream_id=stream.pk, version__workflow__archived=False)
                        .values_list("version__workflow_id", flat=True)
                        .distinct())
        rows = rows.filter(pk__in=workflow_ids)
    items = [{"algorithmId": str(row.pk), "algorithmCode": str(row.pk),
              "algorithmName": row.name} for row in rows.order_by("name", "id")]
    return {
        "algorithmIds": [item["algorithmId"] for item in items],
        "list": items,
        "algorithmInfos": items,
    }


def _task_config_detail(request, payload):
    data = _payload(request, payload)
    workflow = _workflow(data.get("algorithmId") or data.get("algorithmCode"))
    binding = None
    channel_id = None
    if data.get("channelId") not in (None, ""):
        stream = _stream(request, data.get("channelId"))
        channel_id = str(stream.pk)
        binding = _binding(stream.pk, workflow.pk)
    response = _task_response(workflow, binding)
    if channel_id is not None:
        response["channelId"] = channel_id
    return response


def _task_save(request, payload):
    _require_staff(request)
    data = _payload(request, payload)
    stream = _stream(request, data.get("channelId"))
    workflow = _workflow(data.get("algorithmId") or data.get("algorithmCode"))
    config = data.get("taskConfig")
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise CompatError("任务配置格式不正确")
    areas = config.get("areas", [])
    shielded = config.get("shieldedAreas", [])
    params = config.get("params", [])
    if not isinstance(areas, list) or not isinstance(shielded, list) or not isinstance(params, list):
        raise CompatError("检测区域或参数格式不正确")
    existing = _binding(stream.pk, workflow.pk)
    geometry = _engine_geometry(workflow, {"areas": deepcopy(areas), "shieldedAreas": deepcopy(shielded)})
    overrides = {
        "params": deepcopy(params),
        "category": _int_value(data.get("category"), "任务分类", default=0),
        "scheduleId": data.get("scheduleId") or "",
        "pollingId": data.get("pollingId") or "",
        "analysisSpeed": data.get("analysisSpeed") or 2,
        "scheduleName": data.get("scheduleName") or (existing.overrides.get("scheduleName")
                                                     if existing and isinstance(existing.overrides, dict) else ""),
    }
    with transaction.atomic():
        binding = _binding_write(
            stream, workflow,
            geometry=geometry,
            overrides=overrides,
            enabled=bool(existing.enabled) if existing else False,
            fps=overrides["analysisSpeed"],
            actor=_user_id(request),
        )
    _sync([stream.pk])
    return {
        "taskId": str(binding.pk),
        "channelId": str(stream.pk),
        "algorithmId": str(workflow.pk),
        "taskEnableStatus": 1 if binding.enabled else 0,
    }


def _parse_tasks(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise CompatError("任务列表格式不正确") from None
    if not isinstance(value, list) or not value:
        raise CompatError("请选择任务")
    rows = []
    for item in value:
        if not isinstance(item, dict):
            raise CompatError("任务列表格式不正确")
        rows.append(item)
    return rows


def _task_switch(request, payload):
    _require_staff(request)
    data = _payload(request, payload)
    switches = []
    if "tasks" in data:
        switches = _parse_tasks(data.get("tasks"))
    else:
        switches.append(data)
    affected = []
    with transaction.atomic():
        for item in switches:
            stream = _stream(request, item.get("channelId"))
            workflow = _workflow(item.get("algorithmId") or item.get("algorithmCode"))
            enabled = _switch_value(item.get("switch"), "启停状态")
            existing = _binding(stream.pk, workflow.pk)
            if existing is None and not enabled:
                continue
            geometry = existing.geometry if existing else {"areas": [], "shieldedAreas": []}
            overrides = existing.overrides if existing else {}
            _binding_write(
                stream, workflow,
                geometry=geometry,
                overrides=overrides,
                enabled=enabled,
                fps=(overrides or {}).get("analysisSpeed") or 2,
                actor=_user_id(request),
            )
            affected.append(stream.pk)
    _sync(affected)
    return {"updated": len(affected)}


def _task_delete(request, payload):
    _require_staff(request)
    data = _payload(request, payload)
    rows = _parse_tasks(data.get("tasks")) if "tasks" in data else [data]
    deleted = 0
    affected = []
    with transaction.atomic():
        for item in rows:
            binding = None
            if item.get("taskId") not in (None, ""):
                binding = WorkflowBinding.objects.filter(pk=_int_value(
                    item.get("taskId"), "任务编号", minimum=1)).first()
            else:
                stream = _stream(request, item.get("channelId"))
                workflow = _workflow(item.get("algorithmId") or item.get("algorithmCode"))
                binding = _binding(stream.pk, workflow.pk)
            if binding is None:
                continue
            _stream(request, binding.stream_id)
            affected.append(binding.stream_id)
            binding.delete()
            deleted += 1
    _sync(affected)
    return {"deleted": deleted}


def _task_list_channel(request, payload):
    data = _payload(request, payload)
    workflow = _workflow(data.get("algorithmId") or data.get("algorithmCode"))
    rows = StreamModel.objects.filter(workflow_bindings__version__workflow_id=workflow.pk,
                                      workflow_bindings__enabled=True)
    visible = visible_stream_ids(request)
    if visible is not None:
        rows = rows.filter(pk__in=visible)
    rows = rows.distinct().order_by("sort", "id")
    items = []
    for stream in rows:
        name = stream.nickname or stream.camera_name or stream.name or stream.code or f"#{stream.pk}"
        items.append({
            "id": str(stream.pk),
            "channelId": str(stream.pk),
            "videoChannelId": str(stream.pk),
            "channelName": name,
            "channelCode": stream.code,
        })
    return items


def _node_action(workflow, binding, node):
    node_type = node.get("type")
    definition = NODES.get(node_type) or {}
    return {
        "channelId": str(binding.stream_id),
        "taskId": str(binding.pk),
        "algorithmId": str(workflow.pk),
        "actionId": str(node.get("id") or ""),
        "name": definition.get("label") or node_type or "",
        "statusDesc": "运行中" if binding.enabled else "已停止",
        "statusDescKey": "api.error.Success" if binding.enabled else "api.error.ActionStop",
        "fps": binding.fps,
        "processCountPeriod": 0,
        "discardCountPeriod": 0,
        "insertCountPeriod": 0,
    }


def _task_running_detail(request, payload):
    data = _payload(request, payload)
    requested = data.get("tasks")
    bindings = (WorkflowBinding.objects
                .filter(enabled=True, version__workflow__archived=False)
                .select_related("stream", "version__workflow")
                .order_by("stream_id", "id"))
    visible = visible_stream_ids(request)
    if visible is not None:
        bindings = bindings.filter(stream_id__in=visible)
    if requested not in (None, "", []):
        task_ids = _ids(requested, "任务")
        bindings = bindings.filter(pk__in=task_ids)
    status = []
    for binding in bindings:
        workflow = binding.version.workflow
        name = (binding.stream.nickname or binding.stream.camera_name
                or binding.stream.name or binding.stream.code or f"#{binding.stream_id}")
        graph = binding.version.graph if isinstance(binding.version.graph, dict) else {}
        nodes = [item for item in (graph.get("nodes") or []) if isinstance(item, dict)]
        status.append({
            "channelId": str(binding.stream_id),
            "channelName": name,
            "taskId": str(binding.pk),
            "algorithmId": str(workflow.pk),
            "algorithmCode": str(workflow.pk),
            "algorithmName": workflow.name,
            "actionId": "",
            "name": workflow.name,
            "statusDesc": "运行中",
            "statusDescKey": "api.error.Success",
            "fps": binding.fps,
            "processCountPeriod": 0,
            "discardCountPeriod": 0,
            "insertCountPeriod": 0,
            "actionStatus": [_node_action(workflow, binding, node) for node in nodes],
            "actionDurationInfos": [],
            "previewDurationInfos": [],
        })
    return {"status": status}


def _task_apply_batch(request, payload):
    _require_staff(request)
    data = _payload(request, payload)
    workflow = _workflow(data.get("algorithmId") or data.get("algorithmCode"))
    targets = _ids(data.get("targetChannelIds"), "目标通道")
    if not targets:
        raise CompatError("请选择目标通道")
    source = None
    if data.get("sourceChannelId") not in (None, ""):
        source_stream = _stream(request, data.get("sourceChannelId"))
        source = _binding(source_stream.pk, workflow.pk)
    config = data.get("taskConfig") if isinstance(data.get("taskConfig"), dict) else {}
    params = config.get("params")
    if params is None and source is not None:
        params = (source.overrides or {}).get("params")
    if not isinstance(params, list):
        params = []
    affected = []
    with transaction.atomic():
        for target in targets:
            stream = _stream(request, target)
            existing = _binding(stream.pk, workflow.pk)
            geometry = existing.geometry if existing else {"areas": [], "shieldedAreas": []}
            overrides = deepcopy(existing.overrides) if existing and isinstance(existing.overrides, dict) else {}
            overrides["params"] = deepcopy(params)
            _binding_write(
                stream, workflow,
                geometry=geometry,
                overrides=overrides,
                enabled=bool(existing.enabled) if existing else False,
                fps=overrides.get("analysisSpeed") or 2,
                actor=_user_id(request),
            )
            affected.append(stream.pk)
    _sync(affected)
    return {"updated": len(affected)}


def _task_sync(request, payload):
    _require_staff(request)
    try:
        return edge_api._sync_layout(request, _payload(request, payload))
    except edge_api.GraphError as exc:
        raise CompatError(str(exc)) from None


# ---------------------------------------------------------------------------
# Algorithm (scenario task) endpoints


def _flow_item(workflow):
    metadata = _metadata(workflow)[1]
    return {
        "algorithmId": str(workflow.pk),
        "algorithmCode": str(workflow.pk),
        "algorithmName": workflow.name,
        "algorithmUsage": _algorithm_usage(workflow),
        "algorithmCategory": _algorithm_category(workflow),
        "remark": workflow.description or "",
        "region": metadata.get("region") or {"heads": []},
        "regionType": metadata.get("regionType") or "hexagon",
        "scheduleSupport": metadata.get("scheduleSupport", True),
    }


def _algorithm_pass_flow(request, payload):
    rows = [row for row in Workflow.objects.filter(archived=False).order_by("name", "id")
            if _algorithm_usage(row) == "1"]
    items = [_flow_item(row) for row in rows]
    return {"list": items, "rows": items, "total": len(items)}


def _algorithm_row(workflow):
    compat = _compat(workflow)
    counts = WorkflowBinding.objects.filter(version__workflow_id=workflow.pk)
    updated = workflow.updated_at
    if timezone.is_aware(updated):
        updated = timezone.localtime(updated)
    stamp = updated.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "algorithmId": str(workflow.pk),
        "algorithmCode": str(workflow.pk),
        "algorithmName": workflow.name,
        "algorithmCategory": str(compat.get("algorithmCategory") or "2"),
        "algorithmCategoryName": "",
        "algorithmUsage": str(compat.get("algorithmUsage") or "1"),
        "remark": workflow.description or "",
        "supplier": compat.get("supplier") or "",
        "checkType": compat.get("checkType") or 0,
        "eventType": compat.get("eventType") or "",
        "releaseTime": stamp,
        "updateTime": stamp,
        "models": [],
        "envStatus": {},
        "bindings": counts.count(),
        "enabledBindings": counts.filter(enabled=True).count(),
    }


def _algorithm_page(request, payload):
    data = _payload(request, payload)
    rows = [_algorithm_row(row) for row in Workflow.objects.filter(archived=False).order_by("name", "id")]
    name = _text(data.get("algorithmName"), "任务名称", 100).lower()
    if name:
        rows = [row for row in rows if name in row["algorithmName"].lower()]
    category = data.get("algorithmCategory")
    if category not in (None, ""):
        rows = [row for row in rows if row["algorithmCategory"] == str(category)]
    usage = data.get("algorithmUsage")
    if usage not in (None, ""):
        rows = [row for row in rows if row["algorithmUsage"] == str(usage)]
    algorithm_id = data.get("algorithmId")
    if algorithm_id not in (None, ""):
        rows = [row for row in rows if row["algorithmId"] == str(algorithm_id)]
    total = len(rows)
    page_num = _int_value(data.get("pageNum"), "页码", default=1, minimum=1)
    page_size = _int_value(data.get("pageSize"), "每页数量", default=12, minimum=1)
    start = (page_num - 1) * page_size
    paged = rows[start:start + page_size]
    return {
        "rows": paged,
        "list": paged,
        "total": total,
        "pageNum": page_num,
        "pageSize": page_size,
    }


def _algorithm_add(request, payload):
    _require_staff(request)
    name = _text(payload.get("algorithmName"), "任务名称", 32, required=True)
    if Workflow.objects.filter(name=name).exists():
        raise CompatError("任务名称已存在，请换一个名称")
    compat = {
        "algorithmCategory": str(payload.get("algorithmCategory") or "2"),
        "algorithmUsage": str(payload.get("algorithmUsage") or "1"),
        "eventType": payload.get("eventType") or "",
        "checkType": payload.get("checkType") or 0,
        "supplier": payload.get("supplier") or "",
    }
    draft = {"schema": 1, "nodes": [], "edges": [], "compat": compat}
    try:
        with transaction.atomic():
            workflow = Workflow.objects.create(
                name=name,
                description=_text(payload.get("remark"), "任务说明", 300),
                draft=draft,
            )
    except IntegrityError:
        raise CompatError("任务名称已存在，请换一个名称") from None
    return {"algorithmId": str(workflow.pk), "algorithmCode": str(workflow.pk)}


def _algorithm_update(request, payload):
    _require_staff(request)
    workflow = _workflow(payload.get("algorithmId") or payload.get("algorithmCode"))
    name = payload.get("algorithmName")
    if name is not None:
        name = _text(name, "任务名称", 32, required=True)
        if Workflow.objects.exclude(pk=workflow.pk).filter(name=name).exists():
            raise CompatError("任务名称已存在，请换一个名称")
        workflow.name = name
    if "remark" in payload:
        workflow.description = _text(payload.get("remark"), "任务说明", 300)
    draft = workflow.draft if isinstance(workflow.draft, dict) else {}
    compat = _compat(workflow)
    for key in ("algorithmCategory", "algorithmUsage", "eventType", "checkType", "supplier"):
        if key in payload:
            compat[key] = payload.get(key)
    draft["compat"] = compat
    if not isinstance(draft.get("nodes"), list):
        draft["nodes"] = []
    if not isinstance(draft.get("edges"), list):
        draft["edges"] = []
    workflow.draft = draft
    try:
        with transaction.atomic():
            workflow.save()
    except IntegrityError:
        raise CompatError("任务名称已存在，请换一个名称") from None
    return {"algorithmId": str(workflow.pk)}


def _algorithm_delete(request, payload):
    _require_staff(request)
    ids = _ids(payload.get("algorithmIds") if "algorithmIds" in payload else
               payload.get("ids") if "ids" in payload else payload.get("algorithmId"), "场景任务")
    if not ids:
        raise CompatError("请选择要删除的场景任务")
    affected = list(WorkflowBinding.objects.filter(version__workflow_id__in=ids)
                    .values_list("stream_id", flat=True).distinct())
    with transaction.atomic():
        WorkflowBinding.objects.filter(version__workflow_id__in=ids).update(
            enabled=False, updated_at=timezone.now())
        Workflow.objects.filter(pk__in=ids).update(archived=True, updated_at=timezone.now())
    _sync(affected)
    return {"deleted": len(ids)}


def _algorithm_upload(request, payload):
    _require_staff(request)
    raise CompatError("算法包上传暂未接入，请先将算法保存为场景任务")


# ---------------------------------------------------------------------------
# Picture analysis (aihost/PTaskDetectPic)


def _picture_bytes(payload):
    raw = None
    for key in ("image", "imageBase64", "picture", "imageData", "file"):
        if payload.get(key) not in (None, ""):
            raw = payload.get(key)
            break
    if isinstance(raw, str):
        if raw.startswith("data:"):
            _, _, raw = raw.partition(",")
        try:
            return base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError):
            raise CompatError("图片数据不是合法的 Base64") from None
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    path = payload.get("imagePath") or payload.get("filePath")
    if path:
        candidate = Path(str(path))
        if candidate.is_file():
            return candidate.read_bytes()
    upload_id = payload.get("uploadId")
    if upload_id:
        upload_id = str(upload_id)
        if upload_id.startswith("upload://"):
            upload_id = upload_id.split("://", 1)[1]
        media_root = Path(getattr(settings, "MEDIA_ROOT", None)
                          or (Path(settings.BASE_DIR) / "media"))
        candidates = [
            media_root / "uploads" / upload_id,
            media_root / "upload_temp" / upload_id,
            media_root / "upload" / upload_id,
            media_root / "tmp" / upload_id,
            Path(tempfile.gettempdir()) / "cosmo_uploads" / upload_id,
            Path(tempfile.gettempdir()) / "cosmo-uploads" / upload_id,
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate.read_bytes()
        raise CompatError("图片上传已过期，请重新上传")
    raise CompatError("请上传图片或提供有效的 uploadId")


def _debug_run(graph, geometry, pixels, *, fps, live_vlm=True, probe_vlm=True, overrides=None):
    from app.workflows.debug import run_debug

    return run_debug(
        graph, geometry, pixels,
        fps=fps, until=None, live_vlm=live_vlm, live_lookup=False,
        probe_vlm=probe_vlm, overrides=overrides or {},
    )


def _targets_from_trace(trace, width, height):
    targets = []
    width = width or 1
    height = height or 1
    for item in trace:
        if item.get("type") not in {"detect", "detect_async"}:
            continue
        for packet in (item.get("detail") or {}).get("out", []):
            for obj in packet.get("objects") or []:
                box = obj.get("box")
                if not isinstance(box, (list, tuple)) or len(box) != 4:
                    continue
                try:
                    left, top, right, bottom = (float(value) for value in box)
                except (TypeError, ValueError):
                    continue
                label = str(obj.get("label") or "unknown")
                try:
                    score = float(obj.get("score") or 0)
                except (TypeError, ValueError):
                    score = 0.0
                targets.append({
                    "texts": [label],
                    "confidence": [{"label": label, "confidence": score}],
                    "box": {
                        "x": left / width,
                        "y": top / height,
                        "width": max(0.0, right - left) / width,
                        "height": max(0.0, bottom - top) / height,
                    },
                    "bLogicResult": False,
                    "decision": "unknown",
                    "featurePreview": "",
                })
                if len(targets) >= 200:
                    return targets
    return targets


def _vlm_from_trace(trace):
    results = []
    for item in trace:
        if item.get("type") != "vlm":
            continue
        for packet in (item.get("detail") or {}).get("out", []):
            vision = packet.get("vision")
            if vision is not None:
                results.append({"nodeId": item.get("node"), "result": vision})
    return results


def _ptask_detect_pic(request, payload):
    _require_staff(request)
    data = _payload(request, payload)
    workflow = _workflow(data.get("algorithmCode") or data.get("algorithmId"))
    graph = _graph(workflow)
    if graph is None:
        raise CompatError("该场景任务还没有编排内容")
    try:
        from app.workflows.debug import decode_image
        pixels = decode_image(_picture_bytes(data))
    except CompatError:
        raise
    except Exception as exc:
        raise CompatError(f"图片无法解码，请上传 JPG/PNG 图片：{exc}") from None
    geometry = data.get("geometry")
    if not isinstance(geometry, dict):
        geometry = {}
    fps = _int_value(data.get("fps") or data.get("analysisSpeed"), "分析帧率", default=2)
    overrides = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
    try:
        result = _debug_run(
            graph, geometry, pixels,
            fps=max(0.2, min(12.0, float(fps))),
            live_vlm=data.get("live_vlm", True) is not False,
            probe_vlm=data.get("probe_vlm", True) is not False,
            overrides=overrides,
        )
    except edge_api.GraphError as exc:
        raise CompatError(str(exc)) from None
    trace = result.get("trace") or []
    data_result = dict(result)
    data_result.update({
        "schemaVersion": 2,
        "algorithmCode": str(workflow.pk),
        "algorithmName": workflow.name,
        "targetList": _targets_from_trace(trace, result.get("width"), result.get("height")),
        "areaList": [],
        "vlmResults": _vlm_from_trace(trace),
        "outputs": [],
        "nodes": [
            {
                "nodeId": item.get("node"),
                "name": (NODES.get(item.get("type")) or {}).get("label") or item.get("type"),
                "state": item.get("state"),
            }
            for item in trace
        ],
    })
    return data_result


# ---------------------------------------------------------------------------
# edge_api bridge


def _edge(request, action, payload):
    try:
        return edge_api._dispatch(request, action, _payload(request, payload))
    except edge_api.GraphError as exc:
        raise CompatError(str(exc)) from None
    except (ValueError, TypeError, KeyError) as exc:
        raise CompatError(str(exc)) from None


# ---------------------------------------------------------------------------
# dispatch


def _dispatch_task(request, action, payload):
    if action == "selectallalgorithminfo":
        return _task_select_all(request, payload)
    if action == "selectconfigbyalgorithmid":
        return _task_config_detail(request, payload)
    if action == "saveorupdate":
        return _task_save(request, payload)
    if action == "listchannel":
        return _task_list_channel(request, payload)
    if action == "switchtask":
        return _task_switch(request, payload)
    if action == "batchswitchtask":
        return _task_switch(request, payload)
    if action in {"batchdelete", "delete"}:
        return _task_delete(request, payload)
    if action == "runningdetail":
        return _task_running_detail(request, payload)
    if action == "applyparamsbatch":
        return _task_apply_batch(request, payload)
    if action == "syncalgparamtotaskconfig":
        return _task_sync(request, payload)
    raise CompatError("该任务功能尚未接入：" + action)


def _dispatch_algorithm(request, action, payload):
    if action == "passflowlist":
        return _algorithm_pass_flow(request, payload)
    if action == "page":
        return _algorithm_page(request, payload)
    if action == "add":
        return _algorithm_add(request, payload)
    if action == "update":
        return _algorithm_update(request, payload)
    if action == "delete":
        return _algorithm_delete(request, payload)
    if action == "upload":
        return _algorithm_upload(request, payload)
    if action == "layout/list":
        result = _edge(request, "algorithmLayoutList", payload)
        usage = _payload(request, payload).get("algorithmUsage")
        items = []
        for item in result.get("list", []):
            workflow = Workflow.objects.filter(pk=item.get("id"), archived=False).first()
            if workflow is None:
                continue
            if usage not in (None, "", -1, "-1") and _algorithm_usage(workflow) != str(usage):
                continue
            items.append({
                **item,
                "algorithmId": str(workflow.pk),
                "algorithmCode": str(workflow.pk),
                "algorithmName": item.get("name") or workflow.name,
                "algorithmUsage": _algorithm_usage(workflow),
                "algorithmCategory": _algorithm_category(workflow),
            })
        return {"list": items}
    if action == "layout/detail":
        return _edge(request, "algorithmLayoutDetail", payload)
    if action == "layout/save":
        _require_staff(request)
        return _edge(request, "saveAlgorithmLayout", payload)
    if action == "layout/exportsinglealg":
        return _edge(request, "exportSingleAlg", payload)
    raise CompatError("该算法功能尚未接入：" + action)


def _dispatch_aihost(request, action, payload):
    if action == "ptaskdetectpic":
        return _ptask_detect_pic(request, payload)
    if action in {"ptaskcreate", "ptaskcancle"}:
        _require_staff(request)
        return {}
    raise CompatError("该图片分析功能尚未接入：" + action)


def handle(request, endpoint, payload):
    low = endpoint.lower().strip("/")
    if low in {"atomic/action/list", "atomic/model/list"}:
        action = "atomicActionList" if low.endswith("action/list") else "atomicModelList"
        return _edge(request, action, payload)
    if low.startswith("task/"):
        return _dispatch_task(request, low[len("task/"):], payload)
    if low.startswith("algorithm/"):
        return _dispatch_algorithm(request, low[len("algorithm/"):], payload)
    if low.startswith("aihost/"):
        return _dispatch_aihost(request, low[len("aihost/"):], payload)
    raise CompatError("未知的任务操作：" + endpoint)
