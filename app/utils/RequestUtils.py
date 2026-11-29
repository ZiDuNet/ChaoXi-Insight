"""Request helpers shared by view modules."""


def request_scheme(request):
    """Return the browser-facing scheme behind an optional reverse proxy.

    Do not infer HTTPS from the host name alone: a domain can be served over
    plain HTTP, and doing so suppresses the WebSocket playback URLs.
    """
    forwarded = (request.META.get("HTTP_X_FORWARDED_PROTO") or "")
    forwarded = forwarded.split(",", 1)[0].strip().lower()
    if forwarded in ("http", "https"):
        return forwarded

    forwarded_ssl = (request.META.get("HTTP_X_FORWARDED_SSL") or "").strip().lower()
    front_end_https = (request.META.get("HTTP_FRONT_END_HTTPS") or "").strip().lower()
    if forwarded_ssl in ("on", "1", "true") or front_end_https in ("on", "1", "true"):
        return "https"

    origin = request.META.get("HTTP_ORIGIN") or request.META.get("HTTP_REFERER") or ""
    if origin.startswith("https://"):
        return "https"
    if origin.startswith("http://"):
        return "http"
    return "https" if request.is_secure() else "http"
