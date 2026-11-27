"""ChaoXi Insight · 分析模块 Web 层

页面：
- /control/index           布控管理（见 ControlView）

API：
- /alarm/openIndex/openDel/openBatchDel/openClearAlarms
- /analysis/openStatus/openStart/openStop/openReloadZones
"""
from app.views.ViewsBase import *
from app.utils.Utils import buildPageLabels
from django.shortcuts import render
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
import json
import os
import hashlib
import hmac
from django.utils import timezone
from django.conf import settings

from app.models import StreamModel, ZoneModel, AlarmModel, AlarmDelivery, RecordingModel


def _parse_page_params(request, default_ps=12):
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


def _build_page_data(request, page, page_size, count):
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


def _alarm_abs_path(rel_path):
    """将 metadata 中的相对路径（相对 static/）转为绝对路径"""
    if not rel_path:
        return ""
    try:
        from django.conf import settings
        base = str(getattr(settings, "BASE_DIR", ""))
        if base:
            return os.path.join(base, "static", rel_path)
    except Exception:
        pass
    return ""


def _delete_snapshot_file(rel_path):
    """删除单个快照文件（相对 static/ 的路径）"""
    p = _alarm_abs_path(rel_path)
    if p and os.path.isfile(p):
        try:
            os.remove(p)
            return True
        except Exception:
            return False
    return False


def _evidence_path(relative):
    from app.services.alarm_consumer import resolve_evidence_path
    return resolve_evidence_path(relative)


def _workflow_asset_path(meta):
    """Resolve evidence owned by the workflow store without exposing arbitrary paths."""
    asset_id = meta.get("workflow_asset_id") if isinstance(meta, dict) else None
    if not asset_id:
        return None
    try:
        from app.workflows.models import WorkflowAsset
        from app.workflows.resources import root

        asset = WorkflowAsset.objects.filter(pk=asset_id).first()
        if asset is None:
            return None
        base = root().resolve()
        path = (base / asset.path).resolve()
        return path if path.is_relative_to(base) and path.is_file() else None
    except (TypeError, ValueError, OSError):
        return None


def _alarm_image_path(meta):
    """Read both the legacy evidence store and workflow-owned assets."""
    if not isinstance(meta, dict):
        return None
    return _evidence_path(meta.get("evidence_path")) or _workflow_asset_path(meta)


def _annotated_alarm_evidence(alarm):
    """Return the alarm photo with detection boxes and deployment geometry burned in.

    Push channels all render ``evidence_url``, so the annotated copy is generated
    once per asset and cached next to the private workflow store.
    """
    from app.workflows.models import WorkflowEvent

    event = (WorkflowEvent.objects.filter(alarm_id=alarm.pk)
             .select_related("binding", "asset").order_by("-occurred_at", "-id").first())
    if event is None or event.asset_id is None:
        return None
    from app.workflows.annotation import annotated_event_bytes, evidence_cache_path

    try:
        cache = evidence_cache_path(event.asset_id)
    except (TypeError, ValueError, OSError):
        return None
    if cache.is_file():
        try:
            data = cache.read_bytes()
            if data:
                return data
        except OSError:
            pass
    payload = annotated_event_bytes(event.asset, event)
    if not payload:
        return None
    try:
        from app.workflows.resources import atomic_file

        atomic_file(cache, lambda handle: handle.write(payload))
    except OSError:
        pass
    return payload


def _delete_alarm_snapshot(obj):
    meta = json.loads(obj.metadata or "{}")
    evidence = _evidence_path(meta.get("evidence_path"))
    if evidence:
        evidence.unlink(missing_ok=True)
    elif meta.get("snapshot_path"):
        _delete_snapshot_file(meta["snapshot_path"])


# ===================== Alarm =====================

def _alarm_to_dict(a):
    """将 AlarmModel 转为前端字典"""
    try:
        meta = json.loads(a.metadata) if a.metadata else {}
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    reason = meta.get("alarm_reason") or a.description or ""
    subject = meta.get("subject") if isinstance(meta.get("subject"), dict) else {}
    fact = meta.get("fact") if isinstance(meta.get("fact"), dict) else {}
    objects = meta.get("objects") if isinstance(meta.get("objects"), list) else []
    label = str(meta.get("label") or subject.get("label")
                or fact.get("label")
                or (objects[0].get("label") if objects and isinstance(objects[0], dict) else "") or "")
    workflow_event = getattr(a, "workflow_event", None)
    zone_name = meta.get("zone_name") or ""
    if workflow_event is not None:
        data = workflow_event.data if isinstance(workflow_event.data, dict) else {}
        if not label:
            event_objects = data.get("objects") if isinstance(data.get("objects"), list) else []
            event_subject = data.get("subject") if isinstance(data.get("subject"), dict) else {}
            label = str(event_subject.get("label")
                        or (event_objects[0].get("label") if event_objects
                            and isinstance(event_objects[0], dict) else "") or "")
        if not zone_name and workflow_event.binding_id:
            zone_name = workflow_event.binding.name if workflow_event.binding else ""
    notifications = [
        {
            "id": item.pk,
            "channel_id": item.channel_id,
            "channel_name": item.channel_name or (item.channel.name if item.channel else ""),
            "channel_type": item.channel_type or (item.channel.channel_type if item.channel else ""),
            "status": item.status,
            "attempts": item.attempts,
            "last_error": item.last_error,
            "next_attempt_at": item.next_attempt_at,
            "delivered_at": item.delivered_at,
        }
        for item in a.notification_deliveries.all()
    ]
    notification_statuses = {item["status"] for item in notifications}
    if "failed" in notification_statuses:
        notification_state = "failed"
    elif notification_statuses & {"pending", "sending", "retrying"}:
        notification_state = "pending"
    elif "delivered" in notification_statuses:
        notification_state = "delivered"
    elif "suppressed" in notification_statuses:
        notification_state = "suppressed"
    elif "disabled" in notification_statuses:
        notification_state = "disabled"
    else:
        notification_state = ""
    clip_ready = _clip_ready(a)
    evidence_path = _alarm_image_path(meta)
    evidence_status = a.evidence_status
    if evidence_status == "ready" and not evidence_path:
        evidence_status = "missing_file"
    # Only offer the annotated/original toggle when there is actually something
    # to draw: a workflow asset plus detection boxes or deployment geometry.
    annotatable = False
    if workflow_event is not None and workflow_event.asset_id:
        event_data = workflow_event.data if isinstance(workflow_event.data, dict) else {}
        event_geometry = (workflow_event.binding.geometry
                          if workflow_event.binding
                          and isinstance(workflow_event.binding.geometry, dict) else {})
        annotatable = bool(event_data.get("objects")) or bool(event_geometry)
    return {
        "id": a.id,
        "stream_id": a.stream_id,
        "stream_name": (a.stream.nickname if a.stream else ""),
        "event_type": a.event_type,
        "timestamp": str(a.timestamp),
        "metadata": a.metadata,
        "biz_algorithm_id": meta.get("biz_algorithm_id"),
        "biz_algorithm_name": meta.get("biz_algorithm_name") or "",
        "alarm_reason": reason,
        "label": label,
        "zone_name": zone_name,
        "snapshot_path": meta.get("snapshot_path") or "",
        # 报警管理默认展示带检测框/布控区域的识别图；原图通过“原图”切换查看。
        "evidence_url": (("/alarm/openEvidence?id=%d&annotate=1" % a.id)
                         if annotatable and evidence_status == "ready"
                         else ("/alarm/openEvidence?id=%d" % a.id)
                         if evidence_status == "ready" else ""),
        "evidence_original_url": (("/alarm/openEvidence?id=%d" % a.id)
                                  if annotatable and evidence_status == "ready" else ""),
        "evidence_status": evidence_status,
        # The alarm may outlive its workflow event (events are purged on a
        # shorter retention).  Only expose the link while the event still exists.
        "event_id": a.event_id if workflow_event is not None else "",
        "review_status": a.review_status,
        "notification_mode": a.notification_mode,
        "delivery_status": a.delivery.status if hasattr(a, "delivery") else "",
        "delivery_attempts": a.delivery.attempts if hasattr(a, "delivery") else 0,
        "delivery_error": a.delivery.last_error if hasattr(a, "delivery") else "",
        "notifications": notifications,
        "notification_state": notification_state,
        "verification_status": a.verification_status,
        "recording_id": getattr(a, "recording_id", None),
        "recording_offset": (a.timestamp - a.recording_start).total_seconds() if getattr(a, "recording_start", None) else None,
        "clip_ready": clip_ready,
        "clip_url": ("/alarm/openClip?id=%d" % a.id) if clip_ready else "",
        "description": reason or a.description or "",
    }


def _clip_ready(alarm):
    try:
        from app.recording.clip import clip_ready
        return bool(clip_ready(alarm))
    except Exception:
        return False


def _attach_page_recordings(alarms):
    """Resolve overlapping recordings once per requested page, not once per row in SQL."""
    alarms = list(alarms)
    windows = {(a.stream_id, a.timestamp) for a in alarms if a.stream_id}
    if not windows:
        return alarms
    overlap = Q()
    for stream_id, timestamp in windows:
        overlap |= Q(stream_id=stream_id, start_time__lte=timestamp, end_time__gt=timestamp)
    candidates = RecordingModel.objects.filter(overlap).order_by("-start_time", "-pk")
    by_stream = {}
    for segment in candidates:
        by_stream.setdefault(segment.stream_id, []).append(segment)
    for alarm in alarms:
        alarm.recording_id = None
        alarm.recording_start = None
        for segment in by_stream.get(alarm.stream_id, ()):
            if segment.start_time <= alarm.timestamp < segment.end_time:
                alarm.recording_id = segment.pk
                alarm.recording_start = segment.start_time
                break
    return alarms


def alarm_openIndex(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    page_data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            page, page_size = _parse_page_params(request, default_ps=20)
            qs = AlarmModel.objects.select_related("stream", "delivery", "workflow_event__binding").prefetch_related(
                "notification_deliveries__channel").order_by('-id')
            verification = request.GET.get("verification_status")
            qs = qs.filter(verification_status=verification) if verification else qs.exclude(verification_status="rejected")
            stream_id = request.GET.get('stream_id')
            if stream_id and str(stream_id).isdigit():
                qs = qs.filter(stream_id=int(stream_id))
            event_type = request.GET.get('event_type')
            if event_type:
                qs = qs.filter(event_type=event_type)
            since, until = _alarm_time_window(request)
            if since is not None:
                qs = qs.filter(timestamp__gte=since)
            if until is not None:
                qs = qs.filter(timestamp__lte=until)
            keyword = str(request.GET.get("q", "")).strip()
            if keyword:
                qs = qs.filter(
                    Q(description__icontains=keyword)
                    | Q(search_text__icontains=keyword)
                    | Q(stream__nickname__icontains=keyword)
                )
            focus_raw = str(request.GET.get("focus", "")).strip()
            focus_id = int(focus_raw) if focus_raw.isdigit() else None
            focus_found = bool(focus_id and qs.filter(pk=focus_id).exists())
            focus_page = None
            if focus_found and not request.GET.get("p"):
                # The list is ordered by -id.  Counting rows newer than the
                # target gives the page that contains a historical alarm, so
                # the event -> alarm link works beyond the first page.
                focus_page = qs.filter(pk__gt=focus_id).count() // page_size + 1
                page = focus_page
            count = qs.count()
            skip = (page - 1) * page_size
            data = [_alarm_to_dict(a) for a in _attach_page_recordings(qs[skip:skip + page_size])]
            page_data = _build_page_data(request, page, page_size, count)
            page_data["focus"] = {"id": focus_id, "found": focus_found, "page": focus_page}
            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data, "pageData": page_data})


def _alarm_time_window(request):
    """Accept hours/days presets plus explicit from/to timestamps."""
    from datetime import timedelta
    from django.conf import settings
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    now = timezone.now()
    since = until = None
    hours = request.GET.get("hours")
    if hours:
        try:
            since = now - timedelta(hours=max(0.1, float(hours)))
        except (TypeError, ValueError):
            since = None
    raw_from = str(request.GET.get("from", "")).strip()
    raw_to = str(request.GET.get("to", "")).strip()
    if raw_from:
        parsed = parse_datetime(raw_from)
        if parsed is not None:
            since = parsed
    if raw_to:
        parsed = parse_datetime(raw_to)
        if parsed is not None:
            until = parsed
    if not getattr(settings, "USE_TZ", False):
        # SQLite rejects aware values when USE_TZ is off; convert browser
        # local time into the project's naive stored convention.
        def _naive(value):
            if value is not None and timezone.is_aware(value):
                return timezone.make_naive(value, timezone.get_current_timezone())
            return value
        since, until = _naive(since), _naive(until)
        if since is not None and since.tzinfo is not None:
            since = since.replace(tzinfo=None)
        if until is not None and until.tzinfo is not None:
            until = until.replace(tzinfo=None)
    return since, until


def alarm_openExport(request):
    """Stream the current filter as CSV so operators can audit without a DB client."""
    import csv

    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    from django.http import StreamingHttpResponse

    qs = AlarmModel.objects.select_related("stream").order_by("-timestamp")
    verification = request.GET.get("verification_status")
    qs = qs.filter(verification_status=verification) if verification else qs.exclude(verification_status="rejected")
    stream_id = request.GET.get("stream_id")
    if stream_id and str(stream_id).isdigit():
        qs = qs.filter(stream_id=int(stream_id))
    event_type = request.GET.get("event_type")
    if event_type:
        qs = qs.filter(event_type=event_type)
    since, until = _alarm_time_window(request)
    if since is not None:
        qs = qs.filter(timestamp__gte=since)
    if until is not None:
        qs = qs.filter(timestamp__lte=until)
    keyword = str(request.GET.get("q", "")).strip()
    if keyword:
        qs = qs.filter(
            Q(description__icontains=keyword)
            | Q(search_text__icontains=keyword)
            | Q(stream__nickname__icontains=keyword)
        )

    class Echo(object):
        def write(self, value):
            return value

    def rows():
        writer = csv.writer(Echo())
        yield "\ufeff"
        yield writer.writerow(["id", "time", "camera", "event", "reason", "review", "verification", "event_id"])
        for alarm in qs.iterator(chunk_size=500):
            try:
                meta = json.loads(alarm.metadata or "{}")
            except (ValueError, TypeError):
                meta = {}
            yield writer.writerow([
                alarm.pk, alarm.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                (alarm.stream.nickname if alarm.stream else ""),
                alarm.event_type, meta.get("alarm_reason") or alarm.description or "",
                alarm.review_status, alarm.verification_status, alarm.event_id or "",
            ])

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="alarms.csv"'
    return response


def alarm_openRetentionStatus(request):
    """报警保留策略的当前执行情况，供系统设置页展示。"""
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_safe_verify_error")})
    from app.services.alarm_retention import retention_status

    try:
        data = retention_status()
        return f_responseJson({"code": 1000, "msg": LANG_VIEWS_T(request, "msg_success"), "data": data})
    except Exception as exc:
        return f_responseJson({"code": 0, "msg": str(exc)})


def alarm_openEvidence(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    value = request.GET.get("id", "")
    if not value.isdecimal() or len(value) > 18:
        raise Http404
    alarm = AlarmModel.objects.filter(pk=int(value), evidence_status="ready").first()
    if alarm is None:
        raise Http404
    if request.GET.get("annotate") in {"1", "true", "on", "yes"}:
        # Burn detection boxes and deployment geometry into the photo.  Falls
        # back to the original below when nothing can be drawn.
        annotated = _annotated_alarm_evidence(alarm)
        if annotated:
            response = HttpResponse(annotated, content_type="image/jpeg")
            response["Cache-Control"] = "private, max-age=300"
            return response
    try:
        path = _alarm_image_path(json.loads(alarm.metadata))
    except (ValueError, TypeError, AttributeError):
        path = None
    if path is None or not path.is_file():
        raise Http404
    return FileResponse(path.open("rb"), content_type="image/jpeg")


def alarm_openPublicEvidence(request):
    if request.method != "GET":
        raise Http404
    value = request.GET.get("id", "")
    token = request.GET.get("token", "")
    if not value.isdecimal() or len(value) > 18 or len(token) != 64:
        raise Http404
    expected = hmac.new(
        str(settings.SECRET_KEY).encode("utf-8"),
        ("alarm-evidence:%s" % value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, token):
        raise Http404
    alarm = AlarmModel.objects.filter(pk=int(value), evidence_status="ready").first()
    if alarm is None:
        raise Http404
    annotated = _annotated_alarm_evidence(alarm)
    if annotated:
        response = HttpResponse(annotated, content_type="image/jpeg")
        response["Cache-Control"] = "private, max-age=300"
        return response
    try:
        path = _alarm_image_path(json.loads(alarm.metadata))
    except (ValueError, TypeError, AttributeError):
        path = None
    if path is None or not path.is_file():
        raise Http404
    response = FileResponse(path.open("rb"), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=300"
    return response


def alarm_openRecordings(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    value = request.GET.get("id", "")
    if not value.isdecimal() or len(value) > 18:
        raise Http404
    alarm = AlarmModel.objects.filter(pk=int(value)).first()
    if alarm is None:
        raise Http404
    from app.recording.evidence import recordings_for_event

    segments = [{"id": segment.pk, "start": segment.start_time.isoformat(),
                 "end": segment.end_time.isoformat(),
                 "offset": max(0, (alarm.timestamp - segment.start_time).total_seconds())
                 if segment.start_time <= alarm.timestamp < segment.end_time else None}
                for segment in recordings_for_event(alarm)[:50] if os.path.isfile(segment.file_path)]
    return f_responseJson({"code": 1000, "data": segments})


def _alarm_clip_token(alarm_id):
    return hmac.new(
        str(settings.SECRET_KEY).encode("utf-8"),
        ("alarm-clip:%s" % alarm_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def alarm_openClipPrepare(request):
    """生成（或复用）报警前后录像，返回可播放地址。"""
    if request.method != "POST" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后使用"})
    params = f_parsePostParams(request)
    value = str(params.get("id", ""))
    if not value.isdecimal() or len(value) > 18:
        return f_responseJson({"code": 0, "msg": "无效的报警 ID"})
    alarm = AlarmModel.objects.filter(pk=int(value)).select_related("stream").first()
    if alarm is None:
        return f_responseJson({"code": 0, "msg": "报警不存在"})
    from django.utils import timezone
    from app.recording.clip import build_event_clip, clip_ready, event_window
    _begin, finish = event_window(alarm)
    if timezone.now() < finish:
        wait = int((finish - timezone.now()).total_seconds()) + 1
        return f_responseJson({"code": 0, "msg": "后置录像还在录制，请约 %d 秒后再试" % max(1, wait)})
    ok, message, _path = build_event_clip(alarm)
    if not ok or not clip_ready(alarm):
        return f_responseJson({"code": 0, "msg": message or "前后录像不可用"})
    return f_responseJson({
        "code": 1000, "msg": message,
        "data": {
            "url": "/alarm/openClip?id=%d" % alarm.pk,
            "download": "/alarm/openClip?id=%d&download=1" % alarm.pk,
        },
    })


def alarm_openClip(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return HttpResponse(status=403)
    value = request.GET.get("id", "")
    if not value.isdecimal() or len(value) > 18:
        raise Http404
    alarm = AlarmModel.objects.filter(pk=int(value)).first()
    if alarm is None:
        raise Http404
    from app.recording.clip import browser_playable_path, clip_path, clip_ready
    if not clip_ready(alarm):
        raise Http404
    if request.GET.get("download"):
        path = clip_path(alarm)
        response = FileResponse(open(path, "rb"), content_type="video/mp4",
                                as_attachment=True,
                                filename="alarm_%s.mp4" % alarm.pk)
        return response
    from app.views.NvrView import _recording_response
    return _recording_response(browser_playable_path(alarm), request.headers.get("Range"))


def alarm_openPublicClip(request):
    """钉钉/企微里可直接点开的前后录像（签名鉴权，无登录态）。"""
    if request.method != "GET":
        raise Http404
    value = request.GET.get("id", "")
    token = request.GET.get("token", "")
    if not value.isdecimal() or len(value) > 18 or len(token) != 64:
        raise Http404
    if not hmac.compare_digest(_alarm_clip_token(value), token):
        raise Http404
    alarm = AlarmModel.objects.filter(pk=int(value)).first()
    if alarm is None:
        raise Http404
    from django.utils import timezone
    from app.recording.clip import (build_event_clip, browser_playable_path,
                                    clip_ready, event_window)
    if not clip_ready(alarm):
        _begin, finish = event_window(alarm)
        if timezone.now() < finish:
            return _clip_notice("前后录像还在录制中，本页会自动刷新…", refresh=10)
        ok, message, _path = build_event_clip(alarm)
        if not ok or not clip_ready(alarm):
            return _clip_notice(message or "前后录像不可用")
    from app.views.NvrView import _recording_response
    return _recording_response(browser_playable_path(alarm), request.headers.get("Range"))


def _clip_notice(text, refresh=0):
    import html as html_module
    meta = '<meta http-equiv="refresh" content="%d">' % refresh if refresh else ""
    html = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">%s"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>报警前后录像</title><style>"
        "body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#0b1220;color:#e5e7eb;font:14px/1.7 system-ui,-apple-system,sans-serif;}"
        "div{text-align:center;padding:24px;}</style></head><body><div>%s</div></body></html>"
    ) % (meta, html_module.escape(str(text)))
    return HttpResponse(html, content_type="text/html; charset=utf-8")


def alarm_openReview(request):
    actor = f_sessionReadUserId(request)
    if request.method != "POST" or not actor:
        return f_responseJson({"code": 0, "msg": "请登录后审核"})
    params = f_parsePostParams(request)
    if not isinstance(params, dict):
        return f_responseJson({"code": 0, "msg": "无效的审核参数"})
    status = params.get("status")
    value = str(params.get("id", ""))
    if status not in ("confirmed", "dismissed") or not value.isdecimal() or len(value) > 18:
        return f_responseJson({"code": 0, "msg": "无效的审核参数"})
    from app.services.alarm_delivery import enqueue_delivery
    from app.services.notification_service import enqueue_alarm_notifications
    from app.workflows.models import WorkflowEvent

    with transaction.atomic():
        changed = AlarmModel.objects.filter(pk=int(value), review_status="pending").update(
            review_status=status, reviewed_by=str(actor), reviewed_at=timezone.now(),
        )
        if changed and status == "confirmed":
            alarm = AlarmModel.objects.get(pk=int(value))
            workflow_event = WorkflowEvent.objects.select_related("alarm").filter(alarm_id=alarm.pk).first()
            if workflow_event:
                WorkflowEvent.objects.filter(pk=workflow_event.pk, status="pending").update(
                    status="confirmed", reviewed_by_id=actor, reviewed_at=timezone.now())
                workflow_event.refresh_from_db(fields=("status", "review_policy", "notify_policy"))
                if workflow_event.review_policy == "required" and workflow_event.notify_policy and \
                        (workflow_event.notify_policy == "confirmed" or workflow_event.notify_policy == "reviewed"):
                    if workflow_event.notify_policy == "reviewed" or alarm.review_status == "confirmed":
                        workflow_event.review_policy = ""
                        workflow_event.save(update_fields=("review_policy",))
                        from app.workflows.adapter import Adapter

                        class ReviewNotice:
                            def __init__(self, event):
                                self.event = event

                        adapter = Adapter.__new__(Adapter)
                        adapter._enqueue(workflow_event)
            else:
                enqueue_alarm_notifications(alarm, force=True)
                if os.environ.get("CHAOXI_ALARM_WEBHOOK"):
                    enqueue_delivery(alarm)
        elif changed and status == "dismissed":
            WorkflowEvent.objects.filter(alarm_id=int(value), status="pending").update(
                status="rejected", reviewed_by_id=actor, reviewed_at=timezone.now())
    return f_responseJson({"code": 1000 if changed else 0, "msg": "已审核" if changed else "报警不存在或已审核"})


def alarm_openRetryDelivery(request):
    if request.method != "POST" or not f_sessionReadUserId(request):
        return f_responseJson({"code": 0, "msg": "请登录后重发"})
    params = f_parsePostParams(request)
    value = str(params.get("id", "")) if isinstance(params, dict) else ""
    delivery_id = str(params.get("delivery_id", "")) if isinstance(params, dict) else ""
    if not value.isdecimal() or len(value) > 18:
        return f_responseJson({"code": 0, "msg": "无效的告警 ID"})
    alarm_id = int(value)
    changed = 0
    if os.environ.get("CHAOXI_ALARM_WEBHOOK"):
        changed += AlarmDelivery.objects.filter(alarm_id=alarm_id, status="failed").update(
            status="pending", next_attempt_at=timezone.now(), attempts=0, last_error="", lease="",
        )
    from app.models import NotificationDelivery
    if delivery_id.isdecimal():
        deliveries = NotificationDelivery.objects.filter(pk=int(delivery_id))
        if alarm_id:
            deliveries = deliveries.filter(alarm_id=alarm_id)
    else:
        deliveries = NotificationDelivery.objects.filter(alarm_id=alarm_id, channel__isnull=False)
    changed += deliveries.filter(status__in=("failed", "suppressed", "disabled")).update(
        status="pending", next_attempt_at=timezone.now(), attempts=0, last_error="", lease="",
        last_response_code=0,
    )
    return f_responseJson({
        "code": 1000 if changed else 0,
        "msg": ("已重新排队（%d 个渠道）" % changed) if changed else "该告警没有失败的通知",
    })


def alarm_openDel(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                aid = int(params.get("id", 0))
                if aid <= 0:
                    raise ValueError(LANG_VIEWS_T(request, "msg_invalid_parameter"))
                obj = AlarmModel.objects.filter(id=aid).first()
                if not obj:
                    raise ValueError(LANG_VIEWS_T(request, "msg_not_found"))
                try:
                    _delete_alarm_snapshot(obj)
                except Exception:
                    pass
                obj.delete()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def alarm_openBatchDel(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    deleted = 0
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                ids_raw = params.get("ids", "[]")
                ids = json.loads(ids_raw) if isinstance(ids_raw, str) else ids_raw
                if not isinstance(ids, list) or not ids:
                    raise ValueError(LANG_VIEWS_T(request, "msg_invalid_parameter"))
                qs = AlarmModel.objects.filter(id__in=ids)
                for obj in qs:
                    try:
                        _delete_alarm_snapshot(obj)
                    except Exception:
                        pass
                _, counts = qs.delete()
                deleted = counts.get(AlarmModel._meta.label, 0)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": {"deleted": deleted}})


def alarm_openClearAlarms(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    deleted = 0
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                qs = AlarmModel.objects.all()
                for obj in qs:
                    try:
                        _delete_alarm_snapshot(obj)
                    except Exception:
                        pass
                _, counts = qs.delete()
                deleted = counts.get(AlarmModel._meta.label, 0)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": {"deleted": deleted}})


# ===================== 分析控制 =====================

def analysis_openStatus(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                lite = str(request.GET.get("lite", "")).lower() in ("1", "true", "yes")
                from app.views.ControlView import build_analysis_status_data
                data = build_analysis_status_data(lite=lite)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def analysis_openMetrics(request):
    from django.http import HttpResponse

    ret, msg = f_checkRequestSafe(request)
    if not ret:
        return HttpResponse(msg, status=403, content_type="text/plain; charset=utf-8")
    try:
        from app.services.metrics_service import collect_metrics
        return HttpResponse(collect_metrics(), content_type="text/plain; version=0.0.4; charset=utf-8")
    except Exception as exc:
        import logging
        logging.getLogger("app").exception("metrics collection failed: %s", exc)
        return HttpResponse("# metrics unavailable\n", status=503,
                            content_type="text/plain; version=0.0.4; charset=utf-8")


def analysis_openStart(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                sid = int(params.get("stream_id", 0))
                if sid <= 0:
                    raise ValueError(LANG_VIEWS_T(request, "msg_invalid_parameter"))
                enabled = ZoneModel.objects.filter(stream_id=sid, state=1).exists()
                if not enabled:
                    raise ValueError(LANG_VIEWS_T(request, "zone_analysis_need_enabled"))
                stream = StreamModel.objects.get(id=sid)
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().start(stream)
                ret = ok
                msg = info
                if ok:
                    StreamModel.objects.filter(pk=sid).update(analysis_enabled=1)
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
                    msg = LANG_VIEWS_T(request, "zone_analysis_started")
                else:
                    # A failed explicit start must not leave a desired flag that
                    # makes the watchdog retry forever.
                    StreamModel.objects.filter(pk=sid).update(analysis_enabled=0)
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openStop(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                sid = int(params.get("stream_id", 0))
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().stop(sid)
                ret = ok
                msg = info if not ok else LANG_VIEWS_T(request, "zone_analysis_stopped")
                if ok:
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openReloadZones(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                sid = int(params.get("stream_id", 0))
                from app.analysis.manager import AnalysisManager
                ok = AnalysisManager().reload_zones(sid)
                ret = ok
                msg = LANG_VIEWS_T(request, "msg_success") if ok else "pipeline not running"
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openUpdateInferenceConfig(request):
    """热更新推理引擎配置（不持久化到 config.json）。
    POST 参数：
      - shared: 0/1 切换共享推理开关
      - workers: int 调整共享推理 worker 数
      - batch_size: int 调整动态批大小（1-32），不重启 worker
    至少传一个；切换 shared 会重启所有运行中的 pipeline。
    """
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                shared = params.get("shared", None)
                workers = params.get("workers", None)
                batch_size = params.get("batch_size", None)
                if shared is None and workers is None and batch_size is None:
                    raise ValueError("至少需要传 shared、workers 或 batch_size 参数")
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().set_inference_config(
                    shared=shared, workers=workers, batch_size=batch_size)
                ret = ok
                msg = info
                if ok:
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openToggleAlgoInstance(request):
    """切换业务算法的实例化开关（内存，重启丢失，立即生效）。
    POST 参数：
      - algorithm_id: int 业务算法绑定的小模型 ID
      - enabled: 0/1
    """
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                algo_id = int(params.get("algorithm_id", 0))
                enabled = int(params.get("enabled", 1)) == 1
                if algo_id <= 0:
                    raise ValueError(LANG_VIEWS_T(request, "msg_invalid_parameter"))
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().set_algo_instance_enabled(algo_id, enabled)
                ret = ok
                msg = info
                if ok:
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openRestartAlgoInstance(request):
    """重启使用指定算法的所有 pipeline（重新加载引擎）。
    POST 参数：
      - algorithm_id: int 小模型 ID
    """
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            try:
                algo_id = int(params.get("algorithm_id", 0))
                if algo_id <= 0:
                    raise ValueError(LANG_VIEWS_T(request, "msg_invalid_parameter"))
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().restart_algo_instance(algo_id)
                ret = ok
                msg = info
                if ok:
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})


def analysis_openRestartInferencePool(request):
    """重启整个推理池（清除所有引擎缓存）。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.analysis.manager import AnalysisManager
                ok, info = AnalysisManager().restart_inference_pool()
                ret = ok
                msg = info
                if ok:
                    from app.views.ControlView import invalidate_analysis_status_cache
                    invalidate_analysis_status_cache()
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})
