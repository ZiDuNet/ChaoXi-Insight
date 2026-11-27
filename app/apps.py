import os
import sys

from django.apps import AppConfig


class AppConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'app'

    def ready(self):
        # Django runserver 默认带 StatReloader 会启动两个进程：
        #   - 主进程（reloader，RUN_MAIN 未设置）：只负责监听文件变化重启子进程
        #   - 子进程（RUN_MAIN=true）：真正处理 HTTP 请求、运行 AnalysisManager
        # AnalysisManager、推理池等单例资源只能在子进程初始化一次，
        # 否则两个进程会重复启动 pipeline / 推理 worker，互相冲突（端口占用、队列不共享、状态错乱）。
        is_main_worker = (os.environ.get("RUN_MAIN") == "true"
                          or "runserver" not in sys.argv
                          or "--noreload" in sys.argv)
        # SQLite 优化：每个新连接执行 PRAGMA
        # - busy_timeout=5000：写冲突等 5s 而非立即报错
        # - cache_size=-8192：每连接最多约 8MB 页缓存
        # - temp_store=MEMORY：临时表用内存
        from django.db.backends.signals import connection_created

        def _setup_sqlite_pragma(sender, connection, **kwargs):
            if connection.vendor != 'sqlite':
                return
            with connection.cursor() as cur:
                cur.execute('PRAGMA busy_timeout=15000;')
                cur.execute('PRAGMA cache_size=-8192;')
                cur.execute('PRAGMA temp_store=MEMORY;')
                cur.execute('PRAGMA mmap_size=268435456;')
                # WAL 让 Web 读与分析进程写可以并行，避免双进程部署时
                # 页面查询被告警写入长时间阻塞。NORMAL 在 WAL 下已足够安全。
                try:
                    cur.execute('PRAGMA journal_mode=WAL;')
                except Exception:
                    pass
                try:
                    cur.execute('PRAGMA synchronous=NORMAL;')
                except Exception:
                    pass
                try:
                    cur.execute('PRAGMA wal_autocheckpoint=1000;')
                except Exception:
                    pass

        connection_created.connect(_setup_sqlite_pragma)

        # ``db_bootstrap`` 可能在数据库还不存在时运行，由它自己负责建库、
        # 迁移和种子数据；``platform_check`` 用于安装期/容器启动前探测硬件。
        # 两者都不应触发 schema upgrade 或任何运行时服务。
        if "db_bootstrap" in sys.argv or "platform_check" in sys.argv:
            return

        from app.utils.schema_upgrade import (
            ensure_alarm_columns, ensure_alarm_delivery, ensure_camera_group_schema,
            ensure_guangtie_columns, ensure_model_revisions, ensure_notification_schema,
            ensure_stream_analysis_columns, ensure_stream_notification_channels,
            prune_orphan_alarm_children,
        )
        # Must run before any schema_editor: Django validates every foreign key
        # on editor exit, so inherited orphan rows would abort startup.
        prune_orphan_alarm_children()
        ensure_alarm_columns()
        ensure_alarm_delivery()
        ensure_stream_analysis_columns()
        ensure_guangtie_columns()
        ensure_model_revisions()
        ensure_camera_group_schema()
        ensure_stream_notification_channels()
        ensure_notification_schema()

        if "av_algorithm" in self._existing_tables():
            self._upgrade_and_seed()

        from app.runtime_bootstrap import resolve_bootstrap
        decision = resolve_bootstrap(sys.argv, os.environ, main_worker=is_main_worker)
        if not decision.start_web_services:
            return
        import threading
        threading.Thread(target=self._bootstrap_services, args=(decision,),
                         name="app-bootstrap", daemon=True).start()

    @staticmethod
    def _existing_tables():
        from django.db import connection
        return connection.introspection.table_names()

    @staticmethod
    def _upgrade_and_seed():
        try:
            from app.utils.schema_upgrade import ensure_biz_algorithm_line_count_columns
            ensure_biz_algorithm_line_count_columns()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("schema upgrade: %s", e)

        try:
            from app.utils.schema_upgrade import ensure_biz_algorithm_domain_column
            ensure_biz_algorithm_domain_column()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("schema upgrade domain: %s", e)

        try:
            from app.utils.schema_upgrade import ensure_zone_absence_threshold_column
            ensure_zone_absence_threshold_column()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("schema upgrade: %s", e)

        try:
            from app.utils.schema_upgrade import ensure_counting_schema
            ensure_counting_schema()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("schema upgrade counting: %s", e)

        try:
            from app.utils.seed_defaults import ensure_default_dfine_models
            ensure_default_dfine_models()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("seed_default_dfine_models: %s", e)

        try:
            from app.utils.seed_defaults import upgrade_dfine_labels_to_chinese
            upgrade_dfine_labels_to_chinese()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("upgrade_dfine_labels_to_chinese: %s", e)

        try:
            from app.utils.seed_defaults import upgrade_dfine_biz_target_labels
            upgrade_dfine_biz_target_labels()
        except Exception as e:
            import logging
            logging.getLogger("app.bootstrap").warning("upgrade_dfine_biz_target_labels: %s", e)

    def _bootstrap_services(self, decision):
        import logging
        from django.db import close_old_connections
        from app.bootstrap import bootstrap_media
        from app.runtime_bootstrap import acquire_bootstrap_lock
        from app.recording.manager import get_recording_manager
        from app.utils.GlobalUtils import GlobalUtils, g_config, g_gb28181SipServer
        from app.utils.LanguageUtils import GSettingsLangDefault
        from app.utils.MediaServerManager import get_media_server_manager

        logger = logging.getLogger("app.bootstrap")
        logger.info("runtime role=%s web=%s analysis_owner=%s (%s)", decision.mode,
                    decision.start_web_services, decision.local_analysis_owner, decision.reason)
        lock_handle = acquire_bootstrap_lock()
        if lock_handle is None:
            logger.info("Web service bootstrap already owned by another process")
            return
        # Keep the lease open for the lifetime of this process.  A web worker
        # that loses ownership must not start SIP/ZLM a second time.
        self._bootstrap_lock = lock_handle
        try:
            if decision.local_analysis_owner:
                try:
                    from app.workflows.workers import start as start_workflow_workers

                    start_workflow_workers()
                except Exception:
                    logger.exception("workflow workers failed to start")
            if decision.start_alarm_services:
                from app.services.alarm_delivery import start_alarm_delivery
                start_alarm_delivery()
                from app.services.alarm_retention import start_retention
                start_retention()
                from app.services.counting_service import start_flusher
                start_flusher()
                from app.services.runtime_status import start_sampler
                start_sampler()
                from app.services.stream_health_alerts import start_monitor
                start_monitor()
            if g_config.analysisDurableAlarms and decision.start_alarm_services:
                from app.services.alarm_consumer import get_alarm_consumer
                try:
                    get_alarm_consumer()
                except Exception:
                    logger.exception("Alarm queue recovery failed")
            try:
                g_gb28181SipServer.start()
            except OSError:
                logger.exception("GB28181 listener failed to start")
            bootstrap_media(
                g_config, get_media_server_manager(),
                lambda: GlobalUtils.addAllStreamProxy(lang=GSettingsLangDefault),
                get_recording_manager,
            )
            if decision.local_analysis_owner:
                try:
                    # A replaced dev runtime (or a killed appliance process)
                    # leaves spawn children behind; they keep ffmpeg decoders
                    # and CUDA contexts alive. Reclaim them before starting the
                    # new generation so restarts do not accumulate memory.
                    from app.analysis.runtime_guard import cleanup_stale_rings, reap_orphans
                    reaped = reap_orphans()
                    if reaped:
                        logger.warning("回收上一代遗留分析进程 %d 个", reaped)
                    cleanup_stale_rings()
                except Exception:
                    logger.exception("reap orphan analysis workers failed")
                try:
                    from app.analysis import watchdog
                    from app.analysis.manager import AnalysisManager
                    watchdog.ensure_started(AnalysisManager(local=True))
                except Exception:
                    logger.exception("analysis watchdog failed to start")
        except Exception:
            logger.exception("bootstrap failed")
        finally:
            close_old_connections()
