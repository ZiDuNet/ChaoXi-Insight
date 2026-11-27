from django.http import JsonResponse
from django.views.csrf import csrf_failure as default_csrf_failure


def csrf_failure(request, reason=""):
    message = "请求校验失败，请刷新页面后重试"
    if request.path_info in ("/workflow/api", "/workflow/trial"):
        payload = {"ok": False, "error": message}
    elif "/open" in request.path:
        payload = {"code": 0, "msg": message}
    else:
        return default_csrf_failure(request, reason=reason)
    response = JsonResponse(payload, status=403)
    response["Cache-Control"] = "no-store"
    return response
