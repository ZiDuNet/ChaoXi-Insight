"""Scheduled summaries built only from persisted workflow facts."""

from datetime import datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction

from app.workflows.models import WorkflowCount, WorkflowEvent, WorkflowReport, WorkflowReportSchedule


def _period_for_day(schedule, day):
    if schedule.period == "weekly":
        current_week = day - timedelta(days=day.weekday())
        start_date = current_week - timedelta(days=7)
        end_date = current_week
    else:
        start_date = day - timedelta(days=1)
        end_date = day
    return datetime.combine(start_date, time.min), datetime.combine(end_date, time.min)


def _period(schedule, now):
    return _period_for_day(schedule, now.date())


def _summary(schedule, start, end, use_model=True):
    events = WorkflowEvent.objects.filter(occurred_at__gte=start, occurred_at__lt=end)
    counts = WorkflowCount.objects.filter(occurred_at__gte=start, occurred_at__lt=end)
    if schedule.stream_id:
        events, counts = events.filter(stream_id=schedule.stream_id), counts.filter(stream_id=schedule.stream_id)
    rows = list(events.order_by("-occurred_at").values("kind", "title", "status", "severity", "occurred_at")[:200])
    for row in rows:
        if isinstance(row.get("occurred_at"), datetime):
            row["occurred_at"] = row["occurred_at"].isoformat()
    from django.db.models import Sum

    metrics = list(counts.values("metric", "direction", "label").annotate(total=Sum("total")).order_by("metric")[:100])
    data = {"event_total": events.count(), "events": rows, "counts": metrics}
    if schedule.model_id and use_model:
        from app.models import LLMModel
        from app.workflows.providers import chat

        model = LLMModel.objects.filter(pk=schedule.model_id, state=1, inference_tool="OpenAI").first()
        if model:
            try:
                content = chat(model,
                               "你是监控运营报告助手。仅根据 JSON 数据写简洁中文摘要，不推测缺失事实，区分已观察、待复核和已确认。",
                               [{"type": "text", "text": __import__("json").dumps(data, ensure_ascii=False, default=str)}],
                               max_tokens=1200)
                data["summary"] = (content or "")[:6000]
            except Exception as exc:
                data["summary_error"] = type(exc).__name__
    return data


def run_due_reports(now=None):
    now = now or datetime.now()
    generated = 0
    schedules = WorkflowReportSchedule.objects.filter(enabled=True).select_related("model", "stream")
    for schedule in schedules.iterator():
        if now.hour < schedule.hour:
            continue
        current_start, _ = _period(schedule, now)
        step = timedelta(days=7 if schedule.period == "weekly" else 1)
        if schedule.last_run:
            start, _ = _period(schedule, schedule.last_run)
            cursor = start + step
        else:
            cursor = current_start
        # Catch up missed periods in bounded batches.  The checkpoint advances
        # only to the last period actually handled, so an outage longer than
        # this batch continues on the next worker pass instead of skipping the
        # remainder forever.
        limit = 26 if schedule.period == "weekly" else 62
        periods = []
        while cursor <= current_start and len(periods) < limit:
            periods.append(cursor)
            cursor += step
        checkpoint = schedule.last_run
        for start in periods:
            end = start + step
            key = uuid5(NAMESPACE_URL,
                        f"chaoxi:workflow-report:{schedule.pk}:{schedule.period}:{start.isoformat()}").hex
            if WorkflowReport.objects.filter(pk=key).exists():
                checkpoint = end
                continue
            # Only the latest period needs an AI narrative; historical
            # catch-up stays factual so a backlog cannot trigger a burst of
            # model calls.
            data = _summary(schedule, start, end, use_model=start == current_start)
            with transaction.atomic():
                _, created = WorkflowReport.objects.get_or_create(key=key, defaults={
                    "schedule_id": schedule.pk, "stream_id": schedule.stream_id,
                    "period": schedule.period, "start": start, "end": end, "data": data})
                if created:
                    generated += 1
            checkpoint = end
        if checkpoint and checkpoint != schedule.last_run:
            WorkflowReportSchedule.objects.filter(pk=schedule.pk).update(last_run=checkpoint)
    return generated


def generate_now(schedule_id, now=None):
    """Render the most recent completed period immediately, without waiting for the hour."""
    now = now or datetime.now()
    schedule = WorkflowReportSchedule.objects.select_related("model", "stream").get(pk=schedule_id)
    start, end = _period(schedule, now)
    key = uuid5(NAMESPACE_URL, f"chaoxi:workflow-report:{schedule.pk}:{schedule.period}:{start.isoformat()}").hex
    data = _summary(schedule, start, end)
    with transaction.atomic():
        report, created = WorkflowReport.objects.get_or_create(key=key, defaults={
            "schedule_id": schedule.pk, "stream_id": schedule.stream_id,
            "period": schedule.period, "start": start, "end": end, "data": data})
        if not created:
            report.data = data
            report.save(update_fields=["data"])
        WorkflowReportSchedule.objects.filter(pk=schedule.pk).update(last_run=now)
    return report, created
