"""单路自检：拉流 → 解码 → 跑一次推理，逐步返回耗时与失败原因。"""
import logging
import subprocess
import threading
import time

logger = logging.getLogger("services.stream_selftest")

_LOCK = threading.Lock()


def _step(name, ok, started, detail="", **extra):
    item = {"name": name, "ok": bool(ok), "ms": int((time.time() - started) * 1000),
            "detail": detail}
    item.update(extra)
    return item


def _grab_frame(url):
    from app.utils.GlobalUtils import g_config
    from app.analysis.ffmpeg_capabilities import resolve_ffmpeg
    ffmpeg = resolve_ffmpeg(g_config.ffmpeg)
    cmd = [
        ffmpeg, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
        "-timeout", "5000000", "-i", url,
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)


def _pick_algorithm(stream):
    from app.models import ZoneModel
    zones = ZoneModel.objects.filter(stream=stream, state=1).prefetch_related(
        "algorithms", "algorithms__small_model", "algorithms__detector_model").order_by("id")
    for zone in zones:
        for ba in zone.algorithms.all():
            if ba.state != 1:
                continue
            model = ba.detector_model if int(ba.flow_type or 0) == 4 else ba.small_model
            if model is not None and model.state == 1:
                return zone, ba, model
    return None, None, None


def run(stream, with_inference=True):
    """返回 {ok, steps, detections, engine, frame_size}。"""
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "steps": [], "error": "已有自检在执行，请稍后重试"}
    try:
        steps = []
        from app.analysis.manager import AnalysisManager
        url = AnalysisManager.build_rtsp_url(stream)
        if not url:
            return {"ok": False, "steps": [_step("取流地址", False, time.time(), "无法生成 RTSP 地址")]}

        started = time.time()
        try:
            proc = _grab_frame(url)
        except subprocess.TimeoutExpired:
            steps.append(_step("拉流", False, started, "15 秒内没有拿到画面，检查流是否在线"))
            return {"ok": False, "steps": steps}
        if proc.returncode != 0 or not proc.stdout:
            reason = (proc.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
            steps.append(_step("拉流", False, started,
                               reason[-1] if reason else "ffmpeg 未返回画面"))
            return {"ok": False, "steps": steps}
        steps.append(_step("拉流", True, started, "已取到 1 帧", bytes=len(proc.stdout)))

        started = time.time()
        try:
            import cv2
            import numpy as np
            frame = cv2.imdecode(np.frombuffer(proc.stdout, dtype=np.uint8), cv2.IMREAD_COLOR)
        except Exception as exc:
            frame = None
            logger.warning("自检解码失败: %s", exc)
        if frame is None:
            steps.append(_step("解码", False, started, "画面无法解码为图像"))
            return {"ok": False, "steps": steps}
        height, width = frame.shape[:2]
        steps.append(_step("解码", True, started, "%d × %d" % (width, height),
                           frame_size=[width, height]))

        detections = []
        engine_name = ""
        if with_inference:
            zone, biz, model = _pick_algorithm(stream)
            if model is None:
                steps.append(_step("推理", True, time.time(), "该路还没有绑定算法，跳过推理"))
            else:
                started = time.time()
                try:
                    from app.analysis.worker_pool import DetectorWorkerPool
                    pool = DetectorWorkerPool()
                    engine = pool.get_detector(model)
                    if engine is None:
                        raise RuntimeError("模型加载失败（引擎未安装或模型文件缺失）")
                    raw = engine.detect(frame) or []
                    for det in raw[:20]:
                        detections.append({
                            "label": det.get("label", ""),
                            "score": round(float(det.get("score") or 0), 3),
                            "box": [int(v) for v in (det.get("box") or [])][:4],
                        })
                    engine_name = getattr(engine, "ENGINE_NAME", "") or model.inference_engine
                    steps.append(_step("推理", True, started,
                                       "命中 %d 个目标" % len(detections),
                                       algorithm=model.name, engine=engine_name))
                except Exception as exc:
                    steps.append(_step("推理", False, started, str(exc)[:200]))

        return {
            "ok": all(step["ok"] for step in steps),
            "steps": steps,
            "detections": detections,
            "engine": engine_name,
        }
    finally:
        _LOCK.release()
