"""Workflow authoring, publication and camera rollout."""

import json
import logging
import time
from collections import Counter
from math import isfinite

from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Count, F, Max
from django.utils import timezone

from app.models import AlgorithmModel, LLMModel, ModelRevision, NotificationChannel, StreamModel
from app.services.analysis_state import sync_stream_analysis_enabled
from app.services.model_revisions import EXECUTION_FIELDS
from app.workflows.engine import bindings_stamp, stable_id
from app.workflows.graph import GraphError, NODES, check_overrides, compile_graph, inspect_geometry
from app.workflows.models import (Workflow, WorkflowBinding, WorkflowConnector, WorkflowDataset, WorkflowKnowledge,
                                  WorkflowVersion)
from app.workflows.resources import pinned_artifact, root, runtime_models

MAX_BINDINGS = 16
logger = logging.getLogger(__name__)


class RevisionConflict(GraphError):
    pass


def _database_busy(error):
    message = str(error).lower()
    return "database is locked" in message or "database table is locked" in message


def _retry_locked(operation, message):
    """Retry a short write when another camera process holds SQLite's lock."""
    delay = 0.08
    for attempt in range(5):
        try:
            return operation()
        except OperationalError as exc:
            if not _database_busy(exc) or attempt == 4:
                raise GraphError(message) from exc
            time.sleep(delay)
            delay *= 2


def named(value, limit=120):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise GraphError(f"名称长度须为 1–{limit} 个字符")
    return value.strip()


def vlm_signature(model):
    return stable_id(model.pk, model.api_url, model.model_name, model.timeout, model.inference_tool)


def connector_signature(connector):
    return stable_id(connector.pk, connector.url, connector.token_env)


def resolve_resources(compiled, *, pin=True):
    from app.workflows.providers import allowed_endpoint

    resources = {"model": set(), "vlm": set(), "connector": set(), "dataset": set(), "collection": set()}
    for item in compiled.nodes.values():
        for key, definition in NODES[item["type"]]["fields"].items():
            kind = definition["kind"]
            if kind in resources and item["config"].get(key):
                resources[kind].add(item["config"][key])
    detectors = AlgorithmModel.objects.filter(state=1, task_type="detect").in_bulk(resources["model"])
    vlms = LLMModel.objects.filter(state=1, inference_tool="OpenAI").in_bulk(resources["vlm"])
    connectors = WorkflowConnector.objects.filter(enabled=True).in_bulk(resources["connector"])
    datasets = WorkflowDataset.objects.in_bulk(resources["dataset"])
    collections = set(WorkflowKnowledge.objects.filter(enabled=True, collection__in=resources["collection"])
                      .values_list("collection", flat=True))
    for kind, available in zip(resources, (detectors, vlms, connectors, datasets, collections)):
        if resources[kind].difference(available):
            raise GraphError(f"所选资源已停用、不存在或不支持：{kind}")
    for connector in connectors.values():
        if not allowed_endpoint(connector.url):
            raise GraphError(f"连接器 {connector.name} 的地址未被部署白名单授权")
    revisions = ModelRevision.objects.in_bulk([model.active_revision for model in detectors.values() if model.active_revision])
    snapshot = dict(detectors={}, vlms={str(key): vlm_signature(model) for key, model in vlms.items()},
                    connectors={str(key): connector_signature(connector) for key, connector in connectors.items()})
    for key, model in detectors.items():
        if not pin:
            continue
        model_file, digest = pinned_artifact(model)
        labels = model.labels
        try:
            labels = json.loads(labels) if isinstance(labels, str) else labels
            if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
                raise ValueError
        except (TypeError, ValueError):
            raise GraphError(f"检测模型 {model.name} 的类别定义不正确") from None
        spec = {field: getattr(model, field) for field in EXECUTION_FIELDS if field != "model_file_size"}
        revision = revisions.get(model.active_revision)
        checksums = (revision.checksums or {}) if revision and revision.algorithm_id == key else {}
        display_revision = revision.pk if checksums.get("model") and digest.split("-")[0] == checksums["model"] else digest[:16]
        spec.update(id=key, name=model.name, model_file=model_file, artifact_digest=digest,
                    revision=display_revision, labels=labels)
        snapshot["detectors"][str(key)] = spec
    model_labels = {key: {str(label).casefold() for label in spec["labels"]}
                    for key, spec in snapshot["detectors"].items()}
    for item in compiled.nodes.values():
        if item["type"] not in {"detect", "detect_async"}:
            continue
        spec = snapshot["detectors"].get(str(item["config"].get("model")))
        if not spec:
            continue
        unknown = [label for label in item["config"].get("labels") or []
                   if str(label).casefold() not in model_labels[str(spec["id"])]]
        if unknown:
            raise GraphError(f"检测模型 {spec['name']} 不包含类别：{'、'.join(map(str, unknown[:8]))}")
    return snapshot


def save_draft(workflow_id, expected, name, description, graph):
    name = named(name)
    if not isinstance(description, str) or len(description) > 2000:
        raise GraphError("说明最多 2000 字")
    normalized = compile_graph(graph, strict=False).graph
    try:
        with transaction.atomic():
            if workflow_id is None:
                return Workflow.objects.create(name=name, description=description, draft=normalized)
            if type(expected) is not int or expected < 1:
                raise RevisionConflict("缺少草稿版本，请重新加载")
            changed = Workflow.objects.filter(pk=workflow_id, archived=False, draft_revision=expected).update(
                name=name, description=description, draft=normalized, draft_revision=F("draft_revision") + 1,
                updated_at=timezone.now())
            if not changed:
                raise RevisionConflict("草稿已在其他页面更新，请重新加载")
            return Workflow.objects.get(pk=workflow_id)
    except IntegrityError:
        raise GraphError("工作流名称已存在，请换一个名称") from None


def publish(workflow_id, expected, actor):
    draft = Workflow.objects.get(pk=workflow_id, archived=False)
    if expected != draft.draft_revision:
        raise RevisionConflict("草稿已改变，请保存或重新加载后发布")
    compiled = compile_graph(draft.draft)
    problems = publish_problems(compiled.graph)
    if problems:
        raise GraphError("发布前请先补齐：" + "；".join(problems[:6]))
    snapshot = resolve_resources(compiled)
    with transaction.atomic():
        if not Workflow.objects.filter(pk=workflow_id, draft_revision=expected, archived=False).update(updated_at=timezone.now()):
            raise RevisionConflict("发布时草稿已改变，请重试")
        previous = WorkflowVersion.objects.filter(workflow_id=workflow_id)
        latest = previous.order_by("-number").first()
        if latest and latest.graph == compiled.graph and latest.models_snapshot == snapshot:
            version = latest
            version.newly_created = False
        else:
            number = (previous.aggregate(number=Max("number"))["number"] or 0) + 1
            version = WorkflowVersion.objects.create(workflow_id=workflow_id, number=number, graph=compiled.graph,
                                                     models_snapshot=snapshot, publisher_id=actor)
            version.newly_created = True
        Workflow.objects.filter(pk=workflow_id).update(active_version=version)
    return version


def publish_problems(graph):
    """Reject configurations that would silently watch the wrong thing."""
    problems = []
    for node in graph.get("nodes", []):
        name, config = node.get("type"), node.get("config") or {}
        label = NODES[name]["label"] if name in NODES else name
        if name in {"detect", "detect_async"} and not (config.get("labels") or []):
            problems.append(f"「{label}」未选择检测类别（运行时会拒绝该节点，避免把模型全部类别都当成目标）")
        if name == "vlm":
            mode = config.get("mode") or "auto"
            scenes = config.get("scenes") or []
            fields = config.get("fields_out") or []
            prompt = (config.get("prompt") or "").strip()
            if mode == "judge" and not scenes:
                problems.append(f"「{label}」为场景判定但没有场景定义")
            if mode == "understand" and not fields and not prompt:
                problems.append(f"「{label}」为画面理解，但没有提示词或提取字段")
            if mode == "both" and (not scenes or not fields):
                problems.append(f"「{label}」为理解 + 判定，但缺少场景或字段")
            if mode == "auto" and not scenes and not fields and not prompt:
                problems.append(f"「{label}」还没有提示词、场景或提取字段")
    return problems


def version_problems(version):
    """Problems that make an already published graph unsafe to keep running."""
    if version is None:
        return []
    try:
        problems = publish_problems(compile_graph(version.graph).graph)
    except GraphError as exc:
        return [f"已发布版本无法解析：{exc}"]
    try:
        weights_root = (root() / "weights").resolve()
        for spec in (version.models_snapshot or {}).get("detectors", {}).values():
            relative = spec.get("model_file")
            if not relative:
                continue
            path = (root() / relative).resolve()
            if not path.is_relative_to(weights_root) or not path.is_file():
                name = spec.get("name") or spec.get("id") or "未知模型"
                problems.append(f"检测模型 {name} 的权重文件缺失，运行时将无法识别")
    except OSError:
        problems.append("工作流权重目录不可读，无法确认检测模型是否可用")
    return problems


def ensure_runnable(version):
    """Do not activate, roll out or bind a version that the runtime will reject."""
    problems = version_problems(version)
    if problems:
        raise GraphError("该版本存在运行前配置错误：" + "；".join(problems[:4]))
    return version


def set_active(workflow_id, version_id):
    version = WorkflowVersion.objects.get(pk=version_id, workflow_id=workflow_id, workflow__archived=False)
    ensure_runnable(version)
    Workflow.objects.filter(pk=workflow_id).update(active_version=version, updated_at=timezone.now())
    return version


def rollout(workflow_id, version_id):
    """Move every enabled binding of a workflow onto a published version.

    Bindings whose drawn zones no longer match the new graph still upgrade: the
    slots they have not drawn yet are reported back so the operator can fill them
    in later. Only malformed geometry blocks the rollout.
    """
    version = WorkflowVersion.objects.get(pk=version_id, workflow_id=workflow_id,
                                          workflow__archived=False)
    ensure_runnable(version)
    compiled = compile_graph(version.graph)
    bindings = list(WorkflowBinding.objects.filter(version__workflow_id=workflow_id, enabled=True)
                    .select_related("stream").order_by("id"))
    prepared, skipped = [], []
    for binding in bindings:
        try:
            geometry, missing = inspect_geometry(compiled.geometry, binding.geometry)
            check_overrides(compiled, binding.overrides or {})
        except GraphError as exc:
            raise GraphError(f"布控「{binding.name}」无法升级：{exc}") from None
        prepared.append((binding, geometry))
        if missing:
            skipped.append(dict(id=binding.pk, name=binding.name, stream_id=binding.stream_id,
                                stream_name=binding.stream.nickname or binding.stream.name,
                                missing_slots=missing))
    with transaction.atomic():
        for binding, geometry in prepared:
            WorkflowBinding.objects.filter(pk=binding.pk).update(version=version, geometry=geometry,
                                                                  updated_at=timezone.now())
    return sorted({binding.stream_id for binding, _ in prepared}), len(prepared), skipped


def suspend_workflow(workflow_id):
    """Stop every enabled binding of a workflow without deleting history."""
    workflow = Workflow.objects.filter(pk=workflow_id, archived=False).first()
    if not workflow:
        raise Workflow.DoesNotExist("流程不存在")
    bindings = WorkflowBinding.objects.filter(version__workflow=workflow, enabled=True)
    stream_ids = sorted(set(bindings.values_list("stream_id", flat=True)))
    count = bindings.update(enabled=False, updated_at=timezone.now())
    for stream_id in stream_ids:
        sync_stream_analysis_enabled(stream_id)
    return stream_ids, count


def put_binding(workflow_id, binding_id, stream_id, version_id, name, fields, fps, enabled, overrides=None,
                notification_channels=None):
    if type(fps) not in (int, float) or not isfinite(fps) or not 0.2 <= fps <= 12 or type(enabled) is not bool:
        raise GraphError("采样频率须在 0.2–12 帧/秒之间")
    name = named(name)
    version = WorkflowVersion.objects.get(pk=version_id, workflow_id=workflow_id, workflow__archived=False)
    ensure_runnable(version)
    compiled = compile_graph(version.graph)
    geometry, _missing = inspect_geometry(compiled.geometry, fields)
    overrides = check_overrides(compiled, overrides or {})
    if notification_channels is not None:
        if not isinstance(notification_channels, list) or len(notification_channels) > 32:
            raise GraphError("告警渠道格式不正确")
        ids = []
        for value in notification_channels:
            if type(value) is not int or value < 1:
                raise GraphError("告警渠道格式不正确")
            ids.append(value)
        ids = list(dict.fromkeys(ids))
        if ids and set(NotificationChannel.objects.filter(pk__in=ids, state=1)
                       .values_list("pk", flat=True)) != set(ids):
            raise GraphError("告警渠道不存在或已停用")
        notification_channels = ids
    with transaction.atomic():
        stream = StreamModel.objects.filter(pk=stream_id).first()
        if not stream:
            raise StreamModel.DoesNotExist
        if notification_channels is not None:
            stream.notification_channel_ids = notification_channels
            stream.save(update_fields=("notification_channel_ids",))
        if enabled and not stream.analysis_enabled:
            StreamModel.objects.filter(pk=stream_id).update(analysis_enabled=1)
        if enabled and WorkflowBinding.objects.filter(stream_id=stream_id, enabled=True).exclude(pk=binding_id).count() >= MAX_BINDINGS:
            raise GraphError("这路摄像头的启用流程数已达上限")
        if enabled:
            duplicate = WorkflowBinding.objects.filter(
                stream_id=stream_id, enabled=True, version__workflow_id=workflow_id)
            if binding_id:
                duplicate = duplicate.exclude(pk=binding_id)
            if duplicate.exists():
                raise GraphError("这路摄像头已经启用了该流程；请编辑现有布控，不要重复添加")
        if binding_id:
            binding = WorkflowBinding.objects.get(pk=binding_id, version__workflow_id=workflow_id)
            if binding.stream_id != stream_id:
                raise GraphError("不能将已有布控移动到另一摄像头，请新建布控")
        else:
            binding = WorkflowBinding(stream_id=stream_id)
        binding.name, binding.version, binding.geometry = name, version, geometry
        binding.overrides = overrides
        binding.fps, binding.enabled = fps, enabled
        try:
            binding.save()
        except IntegrityError:
            raise GraphError("这路摄像头已有同名布控，请换一个名称") from None
    sync_stream_analysis_enabled(stream_id)
    return binding


def upgrade_binding(binding_id, version_id=None):
    """Move one existing binding to a published version, keeping its zone geometry.

    Bindings are intentionally pinned to the version they were created with, so a
    publication never changes live cameras unless someone asks for it explicitly.
    """
    binding = WorkflowBinding.objects.select_related("version__workflow").get(pk=binding_id)
    workflow = binding.version.workflow
    if workflow.archived:
        raise GraphError("流程已归档，不能升级布控")
    if version_id:
        version = WorkflowVersion.objects.get(pk=version_id, workflow=workflow)
    else:
        version = workflow.active_version
    if version is None:
        raise GraphError("流程还没有已发布版本")
    ensure_runnable(version)
    if version.pk == binding.version_id:
        return binding
    geometry, missing = inspect_geometry(compile_graph(version.graph).geometry, binding.geometry)
    overrides = check_overrides(compile_graph(version.graph), binding.overrides)
    with transaction.atomic():
        WorkflowBinding.objects.filter(pk=binding.pk).update(version=version, geometry=geometry,
                                                             overrides=overrides, updated_at=timezone.now())
    binding.refresh_from_db()
    binding.missing_slots = missing
    return binding


def copy_binding_geometry(source_id, target_ids):
    """Copy drawn zones from one binding to other bindings of the same workflow.

    Cameras rarely share zone positions, so this is an explicit operator action,
    not something applied automatically during rollout.
    """
    if not isinstance(target_ids, list) or not target_ids or len(target_ids) > MAX_BINDINGS:
        raise GraphError("请选择要复制的目标布控")
    source = WorkflowBinding.objects.select_related("version__workflow").get(pk=source_id)
    targets = list(WorkflowBinding.objects.select_related("version__workflow")
                   .filter(pk__in=target_ids, version__workflow_id=source.version.workflow_id))
    if len(targets) != len(set(target_ids)):
        raise GraphError("目标布控必须属于同一流程")
    copied = []
    for target in targets:
        if target.pk == source.pk:
            continue
        geometry, missing = inspect_geometry(compile_graph(target.version.graph).geometry, source.geometry)
        with transaction.atomic():
            WorkflowBinding.objects.filter(pk=target.pk).update(geometry=geometry, updated_at=timezone.now())
        copied.append(dict(id=target.pk, missing_slots=missing, geometry=geometry))
    if not copied:
        raise GraphError("没有需要复制的目标布控")
    return copied


def delete_binding(binding_id):
    """Remove a binding from its camera while keeping historical events readable."""
    stream_id = WorkflowBinding.objects.filter(pk=binding_id).values_list("stream_id", flat=True).first()
    if stream_id is None:
        raise WorkflowBinding.DoesNotExist

    def remove():
        with transaction.atomic():
            WorkflowBinding.objects.filter(pk=binding_id).delete()
        # The row may already be gone when a previous attempt removed it but
        # failed while refreshing the camera's derived running state.
        sync_stream_analysis_enabled(stream_id)
        return stream_id

    return _retry_locked(remove, "数据库繁忙，布控尚未完全删除，请刷新后重试")


def advance_bindings_revision(binding_id, geometry):
    from django.db import transaction

    binding = WorkflowBinding.objects.select_related("version__workflow").get(pk=binding_id,
                                                                              version__workflow__archived=False)
    clean, _missing = inspect_geometry(compile_graph(binding.version.graph).geometry, geometry)
    with transaction.atomic():
        WorkflowBinding.objects.filter(pk=binding_id).update(geometry=clean, updated_at=timezone.now())
    binding.refresh_from_db()
    return binding


def load_bindings(stream_id):
    rows = list(WorkflowBinding.objects.select_related("version__workflow").filter(
        stream_id=stream_id, enabled=True, version__workflow__archived=False).order_by("id")[:MAX_BINDINGS])
    bindings, rejected = [], []
    for row in rows:
        problems = version_problems(row.version)
        try:
            models = runtime_models(row.version.models_snapshot)
        except GraphError as exc:
            problems = [*problems, str(exc)]
            models = {}
        if problems:
            rejected.append(f"{row.name}：{problems[0]}")
            logger.warning("跳过不可运行的流程布控 stream=%s binding=%s：%s", stream_id, row.pk, "；".join(problems))
            continue
        bindings.append(dict(
            id=row.pk, version=row.version_id, name=row.name, fps=row.fps,
            updated=row.updated_at.isoformat(), workflow_id=row.version.workflow_id,
            workflow_name=row.version.workflow.name, overrides=row.overrides or {},
            problems=[], geometry=row.geometry, graph=row.version.graph, models=models,
            vlms=row.version.models_snapshot.get("vlms", {}),
            connectors=row.version.models_snapshot.get("connectors", {})))
    if rows and not bindings:
        raise GraphError("该摄像头的布控均不可运行：" + "；".join(rejected[:3]))
    return bindings


def binding_stamps(stream_ids):
    grouped = {}
    rows = WorkflowBinding.objects.filter(stream_id__in=stream_ids, enabled=True, version__workflow__archived=False
                                          ).order_by("id").values_list("stream_id", "id", "version_id", "updated_at")
    for stream_id, binding_id, version_id, updated in rows:
        grouped.setdefault(stream_id, []).append(dict(id=binding_id, version=version_id, updated=updated.isoformat()))
    return {stream_id: bindings_stamp(grouped.get(stream_id, [])) for stream_id in stream_ids}


def resource_options():
    return {
        "model": list(AlgorithmModel.objects.filter(state=1, task_type="detect").order_by("name").values("id", "name", "labels")),
        "vlm": list(LLMModel.objects.filter(state=1, inference_tool="OpenAI").order_by("name").values("id", "name")),
        "connector": list(WorkflowConnector.objects.filter(enabled=True).order_by("name").values("id", "name")),
        "dataset": list(WorkflowDataset.objects.order_by("name").annotate(
            samples=Count("workflowsample", distinct=True),
            releases=Count("workflowdatasetversion", distinct=True))
            .values("id", "name", "labels", "samples", "releases")),
        "collection": list(WorkflowKnowledge.objects.filter(enabled=True).order_by("collection").values_list("collection", flat=True).distinct()),
        "cameras": list(StreamModel.objects.order_by("nickname", "id").values(
            "id", "nickname", "name", "app", "analysis_enabled", "notification_channel_ids")),
        "notification_channel": list(NotificationChannel.objects.filter(state=1).order_by("name").values(
            "id", "name", "channel_type", "camera_group_id")),
    }
