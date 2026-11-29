#!/usr/bin/env python3
import os, glob
from rknn.api import RKNN
rknn = RKNN(verbose=False)
assert rknn.config(mean_values=[[0,0,0]], std_values=[[255,255,255]],
                   target_platform="rk3568", optimization_level=3) == 0
assert rknn.load_onnx(model="20260705205352_yolo11n.onnx") == 0
print("step1 with proposal ...", flush=True)
ret = rknn.hybrid_quantization_step1(dataset="dataset_real.txt", proposal=True)
print("step1 ret=", ret, flush=True)
assert ret == 0
model = "20260705205352_yolo11n.model"
data  = "20260705205352_yolo11n.data"
cfg   = "20260705205352_yolo11n.quantization.cfg"
for f in (model, data, cfg):
    print(f, os.path.exists(f), flush=True)
print("--- cfg float16 ops ---", flush=True)
print(open(cfg).read()[:2000], flush=True)
ret = rknn.hybrid_quantization_step2(model_input=model, data_input=data, model_quantization_cfg=cfg)
print("step2 ret=", ret, flush=True)
assert ret == 0
assert rknn.export_rknn("yolo11n_hybrid.rknn") == 0
rknn.release()
print("DONE size=%d" % os.path.getsize("yolo11n_hybrid.rknn"), flush=True)
