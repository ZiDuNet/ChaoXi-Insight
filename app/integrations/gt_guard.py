"""广铁取流守护：把短命 token 地址转成 ZLM 固定拉流，token 失效自动换源。

广铁预览地址分钟级失效，ZLM 自己不会重新签名取地址，所以需要一个轻量守护：
- 添加/开启时：取流 -> ZLM addStreamProxy
- 周期巡检：流不在线则重新取流 -> delStreamProxy + addStreamProxy

下游（预览/分析/录像）始终使用 ZLM 的 ``live/<indexCode>`` 固定流，不受上游
token 更换影响。
"""
import logging
import threading
import time

logger = logging.getLogger("integrations.gt_guard")


class GuangtieGuard(object):
    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.RLock()
        self._thread = None
        self._stop = False
        self._state = {}  # code -> {"failures": int, "last_attempt": ts, "last_url": str}
        self.interval = 15
        # 只在真的断流后换源。定时主动换源会 del+add 掐断下游，实测表现为
        # “看几分钟就卡住”，必须避免。token 失效本来就意味着上游已断，
        # 此时重连不会额外损失可用时间。
        self.refresh_interval = 0

    @classmethod
    def instance(cls):
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def ensure_started(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="guangtie-guard", daemon=True)
        self._thread.start()
        logger.info("guangtie guard started")

    def _run(self):
        while not self._stop:
            try:
                self.check_and_repair()
            except Exception as exc:
                logger.warning("guangtie guard loop error: %s", exc)
            time.sleep(self.interval)

    @staticmethod
    def _api():
        from app.integrations.guangtie import GuangtieApi
        return GuangtieApi()

    @staticmethod
    def _zlm():
        from app.utils.GlobalUtils import g_zlm
        return g_zlm

    @staticmethod
    def _streams():
        from app.models import StreamModel
        return list(StreamModel.objects.filter(pull_stream_type=41, gt_guard_enabled=1))

    def _online(self, code):
        try:
            media = self._zlm().getMediaList()
            for item in media:
                if item.get("app") == "live" and item.get("name") == code:
                    return int(item.get("video_width") or 0) > 0
        except Exception:
            return False
        return False

    @staticmethod
    def _media_map(media):
        return {(item.get("app"), item.get("name")): item for item in media}

    @staticmethod
    def _online_item(media_map, code):
        item = media_map.get(("live", code))
        return bool(item and int(item.get("video_width") or 0) > 0)

    def _current_url(self, code):
        try:
            media = self._zlm().getMediaList()
            for item in media:
                if item.get("app") == "live" and item.get("name") == code:
                    return item.get("originUrl") or ""
        except Exception:
            pass
        return ""

    def _mark(self, code, ok):
        state = self._state.setdefault(code, {"failures": 0, "last_attempt": 0.0})
        state["last_attempt"] = time.time()
        state["failures"] = 0 if ok else state["failures"] + 1

    def _backoff(self, code):
        failures = self._state.get(code, {}).get("failures", 0)
        return min(30, 2 ** min(failures, 5))

    def refresh(self, stream):
        """强制换源：重新取流并更新 ZLM 代理。"""
        code = stream.name or stream.code
        with self._lock:
            try:
                url = self._api().preview_url(code, stream_type=1)
            except Exception as exc:
                self._mark(code, False)
                logger.warning("guangtie refresh fetch failed stream=%s: %s", code, exc)
                return False, str(exc)
            self._drop_proxy(code)
            key, msg = self._add_proxy(stream, code, url)
            if key:
                self._mark(code, True)
                state = self._state.setdefault(code, {})
                state["last_url"] = url
                state["last_refresh"] = time.time()
                logger.info("guangtie refresh ok stream=%s", code)
                return True, "success"
            self._mark(code, False)
            logger.warning("guangtie refresh proxy failed stream=%s: %s", code, msg)
            return False, msg

    def _add_proxy(self, stream, code, url):
        zlm = self._zlm()
        key, msg = zlm.addStreamProxy(app="live", name=code, origin_url=url,
                                      is_audio=int(stream.is_audio or 0))
        if key or "already exists" not in str(msg):
            return key, msg
        # ZLM 里残留了同名死代理（status=1 正在重连）时，必须先强关协议再删代理，
        # 否则 add 永远返回 already exists，流就再也拉不起来。
        logger.info("guangtie proxy stale, force rebuild stream=%s", code)
        self._drop_proxy(code)
        return zlm.addStreamProxy(app="live", name=code, origin_url=url,
                                  is_audio=int(stream.is_audio or 0))

    def _drop_proxy(self, code):
        zlm = self._zlm()
        ok, _msg = zlm.delStreamProxy(app="live", name=code)
        if ok:
            return True
        for schema in ("rtsp", "fmp4", "flv", "hls"):
            try:
                zlm.close_streams(schema=schema, app="live", name=code)
            except Exception:
                pass
        return zlm.delStreamProxy(app="live", name=code)[0]

    def ensure(self, stream):
        """添加或开启转发时调用，保证 ZLM 有固定拉流。"""
        code = stream.name or stream.code
        with self._lock:
            if self._online(code):
                state = self._state.setdefault(code, {})
                if not state.get("last_url"):
                    current = self._current_url(code)
                    if current:
                        state["last_url"] = current
                state.setdefault("last_refresh", time.time())
                return True, "online"
            return self.refresh(stream)

    def last_url(self, code):
        return self._state.get(code, {}).get("last_url") or ""

    def check_and_repair(self):
        from app.models import StreamModel
        now = time.time()
        try:
            media_map = self._media_map(self._zlm().getMediaList())
        except Exception:
            return
        for stream in self._streams():
            code = stream.name or stream.code
            state = self._state.get(code, {})
            if now - state.get("last_attempt", 0.0) < self._backoff(code):
                continue
            if self._online_item(media_map, code):
                state["failures"] = 0
                if stream.forward_state != 1:
                    StreamModel.objects.filter(pk=stream.pk).update(forward_state=1)
                # 可选：仅在显式配置了正数周期时才主动换源（默认关闭）。
                if self.refresh_interval > 0 and \
                        now - state.get("last_refresh", 0.0) >= self.refresh_interval:
                    ok, msg = self.refresh(stream)
                    if ok:
                        StreamModel.objects.filter(pk=stream.pk).update(forward_state=1)
                    else:
                        logger.warning("guangtie guard active refresh failed stream=%s: %s", code, msg)
                continue
            if stream.forward_state != 0:
                StreamModel.objects.filter(pk=stream.pk).update(forward_state=0)
            ok, msg = self.refresh(stream)
            if ok:
                StreamModel.objects.filter(pk=stream.pk).update(forward_state=1)
            else:
                logger.warning("guangtie guard retry pending stream=%s: %s", code, msg)


def get_guard():
    return GuangtieGuard.instance()
