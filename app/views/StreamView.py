import json
import mimetypes
import time
from urllib.parse import urlsplit
import requests as _requests
from app.views.ViewsBase import *
from app.models import *
from django.shortcuts import render, redirect
from django.http import HttpResponse, StreamingHttpResponse
from django.db.models import Count, Q
from app.utils.Utils import buildPageLabels, group_by_field, GB28181CodeUtils
from app.utils.UploadUtils import UploadUtils
from app.utils.LogUtils import LogUtils
from app.utils.RequestUtils import request_scheme as _request_scheme
from app.analysis.ffmpeg_frames import DECODE_MODES


def _scope_streams(request, queryset):
    """Superusers see every camera; operators only the cameras assigned to them."""
    user = f_sessionReadUser(request) or {}
    if user.get("is_superuser"):
        return queryset
    return queryset.filter(user_id=user.get("id"))


def _analysis_source_options(params, stream):
    url = str(params.get("analysis_stream_url", stream.analysis_stream_url) or "").strip()
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname or len(url) > 500:
            raise ValueError("分析子码流必须为有效的 RTSP 地址")
    mode = params.get("analysis_decoder", stream.analysis_decoder)
    if mode not in DECODE_MODES:
        raise ValueError("分析解码器无效")
    max_side = int(params.get("analysis_max_side", stream.analysis_max_side) or 0)
    if max_side != 0 and not 320 <= max_side <= 4096:
        raise ValueError("分析帧最长边须为 0（原始）或 320–4096 像素")
    return url, mode, max_side


def api_openDecoderCapabilities(request):
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后查看解码能力"})
    try:
        from app.analysis.ffmpeg_capabilities import probe
        from app.utils.GlobalUtils import g_config
        refresh = str(request.GET.get("refresh", "")).lower() in ("1", "true", "yes")
        ffmpeg = str(request.GET.get("ffmpeg") or "").strip() or g_config.ffmpeg
        capabilities = probe(ffmpeg, g_config.analysisVaapiDevice, refresh=refresh)
        return f_responseJson({"code": 1000, "msg": capabilities.get("reason") or "检测完成",
                               "data": capabilities})
    except Exception as error:
        return f_responseJson({"code": 0, "msg": str(error)})


def _iter_upstream(response):
    try:
        for chunk in response.iter_content(chunk_size=65536):
            if chunk:
                yield chunk
    except GeneratorExit:
        raise
    except Exception:
        pass
    finally:
        response.close()


def media_proxy(request, path):
    """同源代理 ZLMediaKit HTTP 媒体，避免 HTTPS 页面加载 http/ws 被拦截。"""
    if request.method not in ("GET", "HEAD"):
        return HttpResponse(status=405)
    from app.utils.GlobalUtils import g_config
    from app.utils.ZLMediaKitApi import ZLMediaKitApi
    if not ZLMediaKitApi.verify_media_sign(
            path, request.GET.get("exp"), request.GET.get("sign"),
            getattr(g_config, "safe", "")):
        return HttpResponse("media signature invalid or expired",
                            status=403, content_type="text/plain; charset=utf-8")
    target = "http://%s:%s/%s" % (
        getattr(g_config, "internalHost", "127.0.0.1"),
        int(getattr(g_config, "mediaHttpPort", 10002)),
        path,
    )
    query_obj = request.GET.copy()
    query_obj.pop("exp", None)
    query_obj.pop("sign", None)
    query = query_obj.urlencode()
    if query:
        target += "?" + query
    headers = {}
    for name in ("Range", "If-Range", "If-None-Match", "If-Modified-Since"):
        value = request.headers.get(name)
        if value:
            headers[name] = value
    try:
        upstream = _requests.request(
            request.method, target, headers=headers, stream=True, timeout=(5, 60)
        )
    except Exception as e:
        return HttpResponse("media upstream error: %s" % e, status=502, content_type="text/plain; charset=utf-8")

    content_type = upstream.headers.get("Content-Type") or mimetypes.guess_type(path)[0] or "application/octet-stream"
    if request.method == "HEAD":
        response = HttpResponse(status=upstream.status_code, content_type=content_type)
    else:
        response = StreamingHttpResponse(
            _iter_upstream(upstream), status=upstream.status_code, content_type=content_type
        )
    for name in ("Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
        value = upstream.headers.get(name)
        if value:
            response[name] = value
    response["Cache-Control"] = "no-cache"
    response["Content-Encoding"] = "identity"
    response["X-Accel-Buffering"] = "no"
    return response

def online(request):
    context = {}
    # data = Camera.objects.all().order_by("-sort")
    return render(request, 'app/stream/online.html', context)


def wall(request):
    """监控墙：多路实时分屏（4/6/9/16）"""
    return render(request, 'app/stream/wall.html', {
        "view": "wall",
        "wall_debug": bool(getattr(g_config, "wallDebugOverlay", False)),
    })


def api_openWall(request):
    """监控墙数据：一次性返回摄像头与分组，并标注 ZLM 实际在线状态。"""
    if request.method != "GET" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后查看监控墙"})
    cameras = list(_scope_streams(request, StreamModel.objects).values(
        "id", "code", "app", "name", "nickname", "camera_group_id",
        "forward_state", "pull_stream_type",
    ).order_by("sort", "id"))
    online_keys = None
    try:
        medias = g_zlm.getMediaList(
            request_ip=f_parseRequestIp(request),
            request_scheme=_request_scheme(request),
            request_host=request.get_host(),
        )
        online_keys = {"{0}_{1}".format(m.get("app", ""), m.get("name", "")) for m in medias}
    except Exception as exc:
        g_logger.warning("StreamView.api_openWall() getMediaList failed: %s", exc)
    for camera in cameras:
        key = "{0}_{1}".format(camera["app"], camera["name"])
        camera["online"] = (key in online_keys) if online_keys is not None else camera["forward_state"] == 1
    groups = list(CameraGroup.objects.values("id", "name", "sort").order_by("sort", "id"))
    return f_responseJson({"code": 1000, "msg": "success",
                           "data": {"cameras": cameras, "groups": groups}})


def index(request):
    context = {}
    params = f_parseGetParams(request)
    stream_code = params.get("code","").strip()
    context["search_text"] = stream_code # v4.716新增
    return render(request, 'app/stream/index.html', context)

def api_openAddContext(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    request_ip = f_parseRequestIp(request)  # （v4.725新增） 获取实时请求ip
    stream_info = {}

    if "GET" == request.method:
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            g_logger.info("StreamView.openAddContext() request_ip:%s,params:%s" % (request_ip,str(params)))

            pull_stream_username = ""
            pull_stream_password = ""
            stream = g_database.select("select id,pull_stream_username,pull_stream_password from av_stream where pull_stream_type=1 order by id desc limit 1")
            if len(stream) > 0:
                pull_stream_username = stream[0]["pull_stream_username"]
                pull_stream_password = stream[0]["pull_stream_password"]


            code = GB28181CodeUtils().generate_by_time()
            app = g_zlm.default_stream_app
            name = code
            camera_device_id = "default"

            stream_info = {
                "code": code,
                "app": app,
                "name": name,
                "camera_device_id": camera_device_id,
                "is_audio": 0,
                "pull_stream_username": pull_stream_username,
                "pull_stream_password": pull_stream_password,
                "rtspUrl": g_zlm.get_rtspUrl(app=app,name=name,request_ip=request_ip),
                "hlsUrl": g_zlm.get_hlsUrl(app=app,name=name,request_ip=request_ip,request_scheme=_request_scheme(request),request_host=request.get_host()),
                "httpMp4Url": g_zlm.get_httpMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=_request_scheme(request),request_host=request.get_host()),
                "wsMp4Url": g_zlm.get_wsMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=_request_scheme(request),request_host=request.get_host()),
                "record_enable": 0,
            }
            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "stream": stream_info,
        "pull_stream_types": g_pull_stream_types,
        "audio_types": get_audio_types(f_parseRequestLang(request))
    }
    g_logger.info("StreamView.openAddContext() res:%s" % str(res))
    return f_responseJson(res)

def api_openAdd(request):
    __ret = False
    __msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if "POST" == request.method:
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                params = f_parsePostParams(request)
                lang = f_parseRequestLang(request)

                code = params.get("code", "").strip()
                # app = params.get("app", "live").strip()
                # name = params.get("name", "").strip()
                nickname = params.get("nickname", "").strip()
                pull_stream_type = int(params.get("pull_stream_type", 0))
                pull_stream_url = params.get("pull_stream_url", "").strip()
                pull_stream_ip = params.get("pull_stream_ip", "").strip()
                pull_stream_port = int(params.get("pull_stream_port"))

                camera_name = params.get("camera_name", "").strip()
                camera_manufacturer = params.get("camera_manufacturer", "").strip()
                camera_device_id = params.get("camera_device_id", "").strip()

                remark = params.get("remark", "").strip()

                onvif_username = params.get("onvif_username", "").strip()
                onvif_password = params.get("onvif_password", "").strip()
                is_audio = int(params.get("is_audio", 0))
                record_enable = int(params.get("record_enable", 0))
                pull_transport = (params.get("pull_transport") or "tcp").strip().lower()
                if pull_transport not in ("tcp", "udp"):
                    pull_transport = "tcp"
                fetch_mode = (params.get("fetch_mode") or "native").strip().lower()
                if fetch_mode not in ("ffmpeg", "native"):
                    fetch_mode = "native"
                onvif_port = int(params.get("onvif_port") or 80)
                onvif_auth_mode = (params.get("onvif_auth_mode") or "wssecurity").strip().lower()
                if onvif_auth_mode not in ("wssecurity", "digest"):
                    onvif_auth_mode = "wssecurity"
                line_name = (params.get("line_name") or "本机").strip()[:32] or "本机"
                gb_transport_mode = int(params.get("gb_transport_mode") or 0)
                if gb_transport_mode not in (0, 1, 2):
                    gb_transport_mode = 0
                gb_channel_scan_interval = int(params.get("gb_channel_scan_interval") or 3600)
                if gb_channel_scan_interval < 30:
                    gb_channel_scan_interval = 30
                gb_receive_ip = (params.get("gb_receive_ip") or "").strip()[:64]
                xiaomi_resolutions = (params.get("xiaomi_resolutions") or "").strip()[:64]
                raw_camera_group_id = params.get("camera_group_id")
                camera_group_id = None
                if raw_camera_group_id not in (None, ""):
                    camera_group_id = int(raw_camera_group_id)
                if camera_group_id and not CameraGroup.objects.filter(pk=camera_group_id).exists():
                    raise ValueError("摄像头分组不存在")

                if code == "":
                    raise Exception(LANG_VIEWS_T(request, "stream_code_invalid"))


                stream = StreamModel.objects.filter(code=code).filter()
                if stream:
                    raise Exception(LANG_VIEWS_T(request, "msg_code_already_exists"))
                # if app == "":
                #     raise Exception(LANG_VIEWS_T(request, "stream_app_invalid"))
                # if name == "":
                #     raise Exception(LANG_VIEWS_T(request, "stream_name_invalid"))
                if nickname == "":
                    raise Exception(LANG_VIEWS_T(request, "stream_name_incorrect"))
                else:
                    nickname_len = len(nickname)
                    if len(nickname) > 50:
                        raise Exception(LANG_VIEWS_T(request, "stream_name_max_length") % nickname_len)

                if pull_stream_type not in (1, 2, 3, 4, 21, 41):
                    raise Exception(LANG_VIEWS_T(request, "stream_protocol_not_supported"))

                # 广铁为动态短命地址，URL 由守护器取流维护，允许留空
                if pull_stream_url == "" and pull_stream_type not in (21, 41):
                    raise Exception(LANG_VIEWS_T(request, "stream_url_incorrect"))

                if camera_device_id == "":
                    camera_device_id = code

                user_id = f_sessionReadUserId(request)
                now_date = datetime.now()

                stream = StreamModel()
                stream.analysis_stream_url, stream.analysis_decoder, stream.analysis_max_side = _analysis_source_options(params, stream)
                stream.user_id = user_id
                stream.sort = 0
                stream.code = code
                stream.app = APP_NAME_LIVE
                stream.name = code
                stream.pull_stream_url = pull_stream_url
                stream.pull_stream_type = pull_stream_type  # v4.405新增
                stream.pull_stream_transfer_mode = gb_transport_mode  # 0:自动 1:UDP 2:TCP被动
                stream.pull_stream_ip = pull_stream_ip  # v4.405新增
                stream.pull_stream_port = pull_stream_port  # v4.405新增
                stream.pull_stream_username = onvif_username  # 当rtsp类型接入时，用于通过onvif探测接入的摄像头才会有username
                stream.pull_stream_password = onvif_password
                stream.pull_transport = pull_transport
                stream.fetch_mode = fetch_mode
                stream.onvif_port = onvif_port
                stream.onvif_auth_mode = onvif_auth_mode
                stream.line_name = line_name
                stream.gb_channel_scan_interval = gb_channel_scan_interval
                stream.gb_receive_ip = gb_receive_ip
                stream.xiaomi_resolutions = xiaomi_resolutions

                stream.nickname = nickname
                stream.remark = remark
                stream.forward_state = 0  # 默认未开启转发
                stream.is_audio = is_audio  # v4.405新增

                stream.camera_name = camera_name
                stream.camera_manufacturer = camera_manufacturer
                stream.camera_device_id = camera_device_id
                stream.camera_group_id = camera_group_id or None

                stream.record_enable = record_enable

                stream.create_time = now_date
                stream.last_update_time = now_date
                stream.add_type = 0
                stream.state = 0

                stream.save()

                # 添加日志
                user_id = f_sessionReadUserId(request)
                lang = f_parseRequestLang(request)
                LogUtils.add_stream_log(user_id=user_id, stream_code=code,
                                        log_type=LogUtils.LOG_TYPE_ADD, lang=lang)

                __msg = LANG_VIEWS_T(request, "msg_add_success")
                __ret = True

            except Exception as e:
                __msg = str(e)
        else:
            __msg = __check_msg
    else:
        __msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if __ret else 0,
        "msg": __msg
    }
    g_logger.info("StreamView.openAdd() res:%s" % str(res))
    return f_responseJson(res)

def api_openEditContext(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    request_ip = f_parseRequestIp(request)  # （v4.725新增） 获取实时请求ip
    stream_info = {}

    if "GET" == request.method:
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            g_logger.info("StreamView.openEditContext() request_ip:%s,params:%s" % (request_ip,str(params)))

            stream_code = params.get("code", "").strip()

            stream_info = StreamModel.objects.filter(code=stream_code).values().first()
            if stream_info is not None:
                camera_device_id = stream_info["camera_device_id"]
                if camera_device_id is None or camera_device_id == "":
                    stream_info["camera_device_id"] = stream_code

                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            else:
                stream_info = {}
                msg = LANG_VIEWS_T(request, "stream_not_found")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "stream": stream_info,
        "pull_stream_types": g_pull_stream_types,
        "audio_types": get_audio_types(f_parseRequestLang(request))
    }
    return f_responseJson(res)


def api_openCameraGroups(request):
    if request.method not in ("GET", "POST") or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后管理摄像头分组"})
    if request.method == "GET":
        groups = list(CameraGroup.objects.annotate(stream_count=Count("streams")).values(
            "id", "name", "description", "sort", "state", "stream_count"))
        # 分类上的在线/离线：以 ZLM 实际在线流为准，取不到时退回转发状态
        online_keys = None
        try:
            medias = g_zlm.getMediaList(
                request_ip=f_parseRequestIp(request),
                request_scheme=_request_scheme(request),
                request_host=request.get_host(),
            )
            online_keys = {"{0}_{1}".format(m.get("app", ""), m.get("name", "")) for m in medias}
        except Exception as exc:
            g_logger.warning("StreamView.api_openCameraGroups() getMediaList failed: %s", exc)

        group_stat = {}
        summary = {"total": 0, "ungrouped": 0, "online": 0, "offline": 0,
                   "ungrouped_online": 0, "ungrouped_offline": 0}
        for row in StreamModel.objects.values("app", "name", "camera_group_id", "forward_state"):
            key = "{0}_{1}".format(row["app"], row["name"])
            if online_keys is None:
                online = row["forward_state"] == 1
            else:
                online = key in online_keys
            bucket = group_stat.setdefault(row["camera_group_id"], [0, 0])
            bucket[0 if online else 1] += 1
            summary["total"] += 1
            summary["online" if online else "offline"] += 1
            if not row["camera_group_id"]:
                summary["ungrouped"] += 1
                summary["ungrouped_online" if online else "ungrouped_offline"] += 1

        for group in groups:
            online, offline = group_stat.get(group["id"], [0, 0])
            group["online_count"] = online
            group["offline_count"] = offline

        return f_responseJson({"code": 1000, "msg": LANG_VIEWS_T(request, "msg_success"),
                               "data": groups, "summary": summary})

    params = f_parsePostParams(request)
    action = str(params.get("action", "save")).strip()
    try:
        group_id = int(params.get("id", 0) or 0)
        if action == "delete":
            group = CameraGroup.objects.get(pk=group_id)
            group.delete()
            return f_responseJson({"code": 1000, "msg": "分组已删除，摄像头已移至未分组"})
        name = str(params.get("name", "")).strip()
        description = str(params.get("description", "")).strip()
        if not name or len(name) > 64 or len(description) > 200:
            raise ValueError("分组名称必填且不超过 64 字，备注不超过 200 字")
        if CameraGroup.objects.filter(name=name).exclude(pk=group_id or None).exists():
            raise ValueError("分组名称已存在")
        if group_id:
            group = CameraGroup.objects.get(pk=group_id)
            group.name = name
            group.description = description
            group.save(update_fields=["name", "description", "last_update_time"])
        else:
            group = CameraGroup.objects.create(name=name, description=description)
        return f_responseJson({"code": 1000, "msg": "分组已保存", "id": group.pk})
    except CameraGroup.DoesNotExist:
        return f_responseJson({"code": 0, "msg": "分组不存在"})
    except Exception as error:
        return f_responseJson({"code": 0, "msg": str(error)})


def api_openCameraGroupAction(request):
    if request.method != "POST" or not f_checkRequestSafe(request)[0]:
        return f_responseJson({"code": 0, "msg": "请登录后执行分组操作"})
    params = f_parsePostParams(request)
    try:
        group_id = int(params.get("group_id", 0) or 0)
        action = str(params.get("action", "")).strip()
        if group_id <= 0:
            raise ValueError("请选择有效的业务分组")
        allowed = {"start_forward", "stop_forward", "enable_record", "disable_record",
                   "start_analysis", "stop_analysis", "set_decoder_auto", "set_decoder_cuda"}
        if action not in allowed:
            raise ValueError("不支持的分组操作")
        streams = list(StreamModel.objects.filter(camera_group_id=group_id).order_by("id"))
        if not streams:
            raise ValueError("该分组暂无摄像头")
        results = []
        from app.views.NvrView import _sync_stream_recording
        from app.utils.GlobalUtils import GlobalUtils
        manager = None
        if action in ("start_analysis", "stop_analysis", "set_decoder_auto", "set_decoder_cuda"):
            from app.analysis.manager import AnalysisManager
            manager = AnalysisManager()
        for stream in streams:
            ok, message = False, ""
            try:
                if action == "start_forward":
                    ok, message = (True, "已在转发") if stream.forward_state == 1 else GlobalUtils.addStreamProxy(stream)
                    if ok:
                        stream.forward_state = 1
                        stream.save(update_fields=["forward_state"])
                        _sync_stream_recording(stream)
                elif action == "stop_forward":
                    ok, message = GlobalUtils.delStreamProxy(stream)
                    if ok:
                        stream.forward_state = 0
                        stream.save(update_fields=["forward_state"])
                    _sync_stream_recording(stream)
                elif action in ("enable_record", "disable_record"):
                    stream.record_enable = int(action == "enable_record")
                    stream.save(update_fields=["record_enable"])
                    _sync_stream_recording(stream)
                    ok, message = True, "录像配置已更新"
                elif action == "enable_event_record":
                    stream.record_enable = 2
                    stream.save(update_fields=["record_enable"])
                    _sync_stream_recording(stream)
                    ok, message = True, "已切换为事件取证录像（仅保留最近一段环形缓存）"
                elif action == "start_analysis":
                    if not ZoneModel.objects.filter(stream_id=stream.pk, state=1).exists():
                        message = "没有启用的布控规则"
                    else:
                        ok, message = manager.start(stream)
                        if ok:
                            StreamModel.objects.filter(pk=stream.pk).update(analysis_enabled=1)
                        else:
                            StreamModel.objects.filter(pk=stream.pk).update(analysis_enabled=0)
                elif action == "stop_analysis":
                    ok, message = manager.stop(stream.pk)
                else:
                    decoder = "auto" if action == "set_decoder_auto" else "ffmpeg_cuda"
                    stream.analysis_decoder = decoder
                    stream.save(update_fields=["analysis_decoder"])
                    if manager.is_running(stream.pk):
                        has_zones = ZoneModel.objects.filter(stream_id=stream.pk, state=1).exists()
                        manager.stop(stream.pk, keep_desired=has_zones)
                        if has_zones:
                            ok, message = manager.start(stream)
                        else:
                            ok, message = True, "解码器已切换，当前没有启用的布控规则"
                    else:
                        ok, message = True, "解码器已切换，下次启动分析时生效"
            except Exception as error:
                message = str(error)
            results.append({"stream_id": stream.pk, "name": stream.nickname or stream.code,
                            "ok": bool(ok), "message": str(message or "")})
        if action in ("start_analysis", "stop_analysis") and any(item["ok"] for item in results):
            from app.views.ControlView import invalidate_analysis_status_cache
            invalidate_analysis_status_cache()
        succeeded = sum(1 for item in results if item["ok"])
        failed = len(results) - succeeded
        return f_responseJson({"code": 1000, "msg": "操作完成：成功 %d 路，失败 %d 路" % (succeeded, failed),
                               "data": {"success": succeeded, "failed": failed, "results": results}})
    except Exception as error:
        return f_responseJson({"code": 0, "msg": str(error)})

def api_openStreamByAppAndName(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            g_logger.info("StreamView.openStreamByAppAndName() params:%s" % str(params))

            app = params.get("app", "").strip()
            name = params.get("name", "").strip()

            if app and name:
                stream = StreamModel.objects.filter(app=app, name=name).values().first()
                if stream:
                    stream.pop("pull_stream_username", None)
                    stream.pop("pull_stream_password", None)
                    data = stream
                    ret = True
                    msg = LANG_VIEWS_T(request, "msg_success")
                else:
                    msg = LANG_VIEWS_T(request, "stream_not_found")
            else:
                msg = LANG_VIEWS_T(request, "stream_app_name_required")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "data": data
    }
    g_logger.info("StreamView.openStreamByAppAndName() res:%s" % str(res))
    return f_responseJson(res)


def api_openMediaStatus(request):
    if request.method != "GET" or not f_sessionReadUserId(request):
        return f_responseJson({"code": 0, "msg": "请登录后检查摄像头"})
    value = request.GET.get("id", "")
    if not value.isdecimal() or len(value) > 18:
        return f_responseJson({"code": 0, "msg": "无效的摄像头 ID"})
    stream = StreamModel.objects.filter(pk=int(value)).first()
    if stream is None:
        return f_responseJson({"code": 0, "msg": "摄像头不存在"})
    media = g_zlm.getMediaInfo(app=stream.app, name=stream.name) if stream.app and stream.name else {}
    return f_responseJson({"code": 1000, "data": {
        "media_ready": bool(media and media.get("video_ready") and media.get("video_width") and media.get("video_height")),
        "codec": media.get("video_codec_name"), "width": media.get("video_width"),
        "height": media.get("video_height"), "fps": media.get("video_fps"),
        "has_analysis_substream": bool(stream.analysis_stream_url),
    }})

def api_openEdit(request):
    __ret = False
    __msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if "POST" == request.method:
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                params = f_parsePostParams(request)

                lang = f_parseRequestLang(request)

                code = params.get("code", "").strip()
                nickname = params.get("nickname", "").strip()
                pull_stream_url = params.get("pull_stream_url", "").strip()
                pull_stream_ip = params.get("pull_stream_ip", "").strip()
                pull_stream_port = int(params.get("pull_stream_port", 0))

                camera_name = params.get("camera_name", "").strip()
                camera_manufacturer = params.get("camera_manufacturer", "").strip()
                camera_device_id = params.get("camera_device_id", "").strip()

                remark = params.get("remark", "").strip()
                is_audio = int(params.get("is_audio", 0))
                record_enable = int(params.get("record_enable", 0))
                pull_transport = (params.get("pull_transport") or "tcp").strip().lower()
                if pull_transport not in ("tcp", "udp"):
                    pull_transport = "tcp"
                fetch_mode = (params.get("fetch_mode") or "native").strip().lower()
                if fetch_mode not in ("ffmpeg", "native"):
                    fetch_mode = "native"
                onvif_port = int(params.get("onvif_port") or 80)
                onvif_auth_mode = (params.get("onvif_auth_mode") or "wssecurity").strip().lower()
                if onvif_auth_mode not in ("wssecurity", "digest"):
                    onvif_auth_mode = "wssecurity"
                line_name = (params.get("line_name") or "本机").strip()[:32] or "本机"
                gb_transport_mode = int(params.get("gb_transport_mode") or 0)
                if gb_transport_mode not in (0, 1, 2):
                    gb_transport_mode = 0
                gb_channel_scan_interval = int(params.get("gb_channel_scan_interval") or 3600)
                if gb_channel_scan_interval < 30:
                    gb_channel_scan_interval = 30
                gb_receive_ip = (params.get("gb_receive_ip") or "").strip()[:64]
                raw_camera_group_id = params.get("camera_group_id")
                camera_group_id = None
                if raw_camera_group_id not in (None, ""):
                    camera_group_id = int(raw_camera_group_id)

                if code == "":
                    raise Exception(LANG_VIEWS_T(request, "stream_code_invalid"))

                if nickname == "":
                    raise Exception(LANG_VIEWS_T(request, "stream_name_incorrect"))
                else:
                    nickname_len = len(nickname)
                    if len(nickname) > 50:
                        raise Exception(LANG_VIEWS_T(request, "stream_name_max_length") % nickname_len)

                stream = StreamModel.objects.filter(code=code).first()
                if stream:
                    stream.analysis_stream_url, stream.analysis_decoder, stream.analysis_max_side = _analysis_source_options(params, stream)
                    old_transport = (stream.pull_transport or "tcp").lower()
                    old_fetch_mode = (stream.fetch_mode or "native").lower()
                    if (stream.pull_stream_type == 1 or stream.pull_stream_type == 2 or
                            stream.pull_stream_type == 3 or stream.pull_stream_type == 4):
                        if pull_stream_url == "":
                            raise Exception(LANG_VIEWS_T(request, "stream_url_required"))

                        # 检测是否修改摄像头视频地址 start
                        if stream.pull_stream_url != pull_stream_url:
                            # 拉流地址不一致，则首先需要停止拉流代理
                            __del_ret, __del_msg = GlobalUtils.delStreamProxy(stream, lang=lang)
                            stream.forward_state = 0
                            stream.pull_stream_url = pull_stream_url
                        # 检测是否修改摄像头视频地址 end

                    if stream.pull_stream_type != 21:
                        # 非gb28181接入，需要设置分组编号
                        stream.camera_device_id = camera_device_id

                    stream.pull_stream_ip = pull_stream_ip  # v4.405新增
                    stream.pull_stream_port = pull_stream_port  # v4.405新增
                    stream.is_audio = is_audio
                    stream.pull_transport = pull_transport
                    stream.fetch_mode = fetch_mode
                    stream.onvif_port = onvif_port
                    stream.onvif_auth_mode = onvif_auth_mode
                    stream.line_name = line_name
                    stream.gb_channel_scan_interval = gb_channel_scan_interval
                    stream.gb_receive_ip = gb_receive_ip
                    if stream.pull_stream_type == 21:
                        stream.pull_stream_transfer_mode = gb_transport_mode
                    stream.nickname = nickname
                    stream.remark = remark
                    stream.camera_name = camera_name
                    stream.camera_manufacturer = camera_manufacturer
                    if camera_group_id is not None:
                        if camera_group_id and not CameraGroup.objects.filter(pk=camera_group_id).exists():
                            raise ValueError("摄像头分组不存在")
                        stream.camera_group_id = camera_group_id or None

                    old_record = stream.record_enable
                    stream.record_enable = record_enable

                    stream.last_update_time = datetime.now()
                    stream.save()

                    # 传输/取流模式变化后，已转发的流需要按新参数重新拉起
                    if (old_transport != pull_transport or old_fetch_mode != fetch_mode) \
                            and stream.pull_stream_type in (1, 2, 3, 4) \
                            and stream.forward_state == 1:
                        GlobalUtils.delStreamProxy(stream, lang=lang)
                        GlobalUtils.addStreamProxy(stream, lang=lang)

                    from app.views.NvrView import _sync_stream_recording
                    _sync_stream_recording(stream)

                    # 添加日志
                    user_id = f_sessionReadUserId(request)
                    lang = f_parseRequestLang(request)
                    LogUtils.add_stream_log(user_id=user_id, stream_code=code,
                                            log_type=LogUtils.LOG_TYPE_EDIT, lang=lang)

                    __msg = LANG_VIEWS_T(request, "msg_edit_success")
                    __ret = True
                else:
                    __msg = LANG_VIEWS_T(request, "stream_not_found")
            except Exception as e:
                __msg = str(e)
        else:
            __msg = __check_msg
    else:
        __msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if __ret else 0,
        "msg": __msg
    }
    g_logger.info("StreamView.openEdit() res:%s" % str(res))
    return f_responseJson(res)
def api_openPlayer(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    info = {}
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            g_logger.info("StreamView.openPlayer() params:%s" % str(params))
            request_ip = f_parseRequestIp(request)  # （v4.725新增） 获取实时请求ip

            app = params.get("app","").strip()
            name = params.get("name","").strip()
            try:
                if app and name:
                    media_info = g_zlm.getMediaInfo(app=app, name=name)
                    media_is_online = 1 if media_info else 0
                    # v4.706确认，返回结构需要保持当前现状
                    media_codec = media_info.get("video_codec_name", "")
                    play_name = name
                    if media_is_online and g_zlm.is_hevc_codec(media_codec):
                        # 浏览器无法可靠播放 HEVC，自动建立 H.264 转码副本。
                        ok, _msg, compat_name = g_zlm.ensureH264Compat(app=app, name=name, codec_name=media_codec)
                        if ok:
                            play_name = compat_name
                    stream_info = {
                        "is_online": media_is_online,
                        "app": app,
                        "play_name": play_name,
                        # "produce_speed": produce_speed,
                        # "video": video_str,
                        "aliveSecond": media_info.get("aliveSecond", 0),
                        "totalReaderCount": media_info.get("totalReaderCount", 0),
                        "video_codec_name": media_info.get("video_codec_name", ""),
                        "video_width": media_info.get("video_width", 0),
                        "video_height": media_info.get("video_height", 0),
                        "video_fps": media_info.get("video_fps", 0),
                        "bytes_speed": media_info.get("bytes_speed", 0),
                        "reader_count": media_info.get("reader_count", 0),
                        "origin_type_str": media_info.get("origin_type_str", ""),
                        "origin_url": media_info.get("origin_url", ""),
                        "create_stamp": media_info.get("create_stamp", 0),
                        "audio_codec_name": media_info.get("audio_codec_name", ""),
                        "audio_sample_rate": media_info.get("audio_sample_rate", 0),
                        # "audio": audio_str,
                        # "originUrl": d.get("originUrl"),  # 推流地址
                        # "originType": d.get("originType"),  # 推流地址采用的推流协议类型
                        # "originTypeStr": d.get("originTypeStr"),  # 推流地址采用的推流协议类型（字符串）
                        # "clients": d.get("totalReaderCount"),  # 客户端总数量
                        # "schemas_clients": schemas_clients,
                        "videoUrl": g_zlm.get_wsMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "wsHost": g_zlm.get_wsHost(request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "wsMp4Url": g_zlm.get_wsMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "wsFlvUrl": g_zlm.get_wsFlvUrl(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "httpMp4Url": g_zlm.get_httpMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "httpFlvUrl": g_zlm.get_httpFlvUrl(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                        "rtspUrl": g_zlm.get_rtspUrl(app=app, name=name, request_ip=request_ip),
                        "rtmpUrl": g_zlm.get_rtmpUrl(app=app, name=name, request_ip=request_ip)
                    }
                    stream = StreamModel.objects.filter(app=app, name=name).first()
                    if stream:
                        stream_info["code"] = stream.code
                        stream_info["pull_stream_type"] = stream.pull_stream_type
                        stream_info["nickname"] = stream.nickname
                    else:
                        stream_info["code"] = name
                        stream_info["pull_stream_type"] = 0
                else:
                    stream_info = {
                        "pull_stream_type": 0,
                        "is_online": 0,
                    }

            except Exception as e:
                g_logger.error("StreamView.openPlayer() e:%s" % str(e))
                stream_info = {
                    "pull_stream_type": 0,
                    "is_online": 0,
                }

            info["stream"] = stream_info
            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")

        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "info": info
    }
    g_logger.info("StreamView.openPlayer() res:%s" % str(res))
    return f_responseJson(res)

def player(request):
    context = {}
    request_ip = f_parseRequestIp(request)  # （v4.725新增） 获取实时请求ip
    params = f_parseGetParams(request)
    g_logger.info("StreamView.player() request_ip:%s,params:%s" % (request_ip,str(params)))

    app = params.get("app","").strip()
    name = params.get("name","").strip()

    try:
        if app and name:
            stream = StreamModel.objects.filter(app=app, name=name).first()
            if stream and stream.pull_stream_type == 41:
                try:
                    from app.integrations.gt_guard import get_guard
                    guard = get_guard()
                    guard.ensure_started()
                    guard.ensure(stream)
                except Exception as exc:
                    g_logger.warning("广铁播放前恢复取流失败 %s/%s: %s", app, name, exc)
            media_info = g_zlm.getMediaInfo(app=app, name=name)
            media_is_online = 1 if media_info else 0
            media_codec = media_info.get("video_codec_name", "")
            play_name = name
            if media_is_online and g_zlm.is_hevc_codec(media_codec):
                ok, _msg, compat_name = g_zlm.ensureH264Compat(app=app, name=name, codec_name=media_codec)
                if ok:
                    play_name = compat_name
            # v4.706确认，返回结构需要保持当前现状
            stream_info = {
                "is_online": media_is_online,
                "app": app,
                "name": name,
                "play_name": play_name,
                "aliveSecond": media_info.get("aliveSecond", 0),
                "totalReaderCount": media_info.get("totalReaderCount", 0),
                "video_codec_name": media_info.get("video_codec_name", ""),
                "video_width": media_info.get("video_width", 0),
                "video_height": media_info.get("video_height", 0),
                "video_fps": media_info.get("video_fps", 0),
                "bytes_speed": media_info.get("bytes_speed", 0),
                "reader_count": media_info.get("reader_count", 0),
                "origin_type_str": media_info.get("origin_type_str", ""),
                "origin_url": media_info.get("origin_url", ""),
                "create_stamp": media_info.get("create_stamp", 0),
                "audio_codec_name": media_info.get("audio_codec_name", ""),
                "audio_sample_rate": media_info.get("audio_sample_rate", 0),
                "videoUrl": g_zlm.get_wsMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "wsHost": g_zlm.get_wsHost(request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "wsMp4Url": g_zlm.get_wsMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "wsFlvUrl": g_zlm.get_wsFlvUrl(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "httpMp4Url": g_zlm.get_httpMp4Url(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "httpFlvUrl": g_zlm.get_httpFlvUrl(app=app, name=play_name, request_ip=request_ip, request_scheme=_request_scheme(request), request_host=request.get_host()),
                "rtspUrl": g_zlm.get_rtspUrl(app=app, name=name, request_ip=request_ip),
                "rtmpUrl": g_zlm.get_rtmpUrl(app=app, name=name, request_ip=request_ip)
            }

            # 优先：直接按 app+name 查找（live 原始流、rtp 等内部流）
            if stream:
                stream_info["code"] = stream.code
                stream_info["pull_stream_type"] = stream.pull_stream_type
                stream_info["nickname"] = stream.nickname
            else:
                stream_info["code"] = name
                stream_info["pull_stream_type"] = 0
        else:
            stream_info = {
                "pull_stream_type": 0,
                "is_online": 0,
            }
    except Exception as e:
        g_logger.error("StreamView.player() e:%s" % str(e))
        stream_info = {
            "pull_stream_type": 0,
            "is_online": 0,
        }

    # 用 json.dumps 序列化为合法 JSON 字符串（True/False -> true/false），
    # 避免 Django 模板 {{ stream|safe }} 把 Python bool 渲染成 JS 标识符导致 "True/False is not defined"
    context["stream_json"] = json.dumps(stream_info, ensure_ascii=False)
    context["embed"] = str(params.get("embed", "")).strip() == "1"
    g_logger.info("StreamView.player() stream_info:%s" % str(stream_info))
    return render(request, 'app/stream/player.html', context)

def api_openIndex(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    pageData = {}
    stream_count = 0

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            # g_logger.info("StreamView.openIndex() params:%s" % str(params))

            # 同步数据库和在线流状态 start
            medias = g_zlm.getMediaList()
            if len(medias) == 0:
                # 流媒体服务不在线，全部更新下线状态
                g_database.execute("update av_stream set forward_state=0")
            else:
                media_dict = {}
                for m in medias:
                    media_dict[m["an"]] = m

                db_streams = f_dbReadStreamData()
                for d in db_streams:
                    d_id = int(d.get("id", 0))
                    d_forward_state = d.get("forward_state", 0)
                    app_name = "{app}_{name}".format(app=d["app"], name=d["name"])

                    if media_dict.get(app_name):
                        if d_forward_state != 1:
                            g_database.execute("update av_stream set forward_state=1 where id=%d" % d_id)
                    else:
                        if d_forward_state != 0:
                            g_database.execute("update av_stream set forward_state=0 where id=%d" % d_id)
            # 同步数据库和在线流状态 end

            page = params.get('p', 1)
            page_size = params.get('ps', 10)
            search_text = str(params.get('search_text', "")).strip()  # v4.638新增
            try:
                search_status = int(params.get('search_status', -1))   # -1全部 0未转发 1转发中
            except (TypeError, ValueError):
                search_status = -1
            try:
                search_group = int(params.get('camera_group_id', -1))
            except (TypeError, ValueError):
                search_group = -1

            try:
                page = int(page)
            except:
                page = 1

            try:
                page_size = int(page_size)
                if page_size < 1:
                    page_size = 1
            except:
                page_size = 10

            skip = (page - 1) * page_size

            streams = _scope_streams(request, StreamModel.objects.all())
            if search_text:
                streams = streams.filter(Q(nickname__icontains=search_text) | Q(code=search_text))
            if search_status != -1:
                streams = streams.filter(forward_state=search_status)
            if search_group >= 0:
                streams = (streams.filter(camera_group_id__isnull=True) if search_group == 0
                           else streams.filter(camera_group_id=search_group))
            data = list(streams.order_by("-id").values())
            for item in data:
                # 凭据只在编辑时按需读取，列表接口绝不下发。
                item.pop("pull_stream_username", None)
                item.pop("pull_stream_password", None)
            stream_count = len(data)
            rec_ids = set()
            try:
                from app.recording.manager import get_recording_manager
                rec_ids = set(get_recording_manager().list_recording())
            except Exception:
                pass
            for d in data:
                camera_device_id = d.get("camera_device_id")
                if camera_device_id is None or camera_device_id == "":
                    camera_device_id = d["code"]
                d["camera_device_id"] = camera_device_id
                sid = int(d.get("id", 0) or 0)
                d["record_enable"] = int(d.get("record_enable", 0) or 0)
                d["is_recording"] = 1 if sid in rec_ids else 0
            try:
                from app.services.counting_service import today_totals
                totals = today_totals([int(item["id"]) for item in data])
                for item in data:
                    item["counts"] = totals.get(int(item["id"])) or {"in": 0, "out": 0}
            except Exception as exc:
                g_logger.warning("StreamView 通行统计附加失败: %s", exc)
            try:
                from app.services.runtime_status import all_status
                runtime_map = {int(item["stream_id"]): item for item in all_status()}
                for item in data:
                    runtime = runtime_map.get(int(item["id"])) or {}
                    item["runtime"] = {
                        "state": runtime.get("state") or "",
                        "state_label": runtime.get("state_label") or "",
                        "reason": runtime.get("reason") or "",
                        "analysis_fps": runtime.get("analysis_fps") or 0,
                        "decode_fps": runtime.get("decode_fps") or 0,
                        "zone_count": runtime.get("zone_count") or 0,
                        "zones": runtime.get("zones") or {},
                    }
            except Exception as exc:
                g_logger.warning("StreamView 运行状态附加失败: %s", exc)
            group_names = {group.id: group.name for group in CameraGroup.objects.all()}
            for d in data:
                group_id = d.get("camera_group_id")
                d["camera_group_name"] = group_names.get(group_id, "")
                # 列表按业务分组聚合；未分组的摄像头仍按设备编号单独成组
                if group_id and d["camera_group_name"]:
                    d["group_key"] = "group:%s" % group_id
                else:
                    d["group_key"] = "device:%s" % d.get("camera_device_id")

            grouped_data = group_by_field(data, field="group_key")
            count = len(grouped_data)
            if count > 0:
                grouped_data = grouped_data[skip:skip + page_size]
                for i, group in enumerate(grouped_data):
                    # print(f"组 {i + 1}: {group}")

                    for d in group:
                        camera_name = d.get("camera_name","unknown name")
                        d["camera_name"] = camera_name
                        camera_manufacturer = d.get("camera_manufacturer","unknown manufacturer")
                        d["camera_manufacturer"] = camera_manufacturer
                        d["last_update_time"] = d.get("last_update_time").strftime("%Y/%m/%d %H:%M")

                data = grouped_data
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")

            else:
                data = []
                msg = LANG_VIEWS_T(request, "msg_empty")

            page_num = int(count / page_size)  # 总页数
            if count % page_size > 0:
                page_num += 1

            pageData = {
                "page": page,
                "page_size": page_size,
                "page_num": page_num,
                "count": count,
                "summaryText": "共 %d 组 · %d 路" % (count, stream_count),
                "pageLabels": buildPageLabels(page=page, page_num=page_num, lang=f_parseRequestLang(request))
            }
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "data": data,
        "pageData": pageData,
        "extra": {
            "streamCount": stream_count,
            "audioTypes": get_audio_types(f_parseRequestLang(request)),
            "pullStreamTypes": g_pull_stream_types,
            "cameraGroups": list(CameraGroup.objects.filter(state=1).values("id", "name").order_by("sort", "id")),
        }
    }
    return f_responseJson(res)

def api_openRuntimeStatus(request):
    """运行状态：四段链路 + 健康汇总；供视频管理轮询。"""
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    ok, msg = f_checkRequestSafe(request)
    if not ok:
        return f_responseJson({"code": 0, "msg": msg})
    try:
        from app.services.runtime_status import all_status, get_status, summary, stability
        stream_id = request.GET.get("stream_id")
        if stream_id:
            data = get_status(int(stream_id))
            if data:
                data["stability"] = stability(int(stream_id))
            return f_responseJson({"code": 1000 if data else 0,
                                   "msg": "ok" if data else "未找到该路运行状态",
                                   "data": data, "summary": summary()})
        return f_responseJson({"code": 1000, "msg": "ok", "data": all_status(), "summary": summary()})
    except Exception as exc:
        g_logger.exception("api_openRuntimeStatus 失败")
        return f_responseJson({"code": 0, "msg": str(exc)})


def api_openSelfTest(request):
    """单路自检：拉 1 帧 → 解码 → 跑一次推理。"""
    if request.method not in ("GET", "POST"):
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    ok, msg = f_checkRequestSafe(request)
    if not ok:
        return f_responseJson({"code": 0, "msg": msg})
    try:
        params = f_parsePostParams(request) if request.method == "POST" else f_parseGetParams(request)
        stream_id = int(params.get("stream_id") or 0)
        if stream_id <= 0:
            raise ValueError("缺少 stream_id")
        stream = StreamModel.objects.filter(id=stream_id).first()
        if stream is None:
            raise ValueError("摄像头不存在")
        with_inference = str(params.get("with_inference", "1")).lower() not in ("0", "false", "no")
        from app.services.stream_selftest import run
        result = run(stream, with_inference=with_inference)
        return f_responseJson({"code": 1000 if result.get("ok") else 0,
                               "msg": "自检通过" if result.get("ok") else "自检未通过",
                               "data": result})
    except Exception as exc:
        g_logger.exception("api_openSelfTest 失败")
        return f_responseJson({"code": 0, "msg": str(exc)})


def api_openExportFile(request):
    """导出所有摄像头数据为Excel文件（与导入模板格式一致）"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            g_logger.info("StreamView.openExportFile()")

            import io
            from openpyxl import Workbook
            from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
            # lang = f_parseRequestLang(request)

            try:
                # 查询所有摄像头数据
                streams = StreamModel.objects.all().order_by("id")

                # 创建工作簿
                wb = Workbook()
                ws = wb.active
                ws.title = "摄像头数据"

                # 定义表头（与导入模板完全一致）
                headers = [
                    "摄像头编号", "摄像头昵称", "拉流地址", "IP地址", "端口",
                    "用户名", "密码", "备注", "是否音频", "分组编号"
                ]

                # 表头样式
                header_font = Font(name='微软雅黑', size=11, bold=True, color='FFFFFF')
                header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
                header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
                thin_border = Border(
                    left=Side(style='thin'),
                    right=Side(style='thin'),
                    top=Side(style='thin'),
                    bottom=Side(style='thin')
                )

                # 写入表头
                for col_idx, header in enumerate(headers, 1):
                    cell = ws.cell(row=1, column=col_idx, value=header)
                    cell.font = header_font
                    cell.fill = header_fill
                    cell.alignment = header_align
                    cell.border = thin_border

                # 数据样式
                data_font = Font(name='微软雅黑', size=10)
                data_align = Alignment(horizontal='left', vertical='center', wrap_text=True)

                # 写入数据行
                for row_idx, stream in enumerate(streams, 2):
                    # 设备ID处理：如果为空则使用code
                    camera_device_id = stream.camera_device_id if stream.camera_device_id else stream.code

                    row_data = [
                        stream.code or "",
                        stream.nickname or "",
                        stream.pull_stream_url or "",
                        stream.pull_stream_ip or "",
                        stream.pull_stream_port or 554,
                        stream.pull_stream_username or "",
                        stream.pull_stream_password or "",
                        stream.remark or "",
                        stream.is_audio or 0,
                        camera_device_id
                    ]

                    for col_idx, value in enumerate(row_data, 1):
                        cell = ws.cell(row=row_idx, column=col_idx, value=value)
                        cell.font = data_font
                        cell.alignment = data_align
                        cell.border = thin_border

                # 设置列宽
                col_widths = [20, 20, 40, 18, 10, 18, 18, 30, 10, 20]
                for col_idx, width in enumerate(col_widths, 1):
                    ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = width

                # 设置行高（表头）
                ws.row_dimensions[1].height = 25

                # 生成响应
                buffer = io.BytesIO()
                wb.save(buffer)
                buffer.seek(0)

                response = HttpResponse(buffer.getvalue(),
                                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                filename = "cameras_export_%s.xlsx" % datetime.now().strftime("%Y%m%d_%H%M%S")
                response['Content-Disposition'] = 'attachment; filename="%s"' % filename

                return response

            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openExportFile() res:%s" % str(res))

    return f_responseJson(res)

def api_openImportFile(request):
    __ret = False
    __msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            lang = f_parseRequestLang(request)
            g_logger.info("StreamView.openImportFile() params:%s" % str(params))
            try:
                file = request.FILES.get("file")
                importRemark = str(params.get("importRemark", "")).strip()

                upload_utils = UploadUtils()
                __upload_ret, __upload_msg, __upload_data = upload_utils.upload_camera_xlsx(file=file,
                                                                                            upload_dir=g_config.storageTempDir,
                                                                                            lang=lang)

                if __upload_ret:
                    user_id = f_sessionReadUserId(request)
                    success_count = 0
                    error_count = 0
                    for d in __upload_data:
                        try:
                            stream_code = d["code"]
                            if not stream_code:  # 未填写编号，则自动生成编号
                                stream_code = GB28181CodeUtils().generate_by_time()

                            nickname = d["nickname"]
                            pull_stream_url = d["pull_stream_url"]
                            pull_stream_ip = d["pull_stream_ip"]
                            pull_stream_port = d["pull_stream_port"]
                            username = d["username"]
                            password = d["password"]
                            camera_device_id = str(d.get("camera_device_id", "")).strip()
                            is_audio = int(d.get("is_audio", 0))
                            remark = str(d.get("remark", "")).strip()

                            remark = "remark=%s,importRemark=%s" % (remark, importRemark)

                            if camera_device_id is None or camera_device_id == "":
                                camera_device_id = stream_code

                            if pull_stream_url.startswith("rtsp://") or pull_stream_url.startswith("rtsps://"):
                                pull_stream_type = 1
                            elif pull_stream_url.startswith("rtmp://") or pull_stream_url.startswith("rtmps://"):
                                pull_stream_type = 2
                            elif pull_stream_url.startswith("http://") or pull_stream_url.startswith("https://"):
                                pull_stream_type = 3
                            else:
                                raise Exception(LANG_VIEWS_T(request, "stream_url_format_error"))

                            stream = StreamModel.objects.filter(code=stream_code).first()
                            if stream:
                                raise Exception(LANG_VIEWS_T(request, "stream_code_exists"))
                            else:
                                stream = StreamModel()
                                stream.user_id = user_id
                                stream.sort = 0
                                stream.code = stream_code
                                stream.app = g_zlm.default_stream_app
                                stream.name = stream_code
                                stream.pull_stream_url = pull_stream_url
                                stream.pull_stream_type = pull_stream_type  # v4.405新增
                                stream.pull_stream_transfer_mode = 0  # v4.405新增
                                stream.pull_stream_ip = pull_stream_ip  # v4.405新增
                                stream.pull_stream_port = pull_stream_port  # v4.405新增
                                stream.pull_stream_username = username
                                stream.pull_stream_password = password
                                stream.nickname = nickname
                                stream.remark = remark
                                stream.forward_state = 0  # 默认未开启转发
                                stream.camera_device_id = camera_device_id # v4.638新增

                                stream.create_time = datetime.now()
                                stream.last_update_time = datetime.now()
                                stream.add_type = 1
                                stream.state = 0
                                stream.is_audio = is_audio  # v4.405新增

                                stream.save()

                                success_count += 1
                        except Exception as e:
                            g_logger.error("StreamView.openImportFile() error: %s, d=%s" % (str(e),str(d)))
                            error_count += 1

                    __ret = True
                    __msg = LANG_VIEWS_T(request, "msg_batch_result") % (success_count, error_count)

                else:
                    __msg = __upload_msg
            except Exception as e:
                __msg = str(e)
        else:
            __msg = __check_msg
    else:
        __msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if __ret else 0,
        "msg": __msg
    }
    g_logger.info("StreamView.openImportFile() res:%s" % str(res))

    return f_responseJson(res)

def api_openDel(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    lang = f_parseRequestLang(request)
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("StreamView.openDel() params:%s" % str(params))

            handle = params.get("handle") # one：删除一个视频流，all：删除全部视频流
            stream_code = params.get("code")

            if handle == "one":
                stream = StreamModel.objects.filter(code=stream_code).first()
                if stream:
                    __ret, __msg = GlobalUtils.delStreamProxy(stream, lang=lang)
                    if stream.delete():
                        ret = True
                        msg = LANG_VIEWS_T(request, "msg_success")
                    else:
                        msg = LANG_VIEWS_T(request, "stream_delete_failed")
                else:
                    msg = LANG_VIEWS_T(request, "stream_not_found")
            elif handle == "all":
                success_count = 0
                error_count = 0
                streams = StreamModel.objects.all()
                for stream in streams:
                    __ret, __msg = GlobalUtils.delStreamProxy(stream, lang=lang)
                    if stream.delete():
                        g_gb28181SipServer.remove_channel(stream.code)
                        success_count += 1
                    else:
                        error_count += 1
                ret = True
                msg = LANG_VIEWS_T(request, "msg_batch_result") % (success_count, error_count)

            else:
                msg = LANG_VIEWS_T(request, "msg_invalid_parameter")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openDel() res:%s" % str(res))
    return f_responseJson(res)

def api_openHandleAllStreamProxy(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    lang = f_parseRequestLang(request)

    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("StreamView.openHandleAllStreamProxy() params:%s" % str(params))

            handle = params.get("handle")  # add,del (add 开启流，del 关闭流)

            if handle == "add":  # 全部开启转发
                ret,msg = GlobalUtils.addAllStreamProxy(lang=lang)
            elif handle == "del":  # 全部关闭转发
                GlobalUtils.delAllStreamProxy(lang=lang)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            else:
                msg = LANG_VIEWS_T(request, "msg_invalid_parameter")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openHandleAllStreamProxy() res:%s" % str(res))
    return f_responseJson(res)


def api_openMigrateDecoders(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {"updated": 0, "mode": "auto"}
    if request.method == "POST":
        check_ret, check_msg = f_checkRequestSafe(request)
        if check_ret:
            params = f_parsePostParams(request)
            mode = str(params.get("mode") or "auto").strip()
            if mode not in DECODE_MODES:
                msg = "解码器无效"
            else:
                updated = StreamModel.objects.exclude(analysis_decoder=mode).update(
                    analysis_decoder=mode)
                data = {"updated": updated, "mode": mode}
                ret = True
                msg = "已切换 %d 路摄像头；运行中的布控需重启后生效" % updated
        else:
            msg = check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openAddStreamProxy(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    lang = f_parseRequestLang(request)
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("StreamView.openAddStreamProxy() params:%s" % str(params))
            
            stream_code = params.get("code", "").strip()
            stream = StreamModel.objects.filter(code=stream_code).first()
            if stream:
                if stream.forward_state == 1:
                    ret = True
                    msg = LANG_VIEWS_T(request, "stream_forward_already_enabled")
                else:
                    ret, msg = GlobalUtils.addStreamProxy(stream, lang=lang)
                    if ret:
                        stream.forward_state = 1
                        if stream.pull_stream_type == 41:
                            stream.gt_guard_enabled = 1
                        stream.save()
                        from app.views.NvrView import _sync_stream_recording
                        _sync_stream_recording(stream)
                        ret = True
                        msg = LANG_VIEWS_T(request, "stream_forward_enabled_success")
            else:
                msg = LANG_VIEWS_T(request, "stream_not_found")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openAddStreamProxy() res:%s" % str(res))
    return f_responseJson(res)
def api_openDelStreamProxy(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    lang = f_parseRequestLang(request)
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("StreamView.openDelStreamProxy() params:%s" % str(params))
            
            stream_code = params.get("code", "").strip()
            stream = StreamModel.objects.filter(code=stream_code).first()
            if stream:
                __ret, __msg = GlobalUtils.delStreamProxy(stream, lang=lang)
                stream.forward_state = 0
                if stream.pull_stream_type == 41:
                    stream.gt_guard_enabled = 0
                stream.save()
                from app.views.NvrView import _sync_stream_recording
                _sync_stream_recording(stream)

                ret = __ret
                msg = __msg
            else:
                msg = LANG_VIEWS_T(request, "stream_not_found")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openDelStreamProxy() res:%s" % str(res))
    return f_responseJson(res)
def api_openPtz(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    lang = f_parseRequestLang(request)
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("StreamView.openPtz() params:%s" % str(params))

            code = params.get("code", "").strip()
            ptzType = int(params.get("ptzType", 0))
            val = int(params.get("val", 0))

            if ptzType < 0 or ptzType > 11:
                raise Exception(LANG_VIEWS_T(request, "ptz_type_range_error"))

            stream = StreamModel.objects.filter(code=code).first()
            if stream:
                if stream.pull_stream_type == 21:

                    ret, msg = g_gb28181SipServer.request_ptz(client_id=stream.camera_device_id,
                                                   channel_id=stream.code,
                                                   ptz_type=ptzType,
                                                   val=val)
                else:
                    msg = LANG_VIEWS_T(request, "stream_pull_type_not_supported")
            else:
                msg = LANG_VIEWS_T(request, "stream_not_found")
        else:
            msg  = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg
    }
    g_logger.info("StreamView.openPtz() res:%s" % str(res))
    return f_responseJson(res)


def api_openGetAllStreamData(request):
    """在线预览页面获取所有在线流数据（原 OpenView 中的同名接口迁移至此）"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    request_ip = f_parseRequestIp(request)

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parseGetParams(request)
            handle = params.get("handle", "").strip()
            g_logger.info("StreamView.openGetAllStreamData() request_ip:%s,params:%s" % (request_ip, str(params)))

            # 获取所有 ZLM 在线流
            medias = g_zlm.getMediaList(
                request_ip=request_ip,
                request_scheme=_request_scheme(request),
                request_host=request.get_host(),
            )

            # 构建 app_name -> 摄像头信息 映射（从数据库）
            db_streams = g_database.select(
                "select id,app,name,code,nickname,camera_group_id from av_stream")
            db_dict = {}
            for s in db_streams:
                key = "{app}_{name}".format(app=s["app"], name=s["name"])
                db_dict[key] = s
            group_names = {group.id: group.name
                           for group in CameraGroup.objects.filter(state=1)}

            for m in medias:
                app = m.get("app", "")
                name = m.get("name", "")
                app_name = m.get("app_name", "{0}_{1}".format(app, name))

                nickname = name
                code = app_name

                db_info = db_dict.get(app_name)
                if db_info:
                    code = db_info.get("code") or app_name
                    nickname = db_info.get("nickname") or name
                    m["id"] = db_info.get("id")
                    group_id = db_info.get("camera_group_id")
                    m["camera_group_id"] = group_id
                    m["camera_group_name"] = group_names.get(group_id, "")

                m["code"] = code
                m["nickname"] = nickname
                data.append(m)

            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "data": data
    }
    g_logger.info("StreamView.openGetAllStreamData() res.data length:%d" % len(data))
    return f_responseJson(res)


def api_openGetStatisticsStream(request):
    """首页流媒体统计（原 OpenView 接口迁移至此）"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    info = {"groupCount": 0, "count": 0, "forwardCount": 0}
    request_ip = f_parseRequestIp(request)

    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            g_logger.info("StreamView.openGetStatisticsStream() request_ip:%s" % request_ip)
            try:
                # 接入数量 = 数据库中摄像头总数
                db_rows = g_database.select("select app,name from av_stream")
                info["count"] = len(db_rows)

                # 在线数量 = 数据库中确实在线（ZLM 能查到同 app+name）的摄像头数。
                # 直接数 ZLM 流会把播放/转码等会话算进来，出现「在线 44 / 接入 32」。
                medias = g_zlm.getMediaList(request_ip=request_ip)
                online_keys = {"%s_%s" % (m.get("app", ""), m.get("name", "")) for m in medias}
                info["forwardCount"] = sum(
                    1 for r in db_rows
                    if "%s_%s" % (r.get("app") or "", r.get("name") or "") in online_keys)

                # 分组数量 = 不同 app 的数量
                apps = set()
                for r in db_rows:
                    if r.get("app"):
                        apps.add(r["app"])
                info["groupCount"] = len(apps)
            except Exception as e:
                g_logger.error("StreamView.openGetStatisticsStream() e:%s" % str(e))

            ret = True
            msg = LANG_VIEWS_T(request, "msg_success")
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "info": info
    }
    g_logger.info("StreamView.openGetStatisticsStream() res:%s" % str(res))
    return f_responseJson(res)


def api_openOnvifDiscover(request):
    """WS-Discovery 发现局域网 ONVIF 设备"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    if request.method == 'GET':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.services.onvif_discovery import discover_onvif, get_rtsp_url_from_onvif
                params = f_parseGetParams(request)
                timeout = float(params.get("timeout", 3))
                username = (params.get("username") or "").strip()
                password = (params.get("password") or "").strip()
                resolve = str(params.get("resolve_rtsp", "0")).strip() in ("1", "true", "yes")
                devices = discover_onvif(timeout=timeout)
                for d in devices:
                    item = dict(d)
                    if resolve and d.get("xaddr"):
                        rtsp = get_rtsp_url_from_onvif(d["xaddr"], username, password)
                        if rtsp:
                            item["rtsp_url"] = rtsp
                    data.append(item)
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
                g_logger.exception("openOnvifDiscover: %s", e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openOnvifProbe(request):
    """按 IP/端口/账号探测单台 ONVIF 设备，返回可用的 RTSP 地址。

    用于「添加设备 → ONVIF」表单的一站式接入：填 IP + 端口 + RTSP 端口 + 账号，
    后端通过 ONVIF GetStreamUri 反查真实地址，避免用户手拼 RTSP URL。
    """
    from urllib.parse import quote, urlparse, urlunparse

    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported"), "data": data})

    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg, "data": data})

    try:
        from app.services.onvif_discovery import get_rtsp_url_from_onvif

        params = f_parseGetParams(request)
        ip = (params.get("ip") or "").strip()
        onvif_port = int(params.get("port") or 80)
        rtsp_port = int(params.get("rtsp_port") or 0)
        username = (params.get("username") or "").strip()
        password = params.get("password") or ""
        if not ip:
            raise ValueError("IP 不能为空")

        candidates = []
        if onvif_port:
            candidates.append(onvif_port)
        for fallback in (80, 8080):
            if fallback not in candidates:
                candidates.append(fallback)

        rtsp_url = ""
        used_port = onvif_port
        for port in candidates:
            used_port = port
            rtsp_url = get_rtsp_url_from_onvif(
                "http://{0}:{1}/onvif/device_service".format(ip, port), username, password)
            if rtsp_url:
                break

        if not rtsp_url:
            raise ValueError("ONVIF 未返回 RTSP 地址，请检查 IP/端口/账号，或直接填写完整 RTSP 地址")

        # 指定了 RTSP 端口且摄像头返回默认 554 时，按用户填写的端口纠正
        if rtsp_port and rtsp_port != 554:
            parsed = urlparse(rtsp_url)
            if parsed.port in (None, 554):
                netloc = parsed.hostname or ip
                if parsed.username:
                    auth = parsed.username + (":" + parsed.password if parsed.password else "")
                    netloc = auth + "@" + netloc
                netloc = "{0}:{1}".format(netloc, rtsp_port)
                rtsp_url = urlunparse(parsed._replace(netloc=netloc))

        # RTSP 取流需要凭据：ONVIF 只负责发现，地址里补上账号密码
        if username:
            parsed = urlparse(rtsp_url)
            if parsed.scheme.startswith("rtsp") and parsed.username is None:
                auth = quote(username, safe="") + (":" + quote(password, safe="") if password else "")
                netloc = "{0}@{1}".format(auth, parsed.netloc)
                rtsp_url = urlunparse(parsed._replace(netloc=netloc))

        data = {
            "ip": ip,
            "port": used_port,
            "rtsp_port": rtsp_port or 554,
            "rtsp_url": rtsp_url,
        }
        ret = True
        msg = LANG_VIEWS_T(request, "msg_success")
    except Exception as e:
        msg = str(e)
        g_logger.warning("StreamView.openOnvifProbe() failed: %s", e)

    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


_GT_CACHE = {"regions": None, "cameras": None, "regions_ts": 0.0, "cameras_ts": 0.0}


def _gt_api():
    from app.integrations.guangtie import GuangtieApi
    return GuangtieApi()


def _gt_region_subtree_codes(region_code):
    """返回某个区域及其所有子区域的 index_code 集合（用于按分类过滤摄像头）。"""
    tree = _GT_CACHE["regions"]
    if tree is None:
        tree = _gt_api().region_tree()
        _GT_CACHE["regions"] = tree
        _GT_CACHE["regions_ts"] = time.time()
    codes = set()

    def collect(nodes):
        for node in nodes:
            code = node.get("index_code")
            if code:
                codes.add(code)
            collect(node.get("children") or [])

    def find(nodes):
        for node in nodes:
            if node.get("index_code") == region_code:
                collect([node])
                return True
            if find(node.get("children") or []):
                return True
        return False

    find(tree)
    return codes


def api_openGtRegions(request):
    """广铁区域树（分类）。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = []
    if request.method == "GET":
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                if _GT_CACHE["regions"] is None or time.time() - _GT_CACHE["regions_ts"] > 300:
                    _GT_CACHE["regions"] = _gt_api().region_tree()
                    _GT_CACHE["regions_ts"] = time.time()
                data = _GT_CACHE["regions"]
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openGtCameras(request):
    """广铁摄像头清单，可按区域 indexCode 过滤。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {"total": 0, "list": []}
    if request.method == "GET":
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                if _GT_CACHE["cameras"] is None or time.time() - _GT_CACHE["cameras_ts"] > 300:
                    _GT_CACHE["cameras"] = _gt_api().list_cameras()
                    _GT_CACHE["cameras_ts"] = time.time()
                cameras = _GT_CACHE["cameras"]
                region = str(f_parseGetParams(request).get("region_index_code") or "").strip()
                if region:
                    codes = _gt_region_subtree_codes(region)
                    if codes:
                        cameras = [c for c in cameras if c.get("region_index_code") in codes]
                    else:
                        cameras = [c for c in cameras if c.get("region_index_code") == region]
                data = {"total": len(cameras), "list": cameras}
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openGtAdd(request):
    """批量添加广铁摄像头，并立即建立 ZLM 固定拉流。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {"added": [], "failed": []}
    if request.method == "POST":
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.integrations.gt_guard import get_guard
                params = f_parsePostParams(request)
                cameras = params.get("cameras") or []
                if isinstance(cameras, str):
                    cameras = json.loads(cameras)
                if not cameras:
                    raise ValueError("请选择要添加的广铁摄像头")

                guard = get_guard()
                guard.ensure_started()
                user_id = f_sessionReadUserId(request)
                now_date = datetime.now()
                gt_group, _ = CameraGroup.objects.get_or_create(
                    name="广铁",
                    defaults={"description": "广铁线网综合安防平台摄像头", "state": 1, "sort": 0},
                )
                if gt_group.state != 1:
                    gt_group.state = 1
                    gt_group.save(update_fields=["state"])
                # 历史上已添加但未分组的广铁摄像头，统一归入“广铁”分组
                StreamModel.objects.filter(
                    pull_stream_type=41, camera_group_id__isnull=True,
                ).update(camera_group_id=gt_group.pk)
                for cam in cameras:
                    index_code = str(cam.get("index_code") or cam.get("cameraIndexCode") or "").strip()
                    if not index_code:
                        data["failed"].append({"index_code": "", "reason": "缺少摄像头编号"})
                        continue
                    if StreamModel.objects.filter(code=index_code).exists():
                        data["failed"].append({"index_code": index_code, "reason": "已存在"})
                        continue
                    nickname = str(cam.get("name") or cam.get("cameraName") or index_code).strip()
                    region_name = str(cam.get("region_name") or cam.get("regionName") or "").strip()
                    stream = StreamModel()
                    stream.user_id = user_id
                    stream.sort = 0
                    stream.code = index_code
                    stream.app = APP_NAME_LIVE
                    stream.name = index_code
                    stream.nickname = nickname[:50]
                    stream.camera_device_id = index_code
                    stream.camera_owner = region_name[:50]
                    stream.camera_name = nickname[:100]
                    stream.camera_manufacturer = "广铁"
                    stream.camera_group_id = gt_group.pk
                    stream.pull_stream_type = 41
                    stream.pull_stream_url = ""
                    stream.pull_stream_ip = ""
                    stream.pull_stream_port = 0
                    stream.pull_stream_transfer_mode = 0
                    stream.forward_state = 0
                    stream.gt_guard_enabled = 1
                    stream.is_audio = 0
                    stream.state = 0
                    stream.add_type = 0
                    stream.create_time = now_date
                    stream.last_update_time = now_date
                    stream.save()

                    ok, reason = guard.ensure(stream)
                    if ok:
                        from app.analysis.manager import AnalysisManager
                        url = AnalysisManager.build_rtsp_url(stream)
                        StreamModel.objects.filter(pk=stream.pk).update(
                            forward_state=1, pull_stream_url=url[:300])
                        data["added"].append({"index_code": index_code, "nickname": nickname})
                    else:
                        StreamModel.objects.filter(pk=stream.pk).update(
                            forward_state=0, pull_stream_url="")
                        data["failed"].append({"index_code": index_code, "reason": reason})
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})


def api_openGtRefresh(request):
    """手动强制刷新某个广铁流的取流地址（token 换源）。"""
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    data = {}
    if request.method == "POST":
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                from app.integrations.gt_guard import get_guard
                params = f_parsePostParams(request)
                code = str(params.get("code") or "").strip()
                stream = StreamModel.objects.filter(code=code).first()
                if not stream:
                    raise ValueError("视频流不存在")
                guard = get_guard()
                guard.ensure_started()
                ok, reason = guard.refresh(stream)
                if ok:
                    from app.analysis.manager import AnalysisManager
                    url = AnalysisManager.build_rtsp_url(stream)
                    StreamModel.objects.filter(pk=stream.pk).update(
                        forward_state=1, pull_stream_url=url[:300])
                ret = ok
                msg = LANG_VIEWS_T(request, "msg_success") if ok else reason
                data = {"code": code}
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg, "data": data})
