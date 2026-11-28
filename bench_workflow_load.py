"""End-to-end load probe for the workflow debug pipeline.

Each virtual camera replays one JPEG through ``/workflow/debug`` at a fixed
rate.  The endpoint is the same code path the canvas test runner uses, so the
numbers include JSON parsing, graph compilation, inference dispatch, deferred
provider calls and evidence rendering.

    .venv/bin/python bench_workflow_load.py --workflow 12 --image frame.jpg \
        --workers 8 --fps 0.5 --duration 60
"""

import argparse
import json
import mimetypes
import os
import statistics
import sys
import threading
import time
import uuid
from urllib import error, request


def _django():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "framework.settings")
    import django

    django.setup()


def _load_graph(workflow_id):
    from app.workflows.models import Workflow, WorkflowBinding

    workflow = Workflow.objects.filter(pk=workflow_id).first()
    if workflow is None:
        raise SystemExit(f"workflow {workflow_id} not found")
    graph = workflow.draft or (workflow.active_version.graph if workflow.active_version else None)
    if not graph:
        raise SystemExit("workflow has no draft or published graph")
    binding = WorkflowBinding.objects.filter(version__workflow=workflow).first()
    geometry = (binding.geometry if binding else {}) or {}
    return graph, geometry


def _multipart(fields, file_field, filename, payload, content_type):
    boundary = "----wfbench" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                  f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n".encode())
    chunks.append(payload)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class Probe:
    def __init__(self, args, graph, geometry, image):
        self.args = args
        self.graph = graph
        self.geometry = geometry
        self.image = image
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.latency = []
        self.errors = []
        self.sent = 0

    def run(self):
        threads = [threading.Thread(target=self._worker, args=(index,), daemon=True)
                   for index in range(self.args.workers)]
        started = time.monotonic()
        for thread in threads:
            thread.start()
        try:
            while time.monotonic() - started < self.args.duration:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        self.stop.set()
        for thread in threads:
            thread.join(timeout=30)
        elapsed = max(1e-6, time.monotonic() - started)
        with self.lock:
            latency = sorted(self.latency)
            errors = list(self.errors)
            sent = self.sent
        if not latency:
            print(f"sent={sent} ok=0 errors={len(errors)}")
            return 1
        p50 = latency[int(len(latency) * 0.5) - 1]
        p95 = latency[min(len(latency) - 1, int(len(latency) * 0.95))]
        print(json.dumps({
            "seconds": round(elapsed, 1),
            "workers": self.args.workers,
            "target_fps": self.args.fps,
            "sent": sent,
            "ok": len(latency),
            "errors": len(errors),
            "error_samples": errors[:5],
            "achieved_rps": round(len(latency) / elapsed, 2),
            "latency_ms": {"avg": round(statistics.mean(latency), 1), "p50": round(p50, 1),
                           "p95": round(p95, 1), "max": round(latency[-1], 1)},
        }, ensure_ascii=False, indent=2))
        return 0

    def _worker(self, index):
        interval = 1.0 / self.args.fps if self.args.fps > 0 else 0
        next_at = time.monotonic() + index * interval / max(1, self.args.workers)
        while not self.stop.is_set():
            now = time.monotonic()
            if now < next_at:
                self.stop.wait(min(0.2, next_at - now))
                continue
            next_at = max(next_at + interval, now)
            started = time.monotonic()
            try:
                self._post()
                with self.lock:
                    self.latency.append((time.monotonic() - started) * 1000)
            except Exception as exc:
                with self.lock:
                    self.errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
            finally:
                with self.lock:
                    self.sent += 1

    def _post(self):
        fields = {"graph": json.dumps(self.graph, ensure_ascii=False),
                  "geometry": json.dumps(self.geometry, ensure_ascii=False),
                  "overrides": "{}", "fps": str(self.args.fps or 1)}
        body, content_type = _multipart(fields, "image", self.args.image, self.image,
                                        mimetypes.guess_type(self.args.image)[0] or "image/jpeg")
        req = request.Request(self.args.url, data=body, method="POST")
        req.add_header("Content-Type", content_type)
        req.add_header("Cookie", self.args.cookie)
        with request.urlopen(req, timeout=self.args.timeout) as response:
            payload = json.loads(response.read() or b"{}")
        if payload.get("code") not in (None, 1, 200, "1", "200"):
            raise RuntimeError(str(payload.get("message") or payload)[:120])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow", type=int, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--url", default="http://127.0.0.1:10001/workflow/debug")
    parser.add_argument("--cookie", default="ChaoXiInsightSessionID=" + os.environ.get("WF_SESSION", ""))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--fps", type=float, default=0.5)
    parser.add_argument("--duration", type=float, default=30)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    _django()
    graph, geometry = _load_graph(args.workflow)
    with open(args.image, "rb") as handle:
        image = handle.read()
    return Probe(args, graph, geometry, image).run()


if __name__ == "__main__":
    sys.exit(main())
