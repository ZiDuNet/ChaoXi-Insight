"""Replay actual RTSP sessions through an isolated local ZLMediaKit and inference workers."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import configparser
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import threading
import time

import requests

from app.analysis.ffmpeg_frames import DECODE_MODES, build_frame_source
from app.analysis.execution_plan import CameraExecutionPlan
from app.analysis.inference_pool import SharedInferenceDispatcher
from app.analysis.remote_detector import RemoteDetector
from bench_camera_schedule import model_specs


def free_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def stop_publishers(processes):
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + 2
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def observe(url, args, detectors, barrier, startup_failures):
    source = build_frame_source(url, max(2, int(args.fps * 2)), {"mode": args.decoder, "max_side": args.max_side})
    results, latencies = Counter(), []
    condition = threading.Condition()
    stopped = threading.Event()
    latest = None
    delivered = 0

    def decode():
        nonlocal latest, delivered
        try:
            while not stopped.is_set():
                ok, frame = source.read()
                if not ok:
                    stopped.wait(0.05)
                    continue
                with condition:
                    latest = (frame, time.monotonic(), delivered)
                    delivered += 1
                    condition.notify_all()
        finally:
            source.close()

    decoder = threading.Thread(target=decode, name="replay-decoder", daemon=True)
    decoder.start()
    try:
        with condition:
            ready = condition.wait_for(lambda: latest is not None, timeout=25)
        if not ready:
            startup_failures.append(url)
        barrier.wait(timeout=40)
        if not ready:
            return results, latencies, source.health_snapshot()
        next_tick = time.monotonic()
        until = next_tick + args.duration
        with condition:
            baseline = delivered
        plan = CameraExecutionPlan([
            {"id": detector.algorithm_id, "detect_interval_sec": (1 + index) / args.fps,
             "biz_algorithms": [{"flow_type": 1, "small_model_id": detector.algorithm_id}]}
            for index, detector in enumerate(detectors)], [detector.algorithm_id for detector in detectors], args.fps)
        last_sequence = None
        start = next_tick
        while next_tick < until:
            now = time.monotonic()
            periods = 1 + int((now - next_tick) * args.fps)
            skipped = max(0, min(periods - 1, round((until - next_tick) * args.fps)))
            results["missed_slots"] += skipped
            next_tick += skipped / args.fps
            if next_tick >= until:
                break
            time.sleep(max(0, next_tick - now))
            next_tick += 1 / args.fps
            with condition:
                frame, captured_at, sequence = latest
            if sequence == last_sequence or time.monotonic() - captured_at > 2:
                results["stale_source"] += 1
                continue
            last_sequence = sequence
            _, due = plan.select(next_tick - 1 / args.fps, False)
            selected = [detector for detector in detectors if detector.algorithm_id in due]
            if not selected:
                continue
            outcomes = selected[0].detect_frame(frame, selected, captured_at)
            latencies.append(1000 * (time.monotonic() - captured_at))
            results.update(outcome["status"] for outcome in outcomes.values())
        expected_ticks = sum(1 for tick in range(int(args.duration * args.fps) + 1) if start + tick / args.fps < until)
        results["target_model_slots"] = sum((expected_ticks + index) // (1 + index) for index in range(len(detectors)))
        with condition:
            results["delivered"] = delivered - baseline
        return results, latencies, source.health_snapshot()
    finally:
        stopped.set()
        decoder.join(timeout=9)


def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streams", type=int, default=4)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--fps", type=float, default=1)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--models-per-stream", type=int, choices=(1, 2), default=1)
    parser.add_argument("--shared-model-profiles", action="store_true",
                        help="Use the same YOLO model for both profiles, with independent thresholds")
    parser.add_argument("--decoder", choices=DECODE_MODES, default="opencv")
    parser.add_argument("--max-side", type=int, default=0)
    parser.add_argument("--scheduler", choices=("frame", "model_fair"), default="frame")
    parser.add_argument("--transport", choices=("jpeg", "shm"), default="jpeg")
    parser.add_argument("--clip", type=Path)
    parser.add_argument("--minimum-coverage", type=float, default=0,
                        help="Fail if successful rule observations / target is below this ratio")
    parser.add_argument("--zlm", type=Path, default=root / "zlm/bin.x86.gcc9.4/chaoxi_insight_zlm")
    args = parser.parse_args()
    if args.streams < 1 or args.workers < 1 or min(args.duration, args.fps) <= 0:
        parser.error("positive stream count, workers, duration and fps required")
    if args.shared_model_profiles and args.models_per_stream != 2:
        parser.error("--shared-model-profiles requires --models-per-stream 2")
    if not 0 <= args.minimum_coverage <= 1:
        parser.error("--minimum-coverage must be between 0 and 1")

    with tempfile.TemporaryDirectory(prefix="chaoxi-replay-") as directory, ExitStack() as stack:
        http_port, rtsp_port, rtmp_port, rtp_port = free_ports(4)
        folder = Path(directory)
        config = configparser.ConfigParser(interpolation=None)
        config.optionxform = str
        config.read_string((args.zlm.parent / "config.ini").read_bytes().decode("utf-8", errors="replace"))
        secret = secrets.token_hex(24)
        for section, options in {"api": {"secret": secret}, "general": {"listen_ip": "127.0.0.1"},
                                 "hook": {"enable": "0"}, "http": {"port": str(http_port)},
                                 "rtsp": {"port": str(rtsp_port)}, "rtmp": {"port": str(rtmp_port)},
                                 "rtp_proxy": {"port": str(rtp_port), "port_range": "50000-50100"}}.items():
            config[section].update(options)
        with (folder / "zlm.ini").open("w") as output:
            config.write(output)
        log = stack.enter_context((folder / "zlm.log").open("w"))
        env = dict(os.environ, LD_LIBRARY_PATH=str(args.zlm.resolve().parent) + ":" + os.environ.get("LD_LIBRARY_PATH", ""))
        media = subprocess.Popen([str(args.zlm.resolve()), "-c", str(folder / "zlm.ini"), "-t", "2", "--affinity", "0",
                                  "--log-dir", str(folder)], cwd=folder, stdout=log, stderr=log, env=env)
        stack.callback(stop, media)
        api = "http://127.0.0.1:%s/index/api/" % http_port

        def media_list():
            return requests.get(api + "getMediaList", params={"secret": secret}, timeout=0.5).json()

        def wait_for(predicate, timeout):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and media.poll() is None:
                try:
                    if predicate(media_list()):
                        return
                except (requests.RequestException, ValueError):
                    pass
                time.sleep(0.2)
            raise RuntimeError("isolated RTSP relay failed: " + (folder / "zlm.log").read_text()[-1800:])

        wait_for(lambda reply: reply.get("code") == 0, 8)
        clip = args.clip
        if clip is None:
            clip = folder / "fixture.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=15",
                            "-t", "3", "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-g", "15",
                            "-pix_fmt", "yuv420p", str(clip)], check=True)
        urls = ["rtsp://127.0.0.1:%s/live/bench%s" % (rtsp_port, stream) for stream in range(args.streams)]
        publisher_log = stack.enter_context((folder / "publishers.log").open("w"))
        publishers = []
        stack.callback(stop_publishers, publishers)
        for url in urls:
            publishers.append(subprocess.Popen(
                ["ffmpeg", "-nostdin", "-v", "error", "-re", "-stream_loop", "-1", "-threads", "1", "-i", str(clip),
                 "-map", "0:v:0", "-c", "copy", "-f", "rtsp", "-rtsp_transport", "tcp", url],
                stdout=subprocess.DEVNULL, stderr=publisher_log,
            ))
        wait_for(lambda reply: len({item["stream"] for item in reply.get("data", [])}) == args.streams, 12)
        specs = model_specs(root / "static/upload/weight")[:2]
        if args.shared_model_profiles:
            specs[1] = dict(specs[0], id=2, conf_threshold=0.7)
        dispatcher = SharedInferenceDispatcher(num_workers=args.workers, mode=args.scheduler)
        stack.callback(dispatcher.stop)
        barrier = threading.Barrier(args.streams)
        startup_failures = []
        with ThreadPoolExecutor(max_workers=args.streams) as pool:
            futures = []
            for stream_id, url in enumerate(urls):
                response = dispatcher._ctx.Queue(maxsize=8)
                stack.callback(response.close)
                dispatcher.register_stream(stream_id, response)
                stack.callback(dispatcher.unregister_stream, stream_id)
                detectors = [RemoteDetector(dict(specs[(stream_id + index) % len(specs)], device=args.device),
                                            dispatcher.req_queue, response, stream_id=stream_id, transport=args.transport)
                             for index in range(args.models_per_stream)]
                stack.callback(detectors[0].close)
                futures.append(pool.submit(observe, url, args, detectors, barrier, startup_failures))
            samples = [future.result() for future in futures]
        outcomes = Counter()
        delays = []
        for result, latencies, _ in samples:
            outcomes.update(result)
            delays.extend(latencies)
        delays.sort()
        coverage = [result["ok"] / max(1, result["target_model_slots"]) for result, _, _ in samples]
        worst_coverage = min(coverage)
        print(json.dumps({"streams": args.streams, "open_failures": len(startup_failures), "duration_s": args.duration,
                          "sampling_fps": args.fps, "transport": args.transport, "models_per_stream": args.models_per_stream,
                          "shared_model_profiles": args.shared_model_profiles,
                          "min_stream_coverage": round(worst_coverage, 4),
                          "decoder": args.decoder, "decoder_actual": dict(Counter(health["decoder_active"] for _, _, health in samples)),
                          "sample_source": samples[0][2], "device": args.device, "outcomes": outcomes,
                          "wait_p95_ms": round(delays[int((len(delays) - 1) * 0.95)], 1) if delays else None,
                          "scheduler": dispatcher.status()["scheduler"]}, indent=2))
        return int(bool(startup_failures) or not outcomes["ok"] or worst_coverage < args.minimum_coverage or any(
            key not in ("ok", "timeout", "expired", "missed_slots", "overloaded", "delivered", "stale_source",
                        "target_model_slots") for key in outcomes))


if __name__ == "__main__":
    raise SystemExit(main())
