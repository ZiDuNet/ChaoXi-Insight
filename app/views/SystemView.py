import json
import shutil
import os
import sys
import time
import threading
import subprocess
import tempfile
from app.views.ViewsBase import *
from django.shortcuts import render
from app.utils.OSSystem import OSSystem
from app.utils.GlobalUtils import g_filepath_settings_json, GlobalUtils
from framework.settings import PROJECT_VERSION, PROJECT_FLAG, PROJECT_UA, PROJECT_BUILT, PROJECT_ADMIN_START_TIMESTAMP

def f_readSettings(lang):
    try:
        for encoding in ["utf-8", "gbk"]:
            try:
                with open(g_filepath_settings_json, 'r', encoding=encoding) as f:
                    data = json.load(f)
                # 从 languages 字典中直接获取对应语言的 oem 配置
                languages = data.get("languages", {})
                return languages.get(lang, {}).get("oem", {})
            except Exception as e:
                g_logger.error("f_readSettings() error: %s" % str(e))
        return {}
    except:
        return {}

def f_writeSettings(lang, settings_data):
    for encoding in ["utf-8", "gbk"]:
        try:
            with open(g_filepath_settings_json, 'r', encoding=encoding) as f:
                data = json.load(f)
            
            # 更新 languages 字典中对应语言的 oem 配置
            languages = data.get("languages", {})
            if lang in languages:
                languages[lang]["oem"] = settings_data
            
            with open(g_filepath_settings_json, 'w', encoding=encoding) as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            return True
        except Exception as e:
            g_logger.error("f_writeSettings() error: %s"%str(e))
            continue

def config(request):
    lang = f_parseRequestLang(request)
    branding = f_readSettings(lang)
    cfg = g_config.to_dict()
    context = {
        "config": cfg,
        "branding": branding
    }
    return render(request, 'app/system/config.html', context)


def logs(request):
    return render(request, 'app/system/logs.html', {"log_categories": [
        {"key": "all", "label": "全部"},
        {"key": "sip", "label": "SIP / GB28181"},
        {"key": "api", "label": "接口 / 请求"},
        {"key": "alarm", "label": "报警 / 分析"},
        {"key": "system", "label": "系统 / 其他"},
    ]})


_LOG_CATEGORY_KEYWORDS = {
    "sip": ("sip", "gb28181", "invite", "catalog"),
    "api": ("view.", "api_open", "http/1.1", "request", "response", "url:", "/api/"),
    "alarm": ("alarm", "报警", "analysis.", "pipeline", "inference", "stream_health"),
}


def _log_category_match(category, line):
    if category in (None, "", "all"):
        return True
    lowered = line.lower()
    if category == "system":
        for words in _LOG_CATEGORY_KEYWORDS.values():
            if any(word in lowered for word in words):
                return False
        return True
    return any(word in lowered for word in _LOG_CATEGORY_KEYWORDS.get(category, ()))


def _read_log_tail(path, max_bytes=2 * 1024 * 1024):
    """只读文件尾部，避免日志涨到几百 MB 时把整份读进内存。"""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def api_openNotices(request):
    """右上角通知中心：当前活动的推流/拉流/解码/推理/服务异常。"""
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg})
    try:
        from app.services.notice_center import collect
        data = collect()
    except Exception as error:
        g_logger.exception("通知中心采集失败: %s", error)
        return f_responseJson({"code": 0, "msg": "通知中心暂时不可用"})
    return f_responseJson({
        "code": 1000,
        "msg": LANG_VIEWS_T(request, "msg_success"),
        "data": data,
    })


def api_openLogs(request):
    """只读查看运行日志，按 SIP / 接口 / 报警 / 系统 分类过滤。"""
    if request.method != "GET":
        return f_responseJson({"code": 0, "msg": LANG_VIEWS_T(request, "msg_method_not_supported")})
    __check_ret, __check_msg = f_checkRequestSafe(request)
    if not __check_ret:
        return f_responseJson({"code": 0, "msg": __check_msg})
    params = f_parseGetParams(request)
    category = str(params.get("category") or "all").strip().lower()
    keyword = str(params.get("q") or "").strip()
    level = str(params.get("level") or "").strip().upper()
    try:
        limit = max(20, min(2000, int(params.get("lines") or 300)))
    except (TypeError, ValueError):
        limit = 300

    from django.conf import settings
    import glob
    log_dir = os.path.join(str(settings.BASE_DIR), "log")
    files = sorted(glob.glob(os.path.join(log_dir, "*.log")), key=os.path.getmtime, reverse=True)
    picked = []
    for path in files[:3]:
        picked.extend(_read_log_tail(path))
        if len(picked) >= 4000:
            break
    matched = []
    for line in picked[-8000:]:
        text = line.rstrip("\n")
        if not text:
            continue
        if level and ("[%s]" % level) not in text.upper() and level not in text.upper():
            continue
        if keyword and keyword.lower() not in text.lower():
            continue
        if not _log_category_match(category, text):
            continue
        matched.append(text)
    matched = matched[-limit:]
    return f_responseJson({
        "code": 1000,
        "msg": LANG_VIEWS_T(request, "msg_success"),
        "data": {
            "file": os.path.basename(files[0]) if files else "",
            "category": category,
            "lines": matched,
            "total": len(matched),
        },
    })


def _config_api_payload():
    data = g_config.to_dict()
    # 前端习惯 0/1 开关
    for k in (
        "autoAddStreamProxy", "isEnableLoginCaptcha", "logDebug", "wallDebugOverlay",
        "isEnableMediaProxyRtmp", "autoStartMedia", "analysisSharedInference",
        "analysisDurableAlarms", "recordingEnabled",
        "mediaEnableRtmp", "mediaEnableRtsp", "mediaEnableHls",
        "streamAlertEnabled",
    ):
        if k in data:
            data[k] = 1 if _bool_web(data.get(k)) else 0
    sip = data.get("sipServer") or {}
    if "autoInviteAfterRecCateLog" in sip:
        sip["autoInviteAfterRecCateLog"] = 1 if _bool_web(sip.get("autoInviteAfterRecCateLog")) else 0
    data["sipServer"] = sip
    return data


def _bool_web(v):
    return v is True or v == 1 or str(v).strip().lower() in ("1", "true", "yes")


def api_openConfig(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if request.method == 'GET':
        # 加载配置：同时返回基础配置 + OEM 品牌信息
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                lang = f_parseRequestLang(request)
                branding = f_readSettings(lang)
                data = _config_api_payload()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
                res = {
                    "code": 1000,
                    "msg": msg,
                    "data": data,
                    "config": data,
                    "branding": branding
                }
                g_logger.info("SystemView.openConfig(GET) ok")
                return f_responseJson(res)
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg

    elif request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)

            try:
                before = g_config.to_dict()
                g_config.save_from_web(params)
                notes = GlobalUtils.apply_runtime_config(before)

                ret = True
                msg = LANG_VIEWS_T(request, "syscfg_save_success")
                hint_parts = []
                if "adminPort" in notes:
                    hint_parts.append(LANG_VIEWS_T(request, "syscfg_hint_admin_port"))
                if "logDebug" in notes:
                    hint_parts.append(LANG_VIEWS_T(request, "syscfg_hint_log_debug"))
                if "zlm" in notes:
                    hint_parts.append(LANG_VIEWS_T(request, "syscfg_hint_zlm"))
                after = g_config.to_dict()
                media_changed = any(
                    before.get(key) != after.get(key) for key in (
                        "mediaHttpPort", "mediaRtspPort", "mediaRtmpPort",
                        "mediaRtcUdpPort", "mediaRtcTcpPort", "mediaSecret",
                        "mediaEnableRtmp", "mediaEnableRtsp", "mediaEnableHls",
                    )
                )
                if media_changed:
                    try:
                        from app.services.media_config import sync_zlm_config, restart_media
                        changed = sync_zlm_config()
                        if changed:
                            ok_restart, restart_msg = restart_media()
                            if ok_restart:
                                hint_parts.append("已写入 ZLM config.ini 并重启流媒体服务。")
                            else:
                                hint_parts.append("已写入 ZLM config.ini，但重启流媒体失败：%s" % restart_msg)
                        else:
                            hint_parts.append("未找到可同步的 ZLM config.ini，请检查流媒体配置文件路径。")
                    except Exception as exc:
                        hint_parts.append("ZLM 配置同步失败：%s" % exc)
                if any(before.get(key) != after.get(key) for key in
                       ("analysisSchedulerMode", "analysisFrameTransport", "analysisQueueSize",
                        "analysisPerStreamPending", "analysisWorkerModelCache",
                        "analysisReplicaWaitSec", "analysisModelReplicas", "analysisMinFreeVramMb", "analysisBatchSize",
                        "analysisSpawnCooldownSec", "analysisPerWorkerVramMb",
                        "analysisAutoScale", "analysisMinWorkers", "analysisMaxVramPercent",
                        "analysisMaxCpuPercent", "analysisMaxMemoryPercent",
                        "analysisScaleDownIdleSec", "analysisModelIdleUnloadSec",
                        "analysisDurableAlarms", "analysisWatchdogIntervalSec",
                        "analysisWatchdogStallSec", "analysisWatchdogRetrySec",
                        "analysisWatchdogForwardScan", "analysisVaapiDevice")):
                    hint_parts.append("请重启持有分析任务的进程，使调度、传帧、队列与告警配置一致生效。")
                if hint_parts:
                    msg = msg + " " + " ".join(hint_parts)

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
    g_logger.info("SystemView.openConfig() res: %s" % str(res))
    return f_responseJson(res)

def api_openSaveSettings(request):
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")

    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            params = f_parsePostParams(request)
            g_logger.info("SystemView.openSaveSettings() params: %s" % str(params))

            try:
                lang = f_parseRequestLang(request)

                branding_name = str(params.get("name", "")).strip()
                branding_welcome = str(params.get("welcome", "")).strip()
                branding_logo_url = str(params.get("logo_url", "")).strip()
                branding_bottom_name = str(params.get("bottom_name", "")).strip()
                branding_author = str(params.get("author", "")).strip()
                branding_author_link = str(params.get("author_link", "")).strip()
                branding_check_version_download_url = str(params.get("check_version_download_url", "")).strip()
                branding_is_show_author = params.get("is_show_author", False)
                if isinstance(branding_is_show_author, str):
                    branding_is_show_author = branding_is_show_author.lower() in ['true', '1', 'yes']
                branding_site_title = str(params.get("site_title", "")).strip()
                branding_player_watermark = str(params.get("player_watermark", "")).strip()
                branding_default_protocol = str(params.get("default_protocol", "")).strip().lower()
                if branding_default_protocol not in (
                        "", "auto", "ws_mp4", "http_mp4", "ws_flv", "http_flv"):
                    branding_default_protocol = ""
                branding_video_scale = str(params.get("video_scale", "")).strip().lower()
                if branding_video_scale not in ("", "contain", "stretch"):
                    branding_video_scale = ""

                settings_data = {
                    "name": branding_name,
                    "site_title": branding_site_title,
                    "welcome": branding_welcome,
                    "logo_url": branding_logo_url,
                    "bottom_name": branding_bottom_name,
                    "player_watermark": branding_player_watermark,
                    "default_protocol": branding_default_protocol,
                    "video_scale": branding_video_scale,
                    "is_show_author": branding_is_show_author,
                    "author": branding_author,
                    "author_link": branding_author_link,
                    "check_version_download_url": branding_check_version_download_url
                }

                f_writeSettings(lang, settings_data)
                ret = True
                msg = LANG_VIEWS_T(request, "syscfg_save_oem_success")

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
    g_logger.info("SystemView.openSaveSettings() res: %s" % str(res))
    return f_responseJson(res)

def api_openExportLogs(request):
    # 导出日志
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    info = {

    }
    request_ip = f_parseRequestIp(request)
    lang = f_parseRequestLang(request)

    export_dir = None
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                params = f_parsePostParams(request)
                g_logger.info("SystemView.openExportLogs() params:%s" % str(params))

                g_gb28181SipServer.log_status()
                run_errors = []

                # 导出外层文件夹
                export_dirname = "logs%s-%s-%s" % (PROJECT_VERSION, PROJECT_FLAG, datetime.now().strftime("%Y%m%d%H%M%S"))
                export_dir = os.path.join(g_config.storageTempDir, export_dirname)
                export_filename = "%s.xclogs" % export_dirname
                export_filepath = os.path.join(g_config.storageTempDir, export_filename)

                if not os.path.exists(export_dir):
                    os.makedirs(export_dir)

                osSystem = OSSystem()


                try:
                    # 压缩log文件夹->log.tar
                    log_dir = os.path.join(BASE_DIR, "log")
                    if os.path.exists(log_dir):
                        log_tar_filepath = os.path.join(export_dir, "log")
                        shutil.make_archive(log_tar_filepath, 'tar', log_dir)
                except Exception as e:
                    run_errors.append("export log error:%s" % str(e))

                # 写入config.json, settings.json
                if os.path.exists(g_filepath_config_json):
                    dst = os.path.join(export_dir, "config.json")
                    shutil.copyfile(g_filepath_config_json, dst)

                if os.path.exists(g_filepath_settings_json):
                    dst = os.path.join(export_dir, "settings.json")
                    shutil.copyfile(g_filepath_settings_json, dst)


                if os.path.exists(g_config.mediaStartConfigPath):
                    dst = os.path.join(export_dir, "config.ini")
                    shutil.copyfile(g_config.mediaStartConfigPath, dst)

                allowed_hosts_src = os.path.join(BASE_DIR, ".allowed_hosts")
                if os.path.exists(allowed_hosts_src):
                    allowed_hosts_dst = os.path.join(export_dir, ".allowed_hosts")
                    shutil.copyfile(allowed_hosts_src, allowed_hosts_dst)


                # 写入env.txt
                export_filepath_env = os.path.join(export_dir, "env.txt")
                env_f = open(export_filepath_env, 'w', encoding="utf-8")
                env_f.write("name=%s\n" % PROJECT_UA)
                env_f.write("built=%s\n" % PROJECT_BUILT)
                env_f.write("version=%s\n" % PROJECT_VERSION)
                env_f.write("flag=%s\n" % PROJECT_FLAG)
                env_f.write("log_filename=%s\n" % export_filename)
                env_f.write("app_start_date=%s\n" % datetime.fromtimestamp(PROJECT_ADMIN_START_TIMESTAMP).strftime('%Y-%m-%d %H:%M'))
                env_f.write("current_date=%s\n" % datetime.now().strftime('%Y-%m-%d %H:%M'))
                env_f.write("system=%s\n" % osSystem.getSystemName())
                env_f.write("machine=%s\n" % osSystem.getMachineNode())
                env_f.write("uname_a=%s\n" % osSystem.getMachineUnameA())
                env_f.write("zlm.threadsLoad=%s\n" % str(g_zlm.getThreadsLoad()))
                env_f.write("cpu=%s\n" % osSystem.getMachineCpu())
                env_f.write("nvidia=%s\n" % osSystem.getMachineNvidia())
                env_f.write("ascend=%s\n" % osSystem.getMachineAscend())
                env_f.write("rknpu=%s\n" % osSystem.getMachineRknpu())
                env_f.write("os=%s\n" % str(osSystem.getOSInfo()))
                env_f.write("os_release=%s\n" % osSystem.getMachineOsRelease())
                env_f.write("lscpu=%s\n" % osSystem.getMachineLsCpu())
                env_f.close()

                # 写入online.txt
                export_filepath_online = os.path.join(export_dir, "online.txt")
                online_f = open(export_filepath_online, 'w', encoding="utf-8")
                run_info = {}
                for k, v in run_info.items():
                    online_f.write("%s=%s\n" % (str(k), str(v)))

                online_f.write("av_log=%s\n" % str(g_database.select("select * from av_log order by id desc limit 100")))
                online_f.write("run_errors=%s\n" % str(run_errors))
                online_f.close()

                # 压缩导出文件夹
                shutil.make_archive(export_filepath.replace(".xclogs", ""), 'tar', export_dir)
                # 重命名为 .xclogs
                tar_filepath = export_filepath.replace(".xclogs", ".tar")
                if os.path.exists(tar_filepath):
                    shutil.move(tar_filepath, export_filepath)

                info["export_filename"] = export_filename
                ret = True
                msg = LANG_VIEWS_T(request, "syscfg_export_log_success")
            except Exception as e:
                msg = str(e)
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    g_logger.info("export_dir=%s" % str(export_dir))
    if export_dir:
        try:
            if os.path.exists(export_dir):
                shutil.rmtree(export_dir)
        except Exception as e:
            g_logger.error("e=%s" % str(e))

    res = {
        "code": 1000 if ret else 0,
        "msg": msg,
        "info": info
    }
    g_logger.info("SystemView.openExportLogs() res:%s" % str(res))
    return f_responseJson(res)


def api_openRestart(request):
    """重启服务软件（2026-10-11 新增）。

    流程：
    1. 先分离拉起一个守护进程（server_restarter.py），负责在端口下线后观察
       服务是否自行恢复，超时未恢复则按当前启动命令重新拉起；
    2. 本进程延迟 ~1 秒退出：先干净停掉所有布控分析子进程，再以退出码 3 结束
       （runserver autoreloader 约定：子进程退出码 3 → 父进程自动重载工作进程）。
    浏览器端收到响应后轮询首页，服务恢复即自动刷新。
    """
    ret = False
    msg = LANG_VIEWS_T(request, "msg_unknown_error")
    if request.method == 'POST':
        __check_ret, __check_msg = f_checkRequestSafe(request)
        if __check_ret:
            try:
                if getattr(sys, "frozen", False):
                    return f_responseJson({"code": 0, "msg": "打包运行模式下请在服务器上手动重启软件"})
                if os.environ.get("INVOCATION_ID"):
                    return f_responseJson({
                        "code": 0,
                        "msg": "systemd 管理模式下请执行 systemctl restart chaoxi-insight-web，避免与守护进程重复拉起",
                    })

                # 1) 解析服务端口（优先当前请求 host，兜底 10001）
                port = 0
                try:
                    host = request.get_host()
                    if ":" in host:
                        port = int(host.rsplit(":", 1)[1])
                except Exception:
                    port = 0
                if not port:
                    port = 10001

                socket_owned = bool(os.environ.get("CHAOXI_ANALYSIS_SOCKET"))
                # In production the web process is only a proxy.  Use the
                # launcher so a restart keeps the role instead of falling back
                # to an all-in-one owner.
                if socket_owned:
                    argv = [os.path.join(str(BASE_DIR), "deploy", "ubuntu", "run.sh"), "web"]
                else:
                    argv = [sys.executable] + [str(a) for a in sys.argv]

                # 3) 启动规格写临时文件（避免命令行转义问题）
                spec = {"argv": argv, "cwd": str(BASE_DIR)}
                fd, spec_path = tempfile.mkstemp(prefix="chaoxi_insight_restart_", suffix=".json")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(spec, f)

                # 4) 分离拉起守护进程：等下线(30s) → 观察自恢复(25s) → 未恢复则拉起
                helper = os.path.join(str(BASE_DIR), "app", "utils", "server_restarter.py")
                popen_kwargs = {
                    "cwd": str(BASE_DIR),
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
                else:
                    popen_kwargs["start_new_session"] = True
                subprocess.Popen(
                    [sys.executable, helper, str(port), "30", "25", spec_path],
                    **popen_kwargs
                )

                # 5) 延迟退出：仅本地 owner 停止布控子进程，再 os._exit(3)
                def _do_exit():
                    try:
                        if not socket_owned:
                            from app.analysis.manager import AnalysisManager
                            if AnalysisManager._instance is not None:
                                AnalysisManager._instance.shutdown()
                    except Exception:
                        pass
                    time.sleep(0.3)
                    os._exit(3)

                threading.Timer(1.0, _do_exit).start()
                ret = True
                msg = LANG_VIEWS_T(request, "msg_success")
                g_logger.info("SystemView.api_openRestart() 重启已受理 port=%s argv=%s" % (port, argv))
            except Exception as e:
                msg = str(e)
                g_logger.error("SystemView.api_openRestart() error:%s" % str(e))
        else:
            msg = __check_msg
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")
    return f_responseJson({"code": 1000 if ret else 0, "msg": msg})
