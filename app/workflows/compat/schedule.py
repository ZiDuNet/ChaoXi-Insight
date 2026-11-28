"""Persistent time templates for the console's video-access page."""

from __future__ import annotations

import json
import re
import threading
from copy import deepcopy
from uuid import uuid4

from app.utils.GlobalUtils import g_session_key_user
from app.workflows.compat import CompatError
from app.workflows.resources import atomic_file, root


PREFIXES = ("schedule/", "Schedule/")
_NAME = re.compile(r"^[^\x00-\x1f]{1,40}$")
_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_LOCK = threading.Lock()


def _path():
    return root() / "time_templates.json"


def _builtin():
    def day(week):
        return {"weekDay": week, "runTime": [{"timeBegin": "00:00", "timeEnd": "23:59"}]}

    return [
        {"scheduleId": "all-day", "scheduleName": "全天候", "remark": "每天全天",
         "scheduleConfig": [day(week) for week in (1, 2, 3, 4, 5, 6, 0)]},
        {"scheduleId": "weekday", "scheduleName": "工作日", "remark": "周一至周五",
         "scheduleConfig": [day(week) for week in (1, 2, 3, 4, 5)]},
        {"scheduleId": "weekend", "scheduleName": "周末工作", "remark": "周六、周日",
         "scheduleConfig": [day(week) for week in (6, 0)]},
    ]


def _load():
    path = _path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {"templates": _builtin()}
        _save(data)
    templates = data.get("templates") if isinstance(data, dict) else None
    return {"templates": templates if isinstance(templates, list) else []}


def _save(data):
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_file(_path(), lambda output: output.write(payload))


def _staff(request):
    user = request.session.get(g_session_key_user) or {}
    if not (user.get("is_superuser") or user.get("is_staff")):
        raise CompatError("此操作需要管理员权限")


def _text(value, label, limit=40, required=True):
    text = str(value if value is not None else "").strip()
    if required and not text:
        raise CompatError("%s不能为空" % label)
    if len(text) > limit:
        raise CompatError("%s不能超过 %d 个字符" % (label, limit))
    return text


def _config(value):
    if not isinstance(value, list):
        raise CompatError("时间段格式不正确")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise CompatError("时间段格式不正确")
        try:
            week = int(item.get("weekDay"))
        except (TypeError, ValueError):
            raise CompatError("星期必须是数字") from None
        if week not in range(7):
            raise CompatError("星期必须在 0 到 6 之间")
        runs = item.get("runTime")
        if not isinstance(runs, list) or not runs:
            continue
        times = []
        for run in runs:
            if not isinstance(run, dict):
                continue
            begin = str(run.get("timeBegin") or "")
            end = str(run.get("timeEnd") or "")
            if not _TIME.match(begin) or not _TIME.match(end):
                raise CompatError("时间格式必须是 HH:MM")
            times.append({"timeBegin": begin, "timeEnd": end})
        if times:
            result.append({"weekDay": week, "runTime": times})
    return result


def _check_name(templates, name, ignore=None):
    if not _NAME.match(name):
        raise CompatError("模板名称包含不支持的字符")
    if any(item.get("scheduleName") == name and item.get("scheduleId") != ignore
           for item in templates):
        raise CompatError("模板名称已存在")


def _page():
    with _LOCK:
        templates = deepcopy(_load()["templates"])
    return {"rows": templates, "list": templates, "total": len(templates)}


def _add(data):
    name = _text(data.get("scheduleName") or data.get("name"), "模板名称")
    config = _config(data.get("scheduleConfig") or [])
    with _LOCK:
        store = _load()
        _check_name(store["templates"], name)
        item = {
            "scheduleId": uuid4().hex,
            "scheduleName": name,
            "remark": _text(data.get("remark"), "备注", 120, required=False),
            "scheduleConfig": config,
        }
        store["templates"].append(item)
        _save(store)
    return {"id": item["scheduleId"], "scheduleId": item["scheduleId"]}


def _update(data):
    schedule_id = _text(data.get("scheduleId"), "模板编号")
    with _LOCK:
        store = _load()
        item = next((row for row in store["templates"]
                     if row.get("scheduleId") == schedule_id), None)
        if item is None:
            raise CompatError("模板不存在")
        name = _text(data.get("scheduleName") or item.get("scheduleName"), "模板名称")
        _check_name(store["templates"], name, ignore=schedule_id)
        item["scheduleName"] = name
        item["remark"] = _text(data.get("remark", item.get("remark")), "备注", 120, required=False)
        item["scheduleConfig"] = _config(data.get("scheduleConfig") or item.get("scheduleConfig") or [])
        _save(store)
    return {"id": schedule_id, "scheduleId": schedule_id}


def _delete(data):
    schedule_id = _text(data.get("scheduleId"), "模板编号")
    with _LOCK:
        store = _load()
        before = len(store["templates"])
        store["templates"] = [row for row in store["templates"]
                              if row.get("scheduleId") != schedule_id]
        if len(store["templates"]) == before:
            raise CompatError("模板不存在")
        _save(store)
    return {"deleted": 1}


def handle(request, endpoint, payload):
    action = str(endpoint or "").strip("/").split("/", 1)[-1].lower()
    data = dict(payload or {})
    if action in {"page", "list"}:
        return _page()
    if action == "add":
        _staff(request)
        return _add(data)
    if action == "update":
        _staff(request)
        return _update(data)
    if action == "delete":
        _staff(request)
        return _delete(data)
    raise CompatError("该时间模板操作尚未接入：" + endpoint)
