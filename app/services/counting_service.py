"""通行计数 — 过线事件落库、按小时聚合、统计查询。"""
import csv
import io
import json
import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta

logger = logging.getLogger("services.counting")

_BUFFER = []
_LOCK = threading.Lock()
_FLUSHER = None
_FLUSH_INTERVAL = 2.0

DIRECTION_LABELS = {"forward": "进", "reverse": "出"}


def enqueue_crossing(payload):
    """主进程收到过线事件后先入内存缓冲。"""
    if not payload:
        return
    try:
        item = {
            "stream_id": int(payload.get("stream_id") or 0),
            "zone_id": int(payload.get("zone_id") or 0),
            "biz_id": int(payload.get("biz_id") or 0),
            "direction": str(payload.get("direction") or "forward"),
            "label": str(payload.get("label") or "")[:32],
            "track_id": int(payload.get("track_id") or 0),
            "timestamp": float(payload.get("timestamp") or time.time()),
            "meta": json.dumps(payload.get("meta") or {}, ensure_ascii=False),
        }
    except (TypeError, ValueError):
        return
    with _LOCK:
        _BUFFER.append(item)


def _bucket_start(ts):
    return datetime.fromtimestamp(ts).replace(minute=0, second=0, microsecond=0)


def flush():
    """把缓冲写入数据库。供定时线程和测试调用。"""
    with _LOCK:
        items = _BUFFER[:]
        del _BUFFER[:]
    if not items:
        return 0
    from django.db import transaction
    from django.db.models import F
    from app.models import CountEventModel, CountBucketModel

    events = []
    buckets = defaultdict(int)
    for item in items:
        events.append(CountEventModel(
            stream_id=item["stream_id"] or None,
            zone_id=item["zone_id"],
            biz_id=item["biz_id"],
            direction=item["direction"],
            label=item["label"],
            track_id=item["track_id"],
            timestamp=datetime.fromtimestamp(item["timestamp"]),
            meta=item["meta"],
        ))
        key = (
            item["stream_id"], item["zone_id"], item["biz_id"],
            item["direction"], item["label"], _bucket_start(item["timestamp"]),
        )
        buckets[key] += 1

    written = 0
    try:
        with transaction.atomic():
            CountEventModel.objects.bulk_create(events, batch_size=500)
            for key, count in buckets.items():
                stream_id, zone_id, biz_id, direction, label, bucket_start = key
                updated = CountBucketModel.objects.filter(
                    stream_id=stream_id, zone_id=zone_id, biz_id=biz_id,
                    direction=direction, label=label, bucket_start=bucket_start,
                ).update(count=F("count") + count)
                if not updated:
                    try:
                        CountBucketModel.objects.create(
                            stream_id=stream_id, zone_id=zone_id, biz_id=biz_id,
                            direction=direction, label=label,
                            bucket_start=bucket_start, count=count,
                        )
                    except Exception:
                        CountBucketModel.objects.filter(
                            stream_id=stream_id, zone_id=zone_id, biz_id=biz_id,
                            direction=direction, label=label, bucket_start=bucket_start,
                        ).update(count=F("count") + count)
            written = len(events)
    except Exception:
        logger.exception("计数落库失败，丢弃 %d 条缓冲", len(items))
    return written


def _loop():
    while True:
        try:
            flush()
        except Exception:
            logger.exception("计数落库线程异常")
        time.sleep(_FLUSH_INTERVAL)


def start_flusher():
    global _FLUSHER
    if _FLUSHER is not None and _FLUSHER.is_alive():
        return _FLUSHER
    _FLUSHER = threading.Thread(target=_loop, name="count-flusher", daemon=True)
    _FLUSHER.start()
    logger.info("通行计数落库线程已启动")
    return _FLUSHER


def period_start(period, shift_start=8, now=None):
    now = now or datetime.now()
    period = (period or "day").lower()
    if period == "hour":
        return now.replace(minute=0, second=0, microsecond=0)
    if period == "shift":
        start = now.replace(hour=max(0, min(23, int(shift_start or 0))), minute=0, second=0, microsecond=0)
        return start if now >= start else start - timedelta(days=1)
    if period == "none":
        return datetime(1970, 1, 1)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _rule_map():
    from app.models import BizAlgorithmModel
    return {
        row["id"]: row for row in BizAlgorithmModel.objects.values(
            "id", "name", "post_process", "count_mode",
            "count_direction", "count_period", "count_shift_start",
        )
    }


def _direction_allowed(rule, direction):
    if not rule:
        return True
    wanted = (rule.get("count_direction") or "both").lower()
    return wanted == "both" or wanted == direction


def _rule_period_start(rule, now=None):
    """规则自己的统计周期起点；``none`` 表示永不清零。"""
    if not rule:
        return None
    period = (rule.get("count_period") or "day").lower()
    if period == "none":
        return None
    return period_start(period, rule.get("count_shift_start") or 0, now=now)


def _has_cumulative_rule(rules):
    return any((rule.get("count_period") or "day").lower() == "none"
               for rule in (rules or {}).values())


def _earliest_bucket_start():
    from app.models import CountBucketModel
    return CountBucketModel.objects.order_by("bucket_start").values_list(
        "bucket_start", flat=True).first()


def traffic_report(start=None, end=None, stream_id=None, zone_id=None, label=None):
    """返回通行统计：总量、小时曲线、摄像头/区域排行。"""
    from app.models import CountBucketModel, StreamModel, ZoneModel

    end = end or datetime.now()
    explicit_start = start is not None
    rules = _rule_map()
    if not explicit_start:
        # 不同规则可能配置了不同周期（小时/班次/天/不清零）。默认视图从
        # 最早的有效周期起点开始查，再逐行按各自规则的周期过滤。
        starts = [_rule_period_start(rule, now=end) for rule in rules.values()]
        starts = [item for item in starts if item is not None]
        start = min(starts) if starts else period_start("day", now=end)
        if _has_cumulative_rule(rules):
            earliest = _earliest_bucket_start()
            if earliest and earliest < start:
                start = earliest
    qs = CountBucketModel.objects.filter(bucket_start__gte=start.replace(minute=0, second=0, microsecond=0),
                                         bucket_start__lt=end + timedelta(hours=1))
    if stream_id:
        qs = qs.filter(stream_id=int(stream_id))
    if zone_id:
        qs = qs.filter(zone_id=int(zone_id))
    if label:
        qs = qs.filter(label=label)
    rows = list(qs.values("stream_id", "zone_id", "biz_id", "direction", "label", "bucket_start", "count"))

    names = {row["id"]: (row["nickname"] or row["name"] or "#%s" % row["id"])
             for row in StreamModel.objects.values("id", "nickname", "name")}
    zones = {row["id"]: row["name"] for row in ZoneModel.objects.values("id", "name")}

    total_in = total_out = 0
    by_hour = defaultdict(lambda: {"forward": 0, "reverse": 0})
    by_stream = defaultdict(lambda: {"forward": 0, "reverse": 0})
    by_zone = defaultdict(lambda: {"forward": 0, "reverse": 0})
    by_label = defaultdict(lambda: {"forward": 0, "reverse": 0})
    by_rule = defaultdict(lambda: {"forward": 0, "reverse": 0})

    for row in rows:
        rule = rules.get(row["biz_id"])
        if not explicit_start:
            rule_start = _rule_period_start(rule, now=end)
            if rule_start is not None and row["bucket_start"] < rule_start:
                continue
        direction = row["direction"]
        if not _direction_allowed(rule, direction):
            continue
        count = int(row["count"] or 0)
        if direction == "forward":
            total_in += count
        elif direction == "reverse":
            total_out += count
        hour_key = row["bucket_start"].strftime("%Y-%m-%d %H:00")
        by_hour[hour_key][direction] += count
        by_stream[row["stream_id"]][direction] += count
        by_zone[row["zone_id"]][direction] += count
        by_label[row["label"] or "unknown"][direction] += count
        by_rule[row["biz_id"]][direction] += count

    def _ranked(source, name_map=None):
        items = []
        for key, value in source.items():
            total = value["forward"] + value["reverse"]
            if total <= 0:
                continue
            items.append({
                "id": key,
                "name": (name_map or {}).get(key) or ("#%s" % key),
                "in": value["forward"],
                "out": value["reverse"],
                "total": total,
            })
        items.sort(key=lambda item: item["total"], reverse=True)
        return items

    rule_names = {key: (value.get("name") or "#%s" % key) for key, value in rules.items()}
    hours = []
    chart_start = max(start, end - timedelta(days=7)) if _has_cumulative_rule(rules) else start
    cursor = chart_start.replace(minute=0, second=0, microsecond=0)
    while cursor <= end:
        hours.append({
            "hour": cursor.strftime("%H:00"),
            "date": cursor.strftime("%Y-%m-%d"),
            "in": by_hour[cursor.strftime("%Y-%m-%d %H:00")]["forward"],
            "out": by_hour[cursor.strftime("%Y-%m-%d %H:00")]["reverse"],
        })
        cursor += timedelta(hours=1)

    return {
        "start": start.strftime("%Y-%m-%d %H:%M"),
        "end": end.strftime("%Y-%m-%d %H:%M"),
        "total_in": total_in,
        "total_out": total_out,
        "net": total_in - total_out,
        "hours": hours,
        "streams": _ranked(by_stream, names),
        "zones": _ranked(by_zone, zones),
        "labels": _ranked(by_label),
        "rules": _ranked(by_rule, rule_names),
    }


def today_totals(stream_ids=None):
    """视频管理列表用：返回 {stream_id: {in, out}}，按各规则当前周期聚合。"""
    from app.models import CountBucketModel
    now = datetime.now()
    rules = _rule_map()
    starts = [_rule_period_start(rule, now=now) for rule in rules.values()]
    starts = [item for item in starts if item is not None]
    start = min(starts) if starts else now.replace(hour=0, minute=0, second=0, microsecond=0)
    if _has_cumulative_rule(rules):
        earliest = _earliest_bucket_start()
        if earliest and earliest < start:
            start = earliest
    qs = CountBucketModel.objects.filter(bucket_start__gte=start)
    if stream_ids:
        qs = qs.filter(stream_id__in=list(stream_ids))
    result = defaultdict(lambda: {"in": 0, "out": 0})
    for row in qs.values("stream_id", "biz_id", "direction", "count", "bucket_start"):
        rule = rules.get(row["biz_id"])
        rule_start = _rule_period_start(rule, now=now)
        if rule_start is not None and row["bucket_start"] < rule_start:
            continue
        if not _direction_allowed(rule, row["direction"]):
            continue
        item = result[row["stream_id"]]
        if row["direction"] == "forward":
            item["in"] += int(row["count"] or 0)
        elif row["direction"] == "reverse":
            item["out"] += int(row["count"] or 0)
    return dict(result)


def zone_totals(zone_ids):
    """布控画布叠加用：返回 {zone_id: {in, out}}，口径与规则周期一致。"""
    from app.models import CountBucketModel
    ids = [int(z) for z in (zone_ids or []) if int(z or 0) > 0]
    if not ids:
        return {}
    now = datetime.now()
    rules = _rule_map()
    starts = [_rule_period_start(rule, now=now) for rule in rules.values()]
    starts = [item for item in starts if item is not None]
    start = min(starts) if starts else now.replace(hour=0, minute=0, second=0, microsecond=0)
    if _has_cumulative_rule(rules):
        earliest = _earliest_bucket_start()
        if earliest and earliest < start:
            start = earliest
    result = defaultdict(lambda: {"in": 0, "out": 0})
    for row in CountBucketModel.objects.filter(
            zone_id__in=ids, bucket_start__gte=start).values(
            "zone_id", "biz_id", "direction", "count", "bucket_start"):
        rule = rules.get(row["biz_id"])
        rule_start = _rule_period_start(rule, now=now)
        if rule_start is not None and row["bucket_start"] < rule_start:
            continue
        if not _direction_allowed(rule, row["direction"]):
            continue
        item = result[row["zone_id"]]
        if row["direction"] == "forward":
            item["in"] += int(row["count"] or 0)
        elif row["direction"] == "reverse":
            item["out"] += int(row["count"] or 0)
    return dict(result)


def export_csv(start=None, end=None, stream_id=None, label=None):
    """按小时导出 CSV。"""
    from app.models import CountBucketModel, StreamModel, ZoneModel
    report = traffic_report(start=start, end=end, stream_id=stream_id, label=label)
    stream_names = {row["id"]: (row["nickname"] or row["name"] or "#%s" % row["id"])
                    for row in StreamModel.objects.values("id", "nickname", "name")}
    zone_names = {row["id"]: row["name"] for row in ZoneModel.objects.values("id", "name")}
    rules = _rule_map()
    range_start = datetime.strptime(report["start"], "%Y-%m-%d %H:%M")
    range_end = datetime.strptime(report["end"], "%Y-%m-%d %H:%M")
    qs = CountBucketModel.objects.filter(
        bucket_start__gte=range_start, bucket_start__lte=range_end,
    ).order_by("bucket_start", "stream_id", "zone_id")
    if stream_id:
        qs = qs.filter(stream_id=int(stream_id))
    if label:
        qs = qs.filter(label=label)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["时间", "摄像头", "区域", "规则", "方向", "类别", "数量"])
    now = datetime.now()
    for row in qs.iterator():
        rule = rules.get(row.biz_id)
        rule_start = _rule_period_start(rule, now=now)
        if rule_start is not None and row.bucket_start < rule_start:
            continue
        if not _direction_allowed(rule, row.direction):
            continue
        writer.writerow([
            row.bucket_start.strftime("%Y-%m-%d %H:00"),
            stream_names.get(row.stream_id, "#%s" % row.stream_id),
            zone_names.get(row.zone_id, "#%s" % row.zone_id),
            (rule or {}).get("name") or "#%s" % row.biz_id,
            DIRECTION_LABELS.get(row.direction, row.direction),
            row.label,
            row.count,
        ])
    return buffer.getvalue()


def prune(days=90):
    """清理过期明细；聚合保留一年。"""
    from app.models import CountEventModel, CountBucketModel
    now = datetime.now()
    try:
        CountEventModel.objects.filter(timestamp__lt=now - timedelta(days=days)).delete()
        CountBucketModel.objects.filter(bucket_start__lt=now - timedelta(days=365)).delete()
    except Exception:
        logger.exception("清理通行统计失败")
