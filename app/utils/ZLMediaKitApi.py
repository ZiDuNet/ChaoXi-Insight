import hashlib
import hmac
import ipaddress
import time
from urllib.parse import urlsplit

import requests
from framework.settings import PROJECT_UA
from app.utils import Utils
from app.utils.LanguageUtils import LANG_VIEWS_USE_LANG_T

class ZLMediaKitApi():
    # HTTPS 反向代理下的媒体地址带签名，播放器请求不再依赖会话 Cookie
    MEDIA_SIGN_TTL = 6 * 3600

    def __init__(self, logger, config):
        self.__logger = logger
        self.__config = config
        self.default_stream_app = "live"
        self.default_push_stream_app = "analyzer"
        self.timeout = 30
        self.__logger.info("ZLMediaKitApi.__init__()")

    def __byteFormat(self, bytes, suffix="bps"):

        factor = 1024
        for unit in ["", "K", "M", "G"]:
            if bytes < factor:
                return f"{bytes:.2f}{unit}{suffix}"
            bytes /= factor

    @staticmethod
    def _strip_port(host):
        """Return a bare host name.

        ``request.get_host()`` and a hand-written ``config.host`` may both carry
        ``:port``.  Media URLs append their own port, so keeping the original
        port produces impossible addresses such as ``127.0.0.1:10001:10002``.
        """
        value = (host or "").strip()
        if value.startswith("["):
            end = value.find("]")
            return value[1:end] if end > 0 else value
        if value.count(":") == 1:
            return value.split(":", 1)[0]
        return value

    def _public_host(self, request_ip=None, request_host=None):
        host = self._strip_port(request_host) or self._strip_port(request_ip)
        if not host or host == "0.0.0.0":
            host = self._strip_port(self.__config.externalHost)
        if not host or host == "0.0.0.0":
            host = self._strip_port(self.__config.internalHost)
        return host

    def _public_ip(self, request_ip=None, request_host=None):
        """纯主机/IP（去掉 Web 端口），用于拼接 ZLM 的媒体端口。"""
        host = self._public_host(request_ip, request_host)
        if host and host.count(":") == 1:  # IPv4:port 或 [IPv6]:port
            host = host.rsplit(":", 1)[0]
        return host

    def _use_media_proxy(self, request_scheme=None, request_ip=None, request_host=None):
        """Whether browser media should use the same-origin proxy.

        A public reverse proxy usually exposes only HTTP/HTTPS; ZLM's own
        10002 port is then unreachable from the browser. HTTPS always needs
        the proxy to avoid mixed content. HTTP also needs it when the request
        reaches us through the configured public entry or a domain name.
        Direct LAN IP access can keep using ZLM's ws/http port.
        """
        scheme = (request_scheme or "").strip().lower()
        if scheme == "https":
            return True
        host = self._public_host(request_ip, request_host).strip().lower()
        if not host:
            return False
        public_base = str(getattr(self.__config, "publicBaseUrl", "") or "").strip()
        if public_base:
            try:
                public_host = (urlsplit(public_base).hostname or "").strip().lower()
            except ValueError:
                public_host = ""
            if public_host and public_host == host:
                return True
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            return host not in ("localhost",)

    def _media_public_base(self, request_scheme=None):
        """Optional public ZLM base URL, e.g. https://zlm.example.com."""
        value = str(getattr(self.__config, "mediaPublicBaseUrl", "") or "").strip()
        if not value:
            return None
        if "://" not in value:
            value = "http://" + value
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        if (request_scheme or "").strip().lower() == "https" and parsed.scheme != "https":
            # Browsers block http media on an https page; fall back to the
            # same-origin proxy unless a secure ZLM address is configured.
            return None
        return value.rstrip("/")

    def _media_public_url(self, path, request_scheme=None):
        base = self._media_public_base(request_scheme)
        if not base:
            return None
        return "%s/%s" % (base, str(path or "").lstrip("/"))

    def _media_public_ws_base(self, request_scheme=None):
        base = self._media_public_base(request_scheme)
        if not base:
            return None
        parsed = urlsplit(base)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        path = parsed.path.rstrip("/")
        return "%s://%s%s" % (scheme, parsed.netloc, path)

    def _media_proxy_base(self, request_scheme=None, request_ip=None, request_host=None):
        """同源 /media/zlmedia 基础地址，HTTP/HTTPS 均可用。"""
        if self._media_public_base(request_scheme):
            return None
        if not self._use_media_proxy(request_scheme, request_ip, request_host):
            return None
        scheme = "https" if (request_scheme or "").strip().lower() == "https" else "http"
        return "%s://%s/media/zlmedia" % (scheme, self._public_host(request_ip, request_host))

    def _media_sign_query(self, path):
        secret = str(getattr(self.__config, "safe", "") or "")
        exp = int(time.time()) + self.MEDIA_SIGN_TTL
        msg = "%s|%d" % (path, exp)
        sign = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]
        return "?exp=%d&sign=%s" % (exp, sign)

    @staticmethod
    def verify_media_sign(path, exp, sign, secret):
        try:
            exp = int(exp)
        except (TypeError, ValueError):
            return False
        if exp < int(time.time()):
            return False
        msg = "%s|%d" % (path, exp)
        expected = hmac.new(str(secret or "").encode("utf-8"), msg.encode("utf-8"),
                            hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(expected, str(sign or ""))

    def get_wsHost(self, request_ip=None, request_scheme=None, request_host=None):
        public_ws = self._media_public_ws_base(request_scheme)
        if public_ws:
            return public_ws
        if self._use_media_proxy(request_scheme, request_ip, request_host):
            # 同源代理只支持 HTTP 流，前端会回退到 HTTP-fMP4/FLV
            return ""
        __ip = self._public_ip(request_ip, request_host)
        return "ws://" + __ip + ":" + str(self.__config.mediaHttpPort)

    def get_hlsUrl(self, app, name, request_ip=None, request_scheme=None, request_host=None):
        public_url = self._media_public_url("%s/%s.hls.m3u8" % (app, name), request_scheme)
        if public_url:
            return public_url
        __base = self._media_proxy_base(request_scheme, request_ip, request_host)
        if __base:
            path = "%s/%s.hls.m3u8" % (app, name)
            return "%s/%s%s" % (__base, path, self._media_sign_query(path))
        __ip = self._public_ip(request_ip, request_host)
        __address = "http://" + __ip + ":" + str(self.__config.mediaHttpPort)
        return "%s/%s/%s.hls.m3u8" % (__address , app, name)

    def get_httpFlvUrl(self, app, name, request_ip=None, request_scheme=None, request_host=None):
        public_url = self._media_public_url("%s/%s.live.flv" % (app, name), request_scheme)
        if public_url:
            return public_url
        __base = self._media_proxy_base(request_scheme, request_ip, request_host)
        if __base:
            path = "%s/%s.live.flv" % (app, name)
            return "%s/%s%s" % (__base, path, self._media_sign_query(path))
        __ip = self._public_ip(request_ip, request_host)
        __address = "http://" + __ip + ":" + str(self.__config.mediaHttpPort)
        return "%s/%s/%s.live.flv" % (__address, app, name)

    def get_rtspUrl(self, app, name, request_ip=None):
        __ip = self.__config.externalHost
        if __ip == "0.0.0.0" and request_ip:
            # （v4.725新增） 使用实时请求ip代替逻辑
            __ip = request_ip
        __address = "rtsp://" + __ip + ":" + str(self.__config.mediaRtspPort)
        return "%s/%s/%s" % (__address, app, name)
    def get_rtmpUrl(self, app, name, request_ip=None):
        __ip = self.__config.externalHost
        if __ip == "0.0.0.0" and request_ip:
            # （v5.017新增） 使用实时请求ip代替逻辑
            __ip = request_ip
        __address = "rtmp://" + __ip + ":" + str(self.__config.mediaRtmpPort)
        return "%s/%s/%s" % (__address, app, name)
    def get_wsMp4Url(self, app, name, request_ip=None, request_scheme=None, request_host=None):
        public_ws = self._media_public_ws_base(request_scheme)
        if public_ws:
            return "%s/%s/%s.live.mp4" % (public_ws, app, name)
        if self._use_media_proxy(request_scheme, request_ip, request_host):
            return ""
        __ip = self._public_ip(request_ip, request_host)
        __address = "ws://" + __ip + ":" + str(self.__config.mediaHttpPort)
        return "%s/%s/%s.live.mp4" % (__address, app, name)

    def get_wsFlvUrl(self, app, name, request_ip=None, request_scheme=None, request_host=None):
        public_ws = self._media_public_ws_base(request_scheme)
        if public_ws:
            return "%s/%s/%s.live.flv" % (public_ws, app, name)
        if self._use_media_proxy(request_scheme, request_ip, request_host):
            return ""
        __ip = self._public_ip(request_ip, request_host)
        __address = "ws://" + __ip + ":" + str(self.__config.mediaHttpPort)
        return "%s/%s/%s.live.flv" % (__address, app, name)

    def get_httpMp4Url(self, app, name, request_ip=None, request_scheme=None, request_host=None):
        public_url = self._media_public_url("%s/%s.live.mp4" % (app, name), request_scheme)
        if public_url:
            return public_url
        __base = self._media_proxy_base(request_scheme, request_ip, request_host)
        if __base:
            path = "%s/%s.live.mp4" % (app, name)
            return "%s/%s%s" % (__base, path, self._media_sign_query(path))
        __ip = self._public_ip(request_ip, request_host)
        __address = "http://" + __ip + ":" + str(self.__config.mediaHttpPort)
        return "%s/%s/%s.live.mp4" % (__address, app, name)

    # ------------------------------------------------------------------
    # H.265/HEVC 浏览器兼容
    #
    # 浏览器端 EasyPlayer 只有 H.264 能可靠地用 MSE/WebCodecs 硬解；H.265 走
    # wasm 软解时常出现半帧错位（左暗右亮、中间接缝）。ZLM 自带 ffmpeg 拉流
    # 转码能力，这里把 HEVC 源转成 H.264 副本再给浏览器播放，源流本身完全
    # 不动，分析侧仍然直接读原始 RTSP。
    # ------------------------------------------------------------------
    H264_COMPAT_SUFFIX = "_h264"

    @staticmethod
    def is_hevc_codec(codec_name):
        value = str(codec_name or "").strip().lower()
        return value in ("hevc", "h265", "h.265")

    def compat_stream_name(self, app, name, codec_name=None):
        """返回浏览器可播放的流名；非 HEVC 源返回原名。"""
        if not self.is_hevc_codec(codec_name):
            return name
        return "%s%s" % (name, self.H264_COMPAT_SUFFIX)

    def _compat_task_key(self, app, name):
        return "%s/%s%s" % (app, name, self.H264_COMPAT_SUFFIX)

    def ensureH264Compat(self, app, name, force=False, codec_name=None):
        """为 HEVC 源建立（或复用）H.264 转码副本。

        返回 ``(ok, message, stream_name)``。已存在的转码副本直接复用，避免
        每个播放请求都新起一个 ffmpeg 进程。``codec_name`` 可由调用方传入，
        省掉一次重复的 getMediaInfo 往返。
        """
        if not app or not name:
            return False, "missing app or name", name
        dst_name = "%s%s" % (name, self.H264_COMPAT_SUFFIX)
        info = self.getMediaInfo(app=app, name=dst_name)
        if info.get("success") and info.get("video_ready", True):
            if not force:
                return True, "reuse", dst_name
        codec = codec_name
        if codec is None:
            media = self.getMediaInfo(app=app, name=name)
            if not media.get("success"):
                return False, "source stream offline", dst_name
            codec = media.get("video_codec_name", "")
        if not self.is_hevc_codec(codec):
            return True, "no-transcode-needed", name
        src_url = self.get_rtspUrl(app=app, name=name, request_ip="127.0.0.1")
        dst_url = "rtmp://127.0.0.1:%d/%s/%s" % (
            int(self.__config.mediaRtmpPort), app, dst_name)
        try:
            res = requests.get(
                "{host}/index/api/addFFmpegSource".format(host=self.__config.mediaHttpHost),
                params={"secret": self.__config.mediaSecret, "src_url": src_url,
                        "dst_url": dst_url, "timeout_ms": 15000},
                headers={"User-Agent": PROJECT_UA}, timeout=self.timeout)
            payload = res.json() if res.status_code == 200 else {}
            if payload.get("code") == 0:
                self.__logger.info("H.265 转码副本已建立 %s/%s -> %s", app, name, dst_name)
                return True, "started", dst_name
            self.__logger.warning("H.265 转码失败 %s/%s: %s", app, name, payload.get("msg"))
            return False, str(payload.get("msg") or "addFFmpegSource failed"), dst_name
        except Exception as exc:
            self.__logger.warning("H.265 转码异常 %s/%s: %s", app, name, exc)
            return False, str(exc), dst_name

    def stopH264Compat(self, app, name):
        dst_name = "%s%s" % (name, self.H264_COMPAT_SUFFIX)
        try:
            requests.get(
                "{host}/index/api/delFFmpegSource".format(host=self.__config.mediaHttpHost),
                params={"secret": self.__config.mediaSecret, "key": self._compat_task_key(app, name)},
                headers={"User-Agent": PROJECT_UA}, timeout=self.timeout)
        except Exception as exc:
            self.__logger.warning("停止转码副本失败 %s/%s: %s", app, name, exc)

    def getThreadsLoad(self, timeout=None):
        __ret = False
        __msg = "zlm.getThreadsLoad()"
        __data = []
        try:
            url = "{host}/index/api/getThreadsLoad".format(host=self.__config.mediaHttpHost)
            params = {
                "secret": self.__config.mediaSecret
            }

            res = requests.post(url, headers={
                "User-Agent": PROJECT_UA
            }, json=params, timeout=self.timeout if timeout is None else timeout)

            if res.status_code == 200:
                res_json = res.json()
                # print(res_json)
                if 0 == res_json["code"]:
                    __ret = True
                    __msg = "success"
                    __data = res_json["data"]
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:
            __msg += " e:%s"%str(e)
            self.__logger.warning(__msg)

        return __ret, __msg, __data

    def addStreamProxy(self, app, name, origin_url, is_audio=0, vhost="__defaultVhost__", enable_rtmp=0,
                       rtp_type=0, fetch_mode=None):

        __key = None  # 添加成功返回的 "key" : "__defaultVhost__/proxy/0"  流的唯一标识
        __msg = "zlm.addStreamProxy(app=%s,name=%s,origin_url=%s,is_audio=%s,rtp_type=%s)" % (
            app, name, str(origin_url), str(is_audio), str(rtp_type))

        try:
            url = "{host}/index/api/addStreamProxy".format(host=self.__config.mediaHttpHost)
            params = {
                "secret": self.__config.mediaSecret,
                'vhost': vhost,
                'app': app,
                'stream': name,
                'url': origin_url
            }
            # rtsp拉流时，拉流方式：0：tcp，1：udp，2：组播
            params["rtp_type"] = 0 if rtp_type in (None, "", 0, "0") else int(rtp_type)
            # params["timeout_sec"] = 1; #  拉流超时时间，单位秒，float类型
            params["enable_hls"] = 0  # 是否转换成hls协议
            params["enable_mp4"] = 0  # 是否允许mp4录制
            # params["enable_rtsp"] = 1  # 是否转rtsp协议

            if enable_rtmp == 0:
                # 等于0，表示不开启rtmp转发
                params["enable_rtmp"] = 0  # 是否转rtmp / flv协议

            params["enable_ts"] = 0  # 是否转http - ts / ws - ts协议
            # params["enable_fmp4"] = 1  # 是否转http - fmp4 / ws - fmp4协议
            params["enable_audio"] = is_audio  # 转协议时是否开启音频
            params["add_mute_audio"] = 0  # 转协议时，无音频是否添加静音aac音频
            #  params["mp4_save_path"] = "" # mp4录制文件保存根目录，置空使用默认
            #  params["mp4_max_second"] = 1 #  mp4录制切片大小，单位秒
            #  params["hls_save_path"] = "" # hls文件保存保存根目录，置空使用默认

            res = requests.post(url, headers={
                "User-Agent": PROJECT_UA
            }, json=params, timeout=self.timeout)

            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    __key = res_json["data"]["key"]
                    __msg = "success"
                else:
                    raise Exception(str(res_json))

        except Exception as e:
            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)

        return __key, __msg

    def addFFmpegSource(self, app, name, src_url, timeout_ms=10000, enable_rtmp=0,
                        vhost="__defaultVhost__"):
        """用 ZLM 的 FFmpeg 拉流（兼容异常编码/协议）。

        注意：该链路按 config.ini 的 cmd 转码为 H.264，CPU 占用明显高于原生拉流，
        仅建议对原生拉流失败的源使用。
        """
        __key = None
        __msg = "zlm.addFFmpegSource(app=%s,name=%s,src_url=%s)" % (app, name, str(src_url))
        try:
            url = "{host}/index/api/addFFmpegSource".format(host=self.__config.mediaHttpHost)
            dst_url = "rtsp://127.0.0.1/{app}/{name}".format(app=app, name=name)
            params = {
                "secret": self.__config.mediaSecret,
                "src_url": src_url,
                "dst_url": dst_url,
                "timeout_ms": timeout_ms,
                "enable_hls": 0,
                "enable_mp4": 0,
                "enable_rtmp": 0 if enable_rtmp == 0 else 1,
                "enable_ts": 0,
            }
            res = requests.post(url, headers={
                "User-Agent": PROJECT_UA
            }, json=params, timeout=self.timeout)
            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    data = res_json.get("data") or {}
                    __key = data.get("key") or dst_url
                    __msg = "success"
                else:
                    raise Exception(str(res_json))
        except Exception as e:
            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)
        return __key, __msg

    def delFFmpegSource(self, key):
        """停止 addFFmpegSource 拉流进程。key 为 addFFmpegSource 返回的 key。"""
        __flag = False
        __msg = "zlm.delFFmpegSource(key=%s)" % str(key)
        try:
            url = "{host}/index/api/delFFmpegSource".format(host=self.__config.mediaHttpHost)
            res = requests.get(url, params={"secret": self.__config.mediaSecret, "key": key},
                               headers={"User-Agent": PROJECT_UA}, timeout=self.timeout)
            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"] and (res_json.get("data") or {}).get("flag", True):
                    __flag = True
                    __msg = "success"
                else:
                    raise Exception(str(res_json))
        except Exception as e:
            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)
        return __flag, __msg

    def delStreamProxy(self, app, name, vhost="__defaultVhost__"):

        __flag = False  # "flag" : true  成功与否
        __msg = "zlm.delStreamProxy(app=%s,name=%s)" % (app, name)


        key = "{vhost}/{app}/{name}".format(vhost=vhost, app=app, name=name)

        try:
            url = "{host}/index/api/delStreamProxy?secret={secret}&key={key}".format(
                host=self.__config.mediaHttpHost,
                secret=self.__config.mediaSecret,
                key=key
            )
            res = requests.get(url, headers={
                "User-Agent": PROJECT_UA
            }, timeout=self.timeout)
            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    if res_json["data"]["flag"]:
                        __flag = True
                        __msg = "success"
                    else:
                        raise Exception(str(res_json))
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:

            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)

        return __flag, __msg

    def close_streams(self, schema, app, name, vhost="__defaultVhost__"):

        __ret = False
        __msg = "zlm.close_streams(app=%s,name=%s)" % (app, name)

        try:
            url = "{host}/index/api/close_streams?secret={secret}&schema={schema}&vhost={vhost}&app={app}&stream={stream}&force=1".format(
                host=self.__config.mediaHttpHost,
                secret=self.__config.mediaSecret,
                vhost=vhost,
                schema=schema,
                app=app,
                stream=name,
            )
            res = requests.get(url, headers={
                "User-Agent": PROJECT_UA
            }, timeout=self.timeout)
            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    count_hit = res_json.get("count_hit",0)
                    count_closed = res_json.get("count_closed",0)

                    if count_hit > 0:
                        __ret = True
                        __msg = "success"
                    else:
                        raise Exception(str(res_json))
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:

            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)

        return __ret, __msg

    def openRtpServer(self, port, stream_id, tcp_mode=0):
        """
        开启RTP服务器（用于GB28181）

        Args:
            port: RTP端口
            stream_id: 流ID（通常是channel_id）
            tcp_mode: TCP模式（0=UDP, 1=TCP主动, 2=TCP被动）

        Returns:
            tuple: (success, msg, actual_port)
                success: 是否成功
                msg: 消息
                actual_port: 实际分配的端口（可能与请求的不同）
        """
        __msg = f"zlm.openRtpServer(port={port}, stream_id={stream_id}, tcp_mode={tcp_mode})"
        __actual_port = 0

        try:
            url = f"{self.__config.mediaHttpHost}/index/api/openRtpServer"
            params = {
                "port": port,
                "tcp_mode": tcp_mode,
                "stream_id": stream_id,
                "secret": self.__config.mediaSecret
            }

            res = requests.post(url, json=params, timeout=self.timeout)

            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    __actual_port = res_json.get("port", port)
                    __msg = f"success (actual_port={__actual_port})"
                    return True, __msg, __actual_port
                else:
                    __msg = f"failed: {res_json.get('msg', 'unknown error')}"
                    return False, __msg, 0
            else:
                __msg = f"HTTP {res.status_code}"
                return False, __msg, 0

        except Exception as e:
            __msg += f" e:{str(e)}"
            self.__logger.warning(__msg)
            return False, __msg, 0

    def closeRtpServer(self, name):

        __hit = 0
        __msg = "zlm.closeRtpServer(name=%s)" % name

        try:
            url = "{host}/index/api/closeRtpServer?secret={secret}&stream_id={stream_id}".format(
                host=self.__config.mediaHttpHost,
                secret=self.__config.mediaSecret,
                stream_id=name
            )
            res = requests.get(url, headers={
                "User-Agent": PROJECT_UA
            }, timeout=self.timeout)

            if res.status_code == 200:
                res_json = res.json()
                if 0 == res_json["code"]:
                    __hit = res_json["hit"]
                    __msg = "success"
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:
            __msg += " e:%s" % str(e)
            self.__logger.warning(__msg)

        return __hit, __msg

    def getMediaList(self,request_ip=None,request_scheme=None,request_host=None,strict=False):
        mediaList = []
        try:
            url = "{host}/index/api/getMediaList?secret={secret}".format(
                host=self.__config.mediaHttpHost,
                secret=self.__config.mediaSecret
            )
            res = requests.get(url, headers={
                "User-Agent": PROJECT_UA
            }, timeout=self.timeout)

            if 200 == res.status_code:
                res_json = res.json()
                if 0 == res_json.get("code"):
                    data = res_json.get("data")
                    if data:
                        __data_group = {}  # 视频流按照流名称进行分组
                        for d in data:
                            app = d.get("app")  # 应用名
                            name = d.get("stream")  # 流id
                            schema = d.get("schema")  # 协议
                            # 系统内部生成的 H.265->H.264 兼容副本不是摄像头，
                            # 不能出现在在线流列表、统计或自动同步里。
                            if name and str(name).endswith(self.H264_COMPAT_SUFFIX):
                                continue
                            app_name = "%s_%s" % (app, name)
                            v = __data_group.get(app_name)
                            if not v:
                                v = {}
                            v[schema] = d
                            __data_group[app_name] = v
                        for app_name, v in __data_group.items():
                            schema_clients = []
                            index = 0
                            d = None
                            for __schema, __d in v.items():
                                schema_clients.append({
                                    "schema": __schema,
                                    "readerCount": __d.get("readerCount")
                                })
                                if 0 == index:
                                    d = __d
                                index += 1
                            if d:
                                video_str = "无"
                                video_codec_name = None
                                video_width = 0
                                video_height = 0
                                audio_str = "无"
                                tracks = d.get("tracks", None)
                                if tracks:
                                    for track in tracks:
                                        # codec_id = track.get("codec_id","")
                                        codec_id_name = track.get("codec_id_name", "").lower()
                                        codec_type = track.get("codec_type", -1)  # Video = 0, Audio = 1
                                        # ready = track.get("ready","")

                                        if 0 == codec_type:  # 视频类型
                                            fps = track.get("fps")
                                            video_height = int(track.get("height", 0))
                                            video_width = int(track.get("width", 0))
                                            video_codec_name = codec_id_name

                                            video_str = "%s/%d/%dx%d" % (codec_id_name, fps, video_width, video_height)

                                        elif 1 == codec_type:  # 音频类型
                                            channels = track.get("channels")

                                            sample_bit = track.get("sample_bit")
                                            sample_rate = track.get("sample_rate")

                                            audio_str = "%s/%d/%d/%d" % (
                                                codec_id_name, channels, sample_rate, sample_bit)

                                produce_speed = self.__byteFormat(d.get("bytesSpeed"))  # 数据产生速度，单位byte/s

                                app = d.get("app")  # 应用名
                                name = d.get("stream")  # 流id
                                mediaList.append({
                                    "is_online": 1,
                                    "code": app_name,
                                    "an": app_name,
                                    "app_name": app_name,
                                    "app": app,
                                    "name": name,
                                    "produce_speed": produce_speed,
                                    "video": video_str,
                                    "video_codec_name": video_codec_name,
                                    "video_width": video_width,
                                    "video_height": video_height,
                                    "audio": audio_str,
                                    "originUrl": d.get("originUrl"),  # 推流地址
                                    "originType": d.get("originType"),  # 推流地址采用的推流协议类型
                                    "originTypeStr": d.get("originTypeStr"),  # 推流地址采用的推流协议类型（字符串）
                                    "clients": d.get("totalReaderCount"),  # 客户端总数量
                                    "schema_clients": schema_clients,
                                    "videoUrl": self.get_wsMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=request_scheme,request_host=request_host) or self.get_httpMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=request_scheme,request_host=request_host),
                                    "wsHost": self.get_wsHost(request_ip=request_ip,request_scheme=request_scheme,request_host=request_host),
                                    "wsMp4Url": self.get_wsMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=request_scheme,request_host=request_host),
                                    "httpMp4Url": self.get_httpMp4Url(app=app,name=name,request_ip=request_ip,request_scheme=request_scheme,request_host=request_host),
                                    "httpFlvUrl": self.get_httpFlvUrl(app=app,name=name,request_ip=request_ip,request_scheme=request_scheme,request_host=request_host),
                                })
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:

            self.__logger.warning("zlm.getMediaList(request_ip=%s) e:%s" % (request_ip,str(e)))
            if strict:
                raise RuntimeError("media list unavailable") from e

        return mediaList

    def getMediaInfo(self, app, name, schema="rtsp", vhost="__defaultVhost__",media_http_host=None,media_secret=None):
        mediaInfo = {}
        try:
            if media_http_host is None:
                media_http_host = self.__config.mediaHttpHost
            if media_secret is None:
                media_secret = self.__config.mediaSecret

            url = "{host}/index/api/getMediaInfo?secret={secret}&schema={schema}&vhost={vhost}&app={app}&stream={name}".format(
                host=media_http_host,
                secret=media_secret,
                schema=schema,
                vhost=vhost,
                app=app,
                name=name
            )
            res = requests.get(url, headers={
                "User-Agent": PROJECT_UA
            }, timeout=self.timeout)

            if 200 == res.status_code:
                res_json = res.json()
                if 0 == res_json["code"]:
                    """res_json示例
                    {
                        'aliveSecond': 851,
                        'app': 'live',
                        'bytesSpeed': 116449,
                        'code': 0,
                        'createStamp': 1757481125,
                        'isRecordingHLS': False,
                        'isRecordingMP4': False,
                        'originSock': {
                            'identifier': 'class mediakit::RtspPlayerImp-23',
                            'local_ip': '192.168.1.106',
                            'local_port': 32527,
                            'peer_ip': '192.168.1.15',
                            'peer_port': 9554
                        },
                        'originType': 4,
                        'originTypeStr': 'pull',
                        'originUrl': 'rtsp://192.168.1.15:9554/live/cam77506144ae',
                        'params': '',
                        'readerCount': 2,
                        'schema': 'rtsp',
                        'stream': 'cam17306fb84c',
                        'totalBytes': 101651752,
                        'totalReaderCount': 3,
                        'tracks': [{
                            'codec_id': 0,
                            'codec_id_name': 'H264',
                            'codec_type': 0,
                            'duration': 852751,
                            'fps': 25.0,
                            'frames': 21302,
                            'gop_interval_ms': 970,
                            'gop_size': 25,
                            'height': 1080,
                            'key_frames': 853,
                            'loss': 0.0,
                            'ready': True,
                            'width': 1920
                        }],
                        'vhost': '__defaultVhost__'
                    }
                    """

                    mediaInfo["aliveSecond"] = res_json.get("aliveSecond",0) # 存活时长
                    mediaInfo["totalReaderCount"] = res_json.get("totalReaderCount",0)
                    mediaInfo["bytes_speed"] = res_json.get("bytesSpeed", 0)  # 码率（字节/秒）
                    mediaInfo["reader_count"] = res_json.get("readerCount", 0)  # 当前读者数
                    mediaInfo["origin_type_str"] = res_json.get("originTypeStr", "")  # 拉流/推流/转协议
                    mediaInfo["origin_url"] = res_json.get("originUrl", "")  # 源地址
                    mediaInfo["create_stamp"] = res_json.get("createStamp", 0)  # 建流时间戳

                    tracks = res_json.get("tracks", None)
                    if tracks:
                        if len(tracks) > 0:
                            for track in tracks:
                                codec_type = int(track.get("codec_type", -1))  # Video = 0, Audio = 1
                                if 0 == codec_type:  # 视频类型


                                    mediaInfo["codec_id"] = track.get("codec_id")
                                    mediaInfo["video_codec_name"] = track.get("codec_id_name", "").lower()
                                    mediaInfo["video_width"] = int(track.get("width", 0))
                                    mediaInfo["video_height"] = int(track.get("height", 0))
                                    mediaInfo["video_fps"] = track.get("fps")
                                    mediaInfo["video_ready"] = bool(track.get("ready", True))
                                    mediaInfo["gop_size"] = int(track.get("gop_size", 0))

                                    mediaInfo["success"] = True

                                elif 1 == codec_type:  # 音频类型
                                    mediaInfo["audio_codec_name"] = str(track.get("codec_id_name", "")).lower()
                                    mediaInfo["audio_sample_rate"] = track.get("sample_rate", 0)
                                    mediaInfo["audio_channels"] = track.get("channels", 0)

                    if not mediaInfo.get("success"):
                        raise Exception(str(res_json))
                else:
                    raise Exception(str(res_json))
            else:
                raise Exception("status=%d" % res.status_code)

        except Exception as e:
            self.__logger.warning("zlm.getMediaInfo(app=%s,name=%s,schema=%s) e:%s" % (app,name,schema,str(e)))

        if mediaInfo.get("success"):
            return mediaInfo
        else:
            return {}
