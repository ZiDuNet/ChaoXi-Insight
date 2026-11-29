"""广铁（线网综合安防平台）海康开放接口适配器。

平台使用 AK/SK 签名（HMAC-SHA256），没有登录会话；预览地址是分钟级短命 token，
必须取到后立刻交给 ZLM 拉流，失效后再重新签名取一次。

实测结论：
- 签名串是 7 行，POST 带 body 不加 Content-MD5。
- previewURLs 返回内网地址 ``192.168.0.43:554``，公网只映射 ``554/6014``，
  需要把 host 改写成 ``www.xianwang.center:554``。
"""
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid

import requests

logger = logging.getLogger("integrations.guangtie")


class GuangtieApi(object):
    HOST = "https://www.xianwang.center:8443"
    APPKEY = "28254430"
    SECRET = "TLQKWUB4HPjUMKtFR9xp"
    INNER_HOST = "192.168.0.43:554"
    PUBLIC_HOST = "www.xianwang.center:554"

    def __init__(self, timeout=15):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = False

    def _sign(self, method, path, date, nonce):
        string_to_sign = "\n".join([
            method,
            "*/*",
            "application/json",
            date,
            "x-ca-key:%s" % self.APPKEY,
            "x-ca-nonce:%s" % nonce,
            path,
        ])
        digest = hmac.new(self.SECRET.encode("utf-8"),
                          string_to_sign.encode("utf-8"), hashlib.sha256).digest()
        return base64.b64encode(digest).decode("utf-8")

    def _post(self, path, body=None):
        body = body or {}
        date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        nonce = str(uuid.uuid4())
        signature = self._sign("POST", path, date, nonce)
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Date": date,
            "X-Ca-Key": self.APPKEY,
            "X-Ca-Nonce": nonce,
            "X-Ca-Signature": signature,
            "X-Ca-Signature-Headers": "x-ca-key,x-ca-nonce",
        }
        resp = self.session.post(
            self.HOST + path, data=json.dumps(body), headers=headers,
            timeout=self.timeout, verify=False,
        )
        try:
            return resp.json()
        except ValueError:
            return {"code": "-1", "msg": "HTTP %s: %s" % (resp.status_code, resp.text[:200])}

    @staticmethod
    def _ok(data):
        return bool(data) and str(data.get("code", "")) == "0"

    def list_regions(self):
        result = []
        page_no = 1
        while True:
            resp = self._post("/artemis/api/resource/v1/regions", {
                "pageNo": page_no, "pageSize": 500,
                "orderBy": "regionName", "orderType": "asc",
            })
            if not self._ok(resp):
                raise RuntimeError("拉取广铁区域失败: %s %s" % (resp.get("code"), resp.get("msg")))
            data = resp.get("data") or {}
            result.extend(data.get("list") or [])
            total = int(data.get("total") or 0)
            if page_no * 500 >= total or not data.get("list"):
                break
            page_no += 1
        return result

    def region_tree(self):
        regions = self.list_regions()
        nodes = {}
        for region in regions:
            nodes[region.get("indexCode")] = {
                "index_code": region.get("indexCode"),
                "name": region.get("name"),
                "parent_index_code": region.get("parentIndexCode"),
                "children": [],
            }
        roots = []
        for code, node in nodes.items():
            parent = node.get("parent_index_code")
            if parent and parent in nodes and parent != code:
                nodes[parent]["children"].append(node)
            else:
                roots.append(node)

        def sort_tree(items):
            items.sort(key=lambda x: (x.get("name") or ""))
            for item in items:
                sort_tree(item.get("children") or [])

        sort_tree(roots)
        return roots

    def list_cameras(self):
        result = []
        page_no = 1
        while True:
            resp = self._post("/artemis/api/resource/v1/cameras", {
                "pageNo": page_no, "pageSize": 500,
                "orderBy": "cameraName", "orderType": "asc",
            })
            if not self._ok(resp):
                raise RuntimeError("拉取广铁摄像头失败: %s %s" % (resp.get("code"), resp.get("msg")))
            data = resp.get("data") or {}
            for cam in data.get("list") or []:
                result.append({
                    "index_code": cam.get("cameraIndexCode"),
                    "name": cam.get("cameraName"),
                    "region_index_code": cam.get("regionIndexCode"),
                    "status": cam.get("status"),
                    "status_name": cam.get("statusName"),
                    "install_location": cam.get("installLocation"),
                    "treaty_type": cam.get("treatyType"),
                })
            total = int(data.get("total") or 0)
            if page_no * 500 >= total or not data.get("list"):
                break
            page_no += 1
        return result

    def _preview_url(self, index_code, stream_type, protocol, transcode):
        resp = self._post("/artemis/api/video/v2/cameras/previewURLs", {
            "cameraIndexCode": index_code,
            "streamType": int(stream_type),
            "protocol": protocol,
            "transmode": 0,
            "expand": "transcode=%s" % transcode,
            "streamform": "ps",
        })
        if not self._ok(resp):
            raise RuntimeError("广铁取流失败: %s %s" % (resp.get("code"), resp.get("msg")))
        url = ((resp.get("data") or {}).get("url") or "").strip()
        if not url:
            raise RuntimeError("广铁取流返回空地址")
        return url.replace(self.INNER_HOST, self.PUBLIC_HOST)

    def preview_url(self, index_code, stream_type=1, protocol="rtsp"):
        """取公网预览地址，默认让平台转码为 H.264。

        广铁原码流普遍是 H.265，浏览器/MSE 不能直接解 HEVC，之前靠 ZLM 起
        ffmpeg 转码副本，源一换副本就断流卡死。改成平台侧转码 H.264 后，
        ZLM 直拉即可播放，无需本地转码，守护器换源也不再有副本需要重建。
        """
        try:
            return self._preview_url(index_code, stream_type, protocol, 1)
        except Exception:
            # 个别设备/平台策略不允许转码时，退回原始码流
            return self._preview_url(index_code, stream_type, protocol, 0)
