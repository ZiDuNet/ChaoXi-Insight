from django.http import JsonResponse
from django.views.csrf import csrf_failure as default_csrf_failure


def csrf_failure(request, reason=""):
    if "/open" in request.path:
        response = JsonResponse({"code": 0, "msg": "请求校验失败，请刷新页面后重试"}, status=403)
        response["Cache-Control"] = "no-store"
        return response
    return default_csrf_failure(request, reason=reason)
