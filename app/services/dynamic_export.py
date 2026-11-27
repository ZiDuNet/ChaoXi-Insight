"""Export a PyTorch YOLO checkpoint to an ONNX graph with a dynamic batch axis.

Static ``[1, 3, H, W]`` exports cannot share a forward across cameras: their
attention reshapes hard-code batch 1.  This service performs the real
ultralytics export instead of editing the ONNX shape metadata, which would
produce a graph that loads but fails on batch > 1.
"""

import hashlib
import os
import shutil
import time
from pathlib import Path


def _digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_dynamic_onnx(source, output_dir, imgsz=640, opset=17):
    source = Path(source)
    output_dir = Path(output_dir)
    if source.suffix.lower() not in (".pt", ".pth"):
        raise ValueError("只有 .pt/.pth PyTorch 模型可以导出动态 batch ONNX")
    if not source.is_file():
        raise ValueError("模型文件不存在")
    from ultralytics import YOLO

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    name = "%s_dynb_%s" % (stamp, source.stem[:48])
    workspace = output_dir / (name + ".export")
    workspace.mkdir(parents=True, exist_ok=False)
    staged = workspace / "model.pt"
    shutil.copy2(source, staged)
    try:
        exported = YOLO(str(staged)).export(format="onnx", imgsz=int(imgsz), dynamic=True,
                                            simplify=False, opset=int(opset))
    except Exception:
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    produced = Path(exported)
    if not produced.is_file():
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError("导出未生成 ONNX 文件")
    target = output_dir / (name + ".onnx")
    if target.exists():
        raise FileExistsError("导出目标已存在：%s" % target.name)
    shutil.move(str(produced), target)
    for suffix in (".labels", ".names"):
        labels_source = source.with_suffix(suffix)
        if labels_source.is_file():
            shutil.copy2(labels_source, target.with_suffix(suffix))
    shutil.rmtree(workspace, ignore_errors=True)
    return {
        "model_file": target.name,
        "model_file_size": target.stat().st_size,
        "path": str(target),
        "digest": _digest(target),
        "input_size": int(imgsz),
        "dynamic_batch": True,
    }
