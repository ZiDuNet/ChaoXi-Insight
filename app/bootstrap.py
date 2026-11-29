import logging
import time

logger = logging.getLogger("app.bootstrap")


def bootstrap_media(config, media, restore_proxies, start_recording, ready_timeout=20):
    if config.autoStartMedia:
        ok, message = media.start()
        logger.info("Managed media startup: %s (%s)", ok, message)
    if not (config.autoAddStreamProxy or config.recordingEnabled):
        return True
    deadline = time.monotonic() + ready_timeout
    while not media.api_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.error("Media API not ready; skipping proxy and recording recovery")
            return False
        time.sleep(min(0.25, remaining))
    if config.recordingEnabled:
        # 先启动录像守护线程，避免代理恢复（可能有坏流重试）把录像一起拖住；
        # 录像进程拉不到流时会由守护线程自动重试。
        start_recording()
    if config.autoAddStreamProxy:
        time.sleep(max(0, config.autoAddStreamProxySleep))
        ok, message = restore_proxies()
        logger.info("Proxy recovery: %s (%s)", ok, message)
        if not ok:
            # 部分摄像头取流失败不应阻断录像恢复：否则一路坏流会让
            # 所有摄像头的 24/7/事件取证录像都不启动。
            logger.warning("Proxy recovery incomplete, recording will still start")
    return True
