"""Fixed-rate virtual cameras using the real frame request and spawned inference workers."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time

import cv2

from app.analysis.execution_plan import CameraExecutionPlan
from app.analysis.inference_pool import SharedInferenceDispatcher
from app.analysis.remote_detector import RemoteDetector
from app.utils.seed_defaults import COCO_80_EN


def model_specs(weights):
    return [
        {"id": 1, "inference_engine": "onnxruntime", "algorithm_type": "yolo11",
         "model_file": str(weights / "20260705205352_yolo11n.onnx")},
        {"id": 2, "inference_engine": "onnxruntime", "algorithm_type": "dfine", "labels": COCO_80_EN,
         "model_file": str(weights / "dfine/dfine_n_coco_opset17_fp32_static.onnx")},
        {"id": 3, "inference_engine": "openvino", "algorithm_type": "yolo11",
         "model_file": str(weights / "20260705205352_yolo11n.xml")},
    ]


def camera_loop(stream_id, detectors, frame, fps, duration, start_gate):
    base_period = 1 / fps
    zones = [{"id": model_id, "detect_interval_sec": base_period * (1 + index % 2),
              "biz_algorithms": [{"flow_type": 1, "small_model_id": model_id}]}
             for index, model_id in enumerate(detectors)]
    plan = CameraExecutionPlan(zones, detectors, fps)
    results = Counter()
    per_model = {model_id: Counter() for model_id in detectors}
    windows = {"first_5s": Counter(), "after_5s": Counter()}
    latencies = []
    start_gate.wait()
    started = time.monotonic()
    slot = started
    while slot < started + duration:
        now = time.monotonic()
        if now < slot:
            time.sleep(slot - now)
        captured_at = time.monotonic()
        if captured_at >= started + duration:
            break
        _, due = plan.select(captured_at, False)
        window = windows["first_5s" if captured_at - started < 5 else "after_5s"]
        for model_id, missed in plan.missed_slots.items():
            per_model[model_id]["missed_slots"] += missed
            window["missed_slots"] += missed
        if due:
            active = [detectors[model_id] for model_id in sorted(due)]
            outcomes = active[0].detect_frame(frame, active, captured_at)
            latencies.append((time.monotonic() - captured_at) * 1000)
            for model_id, outcome in outcomes.items():
                per_model[model_id][outcome["status"]] += 1
                results[outcome["status"]] += 1
                window[outcome["status"]] += 1
        slot += base_period
        if slot < time.monotonic():
            slot += int((time.monotonic() - slot) / base_period) * base_period
    return {"stream_id": stream_id, "models": per_model, "results": results,
            "latencies": latencies, "windows": windows}


def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streams", type=int, default=10)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--ort-threads", type=int, default=2)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--onnx-only", action="store_true", help="Use only YOLO and D-FINE ONNX models")
    parser.add_argument("--models-per-stream", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--fps", type=float, default=1.0)
    parser.add_argument("--duration", type=float, default=15)
    parser.add_argument("--deadline", type=float, default=2)
    parser.add_argument("--scheduler", choices=("frame", "model_fair"), default="frame")
    parser.add_argument("--transport", choices=("jpeg", "shm"), default="jpeg")
    parser.add_argument("--image", type=Path, default=root / "static/images/720p.jpg")
    args = parser.parse_args()
    if min(args.fps, args.duration, args.deadline, args.streams, args.workers, args.ort_threads) <= 0:
        parser.error("rates, times, stream counts and worker counts must be positive")
    frame = cv2.imread(str(args.image))
    if frame is None:
        parser.error("cannot read image: %s" % args.image)
    specs = model_specs(root / "static/upload/weight")
    if args.onnx_only or args.device == "cuda":
        specs = [dict(spec, device=args.device) for spec in specs if spec["inference_engine"] == "onnxruntime"]
    if args.models_per_stream > len(specs):
        parser.error("models per stream exceeds available benchmark models")
    if any(not Path(spec["model_file"]).is_file() for spec in specs):
        parser.error("checkout does not contain the benchmark model artifacts")
    dispatcher = SharedInferenceDispatcher(num_workers=args.workers, intra_op_threads=args.ort_threads,
                                           mode=args.scheduler)
    response_channels = []
    try:
        start_gate = threading.Barrier(args.streams)
        with ThreadPoolExecutor(max_workers=args.streams) as clients:
            futures = []
            for stream_id in range(args.streams):
                responses = dispatcher._ctx.Queue(maxsize=32)
                dispatcher.register_stream(stream_id, responses)
                chosen = [specs[(stream_id + index) % len(specs)] for index in range(args.models_per_stream)]
                detectors = {spec["id"]: RemoteDetector(spec, dispatcher.req_queue, responses,
                                                        timeout=args.deadline, stream_id=stream_id,
                                                        transport=args.transport)
                             for spec in chosen}
                response_channels.append((next(iter(detectors.values())), responses))
                futures.append(clients.submit(camera_loop, stream_id, detectors, frame, args.fps,
                                              args.duration, start_gate))
            samples = [future.result() for future in futures]
        totals = Counter()
        models = {spec["id"]: Counter() for spec in specs}
        windows = {"first_5s": Counter(), "after_5s": Counter()}
        latencies = []
        for sample in samples:
            totals.update(sample["results"])
            latencies.extend(sample["latencies"])
            for model_id, counts in sample["models"].items():
                models[model_id].update(counts)
            for name, counts in sample["windows"].items():
                windows[name].update(counts)
        latencies.sort()
        p95 = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))] if latencies else None
        print(json.dumps({"virtual_streams": args.streams, "models_per_stream": args.models_per_stream,
                          "requested_device": args.device, "model_backends": [spec["inference_engine"] for spec in specs],
                          "duration_s": args.duration, "frame_requests": len(latencies),
                          "frame_wait_p95_ms": round(p95, 1) if p95 is not None else None,
                          "results": totals, "per_model": models, "windows": windows,
                          "dispatcher": dispatcher.status()}, indent=2))
        return int(any(status not in ("ok", "timeout", "expired", "overloaded") for status in totals))
    finally:
        dispatcher.stop()
        for detector, responses in response_channels:
            detector.close()
            responses.close()


if __name__ == "__main__":
    raise SystemExit(main())
