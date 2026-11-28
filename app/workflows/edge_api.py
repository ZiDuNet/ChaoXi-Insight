"""CosmoEdge-compatible workflow API.

The cosmo-edge editor only understands its own ``AtomicAction`` / AlgorithmData
commands.  This module translates those commands to the local workflow graph
without changing the editor, compiler or runtime contracts.

All responses use the cosmo-edge envelope::

    {"resCode": 1, "resMsg": [], "resData": {...}}

Business failures still return HTTP 200 with ``resCode`` 0 unless the caller is
not logged in, which returns HTTP 401.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect

from app.models import AlgorithmModel, LLMModel, StreamModel
from app.utils.GlobalUtils import g_session_key_user
from app.workflows import service
from app.workflows.graph import ALL, GraphError, NODES, PALETTE_NODES, compile_graph
from app.workflows.models import Workflow, WorkflowVersion


MAX_BODY = 4 << 20
WRITE_ACTIONS = {"saveAlgorithmLayout", "syncAlgParamToTaskConfig"}

# The front-end's type vocabulary from the compatibility contract.
_TYPE_MAP = {
    "text": "text",
    "key": "text",
    "textarea": "textarea",
    "number": "number",
    "int": "number",
    "bool": "switch",
    "select": "select",
    "tags": "labelsSelect",
    "ref": "select",
    "scenes": "visualQuestions",
    "path": "text",
    "value": "text",
    "clock": "text",
    "connector": "select",
    "collection": "select",
    "dataset": "select",
    "metadata": "textarea",
}
_SELECT_KINDS = {"select", "model", "vlm", "ref", "connector", "dataset", "collection",
                 "tags", "scenes"}
_RESOURCE_KINDS = {"model", "vlm", "connector", "dataset"}
_TEXT_KINDS = {"text", "key", "textarea", "path", "ref", "select", "collection", "clock"}

# A few fields are only meaningful when a sibling choice has a specific value.
# The graph contract stores ``choices`` on the controlling field; these entries
# are the field-to-choice associations used by the cosmo-edge inspector.
_DEPENDS_ON = {
    ("zone_rule", "line"): ("rule", "line_crossing"),
    ("zone_rule", "direction"): ("rule", "line_crossing"),
    ("zone_rule", "once"): ("rule", "line_crossing"),
    ("zone_rule", "count"): ("rule", "density"),
    ("zone_rule", "scope"): ("rule", "intrusion"),
    ("count", "shift_hour"): ("period", "shift"),
    ("output", "status"): ("record", "1"),
    ("output", "severity"): ("alarm", "1"),
    ("output", "require_review"): ("alarm", "1"),
    ("output", "policy"): ("notify", "1"),
    ("output", "dataset"): ("sample", "1"),
    ("output", "reason"): ("sample", "1"),
    ("output", "metadata"): ("sample", "1"),
}

# Fields that stay in the basic section even though their graph definition has
# not been annotated yet.  Everything else remains level 1.
_FALLBACK_ADVANCED = {
    "lookup": {"select"},
}

_HEAD_NAMES = {"region": "主区域", "line": "警戒线"}


def _ok(data):
    return JsonResponse(
        {"resCode": 1, "resMsg": [], "resData": data},
        json_dumps_params={"ensure_ascii": False},
    )


def _fail(text, code="ERROR", status=200):
    return JsonResponse(
        {"resCode": 0, "resMsg": [{"msgCode": code, "msgText": str(text)}], "resData": {}},
        status=status,
        json_dumps_params={"ensure_ascii": False},
    )


def _session_user(request):
    session = getattr(request, "session", None) or {}
    try:
        return session.get(g_session_key_user) or None
    except AttributeError:
        return None


def _user_value(user, key):
    if isinstance(user, dict):
        return user.get(key)
    return getattr(user, key, None)


def _staff(user):
    return bool(_user_value(user, "is_superuser") or _user_value(user, "is_staff"))


def _user_id(user, fallback=0):
    value = _user_value(user, "id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _body(request):
    if len(request.body) > MAX_BODY:
        raise GraphError("请求不能超过 4 MiB")
    if not request.body:
        return {}
    try:
        value = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise GraphError("请求 JSON 格式不正确") from None
    if not isinstance(value, dict):
        raise GraphError("请求必须是 JSON 对象")
    return value


def _json_value(value, expected, label, empty):
    if value is None or value == "":
        return deepcopy(empty)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise GraphError(f"{label}不是合法的 JSON 字符串") from None
    if not isinstance(value, expected):
        raise GraphError(f"{label}格式不正确")
    return value


def _int_value(value, label, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise GraphError(f"{label}必须是整数")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise GraphError(f"{label}必须是整数") from None


def _string(value, label, limit=8000):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise GraphError(f"{label}必须是文本")
    value = value.strip()
    if len(value) > limit:
        raise GraphError(f"{label}不能超过 {limit} 个字符")
    return value


def _number(value, default=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value < -20000 or value > 20000:
        return default
    return round(value)


def _param_type(node_name, key, spec):
    kind = spec.get("kind")
    if kind == "mapping":
        return None
    if kind == "model":
        return "modelSelect_detector"
    if kind == "vlm":
        return "modelSelect_qwen3vl"
    return _TYPE_MAP.get(kind, "text")


def _level(node_name, key, spec):
    if spec.get("advanced"):
        return "2"
    if key in _FALLBACK_ADVANCED.get(node_name, set()):
        return "2"
    return "1"


def _options(node_name, key, spec):
    choices = spec.get("choices")
    if isinstance(choices, dict):
        return [{"name": label, "value": str(value)} for value, label in choices.items()]
    if spec.get("kind") == "bool":
        return [{"name": "开启", "value": "1"}, {"name": "关闭", "value": "0"}]
    if spec.get("kind") == "ref":
        value = spec.get("default") or ("line" if spec.get("geometry") == "line" else "region")
        name = _HEAD_NAMES.get(value) or spec.get("label") or value
        return [{"name": name, "value": value}]
    return []


def _encode(value, spec):
    kind = spec.get("kind")
    if value is None:
        return ""
    if kind == "bool":
        return "1" if value else "0"
    if kind == "tags":
        if isinstance(value, (list, tuple)):
            return ",".join(str(item) for item in value)
        return str(value)
    if kind == "scenes":
        if isinstance(value, str):
            return value
        if not value:
            return ""
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if kind in {"metadata", "mapping"}:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if kind == "value":
        if isinstance(value, str):
            return value
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "null"
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _decode(raw, spec, node_id, key):
    kind = spec.get("kind")
    if raw is None:
        return deepcopy(spec.get("default"))
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in {"1", "true", "on", "yes", "开启"}:
            return True
        if text in {"0", "false", "off", "no", "关闭", ""}:
            return False
        raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：开关值不正确")
    if kind == "int":
        if isinstance(raw, bool):
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：必须是整数")
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float) and raw.is_integer():
            return int(raw)
        text = str(raw).strip()
        if not text:
            return deepcopy(spec.get("default"))
        try:
            return int(text)
        except ValueError:
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：必须是整数") from None
    if kind == "number":
        if isinstance(raw, bool):
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：必须是数值")
        if isinstance(raw, (int, float)):
            return raw
        text = str(raw).strip()
        if not text:
            return deepcopy(spec.get("default"))
        try:
            if "." in text or "e" in text.lower():
                return float(text)
            return int(text)
        except ValueError:
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：必须是数值") from None
    if kind == "tags":
        if isinstance(raw, list):
            return [str(item).strip() for item in raw if str(item).strip()]
        text = str(raw).strip()
        return [item.strip() for item in text.split(",") if item.strip()] if text else []
    if kind == "scenes":
        if isinstance(raw, list):
            return deepcopy(raw)
        text = str(raw).strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：场景定义不是合法 JSON") from None
        if not isinstance(value, list):
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：场景定义格式不正确")
        return value
    if kind in {"metadata", "mapping"}:
        if isinstance(raw, dict):
            return deepcopy(raw)
        text = str(raw).strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：映射不是合法 JSON") from None
        if not isinstance(value, dict):
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：映射格式不正确")
        return value
    if kind == "value":
        if not isinstance(raw, str):
            return raw
        text = raw.strip()
        if not text:
            return ""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    if kind in _RESOURCE_KINDS:
        if isinstance(raw, bool) or raw == "":
            return None
        if isinstance(raw, int):
            return raw
        try:
            return int(str(raw).strip())
        except ValueError:
            raise GraphError(f"节点 {node_id} · {spec.get('label', key)}：请选择有效资源") from None
    if kind in _TEXT_KINDS or kind is None:
        return str(raw).strip()
    return raw


def _param(node_name, key, spec):
    param_type = _param_type(node_name, key, spec)
    if param_type is None:
        return None
    item = {
        "key": key,
        "name": spec.get("label", key),
        "type": param_type,
        "defaultValue": _encode(spec.get("default"), spec),
        "description": spec.get("help") or "",
        "failedTip": "请选择" if spec.get("kind") in _SELECT_KINDS else "请填写",
        "level": _level(node_name, key, spec),
        "regexpr": "",
        "options": _options(node_name, key, spec),
    }
    dependency = _DEPENDS_ON.get((node_name, key))
    if dependency:
        item["dependsOn"] = {"key": dependency[0], "value": dependency[1]}
    return item


def _action(node_name):
    node = NODES[node_name]
    params = [
        param for key, spec in node["fields"].items()
        if (param := _param(node_name, key, spec)) is not None
    ]
    return {
        "id": node_name,
        "actionName": node["label"],
        "actionUsage": 1,
        "actionType": 1,
        "businessCategory": "1",
        "remark": node.get("description") or "",
        "inputParamConfig": json.dumps(params, ensure_ascii=False, separators=(",", ":")),
    }


def _catalog():
    return {"list": [_action(name) for name in PALETTE_NODES if NODES.get(name, {}).get("palette")]}


def _labels(raw):
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return [item.strip() for item in raw.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item) for item in value]
    return []


def _model_item(model, *, detector):
    if detector:
        name = model.name or ""
        labels = _labels(getattr(model, "labels", ""))
        conf = float(getattr(model, "conf_threshold", 0) or 0)
    else:
        name = model.name or getattr(model, "model_name", "") or ""
        labels = []
        conf = 0.0
    return {"code": str(model.pk), "name": name, "labels": labels, "conf": conf}


def _models(action_id):
    if action_id == "detect":
        rows = (AlgorithmModel.objects
                .filter(state=1, task_type=AlgorithmModel.TASK_DETECT)
                .order_by("-is_default", "name", "id"))
        return {"list": [_model_item(row, detector=True) for row in rows]}
    if action_id == "vlm":
        rows = LLMModel.objects.filter(inference_tool="OpenAI").order_by("name", "id")
        return {"list": [_model_item(row, detector=False) for row in rows]}
    return {"list": []}


def _workflows():
    rows = Workflow.objects.filter(archived=False).order_by("name", "id")
    return {"list": [{"id": row.pk, "name": row.name} for row in rows]}


def _channel_rows():
    rows = StreamModel.objects.order_by("sort", "id")
    items = []
    for row in rows:
        items.append({
            "id": row.pk,
            "name": row.nickname or row.camera_name or row.name or row.code or f"#{row.pk}",
            "streamUrl": row.analysis_stream_url or row.pull_stream_url or "",
            "status": "online" if row.forward_state == 1 else "offline",
            "enabled": True,
        })
    return {"list": items}


def _graph_only(value):
    if not isinstance(value, dict):
        return {"schema": 1, "nodes": [], "edges": []}
    return {
        "schema": 1,
        "nodes": deepcopy(value.get("nodes") or []),
        "edges": deepcopy(value.get("edges") or []),
    }


def _has_graph(value):
    return isinstance(value, dict) and isinstance(value.get("nodes"), list)


def _detail_graph(workflow):
    draft = getattr(workflow, "draft", None)
    if _has_graph(draft):
        return draft
    active = getattr(workflow, "active_version", None)
    if active is not None and _has_graph(getattr(active, "graph", None)):
        return active.graph
    raise GraphError("该流程还没有编排数据")


def _metadata_params(graph):
    seen = set()
    params = []
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        node_name = node.get("type")
        definition = NODES.get(node_name)
        if not definition:
            continue
        for key, spec in definition["fields"].items():
            if key in seen:
                continue
            param = _param(node_name, key, spec)
            if param is None:
                continue
            seen.add(key)
            params.append(param)
    return params


def _region_heads(graph):
    heads = {}
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        definition = NODES.get(node.get("type"))
        if not definition:
            continue
        config = node.get("config") or {}
        for key, spec in definition["fields"].items():
            if spec.get("kind") != "ref":
                continue
            value = config.get(key) or spec.get("default")
            if not value:
                continue
            value = str(value)
            heads.setdefault(value, {
                "name": _HEAD_NAMES.get(value) or spec.get("label") or value,
                "value": value,
                "type": spec.get("geometry") or "polygon",
            })
    if "region" not in heads:
        heads = {"region": {"name": "主区域", "value": "region", "type": "polygon"}, **heads}
    return list(heads.values())


def _metadata(graph, params):
    heads = _region_heads(graph)
    return {
        "params": params,
        "region": {"heads": heads},
        "regionType": "hexagon",
        "scheduleSupport": True,
    }


def _node_params(node):
    node_name = node.get("type")
    definition = NODES.get(node_name)
    config = node.get("config") or {}
    params = []
    if not definition:
        for key, value in config.items():
            params.append({"key": key, "value": _encode(value, {})})
        return params
    for key, spec in definition["fields"].items():
        if key == "input_map":
            continue
        value = config.get(key, spec.get("default"))
        params.append({"key": key, "value": _encode(value, spec)})
    return params


def _flow_item(node, pre, output=None):
    node_name = node.get("type")
    definition = NODES.get(node_name) or {}
    atomic = {"x": _number(node.get("x", 0)), "y": _number(node.get("y", 0))}
    if output:
        atomic["output"] = output
    return {
        "flowActionId": str(node.get("id")),
        "preFlowActionId": str(pre),
        "actionId": node_name,
        "actionName": definition.get("label") or node_name,
        "configObject": {
            "params": _node_params(node),
            "webConfig": {
                "labelList": [],
                "labelFilterList": [],
                "metaDataParams": [],
                "atomic": atomic,
            },
        },
    }


def _flow_items(graph):
    nodes = [node for node in (graph.get("nodes") or []) if isinstance(node, dict) and node.get("id")]
    edges = [edge for edge in (graph.get("edges") or []) if isinstance(edge, dict)]
    incoming = {}
    for edge in edges:
        target = edge.get("target")
        if target is None:
            continue
        incoming.setdefault(target, []).append(edge)
    items = []
    known = set()
    for node in nodes:
        ident = node.get("id")
        if ident in known:
            continue
        known.add(ident)
        if not incoming.get(ident):
            items.append(_flow_item(node, "-1"))
        for edge in incoming.get(ident, []):
            items.append(_flow_item(node, edge.get("source", "-1"), edge.get("output")))
    return items


def _algorithm_data(workflow):
    graph = _detail_graph(workflow)
    draft = getattr(workflow, "draft", None)
    stored_params = draft.get("params") if isinstance(draft, dict) else None
    params = stored_params if isinstance(stored_params, list) else _metadata_params(graph)
    params = [param for param in params if isinstance(param, dict)]
    metadata = _metadata(graph, params)
    return {
        "algorithmCode": str(workflow.pk),
        "algorithmId": str(workflow.pk),
        "algorithmName": workflow.name,
        "algorithmUsage": "1",
        "algorithmCategory": "",
        "remark": workflow.description or "",
        "algorithmProcessdata": json.dumps(_flow_items(graph), ensure_ascii=False, separators=(",", ":")),
        "algorithmMetadata": json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
        "atomicList": "[]",
    }


def _workflow(workflow_id, *, include_archived=False):
    query = Workflow.objects.filter(pk=workflow_id)
    if not include_archived:
        query = query.filter(archived=False)
    workflow = query.select_related("active_version").first()
    if workflow is None:
        raise GraphError("流程不存在")
    return workflow


def _infer_output(source_type, target_type):
    outputs = NODES[source_type]["outputs"]
    accepted = set(NODES[target_type]["input_types"])
    for port, kind in outputs.items():
        kinds = set(ALL) if kind == "same" else {kind}
        if kinds & accepted:
            return port
    return next(iter(outputs), None)


def _node_config(node_type, params, node_id):
    definition = NODES[node_type]
    supplied = {}
    if isinstance(params, dict):
        entries = params.items()
    elif isinstance(params, list):
        entries = []
        for entry in params:
            if not isinstance(entry, dict) or entry.get("key") is None:
                continue
            entries.append((str(entry.get("key")), entry.get("value")))
    elif params is None or params == "":
        entries = []
    else:
        raise GraphError(f"节点 {node_id} 的参数格式不正确")
    for key, value in entries:
        if key not in definition["fields"]:
            raise GraphError(f"节点 {node_id} 存在未知参数：{key}")
        supplied[key] = value
    config = {}
    for key, spec in definition["fields"].items():
        if key in supplied:
            config[key] = _decode(supplied[key], spec, node_id, key)
        else:
            config[key] = deepcopy(spec.get("default"))
    return config


def _items_to_graph(items):
    if not isinstance(items, list):
        raise GraphError("算法流程格式不正确")
    nodes = {}
    order = []
    pending_edges = []
    for item in items:
        if not isinstance(item, dict):
            raise GraphError("算法流程项格式不正确")
        flow_id = str(item.get("flowActionId") or "").strip()
        if not flow_id or flow_id == "-1":
            raise GraphError("算法流程项缺少节点标识")
        action_id = item.get("actionId")
        if not isinstance(action_id, str) or action_id not in NODES:
            raise GraphError(f"未知节点类型：{action_id or '空'}")
        pre = item.get("preFlowActionId")
        pre = "-1" if pre is None or pre == "" or pre == "-1" or pre == -1 else str(pre).strip()
        config_object = item.get("configObject") or {}
        if not isinstance(config_object, dict):
            raise GraphError(f"节点 {flow_id} 的配置格式不正确")
        config = _node_config(action_id, config_object.get("params") or [], flow_id)
        web_config = config_object.get("webConfig") or {}
        atomic = web_config.get("atomic") if isinstance(web_config, dict) else {}
        if not isinstance(atomic, dict):
            atomic = {}
        x = _number(atomic.get("x"), len(order) * 280)
        y = _number(atomic.get("y"), 0)
        if flow_id in nodes:
            if nodes[flow_id]["type"] != action_id:
                raise GraphError(f"节点 {flow_id} 同时被声明为两种类型")
            if nodes[flow_id]["config"] != config:
                raise GraphError(f"节点 {flow_id} 的多条流程项参数不一致")
            if "x" in atomic:
                nodes[flow_id]["x"] = x
            if "y" in atomic:
                nodes[flow_id]["y"] = y
        else:
            nodes[flow_id] = {
                "id": flow_id,
                "type": action_id,
                "config": config,
                "x": x,
                "y": y,
            }
            order.append(flow_id)
        if pre != "-1":
            pending_edges.append((pre, flow_id, atomic.get("output")))
    for source, target, _ in pending_edges:
        if source not in nodes:
            raise GraphError(f"缺少节点 {source} 的定义")
    edges = []
    for source, target, hint in pending_edges:
        source_type = nodes[source]["type"]
        target_type = nodes[target]["type"]
        output = hint if isinstance(hint, str) and hint in NODES[source_type]["outputs"] else None
        if output is None:
            output = _infer_output(source_type, target_type)
        if output is None:
            raise GraphError(f"无法确定节点 {source} 到 {target} 的输出端口")
        edges.append({"source": source, "output": output, "target": target})
    return {"schema": 1, "nodes": [nodes[ident] for ident in order], "edges": edges}


def _save_layout(body):
    workflow_id = _int_value(
        body.get("algorithmId", body.get("algorithmCode", body.get("id"))),
        "流程编号",
        default=None,
    )
    if workflow_id in {0, -1}:
        workflow_id = None
    items = _json_value(body.get("algorithmProcessdata"), list, "算法流程", [])
    metadata = _json_value(body.get("algorithmMetadata"), dict, "算法元数据", {})
    graph = _items_to_graph(items)
    try:
        compile_graph(graph, strict=False)
    except GraphError as exc:
        raise GraphError(f"算法图不合法：{exc}") from exc
    params = metadata.get("params")
    if not isinstance(params, list):
        params = _metadata_params(graph)
    params = [param for param in params if isinstance(param, dict)]
    draft = {
        "schema": 1,
        "nodes": graph["nodes"],
        "edges": graph["edges"],
        "params": params,
    }
    name = _string(body.get("algorithmName"), "算法名称", 120)
    description = _string(body.get("remark"), "算法说明", 2000)
    with transaction.atomic():
        if workflow_id is None:
            if not name:
                raise GraphError("请填写算法名称")
            workflow = Workflow.objects.filter(name=name, archived=False).first()
            if workflow is None:
                workflow = Workflow.objects.create(name=name, description=description, draft=draft)
                return {"id": workflow.pk}
            if workflow.draft == draft and (not description or workflow.description == description):
                return {"id": workflow.pk}
            Workflow.objects.filter(pk=workflow.pk).update(
                description=description or workflow.description,
                draft=draft,
                draft_revision=F("draft_revision") + 1,
                updated_at=timezone.now(),
            )
            return {"id": workflow.pk}
        workflow = Workflow.objects.select_for_update().filter(pk=workflow_id, archived=False).first()
        if workflow is None:
            raise GraphError("流程不存在")
        next_name = name or workflow.name
        next_description = description if body.get("remark") is not None else workflow.description
        if next_name != workflow.name and Workflow.objects.exclude(pk=workflow.pk).filter(name=next_name).exists():
            raise GraphError("名称已存在，请换一个名称")
        if workflow.draft == draft and workflow.name == next_name and workflow.description == next_description:
            return {"id": workflow.pk}
        Workflow.objects.filter(pk=workflow.pk).update(
            name=next_name,
            description=next_description,
            draft=draft,
            draft_revision=F("draft_revision") + 1,
            updated_at=timezone.now(),
        )
    return {"id": workflow_id}


def _publish_with_params(workflow_id, actor):
    """Publish a draft whose top-level ``params`` are not part of the graph."""
    workflow = Workflow.objects.filter(pk=workflow_id, archived=False).first()
    if workflow is None:
        raise GraphError("流程不存在")
    draft = workflow.draft or {}
    if not isinstance(draft, dict) or "params" not in draft:
        return service.publish(workflow_id, workflow.draft_revision, actor)
    graph = _graph_only(draft)
    compiled = compile_graph(graph)
    problems = service.publish_problems(compiled.graph)
    if problems:
        raise GraphError("发布前请先补齐：" + "；".join(problems[:6]))
    snapshot = service.resolve_resources(compiled)
    snapshot["params"] = deepcopy(draft.get("params"))
    with transaction.atomic():
        if not Workflow.objects.filter(
            pk=workflow_id, draft_revision=workflow.draft_revision, archived=False
        ).update(updated_at=timezone.now()):
            raise GraphError("草稿已改变，请保存或重新加载后发布")
        previous = WorkflowVersion.objects.filter(workflow_id=workflow_id)
        latest = previous.order_by("-number").first()
        if latest and latest.graph == compiled.graph and latest.models_snapshot == snapshot:
            version = latest
        else:
            number = (previous.aggregate(number=Max("number"))["number"] or 0) + 1
            version = WorkflowVersion.objects.create(
                workflow_id=workflow_id,
                number=number,
                graph=compiled.graph,
                models_snapshot=snapshot,
                publisher_id=actor,
            )
        Workflow.objects.filter(pk=workflow_id).update(active_version=version)
    return version


def _ids(value):
    if value is None or value == "":
        return []
    if isinstance(value, list):
        raw = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except json.JSONDecodeError:
                raise GraphError("流程编号格式不正确") from None
        else:
            raw = [item for item in text.split(",") if item.strip()]
    else:
        raw = [value]
    result = []
    for item in raw:
        number = _int_value(item, "流程编号", default=None)
        if number is not None and number not in result:
            result.append(number)
    return result


def _sync_layout(request, body):
    raw = body.get("ids") if body else None
    if raw is None:
        raw = request.GET.get("ids")
    workflow_ids = _ids(raw)
    if not workflow_ids:
        raise GraphError("请选择要发布的流程")
    actor = _user_id(_session_user(request))
    for workflow_id in workflow_ids:
        _publish_with_params(workflow_id, actor)
    return {}


def _export_layout(request, body):
    workflow_id = _int_value(
        body.get("id", request.GET.get("id")),
        "流程编号",
        default=None,
    )
    if workflow_id is None:
        raise GraphError("缺少流程编号")
    workflow = _workflow(workflow_id)
    data = _algorithm_data(workflow)
    root = Path(getattr(settings, "MEDIA_ROOT", None) or (Path(settings.BASE_DIR) / "media"))
    directory = root / "edge_exports"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"algorithm-{workflow.pk}.json"
        temporary = directory / f".{target.name}.tmp"
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        raise GraphError("导出文件写入失败") from exc
    media_url = getattr(settings, "MEDIA_URL", "/media/") or "/media/"
    if not media_url.startswith("/"):
        media_url = "/" + media_url
    url = media_url.rstrip("/") + "/edge_exports/" + target.name
    return {"url": url}


def _request_value(request, body, key, default=None):
    if request.method == "GET":
        return request.GET.get(key, default)
    return body.get(key, request.GET.get(key, default))


def _dispatch(request, action, body):
    if action == "atomicActionList":
        return _catalog()
    if action == "atomicModelList":
        return _models(_request_value(request, body, "actionId", ""))
    if action == "algorithmLayoutList":
        return _workflows()
    if action == "algorithmLayoutDetail":
        workflow_id = _int_value(
            _request_value(request, body, "id", _request_value(request, body, "algorithmId")),
            "流程编号",
            default=None,
        )
        if workflow_id is None:
            raise GraphError("缺少流程编号")
        return _algorithm_data(_workflow(workflow_id))
    if action == "saveAlgorithmLayout":
        return _save_layout(body)
    if action == "getChannelList":
        return _channel_rows()
    if action == "syncAlgParamToTaskConfig":
        return _sync_layout(request, body)
    if action == "exportSingleAlg":
        return _export_layout(request, body)
    if action in {"queryAudioFile", "queryAudioDevice"}:
        return {"list": []}
    raise GraphError(f"未知操作：{action}")


@csrf_protect
def api(request):
    """Single entry point for ``/workflow/edge/api?action=...``."""
    user = _session_user(request)
    if not user:
        return _fail("请先登录", "UNAUTHORIZED", status=401)
    if not _staff(user):
        return _fail("需要管理员权限", "FORBIDDEN")
    if request.method not in {"GET", "POST"}:
        return _fail("仅支持 GET 或 POST")
    try:
        body = _body(request) if request.method == "POST" else {}
        action = request.GET.get("action") or body.get("action")
        if not action:
            raise GraphError("缺少 action 参数")
        if action in WRITE_ACTIONS and request.method != "POST":
            raise GraphError("该操作需要 POST")
        return _ok(_dispatch(request, action, body))
    except GraphError as exc:
        return _fail(exc)
    except IntegrityError:
        return _fail("名称已存在或数据冲突，请修改后重试")
    except (ValueError, TypeError, KeyError, Workflow.DoesNotExist) as exc:
        return _fail(exc)
    except Exception:
        return _fail("服务处理失败，请稍后重试")
