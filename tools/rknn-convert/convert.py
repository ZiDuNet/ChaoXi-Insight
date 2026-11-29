#!/usr/bin/env python3
"""YOLO11n ONNX -> RK3568 RKNN (RKNN Toolkit2 2.3.2)"""
import os
from rknn.api import RKNN

ONNX = "20260705205352_yolo11n.onnx"
DATASET = "dataset.txt"


def convert(quant, out):
    print("\n========== convert %s quant=%s ==========" % (out, quant), flush=True)
    rknn = RKNN(verbose=True)
    ret = rknn.config(
        mean_values=[[0, 0, 0]],
        std_values=[[255, 255, 255]],
        target_platform="rk3568",
        optimization_level=3,
    )
    assert ret == 0, "config failed"
    ret = rknn.load_onnx(model=ONNX)
    assert ret == 0, "load_onnx failed"
    ret = rknn.build(do_quantization=quant, dataset=DATASET if quant else None)
    assert ret == 0, "build failed"
    ret = rknn.export_rknn(out)
    assert ret == 0, "export failed"
    rknn.release()
    print("DONE %s size=%d" % (out, os.path.getsize(out)), flush=True)


if __name__ == "__main__":
    convert(False, "yolo11n_fp16.rknn")
    convert(True, "yolo11n_int8.rknn")
