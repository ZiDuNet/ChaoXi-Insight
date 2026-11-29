#!/usr/bin/env python3
import os, sys
from rknn.api import RKNN
def build(out, **cfg):
    print("==== %s %s ====" % (out, cfg), flush=True)
    rknn = RKNN(verbose=False)
    base = dict(mean_values=[[0,0,0]], std_values=[[255,255,255]], target_platform="rk3568")
    base.update(cfg)
    assert rknn.config(**base) == 0, "config failed"
    assert rknn.load_onnx(model="20260705205352_yolo11n.onnx") == 0
    assert rknn.build(do_quantization=True, dataset="dataset_real.txt") == 0
    assert rknn.export_rknn(out) == 0
    rknn.release()
    print("DONE %s size=%d" % (out, os.path.getsize(out)), flush=True)
try:
    build("yolo11n_int8_opt0.rknn", optimization_level=0)
except Exception as e:
    print("opt0 FAILED:", e, flush=True)
try:
    build("yolo11n_int8_w8a16.rknn", optimization_level=3, quantized_dtype="asymmetric_quantized-16")
except Exception as e:
    print("w8a16 FAILED:", e, flush=True)
