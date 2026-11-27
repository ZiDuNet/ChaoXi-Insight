"""ChaoXi Insight 启动配置 — 所有可配置项均来自 config.json，后台「启动配置」页可编辑。"""
import json
import math
import os

from framework.settings import BASE_DIR


def _resolve_path(path, base=None):
    """相对路径基于项目根目录 BASE_DIR 解析为绝对路径。"""
    base = base or str(BASE_DIR)
    if not path:
        return ""
    p = str(path).strip()
    if not p:
        return ""
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.normpath(os.path.join(base, p.replace("\\", "/")))


def _bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _default_vaapi_device():
    """Pick a render node on Linux so AMD/Intel VAAPI works without config.

    The appliance class this build targets (Ryzen AI MAX+ 395) decodes through
    VCN/VAAPI, not NVDEC.  Leaving the device empty kept ``auto`` on CPU even
    though ``/dev/dri/renderD128`` existed.  Explicit config still wins.
    """
    import glob
    try:
        nodes = sorted(glob.glob("/dev/dri/renderD*"))
    except OSError:
        return ""
    # NVIDIA also creates renderD*, but VAAPI cannot drive it.  Picking that
    # node made the UI show a VAAPI device on a pure CUDA host.
    for node in nodes:
        try:
            with open("/sys/class/drm/%s/device/vendor" % os.path.basename(node)) as handle:
                vendor = handle.read().strip().lower()
        except OSError:
            vendor = ""
        if vendor != "0x10de":
            return node
    return ""


class Config:
    def __init__(self, filepath):
        self.__filepath = filepath
        config_data = None
        for encoding in ["utf-8", "gbk"]:
            try:
                with open(filepath, "r", encoding=encoding) as f:
                    config_data = json.loads(f.read())
                break
            except Exception as e:
                print("Config.__init__() error:%s,encoding=%s|%s" % (str(e), encoding, str(filepath)))

        if not config_data:
            raise Exception("Config.__init__() read %s error" % str(filepath))

        # Removed together with the remote update-check telemetry.
        config_data.pop("isEnableUpdatePopup", None)
        self.__config_data = config_data
        self._apply(config_data)

    def _apply(self, config_data):
        self.__config_data_str = str(config_data)
        base = str(BASE_DIR)

        # —— 基础 ——
        self.safe = config_data.get("safe", "")
        self.internalHost = "127.0.0.1"
        self.externalHost = config_data.get("host", "127.0.0.1")
        self.adminPort = _int(config_data.get("adminPort"), 10001)

        self.logDebug = _bool(config_data.get("logDebug"), False)
        self.wallDebugOverlay = _bool(config_data.get("wallDebugOverlay"), False)
        self.isEnableLoginCaptcha = _bool(config_data.get("isEnableLoginCaptcha"), True)

        self.autoAddStreamProxy = _bool(config_data.get("autoAddStreamProxy"), True)
        self.autoAddStreamProxySleep = _int(config_data.get("autoAddStreamProxySleep"), 15)

        # —— 路径与工具 ——
        self.ffmpeg = str(config_data.get("ffmpeg", "ffmpeg") or "ffmpeg").strip()
        self.fontPath = _resolve_path(config_data.get("fontPath", ""), base)
        self.uploadDir = _resolve_path(config_data.get("uploadDir", "static/upload"), base)
        self.storageDir = _resolve_path(config_data.get("storageDir", "static/storage"), base)

        # —— 流媒体 ZLM ——
        self.mediaHttpPort = _int(config_data.get("mediaHttpPort"), 10002)
        self.mediaRtspPort = _int(config_data.get("mediaRtspPort"), 10554)
        self.mediaRtmpPort = _int(config_data.get("mediaRtmpPort"), 10935)
        self.mediaRtcUdpPort = _int(config_data.get("mediaRtcUdpPort"), 0)
        self.mediaRtcTcpPort = _int(config_data.get("mediaRtcTcpPort"), 0)
        self.mediaEnableRtmp = _bool(config_data.get("mediaEnableRtmp"), True)
        self.mediaEnableRtsp = _bool(config_data.get("mediaEnableRtsp"), True)
        self.mediaEnableHls = _bool(config_data.get("mediaEnableHls"), False)
        self.isEnableMediaProxyRtmp = _bool(config_data.get("isEnableMediaProxyRtmp"), False)
        self.mediaSecret = config_data.get("mediaSecret", "")
        self.mediaPublicBaseUrl = str(config_data.get("mediaPublicBaseUrl") or "").strip().rstrip("/")
        self.mediaStartPath = _resolve_path(config_data.get("mediaStartPath", ""), base)
        self.mediaStartConfigPath = _resolve_path(config_data.get("mediaStartConfigPath", ""), base)
        self.autoStartMedia = _bool(config_data.get("autoStartMedia"), False)

        self.adminHost = "http://" + self.internalHost + ":" + str(self.adminPort)
        self.mediaHttpHost = "http://" + self.internalHost + ":" + str(self.mediaHttpPort)
        # 报警图片要发到钉钉/企业微信，必须给外网客户端一个能访问的地址。
        # 留空时退回 host:adminPort；反向代理/HTTPS 场景应显式填写。
        self.publicBaseUrl = str(config_data.get("publicBaseUrl") or "").strip().rstrip("/")

        # —— 视频分析 ——
        self.analysisTargetFps = _int(config_data.get("analysisTargetFps"), 5)
        self.analysisConfThreshold = _float(config_data.get("analysisConfThreshold"), 0.4)
        self.analysisProcessMode = _int(config_data.get("analysisProcessMode"), 1)
        self.analysisSharedInference = _bool(config_data.get("analysisSharedInference"), True)
        self.analysisInferenceWorkers = max(1, _int(config_data.get("analysisInferenceWorkers"), 2))
        deadline = _float(config_data.get("analysisInferenceDeadlineSec"), 2.0)
        self.analysisInferenceDeadlineSec = max(0.1, deadline) if math.isfinite(deadline) else 2.0
        self.analysisOrtIntraOpThreads = max(1, _int(config_data.get("analysisOrtIntraOpThreads"), 2))
        mode = config_data.get("analysisSchedulerMode", "model_fair")
        self.analysisSchedulerMode = mode if mode in ("frame", "model_fair") else "model_fair"
        self.analysisQueueSize = max(1, _int(config_data.get("analysisQueueSize"), 128))
        self.analysisPerStreamPending = max(1, _int(config_data.get("analysisPerStreamPending"), 4))
        self.analysisWorkerModelCache = max(1, _int(config_data.get("analysisWorkerModelCache"), 8))
        self.analysisIdleUnloadSec = max(0, _int(config_data.get("analysisIdleUnloadSec"), 120))
        replica_wait = _float(config_data.get("analysisReplicaWaitSec"), 2.0)
        self.analysisReplicaWaitSec = max(0.0, replica_wait) if math.isfinite(replica_wait) else 2.0
        self.analysisModelReplicas = max(1, min(8, _int(config_data.get("analysisModelReplicas"), 2)))
        self.analysisMinFreeVramMb = max(0, _int(config_data.get("analysisMinFreeVramMb"), 512))
        cooldown = _float(config_data.get("analysisSpawnCooldownSec"), 5.0)
        self.analysisSpawnCooldownSec = max(0.0, cooldown) if math.isfinite(cooldown) else 5.0
        self.analysisPerWorkerVramMb = max(0, _int(config_data.get("analysisPerWorkerVramMb"), 1024))
        self.analysisBatchSize = max(1, min(32, _int(config_data.get("analysisBatchSize"), 4)))
        self.analysisAutoScale = _bool(config_data.get("analysisAutoScale"), True)
        self.analysisMinWorkers = max(1, _int(config_data.get("analysisMinWorkers"), 1))
        self.analysisMaxVramPercent = max(1, min(99, _int(config_data.get("analysisMaxVramPercent"), 80)))
        self.analysisMaxCpuPercent = max(1, min(99, _int(config_data.get("analysisMaxCpuPercent"), 70)))
        self.analysisMaxMemoryPercent = max(1, min(99, _int(config_data.get("analysisMaxMemoryPercent"), 80)))
        self.analysisScaleDownIdleSec = max(0, _int(config_data.get("analysisScaleDownIdleSec"), 60))
        self.analysisModelIdleUnloadSec = max(0, _int(config_data.get("analysisModelIdleUnloadSec"), 300))
        self.analysisFrameTransport = "jpeg" if config_data.get("analysisFrameTransport") == "jpeg" else "shm"
        # 默认开启：报警先写入本地 spool，由独立消费进程做 LLM 复核与落库。
        # 关闭时流程3 会在分析线程里同步等待 LLM（最长 30s），大并发下会
        # 直接拖垮该路分析帧率。
        self.analysisDurableAlarms = _bool(config_data.get("analysisDurableAlarms"), True)
        self.analysisVaapiDevice = str(config_data.get("analysisVaapiDevice") or "")
        self.analysisVaapiDeviceAuto = not self.analysisVaapiDevice
        if self.analysisVaapiDeviceAuto:
            self.analysisVaapiDevice = _default_vaapi_device()
        # RTSP 断流自动恢复：巡检间隔、卡死判定、失败重试最短间隔。
        self.analysisWatchdogIntervalSec = max(5, _int(config_data.get("analysisWatchdogIntervalSec"), 15))
        self.analysisWatchdogStallSec = max(30, _int(config_data.get("analysisWatchdogStallSec"), 90))
        self.analysisWatchdogRetrySec = max(10, _int(config_data.get("analysisWatchdogRetrySec"), 30))
        self.analysisWatchdogForwardScan = _bool(config_data.get("analysisWatchdogForwardScan"), True)
        # 报警历史保留：0 表示不自动清理。天数与条数可同时生效，谁先命中谁生效。
        self.alarmRetainDays = max(0, _int(config_data.get("alarmRetainDays"), 30))
        self.alarmRetainMax = max(0, _int(config_data.get("alarmRetainMax"), 100000))
        # 未被任何报警引用的证据文件（写盘后落库失败、去重丢弃等）不会命中
        # 上面的历史清理；超过这个时长仍无引用时删除。0 表示关闭。
        self.alarmEvidenceOrphanHours = max(0, _int(config_data.get("alarmEvidenceOrphanHours"), 24))
        # AI 监控（工作流）数据保留：事件、计数、覆盖率、报告各自独立，0 表示不自动清理。
        # 图片证据按“无引用孤儿”回收，因此事件保留期决定证据图的最长生命周期。
        self.workflowJobRetainHours = max(0, _int(config_data.get("workflowJobRetainHours"), 24))
        self.workflowEventRetainDays = max(0, _int(config_data.get("workflowEventRetainDays"), 30))
        self.workflowCountRetainDays = max(0, _int(config_data.get("workflowCountRetainDays"), 90))
        self.workflowCoverageRetainDays = max(0, _int(config_data.get("workflowCoverageRetainDays"), 90))
        self.workflowReportRetainDays = max(0, _int(config_data.get("workflowReportRetainDays"), 365))
        self.workflowAssetOrphanHours = max(0, _int(config_data.get("workflowAssetOrphanHours"), 24))
        self.workflowTrialRetainDays = max(0, _int(config_data.get("workflowTrialRetainDays"), 7))

        # —— 录像 ——
        self.recordingEnabled = _bool(config_data.get("recordingEnabled"), False)
        self.recordingSegmentSeconds = max(60, _int(config_data.get("recordingSegmentSeconds"), 600))
        self.recordingRetainDays = max(0, _int(config_data.get("recordingRetainDays"), 7))
        self.recordingRetainGb = max(0.0, _float(config_data.get("recordingRetainGb"), 0.0))
        self.recordingDiskMaxPercent = max(0, min(99, _int(config_data.get("recordingDiskMaxPercent"), 90)))
        # 事件取证录像（record_enable=2）：短分段环形缓存，报警时无损切片。
        self.recordingEventSegmentSeconds = max(5, _int(config_data.get("recordingEventSegmentSeconds"), 20))
        self.recordingEventBufferSeconds = max(60, _int(config_data.get("recordingEventBufferSeconds"), 600))

        # —— 链路异常通知 ——
        # 某路连续异常超过 60 秒推一次，恢复时再推一次；同一路默认 30 分钟抑制。
        self.streamAlertEnabled = _bool(config_data.get("streamAlertEnabled"), True)
        self.streamAlertRepeatSec = max(60, _int(config_data.get("streamAlertRepeatSec"), 1800))

        # —— GB28181 SIP ——
        __sip = config_data.get("sipServer") or {}
        self.sipServer = {
            "sipServerIp": str(__sip.get("sipServerIp", "127.0.0.1")).strip(),
            "sipServerPort": _int(__sip.get("sipServerPort"), 15060),
            "sipServerNonce": str(__sip.get("sipServerNonce", "")).strip(),
            "sipTransferMode": _int(__sip.get("sipTransferMode"), 0),
            "sipServerId": str(__sip.get("sipServerId", "34020000002000000001")).strip(),
            "sipServerRealm": str(__sip.get("sipServerRealm", "3402000000")).strip(),
            "sipServerPass": str(__sip.get("sipServerPass", "123456")).strip(),
            "sipServerTimeout": _int(__sip.get("sipServerTimeout"), 1800),
            "sipServerExpiry": _int(__sip.get("sipServerExpiry"), 3600),
            "rtpTransferMode": _int(__sip.get("rtpTransferMode"), 0),
            "rtpTransferAudioType": _int(__sip.get("rtpTransferAudioType"), 0),
            "autoInviteAfterRecCateLog": _bool(__sip.get("autoInviteAfterRecCateLog"), True),
            "sipRtpPortMin": max(1024, _int(__sip.get("sipRtpPortMin"), 20002)),
            "sipRtpPortMax": max(1026, _int(__sip.get("sipRtpPortMax"), 30000)),
            "sipDevicePassword": str(__sip.get("sipDevicePassword", "")).strip(),
        }

        self._ensure_storage_dirs()

    def _ensure_storage_dirs(self):
        for d in (self.uploadDir, self.storageDir):
            if d and not os.path.exists(d):
                os.makedirs(d, exist_ok=True)
        self.uploadAlgorithmWeightDir = os.path.join(self.uploadDir, "weight")
        self.uploadAudioDir = os.path.join(self.uploadDir, "audio")
        self.uploadAudioDir_www = "/upload/audio/"

        self.storageTempDir = os.path.join(self.storageDir, "temp")
        self.storageAlarmDir = os.path.join(self.storageDir, "alarm")
        self.storageSnapshotsDir = os.path.join(self.storageDir, "snapshots")
        self.storageRecordDir = os.path.join(self.storageDir, "record")
        for d in (self.storageTempDir, self.storageAlarmDir, self.storageSnapshotsDir, self.storageRecordDir):
            if not os.path.exists(d):
                os.makedirs(d, exist_ok=True)
        self.storageDir_www = "/storage/openAccess?filename="

    def getStr(self):
        return self.__config_data_str

    def to_dict(self):
        """供启动配置页 / API 使用的完整配置快照。"""
        d = dict(self.__config_data)
        d.setdefault("sipServer", {})
        # 布尔/int 与内存态保持一致
        d["host"] = self.externalHost
        d["publicBaseUrl"] = self.publicBaseUrl
        d["autoAddStreamProxy"] = self.autoAddStreamProxy
        d["autoAddStreamProxySleep"] = self.autoAddStreamProxySleep
        d["isEnableLoginCaptcha"] = self.isEnableLoginCaptcha
        d["logDebug"] = self.logDebug
        d["wallDebugOverlay"] = self.wallDebugOverlay
        d["isEnableMediaProxyRtmp"] = self.isEnableMediaProxyRtmp
        d["mediaHttpPort"] = self.mediaHttpPort
        d["mediaRtspPort"] = self.mediaRtspPort
        d["mediaRtmpPort"] = self.mediaRtmpPort
        d["mediaRtcUdpPort"] = self.mediaRtcUdpPort
        d["mediaRtcTcpPort"] = self.mediaRtcTcpPort
        d["mediaEnableRtmp"] = self.mediaEnableRtmp
        d["mediaEnableRtsp"] = self.mediaEnableRtsp
        d["mediaEnableHls"] = self.mediaEnableHls
        d["mediaPublicBaseUrl"] = self.mediaPublicBaseUrl
        d["autoStartMedia"] = self.autoStartMedia
        d["analysisSharedInference"] = self.analysisSharedInference
        d["analysisSchedulerMode"] = self.analysisSchedulerMode
        d["analysisFrameTransport"] = self.analysisFrameTransport
        d["analysisQueueSize"] = self.analysisQueueSize
        d["analysisPerStreamPending"] = self.analysisPerStreamPending
        d["analysisWorkerModelCache"] = self.analysisWorkerModelCache
        d["analysisIdleUnloadSec"] = self.analysisIdleUnloadSec
        d["analysisReplicaWaitSec"] = self.analysisReplicaWaitSec
        d["analysisModelReplicas"] = self.analysisModelReplicas
        d["analysisMinFreeVramMb"] = self.analysisMinFreeVramMb
        d["analysisSpawnCooldownSec"] = self.analysisSpawnCooldownSec
        d["analysisPerWorkerVramMb"] = self.analysisPerWorkerVramMb
        d["analysisBatchSize"] = self.analysisBatchSize
        d["analysisAutoScale"] = self.analysisAutoScale
        d["analysisMinWorkers"] = self.analysisMinWorkers
        d["analysisMaxVramPercent"] = self.analysisMaxVramPercent
        d["analysisMaxCpuPercent"] = self.analysisMaxCpuPercent
        d["analysisMaxMemoryPercent"] = self.analysisMaxMemoryPercent
        d["analysisScaleDownIdleSec"] = self.analysisScaleDownIdleSec
        d["analysisModelIdleUnloadSec"] = self.analysisModelIdleUnloadSec
        d["analysisVaapiDevice"] = self.analysisVaapiDevice
        d["analysisVaapiDeviceSource"] = "auto" if self.analysisVaapiDeviceAuto else "config"
        d["analysisWatchdogIntervalSec"] = self.analysisWatchdogIntervalSec
        d["analysisWatchdogStallSec"] = self.analysisWatchdogStallSec
        d["analysisWatchdogRetrySec"] = self.analysisWatchdogRetrySec
        d["analysisWatchdogForwardScan"] = self.analysisWatchdogForwardScan
        d["analysisDurableAlarms"] = self.analysisDurableAlarms
        d["alarmRetainDays"] = self.alarmRetainDays
        d["alarmRetainMax"] = self.alarmRetainMax
        d["alarmEvidenceOrphanHours"] = self.alarmEvidenceOrphanHours
        d["workflowJobRetainHours"] = self.workflowJobRetainHours
        d["workflowEventRetainDays"] = self.workflowEventRetainDays
        d["workflowCountRetainDays"] = self.workflowCountRetainDays
        d["workflowCoverageRetainDays"] = self.workflowCoverageRetainDays
        d["workflowReportRetainDays"] = self.workflowReportRetainDays
        d["workflowAssetOrphanHours"] = self.workflowAssetOrphanHours
        d["workflowTrialRetainDays"] = self.workflowTrialRetainDays
        d["recordingEnabled"] = self.recordingEnabled
        d["recordingDiskMaxPercent"] = self.recordingDiskMaxPercent
        d["recordingEventSegmentSeconds"] = self.recordingEventSegmentSeconds
        d["recordingEventBufferSeconds"] = self.recordingEventBufferSeconds
        d["streamAlertEnabled"] = self.streamAlertEnabled
        d["streamAlertRepeatSec"] = self.streamAlertRepeatSec
        d["sipServer"] = dict(self.sipServer)
        return d

    def save_from_web(self, params):
        """合并 Web 表单并写回 config.json（保留未在表单中的键）。"""
        data = dict(self.__config_data)
        p = params or {}

        def _set(key, val):
            data[key] = val

        for key in ("safe", "ffmpeg", "mediaSecret", "publicBaseUrl", "mediaPublicBaseUrl"):
            if key in p:
                text = str(p.get(key) or "").strip()
                _set(key, text.rstrip("/") if key.endswith("BaseUrl") else text)
        for key, choices in (("analysisSchedulerMode", ("frame", "model_fair")),
                             ("analysisFrameTransport", ("jpeg", "shm"))):
            if key in p:
                if p[key] not in choices:
                    raise ValueError("无效的分析配置：%s" % key)
                _set(key, p[key])

        if "host" in p:
            _set("host", str(p.get("host") or "").strip())
        if "uploadDir" in p:
            _set("uploadDir", str(p.get("uploadDir") or "").strip())
        if "storageDir" in p:
            _set("storageDir", str(p.get("storageDir") or "").strip())
        if "fontPath" in p:
            _set("fontPath", str(p.get("fontPath") or "").strip())
        if "mediaStartPath" in p:
            _set("mediaStartPath", str(p.get("mediaStartPath") or "").strip())
        if "mediaStartConfigPath" in p:
            _set("mediaStartConfigPath", str(p.get("mediaStartConfigPath") or "").strip())
        if "analysisVaapiDevice" in p:
            _set("analysisVaapiDevice", str(p.get("analysisVaapiDevice") or "").strip())

        int_keys = (
            "adminPort", "mediaHttpPort", "mediaRtspPort", "mediaRtmpPort",
            "mediaRtcUdpPort", "mediaRtcTcpPort",
            "autoAddStreamProxySleep",
            "analysisTargetFps", "analysisProcessMode", "analysisInferenceWorkers",
            "analysisOrtIntraOpThreads", "analysisQueueSize", "analysisPerStreamPending",
            "analysisWorkerModelCache", "analysisIdleUnloadSec", "analysisMinFreeVramMb",
            "analysisPerWorkerVramMb", "analysisBatchSize", "analysisModelReplicas",
            "analysisMinWorkers", "analysisMaxVramPercent", "analysisMaxCpuPercent",
            "analysisMaxMemoryPercent", "analysisScaleDownIdleSec", "analysisModelIdleUnloadSec",
            "analysisWatchdogIntervalSec", "analysisWatchdogStallSec", "analysisWatchdogRetrySec",
            "alarmRetainDays", "alarmRetainMax", "alarmEvidenceOrphanHours",
            "workflowJobRetainHours", "workflowEventRetainDays", "workflowCountRetainDays",
            "workflowCoverageRetainDays", "workflowReportRetainDays",
            "workflowAssetOrphanHours", "workflowTrialRetainDays",
            "recordingSegmentSeconds", "recordingRetainDays",
            "recordingEventSegmentSeconds", "recordingEventBufferSeconds",
            "recordingDiskMaxPercent",
            "streamAlertRepeatSec",
        )
        for key in int_keys:
            if key in p:
                _set(key, _int(p.get(key), data.get(key)))
        if "analysisReplicaWaitSec" in p:
            value = _float(p.get("analysisReplicaWaitSec"), data.get("analysisReplicaWaitSec", 0.6))
            _set("analysisReplicaWaitSec", max(0.0, value) if math.isfinite(value) else 0.6)
        if "analysisSpawnCooldownSec" in p:
            value = _float(p.get("analysisSpawnCooldownSec"), data.get("analysisSpawnCooldownSec", 5.0))
            _set("analysisSpawnCooldownSec", max(0.0, value) if math.isfinite(value) else 5.0)

        float_keys = ("analysisConfThreshold", "analysisInferenceDeadlineSec", "recordingRetainGb")
        for key in float_keys:
            if key in p:
                _set(key, _float(p.get(key), data.get(key)))

        bool_keys = (
            "autoAddStreamProxy", "isEnableLoginCaptcha", "logDebug",
            "wallDebugOverlay",
            "isEnableMediaProxyRtmp", "autoStartMedia",
            "mediaEnableRtmp", "mediaEnableRtsp", "mediaEnableHls",
            "analysisSharedInference", "analysisDurableAlarms", "analysisWatchdogForwardScan",
            "analysisAutoScale",
            "recordingEnabled",
            "streamAlertEnabled",
        )
        for key in bool_keys:
            if key in p:
                _set(key, _bool(p.get(key), _bool(data.get(key))))

        sip = dict(data.get("sipServer") or {})
        sip_map = {
            "sipServerIp": "sipServerIp",
            "sipServerPort": ("sipServerPort", _int),
            "sipServerNonce": "sipServerNonce",
            "sipTransferMode": ("sipTransferMode", _int),
            "sipServerId": "sipServerId",
            "sipServerRealm": "sipServerRealm",
            "sipServerPass": "sipServerPass",
            "sipServerTimeout": ("sipServerTimeout", _int),
            "sipServerExpiry": ("sipServerExpiry", _int),
            "rtpTransferMode": ("rtpTransferMode", _int),
            "rtpTransferAudioType": ("rtpTransferAudioType", _int),
            "autoInviteAfterRecCateLog": ("autoInviteAfterRecCateLog", _bool),
            "sipRtpPortMin": ("sipRtpPortMin", _int),
            "sipRtpPortMax": ("sipRtpPortMax", _int),
            "sipDevicePassword": "sipDevicePassword",
        }
        for param_key, spec in sip_map.items():
            if param_key not in p:
                continue
            if isinstance(spec, tuple):
                sip_key, conv = spec
                sip[sip_key] = conv(p.get(param_key), sip.get(sip_key))
            else:
                sip[spec] = str(p.get(param_key) or "").strip()
        data["sipServer"] = sip
        for _k in ("install", "code", "name", "describe"):
            data.pop(_k, None)

        with open(self.__filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)

        self.__config_data = data
        self._apply(data)
