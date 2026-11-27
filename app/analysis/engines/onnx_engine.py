"""OnnxRuntime 引擎实现 —— YOLO 5/8/11/26 + 全任务 + 设备支持

依赖：onnxruntime, opencv-python, numpy
推理设备：
  cpu -> CPUExecutionProvider
  cuda/gpu -> CUDAExecutionProvider（不可用回退 CPU）
"""
import ast
import logging
import os

from app.analysis.engines.base import BaseEngine, DetectionResult

logger = logging.getLogger("analysis.engines.onnx")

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

try:
    import onnxruntime as ort
    _ORT_AVAILABLE = True
except Exception:
    ort = None
    _ORT_AVAILABLE = False


from app.analysis.engines.ort_devices import (
    prepare_ort_runtime,
    provider_chain_effective,
    providers_for_device as _providers_for_device,
    session_options_for_device,
)


class OnnxEngine(BaseEngine):
    ENGINE_NAME = "onnxruntime"

    def __init__(self, **kwargs):
        super(OnnxEngine, self).__init__(**kwargs)
        self._session = None
        self._input_name = None
        self._output_names = None
        self.task_type = (kwargs.get("task_type") or "detect").lower()
        self.device = kwargs.get("device") or "cpu"
        if not self.providers:
            self.providers = _providers_for_device(self.device)

    @staticmethod
    def is_available():
        return _ORT_AVAILABLE and _CV2_AVAILABLE and _NP_AVAILABLE

    @staticmethod
    def version():
        if not _ORT_AVAILABLE:
            return None
        try:
            return getattr(ort, "__version__", "unknown")
        except Exception:
            return "unknown"

    def load(self):
        if not self.is_available():
            logger.warning("OnnxEngine: 依赖未安装 (ort=%s cv2=%s np=%s)", _ORT_AVAILABLE, _CV2_AVAILABLE, _NP_AVAILABLE)
            return False
        if not self.model_file or not os.path.exists(self.model_file):
            logger.warning("OnnxEngine: 模型文件不存在: %s", self.model_file)
            return False
        if not self.labels:
            self.labels = self._resolve_labels(self.model_file)
        try:
            prepare_ort_runtime(self.device)
            so = ort.SessionOptions()
            so.log_severity_level = 3
            if self.intra_op_threads is not None:
                so.intra_op_num_threads = self.intra_op_threads
                so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            self._session = ort.InferenceSession(self.model_file, sess_options=session_options_for_device(so, self.device),
                                                 providers=self.providers)
            self._input_name = self._session.get_inputs()[0].name
            self._output_names = [o.name for o in self._session.get_outputs()]
            if not self.labels:
                self.labels = self._labels_from_session()
            self._loaded = True
            self._warmup()
            logger.info("OnnxEngine: 已加载 %s, task=%s, labels=%d, providers=%s",
                        self.model_file, self.task_type, len(self.labels), self._session.get_providers())
            if (self.device.lower() not in ("cpu", "")
                    and not provider_chain_effective(self.device, self._session.get_providers())):
                logger.warning("OnnxEngine: 请求设备 %s 未生效，当前 provider=%s",
                               self.device, self._session.get_providers())
            return True
        except Exception as e:
            logger.error("OnnxEngine: 加载失败: %s", e)
            self._loaded = False
            self._session = None
            return False

    def _warmup(self):
        """Run one dummy forward so CUDA graph/autotune cost is not paid by the first camera frame."""
        if self._session is None:
            return
        try:
            input_meta = self._session.get_inputs()[0]
            shape = list(input_meta.shape or [])
            if len(shape) != 4:
                return
            iw, ih = self.input_size
            dims = []
            for index, dim in enumerate(shape):
                if isinstance(dim, int) and dim > 0:
                    dims.append(dim)
                elif index == 0:
                    dims.append(1)
                elif index == 1:
                    dims.append(3)
                elif index == 2:
                    dims.append(int(ih))
                else:
                    dims.append(int(iw))
            dummy = np.zeros(dims, dtype=np.float32)
            self._session.run(self._output_names, {self._input_name: dummy})
        except Exception as exc:
            logger.debug("OnnxEngine 预热失败（忽略）: %s", exc)

    @staticmethod
    def _parse_names(raw):
        if not raw:
            return []
        try:
            names = ast.literal_eval(str(raw))
        except (ValueError, SyntaxError, TypeError):
            return []
        if isinstance(names, dict):
            try:
                return [str(names[key]) for key in sorted(names, key=lambda item: int(item))]
            except (ValueError, TypeError):
                return [str(names[key]) for key in sorted(names)]
        if isinstance(names, (list, tuple)):
            return [str(item) for item in names]
        return []

    def _labels_from_session(self):
        """Read the class names Ultralytics writes into ONNX metadata.

        Without this, a model uploaded with an empty labels field decodes all
        detections as numeric ids, and every business rule targeting a name
        silently never matches.
        """
        if self._session is None:
            return []
        try:
            metadata = self._session.get_modelmeta().custom_metadata_map or {}
        except (AttributeError, RuntimeError, ValueError):
            return []
        return self._parse_names(metadata.get("names"))

    def max_batch_size(self):
        if self._session is None:
            return 1
        try:
            shape = self._session.get_inputs()[0].shape
            dim = shape[0]
            if isinstance(dim, int):
                return dim if dim > 0 else 16
            return 16
        except (AttributeError, IndexError, TypeError, ValueError):
            return 1

    def supports_batch(self):
        return self.max_batch_size() > 1

    def _preprocess(self, frame_bgr):
        iw, ih = self.input_size
        resized = cv2.resize(frame_bgr, (iw, ih))
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        blob = rgb.astype(np.float32) / 255.0
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        return blob

    def _preprocess_batch(self, frames):
        return np.concatenate([self._preprocess(frame) for frame in frames], axis=0)

    def infer_frame(self, frame_bgr):
        return self.decode_frame(self.forward_frame(frame_bgr), frame_bgr.shape)

    def forward_frame(self, frame_bgr, timing=None):
        self.require_frame(frame_bgr)
        blob = timing("preprocess_ms", self._preprocess, frame_bgr) if timing else self._preprocess(frame_bgr)
        if timing:
            return timing("forward_ms", self._session.run, self._output_names, {self._input_name: blob})
        return self._session.run(self._output_names, {self._input_name: blob})

    def forward_batch(self, frames, timing=None):
        """One session.run for N camera frames of the same model."""
        if not frames:
            return []
        self.require_frame(frames[0])
        blob = timing("preprocess_ms", self._preprocess_batch, frames) if timing else self._preprocess_batch(frames)
        outputs = (timing("forward_ms", self._session.run, self._output_names, {self._input_name: blob})
                   if timing else self._session.run(self._output_names, {self._input_name: blob}))
        batch_size = len(frames)
        split = [[] for _ in frames]
        for output in outputs:
            if not isinstance(output, np.ndarray) or output.ndim == 0 or output.shape[0] != batch_size:
                raise ValueError("model output is not batch-splittable")
            for index in range(batch_size):
                split[index].append(output[index:index + 1])
        return split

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

    def info(self):
        d = super(OnnxEngine, self).info()
        d["version"] = self.version()
        d["task_type"] = self.task_type
        d["device"] = self.device
        d["providers"] = self._session.get_providers() if self._session else []
        d["cuda_available"] = ("CUDAExecutionProvider" in (self._session.get_providers() if self._session else []))
        d["rocm_available"] = ("ROCMExecutionProvider" in (self._session.get_providers() if self._session else []))
        d["npu_available"] = any(provider in (self._session.get_providers() if self._session else [])
                                 for provider in ("VitisAIExecutionProvider",
                                                  "RyzenAIExecutionProvider"))
        return d

    def probe(self):
        info = {"engine": self.ENGINE_NAME, "available": self.is_available(),
                "version": self.version(), "input_shape": None, "output_shape": None,
                "labels": self.labels, "model_file": self.model_file,
                "task_type": self.task_type, "device": self.device}
        if not self.is_available() or not self.model_file or not os.path.exists(self.model_file):
            return info
        try:
            so = ort.SessionOptions()
            so.log_severity_level = 3
            sess = ort.InferenceSession(self.model_file, sess_options=so, providers=["CPUExecutionProvider"])
            inputs = sess.get_inputs()
            outputs = sess.get_outputs()
            info["input_shape"] = list(inputs[0].shape) if inputs else None
            info["output_shape"] = [list(o.shape) for o in outputs] if outputs else None
            if inputs and len(inputs[0].shape) >= 4:
                info["input_size_inferred"] = (int(inputs[0].shape[-1]), int(inputs[0].shape[-2]))
            if not self.labels:
                self._session = sess
                self.labels = self._labels_from_session() or self._resolve_labels(self.model_file)
                self._session = None
                info["labels"] = self.labels
        except Exception as e:
            info["error"] = str(e)
        return info
