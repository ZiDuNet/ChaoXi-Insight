"""cosmo-edge console compatibility API.

The vendored console speaks ``/gtw/cwai/<group>/<action>`` and expects the
envelope ``{"resCode": 1, "resMsg": [], "resData": ...}``.  Every group lives
in its own module and exposes ``PREFIXES`` plus ``handle(request, endpoint,
payload)``.
"""

import json
import logging
import time

from django.db import OperationalError
from django.http import JsonResponse
from django.http.response import HttpResponseBase
from urllib.parse import urlsplit
from app.utils.GlobalUtils import g_session_key_user

logger = logging.getLogger("workflows.compat")


class CompatError(Exception):
    """A business error that the console displays verbatim."""


def ok(data=None):
    return JsonResponse({"resCode": 1, "resMsg": [], "resData": data},
                        json_dumps_params={"ensure_ascii": False})


def fail(message, code="0"):
    return JsonResponse({"resCode": 0, "resMsg": [{"msgCode": str(code), "msgText": str(message)}],
                         "resData": None}, json_dumps_params={"ensure_ascii": False})


def payload_of(request):
    if (request.content_type or "").startswith("application/json"):
        try:
            body = json.loads(request.body or b"{}")
        except ValueError:
            raise CompatError("请求体不是合法 JSON")
        return body if isinstance(body, dict) else {}
    if request.method == "POST":
        return {key: request.POST.get(key) for key in request.POST}
    return {}


def _modules():
    from app.workflows.compat import alarm, camera, live, login, model, onvif, schedule, shell, system, task

    return (login, shell, onvif, schedule, camera, live, task, alarm, system, model)


def visible_stream_ids(request):
    """``None`` for administrators, otherwise the caller's own camera ids.

    Camera data must follow the same ownership rule as the legacy console:
    cameras without an owner stay administrative.
    """
    user = request.session.get(g_session_key_user) or {}
    if user.get("is_superuser"):
        return None
    from app.models import StreamModel

    return set(StreamModel.objects.filter(user_id=user.get("id")).values_list("id", flat=True))


def scope_streams(query, request, field="stream_id"):
    visible = visible_stream_ids(request)
    return query if visible is None else query.filter(**{f"{field}__in": visible})


def api(request, endpoint=""):
    user = request.session.get(g_session_key_user) or None
    if not user and not str(endpoint).startswith("login/"):
        return JsonResponse({"resCode": 0, "resMsg": [{"msgCode": "10005", "msgText": "登录已过期"}],
                             "resData": None}, status=401)
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin_write(request):
        return fail("请求来源校验失败，请刷新控制台后重试", code="403")
    try:
        body = payload_of(request)
        return _dispatch(request, endpoint, body)
    except CompatError as exc:
        return fail(exc)
    except Exception:
        logger.exception("compat endpoint failed: %s", endpoint)
        return fail("服务端处理失败，请稍后重试")
    return fail("该功能尚未接入：" + endpoint)


def _dispatch(request, endpoint, body):
    """Run the endpoint, retrying SQLite write contention.

    The console fires several mutations at once when a page loads.  SQLite can
    return ``database is locked`` immediately when a deferred read transaction
    needs to upgrade to a write lock, without honouring ``busy_timeout``.
    Every mutation is wrapped in ``transaction.atomic`` so a failed attempt is
    rolled back before the retry.
    """
    for attempt in range(4):
        try:
            for module in _modules():
                if any(endpoint.startswith(prefix) for prefix in getattr(module, "PREFIXES", ())):
                    result = module.handle(request, endpoint, body)
                    return result if isinstance(result, HttpResponseBase) else ok(result)
            break
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 3:
                raise
            time.sleep(0.12 * (attempt + 1))


def _same_origin_write(request):
    """Reject browser cross-site writes without a global CSRF middleware.

    CSRF only matters when a browser attaches the session cookie by itself, and
    browsers send ``Origin`` on form posts.  Non-browser clients (curl, native
    apps, tests) do not send it and cannot be tricked into a cross-site write.
    """
    source = request.headers.get("Origin") or request.headers.get("Referer") or ""
    return not source or urlsplit(source).netloc == request.get_host()
