"""通行统计接口：看板数据与 CSV 导出。"""
from datetime import datetime, timedelta

from django.http import HttpResponse

from app.views.ViewsBase import *
from app.services import counting_service


def _range(params):
    value = str(params.get("range") or "today").lower()
    now = datetime.now()
    if value == "yesterday":
        end = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(seconds=1)
        start = end.replace(hour=0, minute=0, second=0, microsecond=0)
    elif value == "7d":
        end = now
        start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    elif value == "30d":
        end = now
        start = (now - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
    elif value == "hour":
        end = now
        start = now.replace(minute=0, second=0, microsecond=0)
    else:
        end = now
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, end


def api_openTraffic(request):
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": "仅支持 GET"})
    ok, msg = f_checkRequestSafe(request)
    if not ok:
        return f_responseJson({"code": 0, "msg": msg})
    try:
        params = f_parseGetParams(request)
        start, end = _range(params)
        stream_id = params.get("stream_id") or None
        label = (params.get("label") or "").strip() or None
        data = counting_service.traffic_report(
            start=start, end=end,
            stream_id=int(stream_id) if stream_id else None,
            label=label,
        )
        data["range"] = str(params.get("range") or "today")
        return f_responseJson({"code": 1000, "msg": "ok", "data": data})
    except Exception as exc:
        return f_responseJson({"code": 0, "msg": str(exc)})


def api_openTrafficExport(request):
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": "仅支持 GET"})
    ok, msg = f_checkRequestSafe(request)
    if not ok:
        return f_responseJson({"code": 0, "msg": msg})
    try:
        params = f_parseGetParams(request)
        start, end = _range(params)
        stream_id = params.get("stream_id") or None
        label = (params.get("label") or "").strip() or None
        content = counting_service.export_csv(
            start=start, end=end,
            stream_id=int(stream_id) if stream_id else None,
            label=label,
        )
        response = HttpResponse("\ufeff" + content, content_type="text/csv; charset=utf-8")
        filename = "traffic_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M")
        response["Content-Disposition"] = 'attachment; filename="%s"' % filename
        return response
    except Exception as exc:
        return f_responseJson({"code": 0, "msg": str(exc)})
