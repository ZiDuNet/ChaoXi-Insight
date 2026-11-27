"""Small, crash-safe persistence for per-binding evaluator state.

Evaluator state contains timers (cooldown / interval / daily / count gates),
appearance triggers and short-lived trajectory bookkeeping.  Losing it on a
deploy makes a camera fire the same alarm again, so each camera process mirrors
the JSON-safe parts to a local file.  Frames and tracker instances are
intentionally not stored.
"""

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("workflows.state")

MAX_ENTRIES = 5000
MAX_BYTES = 8 << 20


class _Unsupported(Exception):
    pass


def timer_state(state):
    """Keep only time gates that are safe to carry across a graph change.

    Cooldown / interval / count-gate / daily timers and appearance triggers are
    keyed by node and scope; resetting them on publish would fire the same
    alarm again while a person is still in frame.  Trajectory and motion state
    is geometry-bound and must be dropped.
    """
    return {key: value for key, value in state.items()
            if (isinstance(value, (int, float))
                and (len(key) == 2 or (len(key) == 3 and key[2] == "daily")))
            or (isinstance(value, dict) and set(value) == {"armed", "last_seen"})}


def _pack(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, tuple):
        return {"__t": [_pack(item) for item in value]}
    if isinstance(value, list):
        return [_pack(item) for item in value]
    if isinstance(value, dict):
        return {"__d": [[_pack(key), _pack(item)] for key, item in value.items()]}
    # numpy arrays (motion detector previous frame) are intentionally skipped.
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        raise _Unsupported
    raise _Unsupported


def _unpack(value):
    if isinstance(value, dict):
        if "__t" in value:
            return tuple(_unpack(item) for item in value["__t"])
        if "__d" in value:
            return {_unpack(key): _unpack(item) for key, item in value["__d"]}
    if isinstance(value, list):
        return [_unpack(item) for item in value]
    return value


class RuntimeStateStore:
    def __init__(self, folder, stream_id):
        self.folder = Path(folder)
        self.stream_id = int(stream_id)
        self.path = self.folder / f"stream-{self.stream_id}.json"
        self._lock = threading.Lock()

    def load(self, binding_id, version_id, stamp=""):
        try:
            payload = json.loads(self.path.read_text("utf-8"))
            item = (payload.get("bindings") or {}).get(str(binding_id)) or {}
            if int(item.get("version") or 0) != int(version_id):
                return {}
            if str(item.get("stamp") or "") != str(stamp or ""):
                return {}
            state = {}
            for packed_key, packed_value in item.get("state") or []:
                state[_unpack(packed_key)] = _unpack(packed_value)
            return state
        except (OSError, ValueError, TypeError):
            return {}

    def load_timers(self, binding_id):
        """Load only durable time gates, ignoring version/geometry changes."""
        try:
            payload = json.loads(self.path.read_text("utf-8"))
            item = (payload.get("bindings") or {}).get(str(binding_id)) or {}
            state = {}
            for packed_key, packed_value in item.get("state") or []:
                state[_unpack(packed_key)] = _unpack(packed_value)
            return timer_state(state)
        except (OSError, ValueError, TypeError):
            return {}

    def save(self, bindings):
        """Write a complete snapshot for this camera.

        ``bindings`` maps binding id to ``(version_id, stamp, evaluator_state)``.
        """
        output = {"stream": self.stream_id, "saved_at": time.time(), "bindings": {}}
        for binding_id, (version_id, stamp, state) in bindings.items():
            rows = []
            for key, value in list(state.items())[:MAX_ENTRIES]:
                try:
                    rows.append([_pack(key), _pack(value)])
                except _Unsupported:
                    continue
            output["bindings"][str(binding_id)] = {"version": int(version_id), "stamp": str(stamp or ""),
                                                   "state": rows}
        try:
            encoded = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            logger.exception("workflow runtime state serialization failed")
            return False
        if len(encoded.encode("utf-8")) > MAX_BYTES:
            logger.warning("workflow runtime state for stream %s exceeds %s bytes; keeping timers only",
                           self.stream_id, MAX_BYTES)
            output["bindings"] = {}
            for binding_id, (version_id, stamp, state) in bindings.items():
                rows = []
                for key, value in list(state.items())[:MAX_ENTRIES]:
                    if type(value) not in (int, float):
                        continue
                    try:
                        rows.append([_pack(key), _pack(value)])
                    except _Unsupported:
                        continue
                output["bindings"][str(binding_id)] = {"version": int(version_id), "stamp": str(stamp or ""),
                                                       "state": rows}
            encoded = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
            with self._lock:
                temp.write_text(encoded, "utf-8")
                os.replace(temp, self.path)
            return True
        except OSError:
            logger.exception("workflow runtime state write failed for stream %s", self.stream_id)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
