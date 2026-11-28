"""Authenticated workflow editor and read-only operational APIs."""

import json
import logging
import csv
import re
import time
from datetime import datetime, timedelta
from math import isfinite
from uuid import uuid4

from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Sum
from django.utils import timezone
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_protect

from app.models import StreamModel
from app.services.analysis_state import sync_stream_analysis_enabled
from app.utils.GlobalUtils import g_session_key_user
from app.workflows.datasets import (annotations_from_objects, archive_dataset, dataset_directory, materialize_sample,
                                    yolo_lines)
from app.workflows.graph import GraphError, NODES, compile_graph, slot_shapes, validate_graph
from app.workflows.models import (Workflow, WorkflowAsset, WorkflowBinding, WorkflowConnector, WorkflowCount,
                                  WorkflowCountBucket, WorkflowDataset, WorkflowDatasetItem, WorkflowDatasetVersion,
                                  WorkflowEvent, WorkflowJob, WorkflowKnowledge, WorkflowReport, WorkflowReportSchedule,
                                  WorkflowSample, WorkflowTrial, WorkflowVersion, WorkflowCoverage, WorkflowCountSeen)
from app.workflows.resources import atomic_file, image_path, root, trial_path
from app.workflows.service import (advance_bindings_revision, copy_binding_geometry, delete_binding, publish,
                                   ensure_runnable, put_binding, resource_options, rollout, save_draft, set_active,
                                   suspend_workflow, upgrade_binding, version_problems)

MAX_BODY = 2 << 20
VALIDATE_MAX = 160_000
DAY = timedelta(days=1)
DEBUG_TOKEN = re.compile(r"[a-f0-9]{32}\Z")
DEBUG_MAX_IMAGE = 12 << 20
DEBUG_TTL = 6 * 3600
logger = logging.getLogger(__name__)


def _user(request):
    return request.session.get(g_session_key_user) or None


def _staff(request):
    user = _user(request)
    return bool(user and (user.get("is_superuser") or user.get("is_staff")))


class Forbidden(Exception):
    """Authenticated but not allowed to see this dataset."""


def _visible_stream_ids(request):
    """None means every camera (superuser); otherwise the caller's own cameras.

    Cameras without an owner are administrative data and stay admin-only, which
    matches how the stream console hands cameras to users.
    """
    user = _user(request) or {}
    if user.get("is_superuser"):
        return None
    return set(StreamModel.objects.filter(user_id=user.get("id")).values_list("id", flat=True))


def _scope_streams(query, visible, field="stream_id"):
    return query if visible is None else query.filter(**{f"{field}__in": visible})


def _workflow_scope(visible):
    """Workflow definitions are shared authoring config; camera data is scoped elsewhere."""
    return Workflow.objects.all()


def _guard_stream(visible, stream_id):
    if visible is not None and stream_id not in visible:
        raise Forbidden("无权操作该摄像头")


def _guard_binding(visible, binding_id, label="布控"):
    stream_id = WorkflowBinding.objects.filter(pk=binding_id).values_list("stream_id", flat=True).first()
    if stream_id is None:
        raise WorkflowBinding.DoesNotExist(f"{label}不存在")
    _guard_stream(visible, stream_id)
    return stream_id


def _guard_workflow_bindings(visible, workflow_id):
    if visible is None:
        return
    if WorkflowBinding.objects.filter(version__workflow_id=workflow_id).exclude(
            stream_id__in=visible).exists():
        raise Forbidden("该流程还布控在其他账号的摄像头上")


def _guard_schedule(visible, schedule_id):
    if visible is None:
        return
    stream_id = WorkflowReportSchedule.objects.filter(pk=schedule_id).values_list("stream_id", flat=True).first()
    if stream_id is None:
        raise Forbidden("只有管理员可以维护全部摄像头汇总的报告")
    _guard_stream(visible, stream_id)


def _resource_options(visible):
    """Camera pickers follow ownership; model and connector choices are shared config."""
    options = resource_options()
    if visible is None:
        return options
    options["cameras"] = [row for row in options["cameras"] if row["id"] in visible]
    return options


def _body(request):
    if request.method != "POST" or len(request.body) > MAX_BODY:
        raise GraphError("请求不合法或超过 2 MiB")
    try:
        value = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise GraphError("请求 JSON 格式不正确") from None
    if not isinstance(value, dict):
        raise GraphError("请求必须是 JSON 对象")
    return value


def _version_rows(workflow):
    """Published versions plus the reason the runtime would reject each one."""
    rows = []
    for version in workflow.versions.order_by("-number"):
        rows.append(dict(id=version.pk, number=version.number,
                         published_at=version.published_at.isoformat() if version.published_at else None,
                         problems=version_problems(version)))
    return rows


def _missing_slots(version, geometry):
    """Slot names the graph declares but this binding has not drawn yet."""
    try:
        return [name for name in compile_graph(version.graph).geometry if not slot_shapes(geometry.get(name))]
    except GraphError:
        return []


def _interval_text(config):
    if (config.get("mode") or "interval") == "daily":
        return "每天 " + (config.get("at") or "未设置")
    try:
        seconds = float(config.get("seconds", 60))
    except (TypeError, ValueError):
        seconds = 60
    if seconds >= 60 and abs(seconds / 60 - round(seconds / 60)) < 1e-6:
        minutes = int(round(seconds / 60))
        return f"每 {minutes} 分钟" if minutes > 1 else "每分钟"
    return f"每 {seconds:g} 秒"


def _trigger_summary(graph):
    """Describe the effective business triggers, not only graph roots.

    A timer attached to the video input is still a timer trigger: the first
    node keeps supplying frames, and the interval decides when the branch
    runs.  Looking only at roots made ``camera -> interval -> VLM`` look like a
    plain video flow and hid the common "YOLO event + periodic VLM" shape.
    """
    if not isinstance(graph, dict):
        nodes, edges = graph or [], []
    else:
        nodes, edges = graph.get("nodes") or [], graph.get("edges") or []
    by_id = {node.get("id"): node for node in nodes if isinstance(node, dict) and node.get("id")}
    outgoing = {ident: [] for ident in by_id}
    incoming = {ident: [] for ident in by_id}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source, target = edge.get("source"), edge.get("target")
        if source in by_id and target in by_id:
            outgoing[source].append(target)
            incoming[target].append(source)

    sinks = {ident for ident in by_id if not outgoing[ident]}
    can_reach_sink = set(sinks)
    pending = list(sinks)
    while pending:
        current = pending.pop()
        for source in incoming[current]:
            if source not in can_reach_sink:
                can_reach_sink.add(source)
                pending.append(source)

    video_roots = [ident for ident, node in by_id.items()
                   if node.get("type") in {"frame", "observe"} and not incoming[ident]]
    roots = video_roots + [ident for ident, node in by_id.items()
                           if node.get("type") == "interval" and not incoming[ident]]
    reachable = set(roots)
    pending = list(roots)
    while pending:
        current = pending.pop()
        for target in outgoing[current]:
            if target not in reachable:
                reachable.add(target)
                pending.append(target)

    gate_types = {"interval", "appear"}
    timers = [node for ident, node in by_id.items()
              if ident in reachable and ident in can_reach_sink and node.get("type") == "interval"]
    appearances = [node for ident, node in by_id.items()
                   if ident in reachable and ident in can_reach_sink and node.get("type") == "appear"]

    # "Plain video" means a path from a camera input to a sink that never
    # passes through a timer or an appearance gate.  Excluding both gates is
    # what distinguishes "every frame runs YOLO" from "YOLO only when a target
    # appears" and from "periodic VLM inspection".
    plain_video = False
    if video_roots:
        plain_reachable = set(video_roots)
        pending = list(video_roots)
        while pending:
            current = pending.pop()
            if current in sinks:
                plain_video = True
                break
            for target in outgoing[current]:
                if by_id[target].get("type") in gate_types or target in plain_reachable:
                    continue
                plain_reachable.add(target)
                pending.append(target)

    modes = []
    if plain_video:
        modes.append("video")
    if appearances:
        modes.append("event")
    if timers:
        modes.append("timer")

    parts = []
    if plain_video:
        parts.append("视频帧")
    if appearances:
        parts.append("目标出现")
    if timers:
        schedules = list(dict.fromkeys(_interval_text(node.get("config") or {}) for node in timers))
        parts.append("定时（" + "；".join(schedules) + "）")
    if len(modes) >= 2:
        label = "双触发" if len(modes) == 2 else "多触发"
    elif modes == ["timer"]:
        label = "定时触发"
    elif modes == ["event"]:
        label = "事件触发"
    else:
        label = ""
    kind = "hybrid" if len(modes) >= 2 else (modes[0] if modes else "")
    return dict(trigger_kind=kind, trigger_label=label, trigger_detail=" + ".join(parts))


def _ok(data=None, **extra):
    return JsonResponse({"ok": True, "data": data, **extra}, json_dumps_params={"ensure_ascii": False})


def _error(message, status=400):
    text = str(message)[:300] or "请求失败，请刷新后重试"
    return JsonResponse({"ok": False, "error": text}, status=status,
                        json_dumps_params={"ensure_ascii": False})


WORKFLOW_PANELS = {
    "editor": ("场景任务编排", "选择模板、编排节点、发布版本；布控与事件在独立页面。"),
    "bindings": ("AI 布控", "选择摄像头和已发布流程，在实时画面上绘制区域与方向线。"),
    "events": ("事件中心", "查看流程产生的业务事件、复核状态与证据。"),
    "agent": ("业务问数", "用自然语言查询事件与计数。"),
    "reports": ("日报与周报", "定时生成监控总结。"),
    "samples": ("训练样本", "收集、标注并导出 YOLO 数据集。"),
    "integrations": ("数据接入", "外部查询连接器与知识库。"),
}


@csrf_protect
def page(request):
    if not _user(request):
        return HttpResponse(status=401)
    key = request.path.rstrip("/").rsplit("/", 1)[-1]
    if key in {"", "workflow", "index"}:
        return render(request, "app/workflows/list.html", {"workflow_can_edit": _staff(request)})
    if key == "canvas":
        return render(request, "app/workflows/edge.html", {
            "workflow_can_edit": _staff(request),
            "workflow_id": request.GET.get("id", ""),
        })
    panel = "editor" if key == "editor" else key
    requested = request.GET.get("panel")
    if requested in WORKFLOW_PANELS:
        panel = requested
    if panel not in WORKFLOW_PANELS:
        panel = "editor"
    title, subtitle = WORKFLOW_PANELS[panel]
    return render(request, "app/workflows/index.html", {
        "workflow_can_edit": _staff(request),
        "workflow_panel": panel,
        "workflow_title": title,
        "workflow_subtitle": subtitle,
        "workflow_id": request.GET.get("id", ""),
    })


def console(request):
    """Serve the vendored cosmo-edge console (hash router)."""
    from django.conf import settings
    from django.shortcuts import redirect

    if not _user(request):
        return redirect("/login")
    index = settings.BASE_DIR / "static" / "console" / "index.html"
    if not index.is_file():
        return HttpResponse("控制台尚未构建，请先执行 web/console 的构建脚本", status=503)
    return HttpResponse(index.read_text(encoding="utf-8"), content_type="text/html; charset=utf-8")


@csrf_protect
def trial_upload(request):
    if not _user(request):
        return _error("请先登录", 401)
    if not _staff(request):
        return _error("此操作需要管理员权限", 403)
    if request.method != "POST":
        return _error("仅支持 POST", 405)
    video = request.FILES.get("video")
    if not video or video.size > 48 << 20 or not (video.content_type or "").startswith("video/"):
        return _error("请提供不超过 48 MiB 的视频文件")
    try:
        body = {"workflow": int(request.POST.get("workflow", "")),
                "fps": float(request.POST.get("fps", "1")),
                "geometry": json.loads(request.POST.get("geometry", "{}")),
                "overrides": json.loads(request.POST.get("overrides", "{}") or "{}")}
        return _ok(_create_trial(body, _user(request)["id"], video=video))
    except (GraphError, ValueError, TypeError, ObjectDoesNotExist) as exc:
        return _error(exc)


def _debug_dir():
    return root() / "debugs"


def _cleanup_debug():
    cutoff = time.time() - DEBUG_TTL
    try:
        for path in _debug_dir().glob("*"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        return


def _debug_meta(token, actor):
    if not isinstance(token, str) or not DEBUG_TOKEN.fullmatch(token):
        raise GraphError("调试会话标识不正确")
    path = _debug_dir() / (token + ".json")
    try:
        meta = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        raise GraphError("调试会话不存在或已过期，请重新上传画面") from None
    if meta.get("actor") != actor:
        raise GraphError("调试会话不属于当前用户")
    return meta


@csrf_protect
def debug(request):
    user = _user(request)
    if not user:
        return _error("请先登录", 401)
    if not _staff(request):
        return _error("此操作需要管理员权限", 403)
    if request.method != "POST":
        return _error("仅支持 POST", 405)
    from app.workflows.debug import capture_stream_frame, decode_image, run_debug

    try:
        _cleanup_debug()
        if (request.content_type or "").startswith("multipart/"):
            graph = json.loads(request.POST.get("graph", "{}"))
            geometry = json.loads(request.POST.get("geometry", "{}"))
            overrides = json.loads(request.POST.get("overrides", "{}") or "{}")
            upload = request.FILES.get("image")
            if upload:
                if upload.size > DEBUG_MAX_IMAGE or not (upload.content_type or "").startswith("image/"):
                    raise GraphError("请上传不超过 12 MiB 的 JPG/PNG 图片")
                pixels = decode_image(upload.read())
            else:
                try:
                    stream_id = int(request.POST.get("stream", ""))
                except (TypeError, ValueError):
                    raise GraphError("请选择摄像头或上传图片") from None
                stream = StreamModel.objects.filter(pk=stream_id).first()
                if not stream:
                    raise GraphError("摄像头不存在")
                pixels = capture_stream_frame(stream)
            import cv2

            ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 94])
            if not ok:
                raise GraphError("图片编码失败")
            token = uuid4().hex
            folder = _debug_dir()
            atomic_file(folder / (token + ".jpg"), lambda output: output.write(encoded.tobytes()))
            meta = {"actor": user["id"], "created": time.time(), "graph": graph,
                    "geometry": geometry, "overrides": overrides,
                    "fps": min(12, max(0.2, float(request.POST.get("fps", 2))))}
            atomic_file(folder / (token + ".json"),
                        lambda output: output.write(json.dumps(meta, ensure_ascii=False).encode()))
            until = request.POST.get("until") or None
            live_vlm = request.POST.get("live_vlm", "1") not in {"0", "false", "off"}
            live_lookup = request.POST.get("live_lookup", "0") in {"1", "true", "on"}
            probe_vlm = request.POST.get("probe_vlm", "1") not in {"0", "false", "off"}
            force_timers = request.POST.get("force_timers", "0") in {"1", "true", "on"}
        else:
            body = _body(request)
            token = str(body.get("token", ""))
            meta = _debug_meta(token, user["id"])
            graph = body.get("graph") or meta["graph"]
            geometry = body.get("geometry", meta.get("geometry", {}))
            overrides = body.get("overrides") or meta.get("overrides", {})
            until = body.get("until") or None
            live_vlm = body.get("live_vlm", True) is not False
            live_lookup = body.get("live_lookup", False) is True
            probe_vlm = body.get("probe_vlm", True) is not False
            force_timers = body.get("force_timers", False) is True
            path = _debug_dir() / (token + ".jpg")
            try:
                pixels = decode_image(path.read_bytes())
            except OSError:
                raise GraphError("调试画面已过期，请重新上传") from None
            meta.update(graph=graph, geometry=geometry)
            atomic_file(_debug_dir() / (token + ".json"),
                        lambda output: output.write(json.dumps(meta, ensure_ascii=False).encode()))
        result = run_debug(graph, geometry, pixels, fps=float(meta.get("fps", 2)), until=until,
                           overrides=overrides,
                           live_vlm=live_vlm, live_lookup=live_lookup, probe_vlm=probe_vlm,
                           force_timers=force_timers)
        result.update(token=token, image=f"/workflow/debug/image/{token}")
        return _ok(result)
    except (GraphError, ValueError, TypeError, ObjectDoesNotExist) as exc:
        return _error(exc)
    except Exception:
        logger.exception("workflow debug failed")
        return _error("调试执行失败，请查看服务日志", 500)


def _validate_graph_payload(raw):
    """Parse and validate a graph without persisting it (read-only)."""
    if raw is None:
        raise GraphError("请提供需要校验的流程图")
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > VALIDATE_MAX:
            raise GraphError("流程图超过 160 KiB 限制")
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise GraphError("流程图 JSON 格式不正确") from None
    if not isinstance(raw, dict):
        raise GraphError("流程图必须是 JSON 对象")
    return validate_graph(raw)


def _validation_reply(raw):
    try:
        result = _validate_graph_payload(raw)
    except GraphError as exc:
        return JsonResponse({"ok": False, "errors": [{"node": exc.node or "", "message": str(exc)}],
                             "warnings": []}, status=400,
                            json_dumps_params={"ensure_ascii": False})
    return JsonResponse(result, json_dumps_params={"ensure_ascii": False})


def debug_image(request, token):
    user = _user(request)
    if not user:
        return HttpResponse(status=401)
    try:
        meta = _debug_meta(token, user["id"])
    except GraphError:
        raise Http404
    path = _debug_dir() / (token + ".jpg")
    if not path.is_file() or meta.get("actor") != user["id"]:
        raise Http404
    return FileResponse(path.open("rb"), content_type="image/jpeg")


@csrf_protect
def api(request):
    if not _user(request):
        return _error("请先登录", 401)
    if request.method == "GET":
        action = request.GET.get("action", "bootstrap")
        if action == "validate_graph":
            return _validation_reply(request.GET.get("graph"))
        try:
            return _ok(_get(request, action, _visible_stream_ids(request)))
        except Forbidden as exc:
            return _error(exc, 403)
        except (GraphError, ValueError, ObjectDoesNotExist) as exc:
            return _error(exc)
    try:
        body = _body(request)
    except GraphError as exc:
        return _error(exc)
    if body.get("action") == "validate_graph":
        return _validation_reply(body.get("graph"))
    if not _staff(request):
        return _error("此操作需要管理员权限", 403)
    try:
        return _ok(_post(request, body, _visible_stream_ids(request)))
    except Forbidden as exc:
        return _error(exc, 403)
    except (GraphError, ValueError, ObjectDoesNotExist, Workflow.DoesNotExist,
            WorkflowVersion.DoesNotExist, WorkflowBinding.DoesNotExist, WorkflowDataset.DoesNotExist) as exc:
        return _error(exc)
    except IntegrityError:
        return _error("名称已存在或数据冲突，请修改后重试", 409)
    except Workflow.MultipleObjectsReturned:
        return _error("数据冲突，请重新加载", 409)


def _annotated_image(asset, event):
    """Draw the event's detection boxes and zone geometry over the evidence image."""
    from app.workflows.annotation import annotated_event_bytes

    return annotated_event_bytes(asset, event)


def image(request, asset_id):
    if not _user(request):
        return HttpResponse(status=401)
    asset = WorkflowAsset.objects.filter(pk=asset_id).first()
    path = image_path(asset_id)
    visible = _visible_stream_ids(request)
    if not asset or not path.is_file() or (visible is not None and asset.stream_id not in visible):
        raise Http404
    if request.GET.get("annotate") in {"1", "true", "on", "yes"}:
        try:
            event = (WorkflowEvent.objects.filter(asset_id=asset.pk).select_related("binding")
                     .order_by("-occurred_at", "-id").first())
            payload = _annotated_image(asset, event)
        except Exception:
            logger.exception("Workflow evidence annotation failed")
            payload = None
        if payload:
            return HttpResponse(payload, content_type="image/jpeg")
    return FileResponse(path.open("rb"), content_type="image/jpeg")


def export_file(request, version_id):
    if not _user(request):
        return HttpResponse(status=401)
    version = WorkflowDatasetVersion.objects.filter(pk=version_id).select_related("dataset").first()
    visible = _visible_stream_ids(request)
    if not version:
        raise Http404
    if visible is not None and version.items.exclude(asset__stream_id__in=visible).exists():
        raise Http404
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    buffer = BytesIO()
    dataset_labels = list(version.labels)
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        entries = []
        for item in version.items.select_related("asset").iterator():
            path = image_path(item.asset_id)
            if not path.is_file():
                continue
            split = "val" if item.split == "val" else "train"
            name = f"images/{split}/{item.asset_id}.jpg"
            archive.write(path, name)
            labels = []
            for annotation in item.annotations:
                box, label = annotation.get("box"), annotation.get("label", "")
                if not box:
                    continue
                if label not in version.labels:
                    raise GraphError("训练集版本包含未冻结的标签，请重新创建版本")
                class_id = version.labels.index(label)
                center_x, center_y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
                labels.append(f"{class_id} {center_x:.6f} {center_y:.6f} {box[2]-box[0]:.6f} {box[3]-box[1]:.6f}")
            label_path = f"labels/{split}/{item.asset_id}.txt"
            archive.writestr(label_path, "\n".join(labels))
            entries.append({"image": name, "labels": label_path})
        names = "names:\n" + "".join(f"  {index}: {json.dumps(label, ensure_ascii=False)}\n"
                                      for index, label in enumerate(dataset_labels))
        archive.writestr("data.yaml", "path: .\ntrain: images/train\nval: images/val\n" + names)
        archive.writestr("manifest.json", json.dumps({"dataset": version.dataset.name, "version": version.number,
                                                       "items": entries}, ensure_ascii=False))
    buffer.seek(0)
    response = FileResponse(buffer, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="workflow-dataset-{version.dataset_id}-v{version.number}.zip"'
    return response


def dataset_archive(request, dataset_id):
    """Download the materialized dataset directory as a ZIP archive."""
    if not _user(request):
        return HttpResponse(status=401)
    dataset = WorkflowDataset.objects.filter(pk=dataset_id).first()
    if not dataset:
        raise Http404
    visible = _visible_stream_ids(request)
    if visible is not None and WorkflowSample.objects.filter(dataset=dataset).exclude(
            asset__stream_id__in=visible).exists():
        raise Http404
    response = FileResponse(archive_dataset(dataset), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="dataset-{dataset.pk}.zip"'
    return response


def _get(request, action, visible=None):
    if action == "bootstrap":
        workflows = []
        bindings = _scope_streams(WorkflowBinding.objects.all(), visible)
        binding_counts = dict(bindings.values_list("version__workflow").annotate(total=Count("id")))
        version_counts = {}
        for workflow_id, number, total in (bindings.filter(enabled=True)
                                           .values_list("version__workflow", "version__number")
                                           .annotate(total=Count("id"))):
            version_counts.setdefault(workflow_id, []).append(dict(number=number, count=total))
        for item in (_workflow_scope(visible).filter(archived=False)
                     .select_related("active_version").order_by("name")):
            workflows.append(dict(id=item.pk, name=item.name, description=item.description,
                                  revision=item.draft_revision, draft=item.draft,
                                  active_version=item.active_version_id,
                                  draft_changed=bool(item.active_version and item.draft != item.active_version.graph),
                                  problems=version_problems(item.active_version),
                                  binding_count=binding_counts.get(item.pk, 0),
                                  binding_versions=sorted(version_counts.get(item.pk, []),
                                                          key=lambda row: row["number"], reverse=True),
                                  versions=_version_rows(item)))
        return dict(nodes=NODES, templates=__import__("app.workflows.presets", fromlist=["templates"]).templates(),
                    resources=_resource_options(visible), workflows=workflows, can_edit=_staff(request))
    if action == "binding":
        stream = _query_id(request.GET.get("stream"), "摄像头")
        if visible is not None and stream not in visible:
            raise GraphError("无权查看该摄像头的布控")
        items = []
        rows = (WorkflowBinding.objects.filter(stream_id=stream)
                .select_related("version__workflow", "stream").order_by("id"))
        latest = {}
        for workflow_id, number in (WorkflowVersion.objects.filter(workflow_id__in=[row.version.workflow_id for row in rows])
                                    .values_list("workflow_id", "number")):
            latest[workflow_id] = max(latest.get(workflow_id, 0), number)
        for item in rows:
            items.append(dict(id=item.pk, stream_id=item.stream_id, workflow=item.version.workflow_id,
                              version=item.version_id, name=item.name,
                              workflow_name=item.version.workflow.name,
                              version_number=item.version.number,
                              latest_number=latest.get(item.version.workflow_id, item.version.number),
                              behind=item.version.number < latest.get(item.version.workflow_id, item.version.number),
                              problems=version_problems(item.version),
                              fps=item.fps, enabled=item.enabled, geometry=item.geometry,
                              overrides=item.overrides or {},
                              notification_channel_ids=item.stream.notification_channel_ids or [],
                              missing_slots=_missing_slots(item.version, item.geometry),
                              updated=item.updated_at.isoformat()))
        return items
    if action == "debug_bindings":
        workflow = _query_id(request.GET.get("workflow"), "流程")
        items = []
        for item in (_scope_streams(WorkflowBinding.objects.filter(version__workflow_id=workflow), visible)
                     .select_related("version", "stream").order_by("-updated_at")[:32]):
            items.append(dict(id=item.pk, stream=item.stream_id,
                              stream_name=item.stream.nickname or item.stream.name,
                              name=item.name, version=item.version_id, version_number=item.version.number,
                              geometry=item.geometry, overrides=item.overrides or {},
                              notification_channel_ids=item.stream.notification_channel_ids or [],
                              enabled=item.enabled))
        return items
    if action == "overview":
        workflows = []
        bindings_query = _scope_streams(WorkflowBinding.objects.all(), visible)
        counts = dict(bindings_query.values_list("version__workflow").annotate(total=Count("id")))
        for item in (_workflow_scope(visible).filter(archived=False)
                     .select_related("active_version").order_by("name")):
            workflows.append(dict(id=item.pk, name=item.name, active_version=item.active_version_id,
                                  version_number=item.active_version.number if item.active_version else None,
                                  problems=version_problems(item.active_version),
                                  published_at=item.active_version.published_at.isoformat() if item.active_version else None,
                                  versions=item.versions.count(), bindings=counts.get(item.pk, 0),
                                  updated=item.updated_at.isoformat()))
        bindings, cameras, problem_cache, slot_cache = [], {}, {}, {}
        runtime_by_stream = {}
        enabled_streams = {item.stream_id for item in bindings_query if item.enabled}
        if enabled_streams:
            try:
                from app.analysis.manager import AnalysisManager

                manager = AnalysisManager()
                for stream_id in enabled_streams:
                    try:
                        runtime_by_stream[stream_id] = manager.get_pipeline_info(stream_id) or {}
                    except Exception:
                        runtime_by_stream[stream_id] = {}
            except (RuntimeError, OSError):
                runtime_by_stream = {}
        last_events = {row["stream_id"]: row["last"] for row in
                       _scope_streams(WorkflowEvent.objects.all(), visible)
                       .values("stream_id").annotate(last=Max("occurred_at"))}
        for item in (bindings_query.select_related("version__workflow", "stream").order_by("-updated_at")):
            if item.version_id not in problem_cache:
                problem_cache[item.version_id] = version_problems(item.version)
            if item.version_id not in slot_cache:
                try:
                    slot_cache[item.version_id] = list(compile_graph(item.version.graph).geometry)
                except GraphError:
                    slot_cache[item.version_id] = []
            problems = problem_cache[item.version_id]
            missing = [name for name in slot_cache[item.version_id]
                       if not slot_shapes(item.geometry.get(name))]
            runtime = runtime_by_stream.get(item.stream_id) or {}
            health = str(runtime.get("stream_health") or "")
            observing = bool(runtime.get("healthy"))
            bindings.append(dict(id=item.pk, workflow_id=item.version.workflow_id,
                                 workflow_name=item.version.workflow.name, version_id=item.version_id,
                                 version_number=item.version.number, stream_id=item.stream_id,
                                 stream_name=item.stream.nickname or item.stream.name,
                                 name=item.name, fps=item.fps, enabled=item.enabled,
                                 geometry_slots=len(item.geometry or {}),
                                 overrides=item.overrides or {},
                                 notification_channel_ids=item.stream.notification_channel_ids or [],
                                 problems=problems, missing_slots=missing,
                                 runtime_health=health, observing=observing,
                                 updated=item.updated_at.isoformat()))
            stream_name = item.stream.nickname or item.stream.name
            camera = cameras.setdefault(item.stream_id, dict(
                stream_id=item.stream_id, stream_name=stream_name, name=item.stream.name,
                bindings=0, enabled=0, missing=0, broken=0, unobserved=0, health="",
                workflows=[], workflow_ids=[],
                notification_channel_ids=item.stream.notification_channel_ids or [],
                last_event=None))
            camera["bindings"] += 1
            if item.version.workflow_id not in camera["workflow_ids"]:
                camera["workflow_ids"].append(item.version.workflow_id)
            if item.version.workflow.name not in camera["workflows"]:
                camera["workflows"].append(item.version.workflow.name)
            if item.enabled:
                camera["enabled"] += 1
                camera["health"] = health or camera["health"]
                if problems:
                    camera["broken"] += 1
                elif missing:
                    camera["missing"] += 1
                elif not observing:
                    camera["unobserved"] += 1
            last = last_events.get(item.stream_id)
            if last and (camera["last_event"] is None or last > camera["last_event"]):
                camera["last_event"] = last
        for camera in cameras.values():
            camera["last_event"] = camera["last_event"].isoformat() if camera["last_event"] else None
        camera_total = (StreamModel.objects.count() if visible is None else
                        StreamModel.objects.filter(pk__in=visible).count())
        return dict(workflows=workflows, bindings=bindings, camera_total=camera_total,
                    cameras=sorted(cameras.values(), key=lambda row: (-row["enabled"], row["stream_name"])))
    if action == "workflows":
        include_archived = request.GET.get("archived") == "1"
        bindings_query = _scope_streams(WorkflowBinding.objects.all(), visible)
        events_query = _scope_streams(WorkflowEvent.objects.all(), visible)
        counts = {row["version__workflow"]: row for row in
                  bindings_query.values("version__workflow").annotate(
                      total=Count("id"), cameras=Count("stream_id", distinct=True))}
        enabled_counts = {row["version__workflow"]: row for row in
                          bindings_query.filter(enabled=True).values("version__workflow").annotate(
                              total=Count("id"), cameras=Count("stream_id", distinct=True))}
        items = []
        for item in (_workflow_scope(visible).filter(archived=include_archived)
                     .select_related("active_version").order_by("-updated_at")):
            graph = item.draft or {}
            graph_nodes = graph.get("nodes") or []
            labels = [NODES.get(node.get("type"), {}).get("label") for node in graph_nodes if isinstance(node, dict)]
            labels = [label for label in labels if label]
            problems = version_problems(item.active_version)
            binding_total = (counts.get(item.pk) or {}).get("total", 0)
            binding_cameras = (counts.get(item.pk) or {}).get("cameras", 0)
            enabled_bindings = (enabled_counts.get(item.pk) or {}).get("total", 0)
            if not item.active_version_id:
                status, status_label = "draft", "未发布"
            elif enabled_bindings:
                status, status_label = ("attention", "配置异常") if problems else ("running", "运行中")
            elif binding_total:
                status, status_label = "paused", "已停用"
            else:
                status, status_label = "unbound", "未绑定"
            items.append(dict(id=item.pk, name=item.name, description=item.description,
                              archived=item.archived,
                              version_number=item.active_version.number if item.active_version else None,
                              problems=problems,
                              published_at=item.active_version.published_at.isoformat() if item.active_version else None,
                              versions=item.versions.count(),
                              bindings=binding_total, cameras=binding_cameras,
                              enabled_bindings=enabled_bindings,
                              status=status, status_label=status_label,
                              nodes=len(graph_nodes),
                              summary=" → ".join(labels[:5]) + (" …" if len(labels) > 5 else ""),
                              **_trigger_summary(graph),
                              updated=item.updated_at.isoformat()))
        from app.workflows.presets import templates as workflow_templates
        starters = [dict(key=item["key"], label=item["label"], description=item["description"],
                         tags=item.get("tags") or [])
                    for item in workflow_templates()]
        now = timezone.now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        active = _workflow_scope(visible).filter(archived=False)
        stats = dict(workflows=active.count(),
                     published=active.filter(active_version__isnull=False).count(),
                     bindings=bindings_query.filter(version__workflow__archived=False).count(),
                     events_today=events_query.filter(occurred_at__gte=day_start).count(),
                     events_7d=events_query.filter(occurred_at__gte=now - timedelta(days=7)).count())
        return dict(items=items, templates=starters, stats=stats, archived=include_archived,
                    can_edit=_staff(request))
    if action == "version":
        version = WorkflowVersion.objects.get(pk=_query_id(request.GET.get("id"), "版本"))
        return {"id": version.pk, "workflow": version.workflow_id, "number": version.number,
                "graph": version.graph}
    if action == "events":
        return _events(request.GET, visible)
    if action == "status":
        return _runtime_status(request.GET, visible)
    if action == "retention":
        from app.workflows.retention import retention_status

        return retention_status()
    if action == "agent":
        question = request.GET.get("q", "").strip()
        if not question or len(question) > 500:
            raise GraphError("问题须为 1–500 个字符")
        return _agent(question, request.GET.get("stream"), visible)
    if action == "samples":
        return _samples(request.GET, visible)
    if action == "reports":
        return _reports(visible)
    if action == "datasets":
        return list(WorkflowDataset.objects.order_by("name").values("id", "name", "labels", "created_at"))
    if action == "integrations":
        return dict(connectors=list(WorkflowConnector.objects.order_by("name").values("id", "name", "url",
                                                                                      "token_env", "enabled")),
                    knowledge=list(WorkflowKnowledge.objects.order_by("collection", "title").values(
                        "id", "collection", "title", "text", "enabled")))
    if action == "trial":
        trial = _owned_trial(request.GET.get("id"), _user(request)["id"])
        if trial.status == "running" and datetime.now() > trial.available_at:
            WorkflowTrial.objects.filter(pk=trial.pk, claim=trial.claim, status="running").update(
                status="retry", claim="", available_at=datetime.now(), error="worker_lease_expired")
            trial.refresh_from_db()
        return dict(id=str(trial.pk), status=trial.status, result=trial.result, error=trial.error)
    raise GraphError("未知查询操作")


def _prefill_template_resources(graph):
    """Templates are resource-agnostic; point them at the first usable model."""
    graph = json.loads(json.dumps(graph))
    options = resource_options()
    models = options["model"]
    default_vlm = options["vlm"][0]["id"] if options["vlm"] else None

    def labels_of(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return []
        return [str(item) for item in value] if isinstance(value, list) else []

    for node in graph.get("nodes", []):
        config = node.setdefault("config", {})
        if node.get("type") in {"detect", "detect_async"} and not config.get("model") and models:
            wanted = set(config.get("labels") or [])
            match = next((item for item in models if wanted and wanted <= set(labels_of(item.get("labels")))), None)
            config["model"] = (match or models[0])["id"]
        if node.get("type") == "vlm" and not config.get("model") and default_vlm:
            config["model"] = default_vlm
    return graph


def _post(request, body, visible=None):
    action = body.get("action")
    if action == "create":
        from app.workflows.presets import templates as workflow_templates
        key = body.get("template", "blank")
        template = next((item for item in workflow_templates() if item["key"] == key), None)
        if not template:
            raise GraphError("未知的起始模板")
        graph = _prefill_template_resources(template["graph"])
        requested = str(body.get("name") or "").strip()
        name = requested or template["label"]
        # Only the generated/default name is auto-numbered.  An explicitly
        # typed duplicate must still surface the friendly conflict error.
        if (not requested or name in {template["label"], "新流程", "空白流程"}) \
                and Workflow.objects.filter(name=name).exists():
            index = 2
            while Workflow.objects.filter(name=f"{name} {index}").exists():
                index += 1
            name = f"{name} {index}"
        workflow = save_draft(None, None, name,
                              body.get("description", ""), graph)
        return dict(id=workflow.pk, revision=workflow.draft_revision, name=workflow.name)
    if action == "save":
        workflow = save_draft(body.get("id"), body.get("revision"), body.get("name", ""),
                              body.get("description", ""), body.get("graph"))
        return dict(id=workflow.pk, revision=workflow.draft_revision, name=workflow.name,
                    draft_changed=bool(workflow.active_version and
                                       workflow.draft != workflow.active_version.graph))
    if action in {"archive", "restore"}:
        _guard_workflow_bindings(visible, _body_id(body.get("id"), "流程"))
        target_archived = False if action == "restore" else bool(body.get("archived", True))
        with transaction.atomic():
            workflow = Workflow.objects.select_for_update().filter(pk=body.get("id")).first()
            if not workflow:
                raise Workflow.DoesNotExist("流程不存在")
            stream_ids = []
            if target_archived and not workflow.archived:
                stream_ids = list(WorkflowBinding.objects.filter(version__workflow=workflow, enabled=True)
                                  .values_list("stream_id", flat=True).distinct())
                WorkflowBinding.objects.filter(version__workflow=workflow, enabled=True).update(enabled=False)
            Workflow.objects.filter(pk=workflow.pk).update(archived=target_archived)
        for stream_id in stream_ids:
            sync_stream_analysis_enabled(stream_id)
        _request_camera_reload(stream_ids)
        return {"archived": target_archived}
    if action == "delete":
        raw_ids = body.get("ids")
        if raw_ids is None:
            ids = [_body_id(body.get("id"), "流程")]
        else:
            if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 200:
                raise GraphError("请选择要删除的场景任务")
            ids = list(dict.fromkeys(_body_id(value, "流程") for value in raw_ids))
        streams, deleted = set(), 0
        for workflow_id in ids:
            _guard_workflow_bindings(visible, workflow_id)
            with transaction.atomic():
                workflow = Workflow.objects.select_for_update().filter(pk=workflow_id).first()
                if not workflow or workflow.archived:
                    continue
                streams.update(WorkflowBinding.objects.filter(version__workflow=workflow, enabled=True)
                               .values_list("stream_id", flat=True))
                WorkflowBinding.objects.filter(version__workflow=workflow, enabled=True).update(enabled=False)
                Workflow.objects.filter(pk=workflow.pk).update(archived=True, updated_at=timezone.now())
                deleted += 1
        for stream_id in streams:
            sync_stream_analysis_enabled(stream_id)
        _request_camera_reload(streams)
        return {"deleted": deleted}
    if action == "copy":
        source = (Workflow.objects.filter(pk=_body_id(body.get("id"), "流程"), archived=False)
                  .select_related("active_version").first())
        if not source:
            raise Workflow.DoesNotExist("场景任务不存在")
        base = (source.name + " 副本")[:120]
        name, index = base, 2
        while Workflow.objects.filter(name=name).exists():
            suffix = f" {index}"
            name = base[:120 - len(suffix)] + suffix
            index += 1
        value = source.draft or (source.active_version.graph if source.active_version_id else None)
        if not value:
            raise GraphError("该场景任务还没有可复制的流程")
        workflow = save_draft(None, None, name, source.description or "", value)
        return dict(id=workflow.pk, name=workflow.name, revision=workflow.draft_revision)
    if action in {"enable_workflow", "disable_workflow"}:
        workflow_id = _body_id(body.get("id"), "流程")
        _guard_workflow_bindings(visible, workflow_id)
        if action == "disable_workflow":
            streams, count = suspend_workflow(workflow_id)
            return {"enabled": False, "changed": count,
                    "reload_requested": bool(_request_camera_reload(streams))}
        streams, enabled = set(), 0
        bindings = list(WorkflowBinding.objects.filter(version__workflow_id=workflow_id, enabled=False)
                        .select_related("version", "version__workflow").order_by("id"))
        for binding in bindings:
            ensure_runnable(binding.version)
        for binding in bindings:
            binding.enabled = True
            binding.save(update_fields=("enabled", "updated_at"))
            sync_stream_analysis_enabled(binding.stream_id)
            streams.add(binding.stream_id)
            enabled += 1
        return {"enabled": True, "changed": enabled,
                "reload_requested": bool(_request_camera_reload(streams))}
    if action == "publish":
        version = publish(_int(body.get("id"), "流程"), body.get("revision"), _user(request)["id"])
        return {"id": version.pk, "number": version.number, "created": bool(getattr(version, "newly_created", True)),
                "published_at": version.published_at.isoformat()}
    if action == "rollback":
        version = set_active(_int(body.get("workflow"), "流程"), _int(body.get("version"), "版本"))
        return {"id": version.pk, "number": version.number}
    if action == "rollout":
        _guard_workflow_bindings(visible, _int(body.get("workflow"), "流程"))
        streams, count, skipped = rollout(_int(body.get("workflow"), "流程"), _int(body.get("version"), "版本"))
        return {"bindings": count, "streams": len(streams), "skipped": skipped,
                "reload_requested": _request_camera_reload(streams)}
    if action == "upgrade_binding":
        _guard_binding(visible, _int(body.get("id"), "布控"))
        binding = upgrade_binding(_int(body.get("id"), "布控"),
                                  _int(body["version"], "版本") if body.get("version") else None)
        return {"id": binding.pk, "version": binding.version_id, "version_number": binding.version.number,
                "missing_slots": getattr(binding, "missing_slots", []),
                "reload_requested": bool(_request_camera_reload([binding.stream_id]))}
    if action == "bind":
        stream_id = _int(body.get("stream"), "摄像头")
        _guard_stream(visible, stream_id)
        if body.get("id") is not None:
            _guard_binding(visible, _body_id(body.get("id"), "布控"))
        binding = put_binding(_int(body.get("workflow"), "流程"), body.get("id"), stream_id,
                              _int(body.get("version"), "版本"), body.get("name", ""), body.get("geometry", {}),
                              body.get("fps", 2), body.get("enabled", True), body.get("overrides", {}),
                              body.get("channels"))
        return {"id": binding.pk, "enabled": binding.enabled,
                "missing_slots": _missing_slots(binding.version, binding.geometry),
                "reload_requested": bool(_request_camera_reload([binding.stream_id]))}
    if action == "bind_many":
        workflow_id = _body_id(body.get("workflow"), "流程")
        version_id = _body_id(body.get("version"), "版本")
        raw_streams = body.get("streams")
        if not isinstance(raw_streams, list) or not raw_streams or len(raw_streams) > 64:
            raise GraphError("请选择 1–64 路摄像头")
        stream_ids = list(dict.fromkeys(_body_id(value, "摄像头") for value in raw_streams))
        for stream_id in stream_ids:
            _guard_stream(visible, stream_id)
        suffix = body.get("suffix") or ""
        if not isinstance(suffix, str) or len(suffix) > 40:
            raise GraphError("名称后缀最多 40 个字符")
        fps = body.get("fps", 2)
        if type(fps) not in (int, float) or not isfinite(fps) or not 0.2 <= fps <= 12:
            raise GraphError("采样频率须在 0.2–12 帧/秒之间")
        enabled = body.get("enabled", True)
        if type(enabled) is not bool:
            raise GraphError("启用状态格式不正确")
        channels = body.get("channels")
        if channels is not None:
            if not isinstance(channels, list) or len(channels) > 32 or any(
                    type(value) is not int or value < 1 for value in channels):
                raise GraphError("告警渠道格式不正确")
            from app.models import NotificationChannel
            channels = list(dict.fromkeys(channels))
            if channels and set(NotificationChannel.objects.filter(pk__in=channels, state=1)
                                .values_list("pk", flat=True)) != set(channels):
                raise GraphError("告警渠道不存在或已停用")
        version = WorkflowVersion.objects.filter(pk=version_id, workflow_id=workflow_id,
                                                 workflow__archived=False).first()
        if not version:
            raise GraphError("绑定版本不存在或与流程不匹配")
        ensure_runnable(version)
        suffix = suffix.strip()
        created, skipped = [], []
        for stream_id in stream_ids:
            stream = StreamModel.objects.filter(pk=stream_id).first()
            if not stream:
                skipped.append(dict(stream_id=stream_id, stream_name=f"#{stream_id}", reason="摄像头不存在"))
                continue
            base = (stream.nickname or stream.name or f"#{stream_id}").strip()
            name = (base[:120 - len(suffix)] + suffix).strip()[:120]
            try:
                binding = put_binding(workflow_id, None, stream_id, version_id, name, {}, fps, enabled, {},
                                      channels)
            except (GraphError, StreamModel.DoesNotExist) as exc:
                skipped.append(dict(stream_id=stream_id, stream_name=base, reason=str(exc) or "创建失败"))
                continue
            created.append(dict(id=binding.pk, stream_id=stream_id, stream_name=base, name=binding.name,
                                missing_slots=_missing_slots(binding.version, binding.geometry)))
        streams = sorted({row["stream_id"] for row in created}) if enabled else []
        return {"created": created, "skipped": skipped,
                "reload_requested": bool(_request_camera_reload(streams))}
    if action == "copy_geometry":
        _guard_binding(visible, _int(body.get("source"), "源布控"))
        for target in body.get("targets") or []:
            _guard_binding(visible, _body_id(target, "布控"))
        copied = copy_binding_geometry(_int(body.get("source"), "源布控"), body.get("targets"))
        streams = list(WorkflowBinding.objects.filter(pk__in=[row["id"] for row in copied])
                       .values_list("stream_id", flat=True))
        return {"copied": copied, "reload_requested": bool(_request_camera_reload(streams))}
    if action == "geometry":
        _guard_binding(visible, _int(body.get("id"), "布控"))
        binding = advance_bindings_revision(_int(body.get("id"), "布控"), body.get("geometry", {}))
        return {"id": binding.pk, "updated": binding.updated_at.isoformat(),
                "missing_slots": _missing_slots(binding.version, binding.geometry),
                "reload_requested": bool(_request_camera_reload([binding.stream_id]))}
    if action == "unbind":
        _guard_binding(visible, _int(body.get("id"), "布控"))
        binding = WorkflowBinding.objects.select_related("stream").get(pk=_int(body.get("id"), "布控"))
        stream_id = binding.stream_id
        binding.enabled = False
        binding.save(update_fields=("enabled", "updated_at"))
        sync_stream_analysis_enabled(stream_id)
        return {"disabled": True, "reload_requested": bool(_request_camera_reload([stream_id]))}
    if action == "delete_binding":
        _guard_binding(visible, _int(body.get("id"), "布控"))
        stream_id = delete_binding(_int(body.get("id"), "布控"))
        return {"deleted": True, "reload_requested": bool(_request_camera_reload([stream_id]))}
    if action == "reload_stream":
        stream_id = _int(body.get("stream"), "摄像头")
        _guard_stream(visible, stream_id)
        return {"stream": stream_id, "reload_requested": bool(_request_camera_reload([stream_id]))}
    if action == "delete_bindings":
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise GraphError("请选择要删除的布控")
        ids = [_int(value, "布控") for value in raw_ids[:200]]
        streams, deleted = set(), 0
        for value in ids:
            try:
                _guard_binding(visible, value)
                streams.add(delete_binding(value))
                deleted += 1
            except WorkflowBinding.DoesNotExist:
                continue
        return {"deleted": deleted, "reload_requested": bool(_request_camera_reload(streams))}
    if action == "disable_bindings":
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise GraphError("请选择要停用的布控")
        ids = [_int(value, "布控") for value in raw_ids[:200]]
        streams, disabled = set(), 0
        for value in ids:
            binding = WorkflowBinding.objects.filter(pk=value).first()
            if not binding:
                continue
            _guard_binding(visible, value)
            if not binding.enabled:
                continue
            binding.enabled = False
            binding.save(update_fields=("enabled", "updated_at"))
            sync_stream_analysis_enabled(binding.stream_id)
            streams.add(binding.stream_id)
            disabled += 1
        return {"disabled": disabled, "reload_requested": bool(_request_camera_reload(streams))}
    if action == "enable_bindings":
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise GraphError("请选择要启用的布控")
        ids = [_int(value, "布控") for value in raw_ids[:200]]
        streams, enabled, missing_slots = set(), 0, []
        for value in ids:
            binding = (WorkflowBinding.objects.filter(pk=value)
                       .select_related("version__workflow").first())
            if not binding:
                continue
            _guard_binding(visible, value)
            if binding.enabled:
                continue
            ensure_runnable(binding.version)
            binding.enabled = True
            binding.save(update_fields=("enabled", "updated_at"))
            sync_stream_analysis_enabled(binding.stream_id)
            streams.add(binding.stream_id)
            enabled += 1
            missing_slots.extend(_missing_slots(binding.version, binding.geometry))
        return {"enabled": enabled, "missing_slots": sorted(set(missing_slots)),
                "reload_requested": bool(_request_camera_reload(streams))}
    if action == "suspend_workflow":
        _guard_workflow_bindings(visible, _int(body.get("id"), "流程"))
        streams, count = suspend_workflow(_int(body.get("id"), "流程"))
        return {"suspended": count, "reload_requested": bool(_request_camera_reload(streams))}
    if action == "purge_now":
        if visible is not None:
            raise Forbidden("此操作需要管理员权限")
        from app.workflows.retention import purge_expired

        removed = purge_expired()
        return {"removed": removed, "total": sum(int(value or 0) for value in removed.values())}
    if action == "retry_job":
        return _retry_job(body, visible)
    if action == "trial":
        return _create_trial(body, _user(request)["id"])
    if action == "dataset":
        name = _name(body.get("name"), 120)
        labels = body.get("labels", [])
        if not isinstance(labels, list) or len(labels) > 256 or any(not isinstance(item, str) or not item.strip() or
                                                                      len(item) > 80 for item in labels):
            raise GraphError("数据集标签不正确")
        dataset = WorkflowDataset.objects.create(name=name, labels=list(dict.fromkeys(item.strip() for item in labels)))
        return {"id": dataset.pk, "name": dataset.name}
    if action == "delete_dataset":
        dataset = WorkflowDataset.objects.filter(pk=_body_id(body.get("id"), "数据集")).first()
        if not dataset:
            raise GraphError("数据集不存在")
        if dataset.workflowsample_set.exists() or dataset.workflowdatasetversion_set.exists():
            raise GraphError("数据集里已经有样本或训练集版本，不能删除")
        dataset.delete()
        return {"deleted": True}
    if action == "materialize_samples":
        dataset = WorkflowDataset.objects.filter(pk=_body_id(body.get("dataset"), "数据集")).first()
        if not dataset:
            raise GraphError("数据集不存在")
        samples = WorkflowSample.objects.filter(dataset=dataset).select_related(
            "dataset", "asset__stream", "version__workflow")
        if visible is not None:
            samples = samples.filter(asset__stream_id__in=visible)
        materialized = sum(1 for sample in list(samples) if _materialize_sample_row(sample))
        return {"materialized": materialized}
    if action == "sample":
        return _update_sample(body, _user(request)["id"], visible)
    if action == "export":
        if visible is not None:
            raise Forbidden("此操作需要管理员权限")
        return _snapshot_dataset(body)
    if action == "connector":
        return _save_connector(body)
    if action == "delete_connector":
        connector_id = _int(body.get("id"), "连接器")
        used = False
        for graph in list(Workflow.objects.values_list("draft", flat=True)) + \
                list(WorkflowVersion.objects.values_list("graph", flat=True)):
            for node in (graph or {}).get("nodes") or []:
                if (isinstance(node, dict) and node.get("type") == "lookup" and
                        (node.get("config") or {}).get("connector") == connector_id):
                    used = True
                    break
            if used:
                break
        if used:
            raise GraphError("连接器仍被流程引用，请先在流程中移除后再删除")
        deleted = WorkflowConnector.objects.filter(pk=connector_id).delete()[0]
        if not deleted:
            raise GraphError("连接器不存在")
        return {"deleted": True}
    if action == "knowledge":
        return _save_knowledge(body)
    if action == "delete_knowledge":
        deleted = WorkflowKnowledge.objects.filter(pk=_int(body.get("id"), "知识条目")).delete()[0]
        if not deleted:
            raise GraphError("知识条目不存在")
        return {"deleted": True}
    if action == "schedule":
        return _save_schedule(body, visible)
    if action == "delete_schedule":
        schedule_id = _int(body.get("id"), "报告计划")
        _guard_schedule(visible, schedule_id)
        deleted, _ = WorkflowReportSchedule.objects.filter(pk=schedule_id).delete()
        if not deleted:
            raise GraphError("报告计划不存在")
        return {"deleted": True}
    if action == "generate_report":
        from app.workflows.reports import generate_now

        schedule_id = _int(body.get("id"), "报告计划")
        _guard_schedule(visible, schedule_id)
        report, created = generate_now(schedule_id)
        return {"id": report.pk, "created": created, "start": report.start.isoformat(),
                "end": report.end.isoformat()}
    if action == "review_event":
        return _review_event(body, _user(request)["id"], visible)
    raise GraphError("未知操作")


def _int(value, label):
    if type(value) is not int or value < 1:
        raise GraphError(f"{label} ID 不正确")
    return value


def _query_id(value, label):
    return _int(int(value) if value and value.isdecimal() else None, label)


def _body_id(value, label):
    """Accept ids coming from a JSON body, where form fields arrive as strings."""
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    return _int(value, label)


def _name(value, maximum, label="名称"):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise GraphError(f"{label}须为 1–{maximum} 个字符")
    return value.strip()


def _request_camera_reload(stream_ids):
    if not stream_ids:
        return 0
    from app.analysis.manager import AnalysisManager

    requested = 0
    for stream_id in stream_ids:
        try:
            requested += bool(AnalysisManager().reload_zones(stream_id))
        except (RuntimeError, OSError) as exc:
            logger.warning("布控已保存，暂未热更新摄像头 %s：%s", stream_id, exc)
    return requested


def _page(params):
    try:
        page = int(params.get("page", "1"))
        return min(100000, max(1, page))
    except (ValueError, TypeError):
        return 1


def _event_query(params, visible=None):
    from django.db.models import Q

    query = _scope_streams(WorkflowEvent.objects.select_related(
        "stream", "version__workflow", "binding", "asset", "alarm"), visible)
    stream = params.get("stream")
    if stream:
        stream_id = _query_id(stream, "摄像头")
        if visible is not None and stream_id not in visible:
            raise GraphError("无权查看该摄像头的事件")
        query = query.filter(stream_id=stream_id)
    start, end = _range(params.get("from"), params.get("to"))
    query = query.filter(occurred_at__gte=start, occurred_at__lt=end)
    for key in ("kind", "status"):
        value = params.get(key, "").strip()
        if value:
            query = query.filter(**{key: value[:80]})
    q = params.get("q", "").strip()
    if q:
        query = query.filter(Q(title__icontains=q) | Q(kind__icontains=q) | Q(data__icontains=q))
    if params.get("id"):
        query = query.filter(pk=str(params["id"])[:32])
    try:
        size = max(10, min(100, int(params.get("size", "20"))))
    except (TypeError, ValueError):
        size = 20
    page = _page(params)
    return query, page, size


def _events(params, visible=None):
    query, page, size = _event_query(params, visible)
    total = query.count()
    status_stats = {row["status"]: row["total"] for row in
                    query.values("status").annotate(total=Count("id"))}
    severity_stats = {row["severity"]: row["total"] for row in
                      query.values("severity").annotate(total=Count("id"))}
    rows = list(query.order_by("-occurred_at", "id").values(
        "id", "stream_id", "stream__nickname", "stream__name", "version__workflow__name", "version__number",
        "binding__name", "asset_id", "alarm_id", "kind", "title", "status", "severity", "data", "occurred_at"
    )[(page - 1) * size:page * size])
    for row in rows:
        row["camera"] = row.pop("stream__nickname") or row.pop("stream__name") or ""
        row["workflow"] = row.pop("version__workflow__name") or ""
        row["binding_name"] = row.pop("binding__name") or ""
        row["version_number"] = row.pop("version__number")
        row["image"] = f"/workflow/image/{row['asset_id']}" if row["asset_id"] else ""
        row["image_annotated"] = (f"/workflow/image/{row['asset_id']}?annotate=1"
                                  if row["asset_id"] else None)
        row["occurred_at"] = row["occurred_at"].isoformat(sep=" ")
    return {"rows": rows, "total": total, "page": page, "page_size": size,
            "stats": {"status": status_stats, "severity": severity_stats, "alarms": query.filter(alarm__isnull=False).count()}}


def export_events(request):
    """Download the filtered event timeline as UTF-8 CSV for offline review."""
    if not _user(request):
        return HttpResponse(status=401)
    try:
        query, _page_number, _size = _event_query(request.GET, _visible_stream_ids(request))
    except (GraphError, ValueError) as exc:
        return HttpResponse(str(exc), status=400, content_type="text/plain; charset=utf-8")
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="workflow-events.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(["事件编号", "发生时间", "摄像头", "流程", "版本", "布控", "类型", "标题",
                     "状态", "级别", "结构化结果", "告警编号", "证据图片"])
    rows = query.order_by("-occurred_at", "id").values(
        "id", "stream__nickname", "stream__name", "version__workflow__name", "version__number",
        "binding__name", "kind", "title", "status", "severity", "data", "alarm_id", "asset_id",
        "occurred_at",
    )[:5000]
    for row in rows:
        data = row["data"]
        if not isinstance(data, str):
            data = json.dumps(data or {}, ensure_ascii=False)
        writer.writerow([
            row["id"],
            row["occurred_at"].isoformat(sep=" ") if row["occurred_at"] else "",
            row["stream__nickname"] or row["stream__name"] or "",
            row["version__workflow__name"] or "",
            row["version__number"] or "",
            row["binding__name"] or "",
            row["kind"] or "",
            row["title"] or "",
            row["status"] or "",
            row["severity"] or "",
            data[:4000],
            row["alarm_id"] or "",
            request.build_absolute_uri(f"/workflow/image/{row['asset_id']}") if row["asset_id"] else "",
        ])
    return response


def _range(raw_start=None, raw_end=None):
    def parse(raw):
        value = datetime.fromisoformat(raw)
        return value.astimezone().replace(tzinfo=None) if value.tzinfo else value

    try:
        end = parse(raw_end) if raw_end else datetime.now() + timedelta(seconds=1)
        start = parse(raw_start) if raw_start else end - DAY
        if end <= start or end - start > timedelta(days=90):
            raise ValueError
        return start, end
    except (TypeError, ValueError):
        raise GraphError("时间范围不正确（最多 90 天）") from None


def _runtime_status(params, visible=None):
    stream = params.get("stream")
    if stream:
        stream_id = _query_id(stream, "摄像头")
        if visible is not None and stream_id not in visible:
            raise GraphError("无权查看该摄像头的运行状态")
        streams = [stream_id]
    else:
        query = StreamModel.objects.filter(analysis_enabled=1)
        if visible is not None:
            query = query.filter(pk__in=visible)
        streams = list(query.values_list("id", flat=True)[:500])
    try:
        from app.analysis.manager import AnalysisManager

        manager = AnalysisManager()
        results = []
        for stream_id in streams:
            info = manager.get_pipeline_info(stream_id) or {}
            info["stream_id"] = stream_id
            info["workflow_jobs"] = _job_stats(stream_id)
            results.append(info)
        dead_letters = 0
        dead_letter_rows = []
        try:
            from app.workflows.resources import root
            from app.workflows.spool import Spool

            spool = Spool(root() / "inbound.sqlite3")
            dead_letters = spool.dead_letter_count()
            if dead_letters:
                dead_letter_rows = spool.dead_letters(limit=20)
        except Exception:
            pass
        return {"streams": results, "dead_letter": dead_letters, "dead_letters": dead_letter_rows}
    except (RuntimeError, OSError):
        return {"streams": [{"stream_id": item, "running": False, "status": "analysis_owner_unavailable"}
                            for item in streams]}


def _job_stats(stream_id, hours=24):
    from datetime import timedelta
    from django.db.models import Count
    from app.workflows.models import WorkflowJob

    since = datetime.now() - timedelta(hours=hours)
    # 调试台和历史演练也会写 WorkflowJob，但它们没有布控绑定，不能算作
    # 生产运行状态的失败；否则值班页会被一次调试失败长期污染。
    query = WorkflowJob.objects.filter(created_at__gte=since, stream_id=stream_id,
                                       binding__isnull=False)
    counts = {row["status"]: row["total"] for row in query.values("status").annotate(total=Count("id"))}
    partial = query.filter(status="done", error__startswith="partial_failure").count()
    oldest = (query.filter(status__in=("queued", "retry", "waiting"))
              .order_by("created_at").values_list("created_at", flat=True).first())
    recent = []
    rows = (query.filter(status__in=("failed", "retry"))
            .exclude(error="")
            .select_related("binding", "version__workflow")
            .order_by("-created_at")[:6])
    for job in rows:
        failures = (job.payload or {}).get("failures") or []
        recent.append(dict(
            id=job.pk, status=job.status, retryable=True, error=job.error[:240],
            attempts=job.attempts, lane=job.lane,
            binding=job.binding.name if job.binding else "",
            workflow=job.version.workflow.name if job.version_id else "",
            occurred_at=job.occurred_at.isoformat() if job.occurred_at else "",
            created_at=job.created_at.isoformat() if job.created_at else "",
            age_seconds=max(0, round((datetime.now() - job.created_at).total_seconds())) if job.created_at else 0,
            failures=[dict(node=item.get("node", ""), message=str(item.get("message", ""))[:200])
                      for item in failures[-2:]],
        ))
    partial_jobs = []
    for job in (query.filter(status="done", error__startswith="partial_failure")
                .select_related("binding", "version__workflow").order_by("-created_at")[:4]):
        partial_jobs.append(dict(
            id=job.pk, status="partial", retryable=False, error=job.error[:240],
            binding=job.binding.name if job.binding else "",
            workflow=job.version.workflow.name if job.version_id else "",
            occurred_at=job.occurred_at.isoformat() if job.occurred_at else "",
            created_at=job.created_at.isoformat() if job.created_at else "",
            age_seconds=max(0, round((datetime.now() - job.created_at).total_seconds())) if job.created_at else 0,
            failures=[dict(node=item.get("node", ""), message=str(item.get("message", ""))[:200])
                      for item in ((job.payload or {}).get("failures") or [])[-2:]],
        ))
    return dict(window_hours=hours, counts=counts, partial=partial,
                pending_age_seconds=round((datetime.now() - oldest).total_seconds()) if oldest else 0,
                recent=recent, partial_jobs=partial_jobs)


JOB_ID = re.compile(r"[a-f0-9]{32}\Z")
EVENT_KIND_LABELS = {
    "entered_zone": "区域入侵", "line_cross": "越线", "line_count": "越线计数",
    "direction": "方向入侵", "dwell": "滞留", "density": "密度超限", "absence": "离岗",
    "smoking": "吸烟", "office_smoking": "办公室吸烟", "smoking_high": "高置信度吸烟",
    "smoking_review": "吸烟待复核", "dispatch": "出库核验", "dispatch_missing": "缺少出库单",
    "dispatch_pending": "出库待核验", "patrol": "定时巡检", "event_trigger": "事件触发",
    "vehicle_passages": "车辆通行", "people_passages": "人员通行",
}


def _event_kind_label(kind):
    return EVENT_KIND_LABELS.get(str(kind or ""), str(kind or "未分类"))


def _retry_job(body, visible=None):
    ident = body.get("id")
    if not isinstance(ident, str) or not JOB_ID.fullmatch(ident):
        raise GraphError("任务标识不正确")
    job = WorkflowJob.objects.filter(pk=ident).first()
    if not job:
        raise WorkflowJob.DoesNotExist("任务不存在或已清理")
    _guard_stream(visible, job.stream_id)
    if job.status not in {"failed", "retry"}:
        raise GraphError("只有失败或等待重试的任务可以重新排队")
    payload = dict(job.payload or {})
    payload["failures"] = []
    updated = WorkflowJob.objects.filter(pk=job.pk, status__in=("failed", "retry")).update(
        status="queued", claim="", attempts=0, error="", failures=[], payload=payload,
        available_at=datetime.now())
    if not updated:
        raise GraphError("任务状态已变化，请刷新后重试")
    return {"id": job.pk, "status": "queued"}


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_int(text):
    text = str(text or "").strip()
    if text.isdecimal():
        return int(text)
    if "十" in text:
        tens, _, ones = text.partition("十")
        return (_CN_DIGITS.get(tens, 1) if tens else 1) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)
    return _CN_DIGITS.get(text, 0)


def _agent_span(question, today):
    """Parse 近/最近/过去/前 + N + 天/日/周/星期/月 (Arabic or Chinese numerals)."""
    import re

    match = re.search(r"(?:近|最近|过去|前)\s*([0-9]{1,3}|[零一二两三四五六七八九十]{1,3})\s*"
                      r"(天|日|个?星期|周|个月|月)", question)
    if match:
        amount = _cn_int(match.group(1))
        unit = match.group(2)
        days = amount * (7 if ("周" in unit or "星期" in unit) else 30 if "月" in unit else 1)
        days = max(1, min(365, days))
        return (datetime.combine(today - timedelta(days=days - 1), datetime.min.time()),
                datetime.combine(today + DAY, datetime.min.time()))
    if "上周" in question or "上个星期" in question:
        monday = today - timedelta(days=today.weekday())
        return (datetime.combine(monday - timedelta(days=7), datetime.min.time()),
                datetime.combine(monday, datetime.min.time()))
    return None


def _agent(question, stream_id=None, visible=None):
    import re
    from django.db.models import Q

    today = datetime.now().date()
    if "昨天" in question or "昨日" in question:
        start, end = datetime.combine(today - DAY, datetime.min.time()), datetime.combine(today, datetime.min.time())
    elif "本周" in question or "这周" in question:
        start = datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time())
        end = datetime.combine(today + DAY, datetime.min.time())
    elif "本月" in question or "这个月" in question:
        start = datetime.combine(today.replace(day=1), datetime.min.time())
        end = datetime.combine(today + DAY, datetime.min.time())
    elif span := _agent_span(question, today):
        start, end = span
    else:
        start, end = datetime.combine(today, datetime.min.time()), datetime.combine(today + DAY, datetime.min.time())
    stream = None
    if stream_id and str(stream_id).isdecimal():
        stream = StreamModel.objects.filter(pk=int(stream_id)).first()
        if stream and visible is not None and stream.pk not in visible:
            raise GraphError("无权查询该摄像头")
        if not stream:
            raise GraphError("摄像头不存在")
    if not stream and not stream_id:
        camera_query = StreamModel.objects.order_by("id")
        if visible is not None:
            camera_query = camera_query.filter(pk__in=visible)
        camera_names = camera_query.values_list("nickname", "name")[:2000]
        names = sorted({name for pair in camera_names for name in pair if name}, key=len, reverse=True)
        camera_name = next((name for name in names if name in question), None)
        if camera_name:
            stream = camera_query.filter(Q(nickname=camera_name) | Q(name=camera_name)).order_by("id").first()
    events = _scope_streams(WorkflowEvent.objects.filter(occurred_at__gte=start, occurred_at__lt=end), visible)
    alarms = events.filter(alarm__isnull=False)
    counts = _scope_streams(WorkflowCount.objects.filter(occurred_at__gte=start, occurred_at__lt=end), visible)
    last_moment = end - timedelta(seconds=1)
    if stream:
        events, alarms, counts = events.filter(stream=stream), alarms.filter(stream=stream), counts.filter(stream=stream)
    records_query = events
    asked = question.casefold()
    vehicle_query = bool(re.search(r"车|汽车|车辆|vehicle|car", asked))
    event_query = any(word in asked for word in ("违规", "报警", "告警", "事件", "发生", "异常", "复核"))
    direction = "forward" if any(word in asked for word in ("进", "进入", "进了", "入场")) else (
        "reverse" if any(word in asked for word in ("出", "离开", "出去", "出场")) else "")
    top_camera = not vehicle_query and any(word in asked for word in
                                           ("哪个摄像头", "哪路", "最多", "排行", "排名", "top"))
    type_distribution = not vehicle_query and any(word in asked for word in
                                                  ("哪种", "类型", "分类", "分布"))
    kind = "summary"
    metrics = []
    if top_camera:
        alarm_ranking = any(word in asked for word in ("告警", "报警", "违规"))
        source = alarms if alarm_ranking else events
        ranked = list(source.values("stream_id").annotate(total=Count("id")).order_by("-total", "stream_id")[:5])
        names = {row.id: row.nickname or row.name for row in
                 StreamModel.objects.filter(pk__in=[row["stream_id"] for row in ranked if row["stream_id"]])}
        ranked = [dict(row, camera=names.get(row["stream_id"], "未知摄像头")) for row in ranked]
        kind = "ranking"
        noun = "告警" if alarm_ranking else "业务事件"
        metrics = [
            dict(label=f"{noun}总数", value=source.count(), hint="当前筛选范围"),
            dict(label="上榜摄像头", value=len(ranked), hint=f"按{noun}数前 5"),
            dict(label=f"最高{noun}数", value=ranked[0]["total"] if ranked else 0,
                 hint=ranked[0]["camera"] if ranked else "暂无数据"),
        ]
        if ranked:
            answer = f"{noun}最多的是：" + "；".join(
                f"{row['camera']} {row['total']} 条" for row in ranked) + "。"
            records_query = source.filter(stream_id=ranked[0]["stream_id"])
        else:
            answer = f"该时段没有可用于排行的{noun}。"
            records_query = events.none()
    elif type_distribution:
        distribution = list(events.values("kind").annotate(total=Count("id")).order_by("-total", "kind")[:12])
        kind = "distribution"
        metrics = [
            dict(label="事件类型", value=len(distribution), hint="按业务类型统计"),
            dict(label="事件总数", value=events.count(), hint="当前筛选范围"),
            dict(label="最多类型", value=distribution[0]["total"] if distribution else 0,
                 hint=_event_kind_label(distribution[0]["kind"]) if distribution else "暂无数据"),
        ]
        answer = ("事件类型分布：" + "；".join(
            f"{_event_kind_label(row['kind'])} {row['total']} 条" for row in distribution)
                  if distribution else "该时段没有可用于分类统计的业务事件。")
        records_query = events
    elif vehicle_query:
        kind = "count"
        vehicle_counts = counts.filter(
            Q(metric__icontains="vehicle") | Q(metric__icontains="car") | Q(metric__icontains="车辆") |
            Q(label__icontains="car") | Q(label__icontains="车"))
        if direction:
            vehicle_counts = vehicle_counts.filter(direction=direction)
        workflow_by_stream = {row["stream_id"]: row["total"] or 0 for row in
                              vehicle_counts.values("stream_id").annotate(total=Sum("total"))}
        from app.models import BizAlgorithmModel, CountBucketModel

        vehicle_rules = BizAlgorithmModel.objects.filter(
            Q(domain=BizAlgorithmModel.DOMAIN_VEHICLE) | Q(name__icontains="车辆") | Q(name__icontains="汽车") |
            Q(target_labels__icontains="car") | Q(target_labels__icontains="车辆")).values_list("id", flat=True)
        legacy_counts = CountBucketModel.objects.filter(
            biz_id__in=vehicle_rules, bucket_start__gte=start.replace(minute=0, second=0, microsecond=0),
            bucket_start__lt=end)
        if visible is not None:
            legacy_counts = legacy_counts.filter(stream_id__in=visible)
        if stream:
            legacy_counts = legacy_counts.filter(stream_id=stream.pk)
        if direction:
            legacy_counts = legacy_counts.filter(direction=direction)
        legacy_by_stream = {row["stream_id"]: row["total"] or 0 for row in
                            legacy_counts.values("stream_id").annotate(total=Sum("count"))}
        total = sum(workflow_by_stream.values()) + sum(value for stream_key, value in legacy_by_stream.items()
                                                       if stream_key not in workflow_by_stream)
        matched_streams = set(workflow_by_stream) | set(legacy_by_stream)
        matched_rows = vehicle_counts.count() + legacy_counts.count()
        flow = "进入" if direction == "forward" else "离开" if direction == "reverse" else "通行"
        scope = stream.nickname or stream.name if stream else "全部摄像头"
        has_count_rows = vehicle_counts.exists() or legacy_counts.exists()
        metrics = [
            dict(label=f"车辆{flow}", value=total, hint="已落库计数汇总"),
            dict(label="计数记录", value=matched_rows, hint=f"涉及 {len(matched_streams)} 路摄像头"),
            dict(label="口径", value=flow, hint="只看计数记录，不展示事件明细"),
        ]
        if total == 0 and not has_count_rows:
            answer = (f"没有找到车辆{flow}计数记录：可能尚未布控计数流程，"
                      f"或该时段没有可用数据，不能据此判断为 0。")
        else:
            answer = f"{scope}车辆{flow}计数为 {total}。"
        records_query = events.none()
    elif event_query:
        total_events = events.count()
        total_alarms = alarms.count()
        total_pending = events.filter(status="pending").count()
        pending_only = "待复核" in asked or "未复核" in asked
        kind = "pending" if pending_only else "events"
        metrics = [
            dict(label="业务事件", value=total_events, hint="当前筛选范围"),
            dict(label="事件关联告警", value=total_alarms, hint="当前事件范围已生成告警"),
            dict(label="待复核", value=total_pending, hint="需要人工确认"),
        ]
        if pending_only:
            pending = events.filter(status="pending")
            answer = (f"共有 {pending.count()} 条待复核事件，"
                      f"其中告警 {pending.filter(alarm__isnull=False).count()} 条；业务事件共 {total_events} 条。")
            records_query = pending
        elif any(word in asked for word in ("违规", "报警", "告警")):
            violations = events.filter(Q(severity__in=("warning", "critical")) |
                                       Q(kind__icontains="violation") | Q(kind__icontains="违规") |
                                       Q(title__icontains="违规"))
            answer = (f"共记录 {violations.count()} 条违规/高等级事件，"
                      f"其中已生成告警 {total_alarms} 条；业务事件共 {total_events} 条。")
            records_query = violations
        else:
            answer = f"记录到 {total_events} 条业务事件（最多展示 20 条）。"
            records_query = events
    else:
        result = counts.values("metric").annotate(total=Sum("total")).order_by("metric")[:16]
        metrics = [
            dict(label="业务事件", value=events.count(), hint="当前筛选范围"),
            dict(label="计数指标", value=len(result), hint="不同 metric 数量"),
            dict(label="计数总量", value=counts.aggregate(total=Sum("total"))["total"] or 0, hint="已落库计数汇总"),
        ]
        answer = "；".join(f"{row['metric']}：{row['total']}" for row in result) or "该时段尚无可查询的计数记录。"
        records_query = events
    coverage = _scope_streams(WorkflowCoverage.objects.filter(
        started_at__lt=end, ended_at__gt=start,
        **({"binding__stream": stream} if stream else {})), visible, "binding__stream_id").values(
            "binding__stream_id", "started_at", "observed", "failed", "observed_mask", "failed_mask")
    # Several workflows can run on one camera.  Summing their coverage would
    # report the same minute twice and can exceed 100%, so union the per-minute
    # masks and fall back to the legacy counters for pre-mask rows.  Minutes
    # after the last reported row must count as unobserved; otherwise a camera
    # that stopped reporting an hour ago still looks almost fully covered.
    merged, legacy, first_seen = {}, {}, {}
    coverage_end = min(end, datetime.now())
    bindings = _scope_streams(WorkflowBinding.objects.filter(
        enabled=True, version__workflow__archived=False, created_at__lt=coverage_end), visible)
    if stream:
        bindings = bindings.filter(stream=stream)
    for stream_id, created_at in bindings.values_list("stream_id", "created_at"):
        # A camera with no coverage row at all is still expected to report.
        # Count the interval from when it was configured, not from whenever a
        # first row happens to appear.
        expected_from = max(start, created_at)
        first_seen[stream_id] = min(first_seen.get(stream_id, expected_from), expected_from)
    for row in coverage:
        key = (row["binding__stream_id"], row["started_at"])
        first_seen[key[0]] = min(first_seen.get(key[0], row["started_at"]), row["started_at"])
        if row["observed_mask"] or row["failed_mask"]:
            observed_mask, failed_mask = merged.get(key, (0, 0))
            merged[key] = (observed_mask | row["observed_mask"], failed_mask | row["failed_mask"])
        else:
            observed, failed = legacy.get(key, (0, 0))
            legacy[key] = (max(observed, row["observed"]), max(failed, row["failed"]))
    observed = failed = 0
    for stream_id, first in first_seen.items():
        stream_observed = sum(mask.bit_count() for (key_stream, _), (mask, _) in merged.items()
                              if key_stream == stream_id)
        stream_observed += sum(value for (key_stream, _), (value, _) in legacy.items()
                               if key_stream == stream_id)
        stream_failed = sum(mask.bit_count() for (key_stream, _), (_, mask) in merged.items()
                            if key_stream == stream_id)
        stream_failed += sum(value for (key_stream, _), (_, value) in legacy.items()
                             if key_stream == stream_id)
        elapsed = max(0.0, (coverage_end - max(start, first)).total_seconds())
        missing = max(0.0, elapsed - stream_observed - stream_failed)
        observed += stream_observed
        failed += stream_failed + int(missing)
    records = list(records_query.select_related("stream", "version__workflow", "binding", "asset")
                   .order_by("-occurred_at", "id").values(
                       "id", "stream__nickname", "stream__name", "version__workflow__name", "version__number",
                       "binding__name", "asset_id", "kind", "title", "status", "severity", "data", "occurred_at")[:20])
    for row in records:
        row["camera"] = row.pop("stream__nickname") or row.pop("stream__name") or ""
        row["workflow"] = row.pop("version__workflow__name") or ""
        row["binding_name"] = row.pop("binding__name") or ""
        row["version_number"] = row.pop("version__number")
        row["image"] = f"/workflow/image/{row['asset_id']}" if row["asset_id"] else ""
        row["occurred_at"] = row["occurred_at"].isoformat(sep=" ")
    return {"answer": answer, "camera": stream.nickname or stream.name if stream else "全部摄像头",
            "kind": kind,
            "start": start.isoformat(sep=" "), "end": last_moment.isoformat(sep=" "),
            "metrics": metrics,
            "coverage": {"observed_seconds": observed, "unobserved_seconds": failed},
            "sources": {"alarms": alarms.count(), "events": events.count(), "count_records": counts.count()},
            "records": records}


def _samples(params, visible=None):
    query = _scope_streams(WorkflowSample.objects.select_related(
        "dataset", "asset__stream", "version__workflow"), visible, "asset__stream_id")
    scope = _scope_streams(WorkflowSample.objects.all(), visible, "asset__stream_id")
    if params.get("dataset", "").isdecimal():
        dataset_id = int(params["dataset"])
        query = query.filter(dataset_id=dataset_id)
        scope = scope.filter(dataset_id=dataset_id)
    if params.get("status") in {"pending", "accepted", "rejected"}:
        query = query.filter(status=params["status"])
    size, page = 48, _page(params)
    total = query.count()
    rows = list(query.order_by("-created_at")[(page - 1) * size:page * size])
    stats = {row["status"]: row["total"] for row in scope.values("status").annotate(total=Count("id"))}
    annotation_scope = list(scope.values_list("annotations", "predictions", "asset__width", "asset__height"))
    stats["total"] = len(annotation_scope)
    stats["with_objects"] = sum(
        1 for annotations, predictions, width, height in annotation_scope
        if annotations or annotations_from_objects(predictions or [], width, height))
    stats["negative"] = stats["total"] - stats["with_objects"]
    stats["datasets"] = WorkflowDataset.objects.count()
    versions = []
    dataset_id = int(params["dataset"]) if params.get("dataset", "").isdecimal() else None
    dataset = WorkflowDataset.objects.filter(pk=dataset_id).first() if dataset_id else None
    if dataset_id and (visible is None or scope.exists()):
        versions = list(WorkflowDatasetVersion.objects.filter(dataset_id=dataset_id).annotate(
            item_count=Count("items")).order_by("-number").values("id", "number", "item_count", "created_at"))
        for item in versions:
            item["items"] = item.pop("item_count")
            item["download"] = f"/workflow/dataset/{item['id']}"
    def sample_row(row):
        annotations = row.annotations or annotations_from_objects(
            row.predictions or [], row.asset.width, row.asset.height)
        labels = list(row.dataset.labels or [])
        counts = {}
        for annotation in annotations:
            label = annotation.get("label", "")
            counts[label] = counts.get(label, 0) + 1
        preview_labels = list(labels)
        for annotation in annotations:
            if annotation.get("label") not in preview_labels:
                preview_labels.append(annotation["label"])
        summary = " · ".join(f"{label}×{count}" for label, count in counts.items()) or "负样本（无目标）"
        stored = (row.provenance or {}).get("dataset_files") or {}
        return dict(
            id=row.pk, dataset=row.dataset.name, dataset_id=row.dataset_id, status=row.status,
            revision=row.revision, image=f"/workflow/image/{row.asset_id}",
            image_annotated=f"/workflow/image/{row.asset_id}?annotate=1",
            predictions=row.predictions, annotations=annotations, provenance=row.provenance,
            width=row.asset.width, height=row.asset.height, labels=labels, summary=summary,
            camera=row.asset.stream.nickname or row.asset.stream.name,
            label_preview="\n".join(yolo_lines(annotations, preview_labels)), stored=stored,
            created_at=row.created_at.isoformat(sep=" "),
        )

    return {"total": total, "page": page, "page_size": size, "stats": stats, "versions": versions,
            "dataset_path": str(dataset_directory(dataset)) if dataset else "",
            "rows": [sample_row(row) for row in rows]}


def _materialize_sample_row(sample):
    """Write an existing sample that predates automatic dataset materialization."""
    provenance = sample.provenance or {}
    if provenance.get("dataset_files"):
        return False
    path = image_path(sample.asset_id)
    if not path.is_file():
        return False
    annotations = sample.annotations or annotations_from_objects(
        sample.predictions or [], sample.asset.width, sample.asset.height)
    with transaction.atomic():
        dataset = WorkflowDataset.objects.select_for_update().get(pk=sample.dataset_id)
        labels = list(dataset.labels or [])
        for annotation in annotations:
            if annotation["label"] not in labels:
                labels.append(annotation["label"])
        if labels != (dataset.labels or []):
            dataset.labels = labels
            dataset.save(update_fields=("labels",))
        sample.dataset = dataset
        sample.annotations = annotations
        sample.status = "accepted"
        sample.save(update_fields=("annotations", "status"))
        stored = materialize_sample(sample, path.read_bytes())
        sample.provenance = {**provenance, "dataset_files": stored}
        sample.save(update_fields=("provenance",))
    return True


def _owned_trial(value, actor):
    from uuid import UUID

    try:
        trial_id = UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise GraphError("演练 ID 不正确") from None
    trial = WorkflowTrial.objects.filter(pk=trial_id, actor_id=actor).first()
    if not trial:
        raise WorkflowTrial.DoesNotExist("演练不存在")
    return trial


def _create_trial(body, actor, video=None):
    workflow = Workflow.objects.get(pk=_int(body.get("workflow"), "流程"), archived=False)
    if not workflow.active_version_id:
        raise GraphError("先发布一个版本，再进行演练")
    version = workflow.active_version
    graph = compile_graph(version.graph)
    binding = WorkflowBinding.objects.filter(version=version, enabled=True).order_by("id").first()
    geometry, _missing = __import__("app.workflows.graph", fromlist=["inspect_geometry"]).inspect_geometry(
        graph.geometry, body.get("geometry", binding.geometry if binding else {}))
    from app.workflows.graph import check_overrides

    overrides = check_overrides(graph, body.get("overrides") or (binding.overrides if binding else {}))
    upload = video or body.get("video")
    if not upload:
        raise GraphError("请使用视频上传接口提交演练文件")
    if getattr(upload, "size", 0) > 48 << 20 or not (getattr(upload, "content_type", "") or "").startswith("video/"):
        raise GraphError("请提供不超过 48 MiB 的视频文件")
    from uuid import uuid4
    trial_id = uuid4()
    path = trial_path(trial_id)
    from app.workflows.resources import atomic_file

    try:
        atomic_file(path, lambda output: [output.write(chunk) for chunk in upload.chunks()])
        WorkflowTrial.objects.create(id=trial_id, actor_id=actor, payload={"graph": graph.graph, "geometry": geometry,
                                    "fps": min(6, max(0.2, float(body.get("fps", 1)))),
                                    "overrides": overrides,
                                    "start": 0, "models": __import__("app.workflows.resources", fromlist=["runtime_models"])
                                    .runtime_models(version.models_snapshot)},
                                    status="queued", available_at=datetime.now())
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {"id": str(trial_id), "status": "queued"}


def _update_sample(body, actor, visible=None):
    sample = WorkflowSample.objects.get(pk=str(body.get("id", ""))[:32])
    _guard_stream(visible, sample.asset.stream_id)
    expected, revision = body.get("revision"), body.get("annotations")
    if type(expected) is not int or expected != sample.revision or not isinstance(revision, list) or len(revision) > 128:
        raise GraphError("标注版本冲突或数据不正确，请重新加载")
    allowed_labels = set(sample.dataset.labels)
    for item in revision:
        if not isinstance(item, dict) or set(item) - {"label", "box", "attributes"}:
            raise GraphError("标注字段不正确")
        box = item.get("box")
        if box is not None and (not isinstance(box, list) or len(box) != 4 or
                                any(type(value) not in (float, int) or not 0 <= value <= 1 for value in box)
                                or box[0] >= box[2] or box[1] >= box[3]):
            raise GraphError("框坐标不正确")
        if not isinstance(item.get("label"), str) or not item["label"].strip() or len(item["label"]) > 80:
            raise GraphError("请为标注填写类别")
        if item["label"] not in allowed_labels:
            raise GraphError("标注类别不属于当前数据集")
    status = body.get("status", "pending")
    if status not in {"pending", "accepted", "rejected"}:
        raise GraphError("标注状态不正确")
    changed = WorkflowSample.objects.filter(pk=sample.pk, revision=expected).update(
        annotations=revision, status=status, reviewer_id=actor, revision=expected + 1)
    if not changed:
        raise GraphError("样本已被其他页面修改")
    return {"revision": expected + 1, "status": status}


def _snapshot_dataset(body):
    dataset = WorkflowDataset.objects.get(pk=_int(body.get("dataset"), "数据集"))
    with transaction.atomic():
        dataset = WorkflowDataset.objects.select_for_update().get(pk=dataset.pk)
        samples = WorkflowSample.objects.filter(dataset=dataset, status="accepted", annotations__isnull=False)
        labels = list(dataset.labels)
        valid_samples = []
        sample_rows = list(samples.select_related("asset").order_by("id"))
        for sample in sample_rows:
            annotations = sample.annotations
            if not annotations:
                continue
            valid_samples.append(annotations)
            for annotation in annotations:
                label = annotation.get("label")
                if label not in labels:
                    raise GraphError("已审核样本包含数据集外类别，请先修改数据集后重审")
        if not valid_samples:
            raise GraphError("没有已审核且带有标注的样本")
        if len(valid_samples) < 2:
            raise GraphError("至少需要两张已标注图片才能创建训练/验证集")
        number = (WorkflowDatasetVersion.objects.filter(dataset=dataset).aggregate(value=Max("number"))["value"] or 0) + 1
        snapshot = WorkflowDatasetVersion.objects.create(dataset=dataset, number=number, labels=labels)
        for index, sample in enumerate(row for row in sample_rows if row.annotations):
            WorkflowDatasetItem.objects.get_or_create(version=snapshot, asset=sample.asset,
                defaults={"annotations": sample.annotations,
                          "split": "val" if index == len(valid_samples) - 1 else "train",
                          "sample_id": sample.pk, "sample_revision": sample.revision})
    return {"id": snapshot.pk, "number": number, "items": snapshot.items.count()}


def _save_connector(body):
    name = _name(body.get("name"), 120)
    url, token = body.get("url"), body.get("token_env", "")
    if not isinstance(url, str) or len(url) > 400 or not isinstance(token, str):
        raise GraphError("连接器配置不正确")
    from app.workflows.providers import TOKEN_ENV, allowed_endpoint
    if not allowed_endpoint(url) or token and not TOKEN_ENV.fullmatch(token):
        raise GraphError("连接器域名未授权，或凭据环境变量名不正确")
    connector_id = body.get("id")
    if connector_id:
        connector, _ = WorkflowConnector.objects.update_or_create(id=_body_id(connector_id, "连接器"), defaults={
            "name": name, "url": url, "token_env": token, "enabled": body.get("enabled") is True})
    else:
        connector = WorkflowConnector.objects.create(name=name, url=url, token_env=token,
                                                      enabled=body.get("enabled") is True)
    return {"id": connector.pk, "name": connector.name}


def _save_knowledge(body):
    collection = _name(body.get("collection"), 100, "知识库集合")
    title, text = _name(body.get("title"), 160, "标题"), body.get("text")
    if not isinstance(text, str) or len(text) > 50000:
        raise GraphError("知识正文最多 50,000 字")
    item_id = body.get("id")
    if item_id:
        item, _ = WorkflowKnowledge.objects.update_or_create(id=_body_id(item_id, "知识条目"), defaults={
            "collection": collection, "title": title, "text": text, "enabled": body.get("enabled") is not False})
    else:
        item = WorkflowKnowledge.objects.create(collection=collection, title=title, text=text,
                                                enabled=body.get("enabled") is not False)
    return {"id": item.pk, "collection": collection, "title": title}


def _save_schedule(body, visible=None):
    name = _name(body.get("name"), 120)
    period, hour, stream = body.get("period"), body.get("hour", 8), body.get("stream")
    if period not in {"daily", "weekly"} or type(hour) is not int or not 0 <= hour <= 23:
        raise GraphError("日报/周报时段不正确")
    if visible is not None:
        if not stream:
            raise Forbidden("只有管理员可以维护全部摄像头汇总的报告")
        _guard_stream(visible, _int(stream, "摄像头"))
    model_id = body.get("model")
    from app.models import LLMModel
    if model_id is not None and (type(model_id) is not int or not LLMModel.objects.filter(pk=model_id, state=1).exists()):
        raise GraphError("日报模型 ID 不正确")
    defaults = {"name": name, "period": period, "hour": hour,
                "stream_id": _int(stream, "摄像头") if stream else None, "model_id": model_id,
                "enabled": body.get("enabled") is not False}
    schedule_id = body.get("id")
    if schedule_id:
        schedule, _ = WorkflowReportSchedule.objects.update_or_create(id=_body_id(schedule_id, "报告计划"), defaults=defaults)
    else:
        schedule = WorkflowReportSchedule.objects.create(**defaults)
    return {"id": schedule.pk, "name": schedule.name}


def _reports(visible=None):
    schedules = _scope_streams(WorkflowReportSchedule.objects.select_related("stream", "model"),
                               visible).order_by("name").values(
        "id", "name", "period", "hour", "enabled", "last_run", "stream_id", "stream__nickname",
        "stream__name", "model_id", "model__name")
    reports = _scope_streams(WorkflowReport.objects.select_related("stream", "schedule"), visible)
    return {"schedules": list(schedules),
            "reports": list(reports.order_by("-created_at")
                            .values("key", "schedule_id", "period", "start", "end", "data", "created_at",
                                    "stream__nickname", "stream__name", "schedule__name")[:100])}


def _review_event(body, actor, visible=None):
    status = body.get("status")
    if status not in {"confirmed", "rejected"}:
        raise GraphError("人工复核状态不正确")
    with transaction.atomic():
        event = WorkflowEvent.objects.filter(pk=str(body.get("id", ""))[:32], status="pending").first()
        if not event:
            raise WorkflowEvent.DoesNotExist("事件不存在或已复核")
        _guard_stream(visible, event.stream_id)
        changed = WorkflowEvent.objects.filter(pk=event.pk, status="pending").update(
            status=status, reviewed_by_id=actor, reviewed_at=datetime.now())
        if not changed:
            raise WorkflowEvent.DoesNotExist("事件已被其他人复核，请刷新")
        if event.alarm_id:
            from app.models import AlarmModel
            AlarmModel.objects.filter(pk=event.alarm_id, review_status="pending").update(
                review_status="confirmed" if status == "confirmed" else "dismissed",
                reviewed_by=str(actor), reviewed_at=datetime.now())
            if status == "confirmed" and event.notify_policy:
                from app.workflows.adapter import Adapter

                event.refresh_from_db()
                Adapter._enqueue(event)
    return {"status": status}
