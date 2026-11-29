#!/usr/bin/env python3
"""INT8 recalibration with real camera frames (RK3568)."""
import os
from rknn.api import RKNN
rknn = RKNN(verbose=False)
assert rknn.config(mean_values=[[0,0,0]], std_values=[[255,255,255]],
                   target_platform="rk3568", optimization_level=3) == 0
assert rknn.load_onnx(model="20260705205352_yolo11n.onnx") == 0
assert rknn.build(do_quantization=True, dataset="dataset_real.txt") == 0
assert rknn.export_rknn("yolo11n_int8_real.rknn") == 0
rknn.release()
print("DONE size=%d" % os.path.getsize("yolo11n_int8_real.rknn"), flush=True)
