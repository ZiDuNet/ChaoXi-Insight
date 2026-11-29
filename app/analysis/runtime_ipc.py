"""Local JSON control plane. Video frames never traverse this socket."""
import json
import os
import socket
import socketserver
from pathlib import Path

PROTOCOL = 1
METHODS = frozenset({"start", "stop", "is_running", "list_running", "get_pipeline_info", "reload_zones",
                     "inference_status", "set_inference_config", "set_algo_instance_enabled",
                     "is_algo_instance_enabled", "get_disabled_algos", "restart_algo_instance",
                     "restart_inference_pool", "runtime_config", "node_status", "pipeline_statuses",
                     "preview_infer"})
_MAX_REQUEST = 8 * 1024 * 1024
_MAX_RESPONSE = 16 * 1024 * 1024


class RuntimeClient:
    def __init__(self, address):
        self.address = address

    def start(self, stream):
        return self._call("start", stream.pk)

    def __getattr__(self, method):
        if method not in METHODS:
            raise AttributeError(method)
        return lambda *args, **kwargs: self._call(method, *args, **kwargs)

    def _call(self, method, *args, **kwargs):
        request = {"version": PROTOCOL, "method": method, "args": args, "kwargs": kwargs}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(25)
            client.connect(self.address)
            client.sendall(json.dumps(request).encode() + b"\n")
            with client.makefile("rb") as stream:
                line = stream.readline(_MAX_RESPONSE + 1)
        if not line or len(line) > _MAX_RESPONSE:
            raise RuntimeError("分析运行服务未返回有效响应")
        response = json.loads(line)
        if not response["ok"]:
            raise RuntimeError(response["error"])
        return response["result"]


def dispatch(manager, request, stream_lookup):
    if not isinstance(request, dict) or request.get("version") != PROTOCOL or request.get("method") not in METHODS:
        raise ValueError("unsupported runtime method or protocol")
    method = request["method"]
    args = request.get("args", [])
    if not isinstance(args, list) or not isinstance(request.get("kwargs", {}), dict):
        raise ValueError("invalid arguments")
    if method == "start":
        if len(args) != 1:
            raise ValueError("one stream ID required")
        args = [stream_lookup(args[0])]
    result = getattr(manager, method)(*args, **request.get("kwargs", {}))
    return sorted(result) if isinstance(result, set) else result


class RuntimeServer(socketserver.ThreadingMixIn,
                    getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, manager, stream_lookup):
        self.manager = manager
        self.stream_lookup = stream_lookup
        super().__init__(address, _Handler)
        os.chmod(address, 0o600)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        import logging
        from django.db import close_old_connections

        self.request.settimeout(2)
        close_old_connections()
        try:
            line = self.rfile.readline(_MAX_REQUEST + 1)
            if not line or len(line) > _MAX_REQUEST:
                return
            result = dispatch(self.server.manager, json.loads(line), self.server.stream_lookup)
            response = {"ok": True, "result": result}
        except (ValueError, TypeError) as exc:
            response = {"ok": False, "error": str(exc)}
        except Exception:
            logging.getLogger("runtime.ipc").exception("Runtime request failed")
            response = {"ok": False, "error": "分析运行请求失败，详见运行服务日志"}
        finally:
            close_old_connections()
        try:
            self.wfile.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


def serve_runtime(address, create_owner, stream_lookup):
    import fcntl

    path = Path(address)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        raise PermissionError("Runtime socket directory must have mode 0700")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            if not path.is_socket():
                raise ValueError("Runtime socket path is occupied")
            path.unlink()
        try:
            with RuntimeServer(address, create_owner(), stream_lookup) as server:
                server.serve_forever()
        finally:
            if path.is_socket():
                path.unlink()
