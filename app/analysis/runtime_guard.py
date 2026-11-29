"""Keep analysis children owned by exactly one runtime generation.

``daemon=True`` does not kill a child when its parent is SIGKILLed, and a
child blocked in a CUDA call can survive for hours. Each leftover keeps its
ffmpeg decoders, shared-memory rings and GPU context alive, so a handful of
restarts silently consumes the machine.

Rather than scanning ``/proc`` for anything that looks like ours (which can
hit an unrelated process, or a live worker of the current generation), every
child is *registered* with its pid and kernel start time. Reaping then only
targets pids whose recorded owner is provably dead and whose start time still
matches, which makes pid reuse a non-issue.
"""
import json
import logging
import os
import signal
import sys
import threading
import time

logger = logging.getLogger("analysis.runtime_guard")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

_LOCK = threading.Lock()
_REGISTRY_NAME = "analysis-children.json"


def _runtime_dir():
    try:
        from app.analysis.ffmpeg_capabilities import runtime_dir
        return runtime_dir()
    except Exception:
        configured = str(os.environ.get("CHAOXI_RUNTIME_DIR") or "").strip()
        root = configured or os.path.join(PROJECT_ROOT, ".runtime")
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
        except OSError:
            pass
        return root


def _registry_path():
    return os.path.join(_runtime_dir(), _REGISTRY_NAME)


def _start_ticks(pid):
    """Kernel start time of ``pid`` (field 22 of /proc/<pid>/stat).

    Used to prove that a pid still refers to the process we registered and
    not to an unrelated process that inherited the number.
    """
    try:
        with open("/proc/%s/stat" % int(pid), "rb") as handle:
            data = handle.read()
        # comm may contain spaces/parens; split after the closing paren.
        fields = data[data.rindex(b")") + 1:].split()
        return int(fields[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def _alive(pid, ticks=None):
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    if ticks is None:
        return True
    current = _start_ticks(pid)
    return current is not None and current == ticks


def _read_cmdline(pid):
    try:
        with open("/proc/%s/cmdline" % int(pid), "rb") as handle:
            return handle.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except (OSError, ValueError, TypeError):
        return ""


def _ppid(pid):
    try:
        with open("/proc/%s/stat" % int(pid), "rb") as handle:
            data = handle.read()
        fields = data[data.rindex(b")") + 1:].split()
        return int(fields[1])
    except (OSError, ValueError, IndexError, TypeError):
        return -1


def _identity(pid=None):
    pid = int(pid or os.getpid())
    return {"pid": pid, "start": _start_ticks(pid)}


def _load():
    try:
        with open(_registry_path(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict):
            children = payload.get("children")
            return children if isinstance(children, dict) else {}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save(children):
    path = _registry_path()
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "children": children}, handle)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def register_child(pid, kind="pipeline"):
    """Record a freshly spawned child under the current runtime."""
    if not pid:
        return
    entry = dict(_identity(pid), kind=str(kind), owner=_identity())
    with _LOCK:
        children = _load()
        children[str(pid)] = entry
        _save(children)


def forget_child(pid):
    if not pid:
        return
    with _LOCK:
        children = _load()
        if children.pop(str(pid), None) is not None:
            _save(children)


def owned_children():
    """Live children recorded for this runtime (used by shutdown/status)."""
    mine = _identity()
    with _LOCK:
        children = _load()
    return [
        int(pid) for pid, entry in children.items()
        if entry.get("owner", {}).get("pid") == mine["pid"]
        and entry.get("owner", {}).get("start") == mine["start"]
    ]


def _terminate(pid, ticks, timeout=2.0):
    if not _alive(pid, ticks):
        return False
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _alive(pid, ticks):
            break
        time.sleep(0.05)
    else:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass
    return True


def reap_orphans():
    """Kill children whose recorded owner is no longer running.

    Safe to call on every runtime start: entries for a live owner are kept,
    and a stale pid is ignored because its start time no longer matches.
    """
    keep = {}
    stale = []
    changed = False
    with _LOCK:
        children = _load()
        for pid, entry in children.items():
            owner = entry.get("owner") or {}
            if _alive(owner.get("pid"), owner.get("start")):
                keep[pid] = entry
            elif _alive(pid, entry.get("start")):
                stale.append((pid, entry))
            else:
                # Child is gone too: drop the record so the file does not grow
                # forever across restarts.
                changed = True
        if stale:
            changed = True
        if changed:
            _save(keep)
    reaped = 0
    for pid, entry in stale:
        if _terminate(pid, entry.get("start")):
            reaped += 1
            logger.warning("回收上一代遗留分析进程 pid=%s kind=%s", pid, entry.get("kind"))
    _reap_orphan_trackers()
    return reaped


_RUNTIME_MARKERS = ("manage.py", "run_analysis_runtime", "gunicorn", "wsgi:application")


def _is_runtime_owner(pid, root):
    if pid <= 1:
        return False
    cmdline = _read_cmdline(pid)
    if not any(marker in cmdline for marker in _RUNTIME_MARKERS):
        return False
    if root in cmdline:
        return True
    try:
        cwd = os.path.realpath(os.readlink("/proc/%s/cwd" % pid))
    except OSError:
        return False
    return cwd.startswith(root)


def _has_live_owner(pid, root, depth=5):
    """Walk ancestors; true when one of them is a live runtime of this project.

    The tracker of the *current* runtime is a child of that runtime, while a
    tracker left behind by a SIGKILLed runtime is adopted by systemd. That is
    the discriminator, so no pid heuristics are involved.
    """
    current = int(pid)
    for _ in range(depth):
        current = _ppid(current)
        if current <= 1:
            return False
        if _is_runtime_owner(current, root):
            return True
    return False


def _reap_orphan_trackers():
    """Stop ``multiprocessing`` trackers adopted by systemd after a SIGKILL.

    These hold only pipes (~19MB each) but accumulate one per restart. They are
    matched by their interpreter entry point and project working directory.
    Two exclusions make this safe: anything owned by a live runtime is left
    alone (that is how the *current* generation's trackers survive), and
    anything in the child registry is a real worker, never a tracker.
    """
    if not sys.platform.startswith("linux"):
        return 0
    root = os.path.realpath(PROJECT_ROOT)
    with _LOCK:
        registered = set(_load())
    reaped = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        if str(pid) in registered:
            continue
        cmdline = _read_cmdline(pid)
        if "multiprocessing" not in cmdline:
            continue
        try:
            cwd = os.path.realpath(os.readlink("/proc/%s/cwd" % pid))
        except OSError:
            continue
        if not cwd.startswith(root):
            continue
        if _has_live_owner(pid, root):
            continue
        if _terminate(pid, _start_ticks(pid), timeout=1.0):
            reaped += 1
            logger.warning("回收遗留 multiprocessing 追踪进程 pid=%s", pid)
    return reaped


def watch_parent(stop_event, on_orphaned, expected_ppid=None, interval=2.0):
    """Call ``on_orphaned`` once the owning process disappears.

    Workers are ``spawn`` children, so ``expected_ppid`` is the analysis owner
    that created them. Reparenting to init/systemd changes ``getppid`` even
    though the process keeps running.
    """
    expected = int(expected_ppid or os.getppid())

    def _loop():
        while not stop_event.is_set():
            if os.getppid() != expected:
                logger.warning("分析子进程失去父进程 %s，主动退出以免遗留", expected)
                try:
                    on_orphaned()
                except Exception:
                    logger.exception("orphan shutdown failed")
                return
            stop_event.wait(interval)

    thread = threading.Thread(target=_loop, name="parent-watchdog", daemon=True)
    thread.start()
    return thread


def cleanup_stale_rings(root="/dev/shm"):
    """Unlink ``/dev/shm/chaoxi-*`` whose owning pid no longer exists.

    POSIX shared memory survives SIGKILL, so a wedged runtime leaves a ring
    per camera per frame slot behind. Fifty cameras over a few restarts is
    gigabytes of tmpfs that nothing ever reclaims.
    """
    if not sys.platform.startswith("linux"):
        return 0
    prefix = "chaoxi-ring-"
    prefixes = (prefix, "chaoxi-frame-")
    removed = 0
    try:
        entries = os.listdir(root)
    except OSError:
        return 0
    for name in entries:
        matched = next((item for item in prefixes if name.startswith(item)), None)
        if not matched:
            continue
        try:
            owner = int(name[len(matched):].split("-")[0])
        except (IndexError, ValueError):
            continue
        if _alive(owner):
            continue
        try:
            os.unlink(os.path.join(root, name))
            removed += 1
        except OSError:
            pass
    if removed:
        logger.warning("清理失效共享内存 %d 个", removed)
    return removed
