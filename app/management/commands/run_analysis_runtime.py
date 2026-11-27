import os
import signal

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Run analysis on a local, permission-restricted Unix socket."

    def add_arguments(self, parser):
        parser.add_argument("--socket", default=os.environ.get("CHAOXI_ANALYSIS_SOCKET"))

    def handle(self, *args, **options):
        os.environ["CHAOXI_ANALYSIS_RUNTIME"] = "1"
        os.environ.pop("CHAOXI_WEB_ONLY", None)
        os.environ.pop("CHAOXI_ANALYSIS_DISABLED", None)
        from app.analysis.manager import AnalysisManager
        from app.analysis.runtime_ipc import serve_runtime
        from app.models import StreamModel

        address = options["socket"]
        if not address or os.name != "posix":
            raise CommandError("Use --socket /private/0700/directory/analysis.sock on POSIX")

        def terminate(signum, frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, terminate)

        def lookup(stream_id):
            return StreamModel.objects.get(pk=stream_id)

        def create_owner():
            from app.utils.GlobalUtils import g_config
            from app.services.alarm_delivery import start_alarm_delivery

            start_alarm_delivery()
            if g_config.analysisDurableAlarms:
                from app.services.alarm_consumer import get_alarm_consumer
                get_alarm_consumer()
            manager = AnalysisManager(local=True)
            from app.workflows.workers import start as start_workflow_workers
            start_workflow_workers()
            from app.analysis import watchdog
            watchdog.ensure_started(manager)
            return manager

        try:
            serve_runtime(address, create_owner, lookup)
        except KeyboardInterrupt:
            pass
        except OSError as exc:
            raise CommandError(str(exc)) from exc
        finally:
            from app.workflows.workers import stop as stop_workflow_workers
            stop_workflow_workers()
            manager = AnalysisManager._instance
            if manager is not None:
                manager.shutdown()
