"""Bound workflow history and assets so a 24/7 appliance keeps running."""

import logging
import os
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger("workflows.retention")


def _config(name, default):
    try:
        from app.utils.GlobalUtils import g_config

        return max(0, int(getattr(g_config, name, default) or 0))
    except Exception:
        return default


def purge_expired(now=None):
    """Delete finished jobs, old events and unreferenced images.

    ``0`` disables a category. Jobs keep their events; events keep their alarms.
    Assets are removed only when no job, event or sample points at them.
    """
    from app.workflows.models import (WorkflowAsset, WorkflowCount, WorkflowCountBucket, WorkflowCountSeen,
                                      WorkflowCoverage, WorkflowEvent, WorkflowJob, WorkflowJoinReceipt,
                                      WorkflowReport, WorkflowSample, WorkflowTrial)
    from app.workflows.resources import root

    now = now or timezone.now()
    job_hours = _config("workflowJobRetainHours", 24)
    event_days = _config("workflowEventRetainDays", 30)
    count_days = _config("workflowCountRetainDays", 90)
    coverage_days = _config("workflowCoverageRetainDays", 90)
    report_days = _config("workflowReportRetainDays", 365)
    asset_hours = _config("workflowAssetOrphanHours", 24)
    trial_days = _config("workflowTrialRetainDays", 7)
    dead_letter_days = _config("workflowDeadLetterRetainDays", 14)
    removed = {"jobs": 0, "events": 0, "counts": 0, "coverage": 0, "reports": 0,
               "trials": 0, "assets": 0, "receipts": 0, "dead_letters": 0}
    candidates = set()

    if job_hours:
        cutoff = now - timedelta(hours=job_hours)
        finished = WorkflowJob.objects.filter(status__in=("done", "failed"), created_at__lt=cutoff)
        candidates.update(finished.exclude(asset__isnull=True).values_list("asset_id", flat=True))
        removed["jobs"] = finished.count()
        finished.delete()
        removed["receipts"], _ = WorkflowJoinReceipt.objects.filter(created_at__lt=cutoff).delete()

    if event_days:
        cutoff = now - timedelta(days=event_days)
        events = WorkflowEvent.objects.filter(occurred_at__lt=cutoff)
        candidates.update(events.exclude(asset__isnull=True).values_list("asset_id", flat=True))
        removed["events"], _ = events.delete()
        WorkflowCountSeen.objects.filter(first_seen__lt=cutoff).delete()

    if count_days:
        cutoff = now - timedelta(days=count_days)
        removed["counts"], _ = WorkflowCount.objects.filter(occurred_at__lt=cutoff).delete()
        WorkflowCountBucket.objects.filter(start__lt=cutoff).delete()

    if coverage_days:
        cutoff = now - timedelta(days=coverage_days)
        removed["coverage"], _ = WorkflowCoverage.objects.filter(ended_at__lt=cutoff).delete()

    if report_days:
        cutoff = now - timedelta(days=report_days)
        removed["reports"], _ = WorkflowReport.objects.filter(created_at__lt=cutoff).delete()

    if trial_days:
        cutoff = now - timedelta(days=trial_days)
        removed["trials"], _ = WorkflowTrial.objects.filter(
            status__in=("done", "failed"), created_at__lt=cutoff).delete()

    if dead_letter_days:
        try:
            from app.workflows.spool import Spool

            spool = Spool(root() / "inbound.sqlite3")
            removed["dead_letters"] = spool.purge_dead_letters(
                (now - timedelta(days=dead_letter_days)).timestamp())
        except Exception:
            logger.warning("workflow dead-letter retention failed", exc_info=True)

    for asset_id in candidates:
        if (WorkflowJob.objects.filter(asset_id=asset_id).exists()
                or WorkflowEvent.objects.filter(asset_id=asset_id).exists()
                or WorkflowSample.objects.filter(asset_id=asset_id).exists()
                or _alarm_references(asset_id)):
            continue
        asset = WorkflowAsset.objects.filter(pk=asset_id).first()
        if not asset:
            continue
        try:
            path = (root() / asset.path).resolve()
            if path.is_relative_to(root()) and path.is_file():
                path.unlink()
            from app.workflows.annotation import evidence_cache_path

            cache = evidence_cache_path(asset.id)
            cache.unlink(missing_ok=True)
            cache.with_name(cache.name + ".sig").unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        asset.delete()
        removed["assets"] += 1

    if asset_hours:
        cutoff = now - timedelta(hours=asset_hours)
        for asset in WorkflowAsset.objects.filter(created_at__lt=cutoff).iterator(chunk_size=200):
            if (WorkflowJob.objects.filter(asset_id=asset.id).exists()
                    or WorkflowEvent.objects.filter(asset_id=asset.id).exists()
                    or WorkflowSample.objects.filter(asset_id=asset.id).exists()
                    or _alarm_references(asset.id)):
                continue
            try:
                path = (root() / asset.path).resolve()
                if path.is_relative_to(root()) and path.is_file():
                    path.unlink()
                from app.workflows.annotation import evidence_cache_path

                cache = evidence_cache_path(asset.id)
                cache.unlink(missing_ok=True)
                cache.with_name(cache.name + ".sig").unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
            asset.delete()
            removed["assets"] += 1

    if any(removed.values()):
        logger.info("workflow retention removed %s", removed)
    return removed


def _alarm_references(asset_id):
    from app.models import AlarmModel

    return AlarmModel.objects.filter(metadata__contains=str(asset_id)).exists()


def retention_status():
    from app.workflows.models import (WorkflowAsset, WorkflowCount, WorkflowCoverage, WorkflowEvent,
                                      WorkflowJob, WorkflowReport, WorkflowTrial)
    from app.workflows.resources import root

    directory = root()
    images = directory / "images"
    image_bytes = 0
    image_files = 0
    trials = directory / "trials"
    trial_bytes = 0
    for folder, counter in ((images, "image"), (trials, "trial")):
        if not folder.is_dir():
            continue
        for entry in folder.rglob("*"):
            try:
                if not entry.is_file():
                    continue
                size = entry.stat().st_size
            except OSError:
                continue
            if counter == "image":
                image_bytes += size
                image_files += 1
            else:
                trial_bytes += size
    usage = None
    try:
        stat = os.statvfs(directory)
        total = stat.f_blocks * stat.f_frsize
        free = stat.f_bavail * stat.f_frsize
        usage = {"total": total, "free": free, "used_percent": round((total - free) * 100 / total, 1) if total else None}
    except (AttributeError, OSError):
        pass
    return {
        "job_hours": _config("workflowJobRetainHours", 24),
        "event_days": _config("workflowEventRetainDays", 30),
        "count_days": _config("workflowCountRetainDays", 90),
        "coverage_days": _config("workflowCoverageRetainDays", 90),
        "report_days": _config("workflowReportRetainDays", 365),
        "trial_days": _config("workflowTrialRetainDays", 7),
        "asset_orphan_hours": _config("workflowAssetOrphanHours", 24),
        "jobs": WorkflowJob.objects.count(),
        "events": WorkflowEvent.objects.count(),
        "assets": WorkflowAsset.objects.count(),
        "counts": WorkflowCount.objects.count(),
        "coverage": WorkflowCoverage.objects.count(),
        "reports": WorkflowReport.objects.count(),
        "trials": WorkflowTrial.objects.count(),
        "image_files": image_files,
        "image_bytes": image_bytes,
        "trial_bytes": trial_bytes,
        "disk": usage,
        "directory": str(directory),
    }
