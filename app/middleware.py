from django.http import HttpResponseRedirect, JsonResponse
from django.middleware.gzip import GZipMiddleware


class MediaGZipMiddleware(GZipMiddleware):
    """不要对视频/图片流做 gzip。

    GZipMiddleware 会把 StreamingHttpResponse 也压缩，视频流压缩既浪费 CPU，
    又会让 Range 请求失效（浏览器无法拖动进度条）。
    """

    SKIP_PREFIXES = (
        "/nvr/openRecordFile",
        "/alarm/openClip",
        "/alarm/openPublicClip",
        "/alarm/openEvidence",
        "/alarm/openPublicEvidence",
        "/stream/openPreviewStream",
    )

    def process_response(self, request, response):
        if request.path.startswith(self.SKIP_PREFIXES):
            return response
        return super().process_response(request, response)

try:
    from django.utils.deprecation import MiddlewareMixin
except ImportError:
    MiddlewareMixin = object

# 无需登录即可访问的路径前缀（精确控制，禁止 blanket /open/ 放行）
AUTH_WHITELIST_PREFIXES = (
    '/login',
    '/logout',
    '/gtw/cwai/login/',
    '/gtw/adm/login/doLogin',
    '/inner/',
    '/nvr/openSnap',
    # 报警证据图供钉钉/企业微信客户端直接抓取，链接本身带 HMAC 签名和
    # 有效期，不能再要求会话或 Safe 头，否则群机器人永远只能拿到 401。
    '/alarm/openPublicEvidence',
    # 前后录像的同款签名链接，钉钉里点开即可播放（无登录态）。
    '/alarm/openPublicClip',
    '/user/openCaptcha',
    '/static/',
    '/favicon.ico',  # 浏览器标签页图标（每个页面都会自动请求）
    # 媒体代理：URL 带 HMAC 签名和有效期，由视图自行校验，避免播放器
    # 的 fetch/Worker 请求因会话 Cookie 缺失被重定向到登录页。
    '/media/zlmedia/',
)

# 需 Safe 请求头鉴权的 open API（供 ZLM/内部服务调用，不暴露给浏览器）
OPEN_API_SAFE_HEADER_PREFIXES = (
    '/inner/',
)


class SimpleMiddleware(MiddlewareMixin):
    def process_request(self, request):
        path = request.path_info

        for prefix in AUTH_WHITELIST_PREFIXES:
            if path.startswith(prefix):
                return None

        if request.session.get("user"):
            if path.startswith("/login"):
                return HttpResponseRedirect("/")
            return None

        # 未登录：open API 须带 Safe 头（config.json safe 字段）
        if '/open' in path:
            headers = request.headers
            safe = headers.get("Safe") or request.META.get("HTTP_SAFE")
            try:
                from app.utils.GlobalUtils import g_config
                if safe and safe == g_config.safe:
                    return None
            except Exception:
                pass
            response = JsonResponse({"code": 0, "msg": "登录已过期，请重新登录"}, status=401)
            response["Cache-Control"] = "no-store"
            return response

        return HttpResponseRedirect("/login")

    def process_response(self, request, response):
        return response
