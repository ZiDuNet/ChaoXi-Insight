"""RKNN NPU 引擎 —— Rockchip RK3566/RK3568/RK3588 (rknn-toolkit-lite2)

依赖: rknn-toolkit-lite2, opencv-python, numpy
模型: 由 RKNN Toolkit2 在 x86 PC 上从 ONNX 转换出的 .rknn (target=rk3568)
设备: npu (RK3568 单核 NPU)

注意: RKNN 不做图像缩放/颜色转换，预处理在 BGR->RGB + resize 后以
uint8 NHWC 送入；后处理复用项目的 yolo_postprocess。
"""

import importlib.metadata
import logging
import os

from app.analysis.engines.base import BaseEngine, DetectionResult

logger = logging.getLogger("analysis.engines.rknn")

try:
    from rknnlite.api import RKNNLite
    _RKNN_AVAILABLE = True
except Exception:
    RKNNLite = None
    _RKNN_AVAILABLE = False

try:
    import numpy as np
    _NP_AVAILABLE = True
except Exception:
    np = None
    _NP_AVAILABLE = False

try:
    import cv2
    _CV2_AVAILABLE = True
except Exception:
    cv2 = None
    _CV2_AVAILABLE = False


class RknnEngine(BaseEngine):
    ENGINE_NAME = "rknn"

    def __init__(self, **kwargs):
        super(RknnEngine, self).__init__(**kwargs)
        self._rknn = None
        self.device = kwargs.get("device") or "npu"

    @staticmethod
    def is_available():
        return _RKNN_AVAILABLE and _NP_AVAILABLE and _CV2_AVAILABLE

    @staticmethod
    def version():
        try:
            return importlib.metadata.version("rknn-toolkit-lite2")
        except Exception:
            return None

    def load(self):
        if not self.is_available():
            logger.warning("RknnEngine: 依赖未安装 (rknn=%s cv2=%s np=%s)",
                           _RKNN_AVAILABLE, _CV2_AVAILABLE, _NP_AVAILABLE)
            return False
        if not self.model_file or not os.path.exists(self.model_file):
            logger.warning("RknnEngine: 模型文件不存在: %s", self.model_file)
            return False
        if not self.labels:
            self.labels = self._resolve_labels(self.model_file)
        try:
            self._rknn = RKNNLite(verbose=False)
            ret = self._rknn.load_rknn(self.model_file)
            if ret != 0:
                raise RuntimeError("load_rknn 失败, ret=%s" % ret)
            ret = self._rknn.init_runtime()
            if ret != 0:
                raise RuntimeError("init_runtime 失败, ret=%s" % ret)
            self._loaded = True
            self._warmup()
            logger.info("RknnEngine: 已加载 %s (RKNN Lite %s), task=%s, labels=%d",
                        self.model_file, self.version(), self.task_type, len(self.labels))
            return True
        except Exception as e:
            logger.error("RknnEngine: 加载失败: %s", e)
            try:
                if self._rknn is not None:
                    self._rknn.release()
            except Exception:
                pass
            self._rknn = None
            self._loaded = False
            return False

    def _warmup(self):
        if self._rknn is None:
            return
        try:
            iw, ih = self.input_size
            dummy = np.zeros((1, ih, iw, 3), dtype=np.uint8)
            self._rknn.inference(inputs=[dummy])
        except Exception as exc:
            logger.debug("RknnEngine 预热失败（忽略）: %s", exc)

    def _preprocess(self, frame_bgr):
        iw, ih = self.input_size
        resized = cv2.resize(frame_bgr, (iw, ih))
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        return np.ascontiguousarray(rgb[None, ...], dtype=np.uint8)

    @staticmethod
    def _merge_split_outputs(outputs):
        """兼容拆分输出版模型：boxes(1,4,N) + scores(1,nc,N) 两个输出时
        合并回标准 (1,4+nc,N)。拆分是为了避免 box/cls 共用一个 INT8
        量化区间导致类别分数全部塌缩为 0（见 docs/RK3568_ADAPTATION_CN.md）。"""
        if outputs is None or len(outputs) != 2:
            return outputs
        a, b = np.asarray(outputs[0]), np.asarray(outputs[1])
        if a.ndim == 3 and b.ndim == 3 and a.shape[0] == b.shape[0] == 1 \
                and a.shape[2] == b.shape[2] and a.shape[1] == 4 and b.shape[1] >= 1:
            return [np.concatenate([a, b], axis=1)]
        return outputs

    def forward_frame(self, frame_bgr, timing=None):
        self.require_frame(frame_bgr)
        blob = timing("preprocess_ms", self._preprocess, frame_bgr) if timing else self._preprocess(frame_bgr)
        if timing:
            outputs = timing("forward_ms", self._rknn.inference, [blob])
        else:
            outputs = self._rknn.inference(inputs=[blob])
        return self._merge_split_outputs(outputs)

    def infer_frame(self, frame_bgr):
        return self.decode_frame(self.forward_frame(frame_bgr), frame_bgr.shape)

    def decode_frame(self, outputs, shape, labels=None, conf_threshold=None, iou_threshold=None):
        height, width = shape[:2]
        from app.analysis.engines.yolo_postprocess import decode_outputs
        results = decode_outputs(
            outputs=outputs,
            algorithm_type=self.algorithm_type,
            task_type=self.task_type,
            labels=labels or self.labels,
            input_size=self.input_size,
            conf_threshold=self.conf_threshold if conf_threshold is None else conf_threshold,
            iou_threshold=self.iou_threshold if iou_threshold is None else iou_threshold,
            orig_size=(width, height),
            strict=True,
        )
        return [DetectionResult(**result) for result in results]

    def max_batch_size(self):
        return 1

    def supports_batch(self):
        return False

    def info(self):
        d = super(RknnEngine, self).info()
        d["version"] = self.version()
        d["task_type"] = self.task_type
        d["device"] = self.device
        d["npu_available"] = self.is_available()
        return d

    def probe(self):
        info = {"engine": self.ENGINE_NAME, "available": self.is_available(),
                "version": self.version(), "input_shape": None, "output_shape": None,
                "labels": self.labels, "model_file": self.model_file,
                "task_type": self.task_type, "device": self.device}
        if not self.is_available() or not self.model_file or not os.path.exists(self.model_file):
            return info
        try:
            rknn = RKNNLite(verbose=False)
            ret = rknn.load_rknn(self.model_file)
            if ret != 0:
                info["error"] = "load_rknn ret=%s" % ret
                return info
            rknn.release()
            if not self.labels:
                self.labels = self._resolve_labels(self.model_file)
                info["labels"] = self.labels
        except Exception as e:
            info["error"] = str(e)
        return info

    def release(self):
        try:
            if self._rknn is not None:
                self._rknn.release()
        except Exception:
            pass
        self._rknn = None
        self._loaded = False
