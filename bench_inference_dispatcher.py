"""共享推理调度器压测脚本。

用法：
  python bench_inference_dispatcher.py --workers 2 --requests 200
  python bench_inference_dispatcher.py --ctx fork --workers 2 --requests 200
  python bench_inference_dispatcher.py --model /abs/path/model.onnx --image /abs/path/a.jpg

输出：吞吐、P50/P95 延迟、路由/丢弃计数。用于对比：
- 旧结构：单转发线程，1 个在途请求；
- 新结构：SharedInferenceDispatcher，N 个在途请求 + 按 stream_id 路由响应。
"""
import argparse
import json
import multiprocessing as mp
import os
import time
import uuid

import cv2

from app.analysis.inference_pool import SharedInferenceDispatcher


def _build_algo(model_path, device="cpu"):
    return {
        "id": 1,
        "name": "bench",
        "inference_engine": "onnxruntime",
        "model_file": model_path,
        "labels": [],
        "input_width": 640,
        "input_height": 640,
        "conf_threshold": 0.25,
        "iou_threshold": 0.5,
        "algorithm_type": "yolo11",
        "task_type": "detect",
        "device": device,
    }


def _encode(image_path):
    img = cv2.imread(image_path)
    if img is None:
        raise SystemExit("cannot read image: %s" % image_path)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    if not ok:
        raise SystemExit("jpeg encode failed")
    return buf.tobytes()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--ort-threads", type=int, default=2, help="Intra-op threads; 0 uses the runtime default")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--ctx", choices=("spawn", "fork"), default="spawn")
    parser.add_argument("--model", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "static", "upload", "weight", "20260705205352_yolo11n.onnx"))
    parser.add_argument("--image", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "static", "images", "720p.jpg"))
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()

    if not os.path.isfile(args.model):
        raise SystemExit("model not found: %s" % args.model)

    ctx = mp.get_context(args.ctx)
    jpeg = _encode(args.image)
    algo = _build_algo(os.path.abspath(args.model), args.device)

    dispatcher = SharedInferenceDispatcher(
        num_workers=args.workers, ctx=ctx, start_workers=True, intra_op_threads=args.ort_threads or None)
    streams = max(1, args.streams)
    queues = {}
    for sid in range(streams):
        queues[sid] = ctx.Queue(maxsize=256)
        dispatcher.register_stream(sid, queues[sid])

    def send(sid, req_id):
        dispatcher.req_queue.put({
            "req_id": req_id,
            "stream_id": sid,
            "algorithm": algo,
            "jpeg": jpeg,
        })

    # 预热：每个 worker 加载一次模型
    for sid in range(min(streams, args.workers)):
        rid = uuid.uuid4().hex
        send(sid, rid)
        msg = queues[sid].get(timeout=args.timeout)
        if not msg.get("ok"):
            raise SystemExit("warmup failed: %s" % msg)

    pending = {sid: {} for sid in range(streams)}
    sent_at = {}
    t0 = time.time()
    for i in range(args.requests):
        sid = i % streams
        rid = uuid.uuid4().hex
        pending[sid][rid] = True
        sent_at[rid] = time.time()
        send(sid, rid)

    latencies = []
    while any(pending.values()):
        for sid in range(streams):
            if not pending[sid]:
                continue
            msg = queues[sid].get(timeout=args.timeout)
            rid = msg.get("req_id")
            if rid not in pending[sid]:
                continue
            if not msg.get("ok"):
                dispatcher.stop()
                raise SystemExit("inference failed: %s" % msg)
            pending[sid].pop(rid, None)
            latencies.append((time.time() - sent_at.pop(rid, time.time())) * 1000.0)

    elapsed = max(1e-9, time.time() - t0)
    latencies.sort()

    def pct(p):
        if not latencies:
            return 0.0
        idx = min(len(latencies) - 1, int(len(latencies) * p))
        return round(latencies[idx], 2)

    result = {
        "ctx": args.ctx,
        "workers": args.workers,
        "requested_device": args.device,
        "streams": streams,
        "requests": args.requests,
        "elapsed_s": round(elapsed, 3),
        "throughput_req_s": round(args.requests / elapsed, 2),
        "latency_ms_p50": pct(0.50),
        "latency_ms_p95": pct(0.95),
        "latency_ms_max": round(max(latencies), 2) if latencies else 0.0,
        "dispatcher": dispatcher.status(),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    dispatcher.stop()


if __name__ == "__main__":
    main()
