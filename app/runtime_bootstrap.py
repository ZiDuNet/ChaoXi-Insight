"""Resolve which runtime services a Django process is allowed to start.

The web/media process and the analysis owner are separate production roles.
Only an explicit ``all`` mode may own both.  Keeping the decision in one pure
function makes the rule testable and prevents future WSGI launchers from
silently turning every web worker into an analysis owner.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import sys


TRUE_VALUES = frozenset(("1", "true", "yes", "on"))
NON_SERVICE_COMMANDS = frozenset((
    "run_analysis_runtime", "test", "check", "migrate", "makemigrations",
    "showmigrations", "sqlmigrate", "collectstatic", "shell", "shell_plus",
    "createsuperuser", "changepassword", "dumpdata", "loaddata", "inspectdb",
    "platform_check",
))


@dataclass(frozen=True)
class BootstrapDecision:
    mode: str
    start_web_services: bool
    start_alarm_services: bool
    local_analysis_owner: bool
    reason: str


def _truthy(value):
    return str(value or "").strip().lower() in TRUE_VALUES


def resolve_bootstrap(argv=None, environ=None, main_worker=None):
    """Return the services this process should bootstrap.

    ``main_worker`` follows Django's autoreloader convention: only the child
    with ``RUN_MAIN=true`` serves requests.  Production launchers should pass
    ``main_worker=True`` because they do not use the autoreloader.
    """
    argv = list(sys.argv if argv is None else argv)
    env = os.environ if environ is None else environ
    if main_worker is None:
        main_worker = env.get("RUN_MAIN") == "true"

    if any(command in argv for command in NON_SERVICE_COMMANDS):
        return BootstrapDecision("skip", False, False, False, "management command")

    runserver = "runserver" in argv
    if runserver and "--noreload" not in argv and not main_worker:
        return BootstrapDecision("skip", False, False, False, "runserver reloader parent")

    socket_path = str(env.get("CHAOXI_ANALYSIS_SOCKET") or "").strip()
    explicit_owner = _truthy(env.get("CHAOXI_RUNTIME_OWNER"))
    web_only = _truthy(env.get("CHAOXI_WEB_ONLY")) or _truthy(env.get("CHAOXI_ANALYSIS_DISABLED"))
    web_bootstrap = _truthy(env.get("CHAOXI_WEB_BOOTSTRAP"))

    # A socket always wins: even a stale owner flag must not turn a proxy into
    # a second analysis owner.
    if socket_path:
        return BootstrapDecision("web", True, False, False, "web proxy")
    if explicit_owner:
        return BootstrapDecision("all", True, True, True, "explicit all-in-one")
    if web_only:
        return BootstrapDecision("web-dev", True, False, False, "web-only without analysis")
    if web_bootstrap:
        return BootstrapDecision("web", True, False, False, "explicit web bootstrap")
    if runserver and main_worker:
        # Plain development runserver keeps its historic all-in-one behavior.
        # Production must use ``run.sh web`` plus ``run.sh analysis``.
        return BootstrapDecision("dev-all", True, True, True, "development all-in-one")
    return BootstrapDecision("skip", False, False, False, "no runtime role selected")


def acquire_bootstrap_lock(environ=None):
    """Take a non-blocking process lease for media/SIP bootstrap.

    Returns an open file handle on success and ``None`` when another process
    already owns it.  The caller must retain the handle for its lifetime.
    """
    env = os.environ if environ is None else environ
    from framework.settings import BASE_DIR

    root = Path(env.get("CHAOXI_RUNTIME_DIR") or (Path(BASE_DIR) / ".runtime"))
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and (root.stat().st_mode & 0o077):
            root.chmod(0o700)
        handle = (root / "web-services.lock").open("a+")
        if os.name == "posix":
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                return None
        else:
            import msvcrt
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                return None
        return handle
    except OSError:
        return None
