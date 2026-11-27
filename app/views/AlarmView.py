import json
from datetime import datetime, timedelta

from django.shortcuts import render
from django.db.models import Count
from django.db.models.functions import ExtractHour, TruncDate
from django.db import connection

from app.views.ViewsBase import *
from app.models import AlarmModel, StreamModel


def index(request):
    """报警管理页面：集中展示与处理进入区域/滞留/运动等报警事件及快照"""
    return render(request, 'app/alarm/index.html', {})


def dashboard(request):
    """报警统计看板页面"""
    return render(request, 'app/alarm/dashboard.html', {})


# 报警事件类型中文名（与 services/alarm_service.ALARM_EVENT_TYPES 对齐）
_ALARM_TYPE_NAMES = {
    'entered_zone': '区域入侵',
    'loiter': '滞留',
    'dwell': '滞留报警',
    'absence': '离岗检测',
    'line_cross': '越线检测',
    'line_count': '越线计数',
    'direction': '方向入侵',
    'density': '密度报警',
    'motion': '区域运动',
    'fire_smoke': '烟火检测',
    'alarm': '报警',
}


def _stream_display_name(s):
    return (getattr(s, 'nickname', '') or getattr(s, 'name', '') or ('#%s' % s.id))


def _with_valid_timestamps(qs):
    """忽略无法解析的报警时间，避免整页统计直接失败。

    SQLite 把 ``TruncDate`` 编译成 ``django_datetime_cast_date`` 这个
    user-defined function。损坏的库或字段错位的导入数据里可能出现
    ``''`` / ``'）2026-11-24 ...'`` 之类的值，函数抛异常后整条查询报
    ``user-defined function raised exception``，统计看板就整页空白。
    这类行的日期本来就无法解读，聚合时直接排除即可；写入侧仍按正常
    datetime 保存，不受影响。
    """
    if connection.vendor == "sqlite":
        return qs.extra(where=[
            "substr(timestamp, 1, 10) GLOB "
            "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"])
    return qs


def _build_alarm_stats(request):
    """聚合报警统计数据。

    返回的维度同时服务于「统计看板」和「控制面板」：趋势、类型、时段、
    星期×小时热力、TOP 摄像头、区域、业务算法、复核/校验状态。
    ``days`` 仅支持 7 / 30；所有聚合都遵循同一个时间窗口，避免口径不一致。
    """
    try:
        days = int(request.GET.get('days', 7))
    except Exception:
        days = 7
    days = 30 if days >= 30 else 7

    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=6)  # 近7天（含今天）
    range_start = today_start - timedelta(days=days - 1)
    yesterday_start = today_start - timedelta(days=1)

    alarms = _with_valid_timestamps(
        AlarmModel.objects.exclude(verification_status="rejected"))
    total = alarms.count()
    today = alarms.filter(timestamp__gte=today_start).count()
    week = alarms.filter(timestamp__gte=week_start).count()
    yesterday = alarms.filter(timestamp__gte=yesterday_start,
                              timestamp__lt=today_start).count()
    stream_count = (alarms.exclude(stream_id__isnull=True)
                    .values('stream_id').distinct().count())

    windowed = alarms.filter(timestamp__gte=range_start)
    windowed_total = windowed.count()
    active_streams = (windowed.exclude(stream_id__isnull=True)
                      .values('stream_id').distinct().count())

    # 近 days 天每日趋势：总数 + 大模型校验通过 / 判否（无报警的日期补 0）
    tq = (windowed
          .annotate(d=TruncDate('timestamp'))
          .values('d', 'verification_status').annotate(c=Count('id')))
    tmap = {}
    for row in tq:
        d = row['d']
        key = d.strftime('%Y-%m-%d') if hasattr(d, 'strftime') else str(d)[:10]
        bucket = tmap.setdefault(key, {"count": 0, "verified": 0, "rejected": 0})
        status = row['verification_status']
        bucket["count"] += row['c']
        if status in ("verified", "rejected"):
            bucket[status] += row['c']
    trend = []
    for i in range(days):
        d = range_start + timedelta(days=i)
        key = d.strftime('%Y-%m-%d')
        bucket = tmap.get(key) or {"count": 0, "verified": 0, "rejected": 0}
        trend.append({"date": d.strftime('%m-%d'), "full": key,
                      "count": bucket["count"], "verified": bucket["verified"],
                      "rejected": bucket["rejected"]})

    # 报警类型分布
    ty = alarms.values('event_type').annotate(c=Count('id')).order_by('-c')
    by_type = []
    for r in ty:
        et = r['event_type'] or 'unknown'
        by_type.append({"type": et, "name": _ALARM_TYPE_NAMES.get(et, et), "count": r['c']})

    # TOP 报警摄像头
    top = (alarms.exclude(stream_id__isnull=True)
           .filter(timestamp__gte=range_start)
           .values('stream_id').annotate(c=Count('id')).order_by('-c')[:10])
    sids = [r['stream_id'] for r in top]
    smap = {s.id: _stream_display_name(s) for s in StreamModel.objects.filter(id__in=sids)}
    top_streams = [{"stream_id": r['stream_id'],
                    "name": smap.get(r['stream_id'], '#%s' % r['stream_id']),
                    "count": r['c']} for r in top]

    # 时段分布（0-23 点）与星期×小时热力
    hour_rows = (windowed.annotate(h=ExtractHour('timestamp'))
                 .values('h').annotate(c=Count('id')))
    hour_map = {int(r['h']): r['c'] for r in hour_rows if r['h'] is not None}
    by_hour = [{"hour": h, "label": "%02d:00" % h, "count": hour_map.get(h, 0)}
               for h in range(24)]
    peak_hour = max(by_hour, key=lambda item: item["count"]) if by_hour else None

    heat_rows = (windowed.annotate(d=TruncDate('timestamp'))
                 .annotate(h=ExtractHour('timestamp'))
                 .values('d', 'h').annotate(c=Count('id')))
    heat = [[0 for _ in range(24)] for _ in range(7)]
    for row in heat_rows:
        d, hour = row['d'], row['h']
        if d is None or hour is None:
            continue
        date_value = d.date() if hasattr(d, 'date') else d
        heat[date_value.weekday()][int(hour)] += row['c']
    heatmap = [[h, w, heat[w][h]] for w in range(7) for h in range(24)]

    # 复核 / 校验状态
    def _status_counts(field, source):
        result = {}
        for row in source.values(field).annotate(c=Count('id')):
            result[row[field] or 'unknown'] = row['c']
        return result

    # ``alarms`` drops AI-rejected events (false positives filtered by the
    # large model).  Quality metrics must still see them, otherwise the
    # false-positive rate would always read 0.
    all_alarms = _with_valid_timestamps(AlarmModel.objects.all())
    verification = _status_counts('verification_status', all_alarms)
    # 复核只针对有效报警；“判否”的事件不应该拉低人工复核率。
    review = _status_counts('review_status', alarms)
    ai_checked = verification.get('verified', 0) + verification.get('rejected', 0)
    false_rate = (verification.get('rejected', 0) / ai_checked * 100) if ai_checked else 0.0
    reviewed = sum(review.get(key, 0) for key in ('confirmed', 'dismissed'))
    review_rate = (reviewed / total * 100) if total else 0.0

    verification_labels = {
        'verified': '校验通过', 'unverified': '待校验',
        'rejected': '校验判否', 'not_required': '无需校验', 'unknown': '未知',
    }
    review_labels = {
        'pending': '待复核', 'confirmed': '已确认',
        'dismissed': '已忽略', 'not_required': '无需复核', 'unknown': '未知',
    }
    by_verification = [{"status": k, "name": verification_labels.get(k, k), "count": v}
                       for k, v in sorted(verification.items(), key=lambda kv: -kv[1])]
    by_review = [{"status": k, "name": review_labels.get(k, k), "count": v}
                 for k, v in sorted(review.items(), key=lambda kv: -kv[1])]

    # 区域 / 业务算法分布：元数据是 JSON 文本，SQLite 与 PostgreSQL 的
    # JSON 函数语法不同，这里统一在 Python 侧解析。限制在时间窗口内并设上限，
    # 避免历史库很大时拖慢看板。
    zone_counts, biz_counts = {}, {}
    parsed = 0
    breakdown_capped = False
    for raw in windowed.values_list('metadata', flat=True)[:80000]:
        parsed += 1
        try:
            meta = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        zone = str(meta.get('zone_name') or '').strip() or '未命名区域'
        biz = str(meta.get('biz_algorithm_name') or '').strip() or '未绑定算法'
        zone_counts[zone] = zone_counts.get(zone, 0) + 1
        biz_counts[biz] = biz_counts.get(biz, 0) + 1
    if windowed_total > parsed:
        breakdown_capped = True

    def _top_items(counter, limit):
        return [{"name": name, "count": count}
                for name, count in sorted(counter.items(), key=lambda kv: -kv[1])[:limit]]

    top_zones = _top_items(zone_counts, 8)
    top_biz = _top_items(biz_counts, 8)

    return {
        "today": today,
        "yesterday": yesterday,
        "week": week,
        "total": total,
        "stream_count": stream_count,
        "days": days,
        "window_total": windowed_total,
        "active_streams": active_streams,
        "avg_per_stream": round(windowed_total / active_streams, 1) if active_streams else 0,
        "delta_today": (round((today - yesterday) / yesterday * 100, 1) if yesterday else None),
        "peak_hour": peak_hour,
        "false_rate": round(false_rate, 1),
        "review_rate": round(review_rate, 1),
        "trend": trend,
        "by_type": by_type,
        "top_streams": top_streams,
        "by_hour": by_hour,
        "heatmap": heatmap,
        "by_verification": by_verification,
        "by_review": by_review,
        "top_zones": top_zones,
        "top_biz": top_biz,
        "breakdown_capped": breakdown_capped,
    }


def api_openStats(request):
    """报警统计聚合接口"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                data = _build_alarm_stats(request)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})
