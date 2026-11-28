from django.urls import path
from django.views.generic import RedirectView
from django.views.decorators.csrf import csrf_exempt
from django.http import FileResponse
from pathlib import Path as _FavPath
from .views import UserView
from .views import IndexView
from .views import SystemView
from .views import StreamView
from .views import StatView
from .views import InnerlView
from .views import NvrView
from .views import StorageView
from .views import VersionView
from .views import AnalysisView
from .views import AlgorithmView
from .views import SmallModelView
from .views import LLMView
from .views import AlarmView
from .views import NotificationView
from .views import ControlView
from .views import PreviewView
from .workflows import views as WorkflowView
from .workflows.compat import api as CompatApi
from .workflows.compat.login import login as CompatLogin
from .workflows.edge_api import api as EdgeApi
from .workflows.device_api import api as DeviceApi
from .workflows.metrics_api import view as WorkflowMetrics

app_name = 'app'

urlpatterns = [
    path('workflow/', WorkflowView.page),
    path('workflow/index', WorkflowView.page),
    path('workflow/editor', WorkflowView.page),
    path('workflow/canvas', WorkflowView.page),
    path('console', WorkflowView.console),
    path('console/', WorkflowView.console),
    path('gtw/cwai/<path:endpoint>', CompatApi),
    path('gtw/adm/login/doLogin', CompatLogin),
    path('workflow/edge/api', EdgeApi),
    path('workflow/metrics', WorkflowMetrics),
    path('device/openApi', DeviceApi),
    path('workflow/bindings', WorkflowView.page),
    path('workflow/events', WorkflowView.page),
    path('workflow/agent', WorkflowView.page),
    path('workflow/reports', WorkflowView.page),
    path('workflow/samples', WorkflowView.page),
    path('workflow/integrations', WorkflowView.page),
    path('workflow/api', WorkflowView.api),
    path('workflow/events/export', WorkflowView.export_events),
    path('workflow/trial', WorkflowView.trial_upload),
    path('workflow/debug', WorkflowView.debug),
    path('workflow/debug/image/<str:token>', WorkflowView.debug_image),
    path('workflow/image/<uuid:asset_id>', WorkflowView.image),
    path('workflow/dataset/<int:dataset_id>/archive', WorkflowView.dataset_archive),
    path('workflow/dataset/<int:version_id>', WorkflowView.export_file),
    # 主页功能
    path('', IndexView.index),
    path('setup/index', RedirectView.as_view(url='/stream/index', permanent=False)),
    path('index/openIndex', IndexView.api_openIndex),
    path('index/openGpuInfo', IndexView.api_openGpuInfo),
    path('index/openMediaStatus', IndexView.api_openMediaStatus),
    path('index/openMediaControl', IndexView.api_openMediaControl),
    path('index/openHealth', IndexView.api_openHealth),
    path('index/openLoad', IndexView.api_openLoad),
    path('index/openTopMetrics', IndexView.api_openTopMetrics),
    path('forbidden', IndexView.forbidden),
    path('index/openSwitchLang', IndexView.api_openSwitchLang),

    # 登陆退出
    path('user/openCaptcha', UserView.api_openCaptcha),
    path('login', UserView.login),
    path('logout', UserView.logout),

    # 用户管理
    path('user/index', UserView.index),
    path('user/openIndex', UserView.api_openIndex),
    path('user/openAdd', UserView.api_openAdd),
    path('user/openEdit', UserView.api_openEdit),
    path('user/openInfo', UserView.api_openInfo),
    path('user/openDel', UserView.api_openDel),

    # 视频流功能
    path('stream/online', StreamView.online),
    path('stream/wall', StreamView.wall),
    path('stream/openWall', StreamView.api_openWall),
    path('stream/index', StreamView.index),
    path('stream/openIndex', StreamView.api_openIndex),
    path('stream/openRuntimeStatus', StreamView.api_openRuntimeStatus),
    path('stream/openSelfTest', StreamView.api_openSelfTest),
    path('stream/openCameraGroups', StreamView.api_openCameraGroups),
    path('stream/openCameraGroupAction', StreamView.api_openCameraGroupAction),
    path('stream/openHandleAllStreamProxy', StreamView.api_openHandleAllStreamProxy),
    path('stream/openMigrateDecoders', StreamView.api_openMigrateDecoders),
    path('stream/openImportFile', StreamView.api_openImportFile),
    path('stream/openExportFile', StreamView.api_openExportFile),
    path('stream/openAddContext', StreamView.api_openAddContext),
    path('stream/openAdd', StreamView.api_openAdd),
    path('stream/openEditContext', StreamView.api_openEditContext),
    path('stream/openStreamByAppAndName', StreamView.api_openStreamByAppAndName),
    path('stream/openMediaStatus', StreamView.api_openMediaStatus),
    path('stream/openEdit', StreamView.api_openEdit),
    path('stream/openDel', StreamView.api_openDel),
    path('stream/openPtz', StreamView.api_openPtz),
    path('stream/openPlayer', StreamView.api_openPlayer),
    path('stream/player', StreamView.player),
    path('stream/live', PreviewView.preview_page),
    path('stream/openPreviewOptions', PreviewView.api_openPreviewOptions),
    path('stream/openPreviewStart', PreviewView.api_openPreviewStart),
    path('stream/openPreviewPoll', PreviewView.api_openPreviewPoll),
    path('stream/openPreviewStream', PreviewView.api_openPreviewStream),
    path('stream/openPreviewStop', PreviewView.api_openPreviewStop),
    path('stream/openDecoderCapabilities', StreamView.api_openDecoderCapabilities),
    path('stream/openAddStreamProxy', StreamView.api_openAddStreamProxy),
    path('stream/openDelStreamProxy', StreamView.api_openDelStreamProxy),
    path('media/zlmedia/<path:path>', StreamView.media_proxy),
    path('open/getAllStreamData', StreamView.api_openGetAllStreamData),
    path('open/getStatisticsStream', StreamView.api_openGetStatisticsStream),
    path('version/openCheckVersion', VersionView.api_openCheckVersion),
    path('version/index', VersionView.index),

    # 被内部模块调用接口（ZLMediaKit 回调，CSRF 豁免）
    path('inner/on_media_update_stream', csrf_exempt(InnerlView.api_on_media_update_stream)),
    path('inner/on_media_delete_stream', csrf_exempt(InnerlView.api_on_media_delete_stream)),
    path('inner/on_publish', csrf_exempt(InnerlView.api_on_publish)),
    path('inner/on_stream_not_found', csrf_exempt(InnerlView.api_on_stream_not_found)),

    # 系统功能
    path('system/config', SystemView.config),
    path('system/logs', SystemView.logs),
    path('system/openLogs', SystemView.api_openLogs),
    path('system/openNotices', SystemView.api_openNotices),
    path('system/openConfig', SystemView.api_openConfig),
    path('system/openSaveSettings', SystemView.api_openSaveSettings),
    path('system/settings', RedirectView.as_view(url='/', permanent=False)),
    path('system/openExportLogs', SystemView.api_openExportLogs),
    path('system/openRestart', SystemView.api_openRestart),

    # 浏览器默认请求的站点图标（每个标签页都要有 ico）
    # 直接在站点根路径吐出 ico 文件（不走 302）：Chrome/Edge 对 /favicon.ico 有特殊信任，
    # 且可绕过浏览器对旧地址的 favicon 死缓存
    path('favicon.ico', lambda r: FileResponse(
        open(_FavPath(__file__).resolve().parent.parent / 'static' / 'images' / 'favicon.ico', 'rb'),
        content_type='image/x-icon',
        headers={'Cache-Control': 'public, max-age=3600'},
    )),

    # NVR/录像
    path('record/index', NvrView.record_index),
    path('nvr/openVideoIsRecording', NvrView.api_openVideoIsRecording),
    path('nvr/openStartRecordVideo', NvrView.api_openStartRecordVideo),
    path('nvr/openStopRecordVideo', NvrView.api_openStopRecordVideo),
    path('nvr/openSnapShot', NvrView.api_openSnapShot),
    path('nvr/openSnap', NvrView.api_openSnap),
    path('nvr/openRecordIndex', NvrView.api_openRecordIndex),
    path('nvr/openRecordFile', NvrView.api_openRecordFile),
    path('nvr/openRecordDel', NvrView.api_openRecordDel),

    path('stream/openOnvifDiscover', StreamView.api_openOnvifDiscover),
    path('stream/openOnvifProbe', StreamView.api_openOnvifProbe),
    path('stream/openGtRegions', StreamView.api_openGtRegions),
    path('stream/openGtCameras', StreamView.api_openGtCameras),
    path('stream/openGtAdd', StreamView.api_openGtAdd),
    path('stream/openGtRefresh', StreamView.api_openGtRefresh),

    # 存储 存根接口（原 Storage 模块已移除，保留路由以兼容前端模板）
    path('storage/openInfo', StorageView.api_openInfo),
    path('storage/openDownload', StorageView.api_openDownload),

    # 系统授权（已移除）

    # 布控管理
    path('control/index', ControlView.control_index),
    path('control/openIndex', ControlView.control_openIndex),
    path('control/openPageData', ControlView.control_openPageData),
    path('control/openAdd', ControlView.control_openAdd),
    path('control/openEdit', ControlView.control_openEdit),
    path('control/openDel', ControlView.control_openDel),
    path('control/openBatchDel', ControlView.control_openBatchDel),
    path('control/openToggleZone', ControlView.control_openToggleZone),
    path('control/openBatchAnalysis', ControlView.control_openBatchAnalysis),
    path('control/openRecentAlarms', ControlView.control_openRecentAlarms),
    path('zone/index', RedirectView.as_view(url='/control/index', permanent=False)),
    # 旧 /zone/* API 别名（POST 与带参 GET 不可仅用 RedirectView）
    path('zone/openIndex', ControlView.control_openIndex),
    path('zone/openPageData', ControlView.control_openPageData),
    path('zone/openAdd', ControlView.control_openAdd),
    path('zone/openEdit', ControlView.control_openEdit),
    path('zone/openDel', ControlView.control_openDel),
    path('zone/openRecentAlarms', ControlView.control_openRecentAlarms),

    # 报警管理
    path('alarm/index', AlarmView.index),
    path('alarm/notifications', NotificationView.notification_index),
    path('alarm/dashboard', AlarmView.dashboard),
    path('alarm/openStats', AlarmView.api_openStats),
    path('alarm/openIndex', AnalysisView.alarm_openIndex),
    path('alarm/openExport', AnalysisView.alarm_openExport),
    path('alarm/openRetentionStatus', AnalysisView.alarm_openRetentionStatus),
    path('stat/openTraffic', StatView.api_openTraffic),
    path('stat/openTrafficExport', StatView.api_openTrafficExport),
    path('alarm/openEvidence', AnalysisView.alarm_openEvidence),
    path('alarm/openPublicEvidence', AnalysisView.alarm_openPublicEvidence),
    path('alarm/openRecordings', AnalysisView.alarm_openRecordings),
    path('alarm/openClipPrepare', AnalysisView.alarm_openClipPrepare),
    path('alarm/openClip', AnalysisView.alarm_openClip),
    path('alarm/openPublicClip', AnalysisView.alarm_openPublicClip),
    path('alarm/openReview', AnalysisView.alarm_openReview),
    path('alarm/openRetryDelivery', AnalysisView.alarm_openRetryDelivery),
    path('alarm/openDel', AnalysisView.alarm_openDel),
    path('alarm/openBatchDel', AnalysisView.alarm_openBatchDel),
    path('alarm/openClearAlarms', AnalysisView.alarm_openClearAlarms),
    path('alarm/openNotificationChannels', NotificationView.api_openNotificationChannels),
    path('alarm/openNotificationTest', NotificationView.api_openNotificationTest),
    path('alarm/openNotificationDeliveries', NotificationView.api_openNotificationDeliveries),
    path('alarm/openNotificationRetry', NotificationView.api_openNotificationRetry),

    path('analysis/openStatus', AnalysisView.analysis_openStatus),
    path('analysis/openMetrics', AnalysisView.analysis_openMetrics),
    path('analysis/openStart', AnalysisView.analysis_openStart),
    path('analysis/openStop', AnalysisView.analysis_openStop),
    path('analysis/openReloadZones', AnalysisView.analysis_openReloadZones),
    path('analysis/openUpdateInferenceConfig', AnalysisView.analysis_openUpdateInferenceConfig),
    path('analysis/openToggleAlgoInstance', AnalysisView.analysis_openToggleAlgoInstance),
    path('analysis/openRestartAlgoInstance', AnalysisView.analysis_openRestartAlgoInstance),
    path('analysis/openRestartInferencePool', AnalysisView.analysis_openRestartInferencePool),

    # 小模型管理（原算法模型 CRUD）
    path('smallmodel/index', SmallModelView.smallmodel_index),
    path('smallmodel/test', SmallModelView.smallmodel_test),
    path('smallmodel/openIndex', SmallModelView.smallmodel_openIndex),
    path('smallmodel/openDetail', SmallModelView.smallmodel_openDetail),
    path('smallmodel/openTestStart', SmallModelView.smallmodel_openTestStart),
    path('smallmodel/openTestStatus', SmallModelView.smallmodel_openTestStatus),
    path('smallmodel/openTestOutput', SmallModelView.smallmodel_openTestOutput),
    path('smallmodel/openTestClearTemp', SmallModelView.smallmodel_openTestClearTemp),
    path('smallmodel/openAdd', SmallModelView.smallmodel_openAdd),
    path('smallmodel/openEdit', SmallModelView.smallmodel_openEdit),
    path('smallmodel/openRevisions', SmallModelView.smallmodel_openRevisions),
    path('smallmodel/openRollback', SmallModelView.smallmodel_openRollback),
    path('smallmodel/openDel', SmallModelView.smallmodel_openDel),
    path('smallmodel/openUploadModel', SmallModelView.smallmodel_openUploadModel),
    path('smallmodel/openProbe', SmallModelView.smallmodel_openProbe),
    path('smallmodel/openEngines', SmallModelView.smallmodel_openEngines),
    path('smallmodel/openDetectors', SmallModelView.smallmodel_openDetectors),
    path('smallmodel/openExportDynamic', SmallModelView.smallmodel_openExportDynamic),
    path('smallmodel/openSetActive', SmallModelView.smallmodel_openSetActive),
    path('smallmodel/openAssignStreams', SmallModelView.smallmodel_openAssignStreams),

    # 算法管理（业务逻辑：小模型/大模型 + 后处理）
    path('algorithm/index', AlgorithmView.algorithm_index),
    path('algorithm/openIndex', AlgorithmView.algorithm_openIndex),
    path('algorithm/openCheckModels', AlgorithmView.algorithm_openCheckModels),
    path('algorithm/openOptions', AlgorithmView.algorithm_openOptions),
    path('algorithm/openAdd', AlgorithmView.algorithm_openAdd),
    path('algorithm/openEdit', AlgorithmView.algorithm_openEdit),
    path('algorithm/openDel', AlgorithmView.algorithm_openDel),
    path('algorithm/openBatchDel', AlgorithmView.algorithm_openBatchDel),
    path('algorithm/openAssignContext', AlgorithmView.algorithm_openAssignContext),
    path('algorithm/openAssignZones', AlgorithmView.algorithm_openAssignZones),

    # 大模型管理
    path('llm/index', LLMView.index),
    path('llm/test', LLMView.test),
    path('llm/openIndex', LLMView.api_openIndex),
    path('llm/openAdd', LLMView.api_openAdd),
    path('llm/openEdit', LLMView.api_openEdit),
    path('llm/openInfo', LLMView.api_openInfo),
    path('llm/openDel', LLMView.api_openDel),
    path('llm/openTest', csrf_exempt(LLMView.api_openTest)),
]
