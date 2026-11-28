"""Read-only operational metrics for the workflow runtime."""

from datetime import datetime, timedelta
import os
import sqlite3
from contextlib import closing

from django.http import JsonResponse

from app.workflows import metrics
from app.workflows.models import WorkflowJob
from app.workflows.resources import root
from app.utils.GlobalUtils import g_session_key_user


def _jobs():
    now = datetime.now()
    rows = (WorkflowJob.objects
            .filter(status__in=("queued", "retry", "waiting", "running"))
            .values_list("lane", "status"))
    counts = {}
    for lane, status in rows:
        bucket = counts.setdefault(lane, {"queued": 0, "retry": 0, "waiting": 0, "running": 0})
        bucket[status] = bucket.get(status, 0) + 1
    expired = WorkflowJob.objects.filter(status="running", available_at__lte=now).count()
    failed = WorkflowJob.objects.filter(status="failed",
                                        created_at__gte=now - timedelta(hours=1)).count()
    return {"by_lane": counts, "expired_leases": expired, "failed_last_hour": failed}


def _spool():
    path = root() / "inbound.sqlite3"
    if not path.is_file():
        return {"size_mb": 0, "rows": 0, "oldest_age_sec": None}
    try:
        with closing(sqlite3.connect(path, timeout=1)) as database:
            size = database.execute("SELECT count(*), coalesce(sum(size), 0) FROM inbound").fetchone()
            oldest = database.execute("SELECT min(available) FROM inbound").fetchone()[0]
    except sqlite3.Error:
        return {"size_mb": round(path.stat().st_size / (1024 * 1024), 2), "rows": None, "oldest_age_sec": None}
    return {
        "size_mb": round((size[1] or 0) / (1024 * 1024), 2),
        "rows": size[0] or 0,
        "oldest_age_sec": round(max(0.0, datetime.now().timestamp() - oldest), 1) if oldest else None,
    }


def payload():
    snapshot = metrics.snapshot()
    snapshot.update({
        "jobs": _jobs(),
        "spool": _spool(),
        "limits": {
            "vlm_concurrency": int(os.environ.get("WORKFLOW_VLM_CONCURRENCY", "4")),
            "vlm_wait_sec": float(os.environ.get("WORKFLOW_VLM_WAIT_SEC", "8")),
        },
    })
    return snapshot


def view(request):
    """Staff-only JSON snapshot for dashboards and on-call checks."""
    if request.method != "GET":
        return JsonResponse({"error": "仅支持 GET"}, status=405)
    user = request.session.get(g_session_key_user) or {}
    if not user:
        return JsonResponse({"error": "请先登录"}, status=401)
    if not (user.get("is_superuser") or user.get("is_staff")):
        return JsonResponse({"error": "需要管理员权限"}, status=403)
    return JsonResponse(payload(), json_dumps_params={"ensure_ascii": False})
