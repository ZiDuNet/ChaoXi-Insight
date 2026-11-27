#!/usr/bin/env python3
"""把 YOLO ONNX 量化成 VitisAI 可上 NPU 的 a8w8 模型。

令 NPU 可用需要同时满足三件事，缺一即静默回退 CPU：

1. 模型是 a8w8 量化图（FP32/FP16 都不行）——本脚本负责这一步；
2. 图里没有多输出 ``Split``（VitisAI 只支持单输出，需改写成 Slice）；
3. 运行时有 ``XILINX_XRT`` 环境变量（run.sh 已自动导出）。

用法::

    python tools/quantize_npu.py in.onnx out.onnx [--no-fix-split]
"""
import argparse
import os
import sys

import numpy as np


def fix_multi_output_split(model):
    """Rewrite every multi-output Split as per-slice Slice nodes.

    VitisAI's xir frontend aborts with ``only support single output`` on
    YOLO's Detect head otherwise; the rewrite is value-preserving.
    """
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    graph = model.graph
    initializers = {init.name: init for init in graph.initializer}
    rewritten = 0
    nodes = []
    for node in graph.node:
        if node.op_type != "Split" or len(node.output) <= 1:
            nodes.append(node)
            continue
        axis = next((attr.i for attr in node.attribute if attr.name == "axis"), 1)
        split_name = node.input[1] if len(node.input) > 1 else None
        sizes = None
        if split_name and split_name in initializers:
            sizes = numpy_helper.to_array(initializers[split_name]).tolist()
        if not sizes:
            nodes.append(node)
            continue
        start = 0
        for index, output in enumerate(node.output):
            size = int(sizes[index])
            tags = []
            for suffix, value in (("st", start), ("en", start + size), ("ax", axis)):
                name = "split_%s_%d_%d" % (suffix, rewritten, index)
                graph.initializer.append(
                    numpy_helper.from_array(np.array([value], dtype=np.int64), name))
                tags.append(name)
            nodes.append(helper.make_node(
                "Slice", [node.input[0]] + tags, [output],
                name="%s_slice_%d" % (node.name or "split", index)))
            start += size
        rewritten += 1
    if rewritten:
        del graph.node[:]
        graph.node.extend(nodes)
    return rewritten


def dedupe_node_names(model):
    """Give duplicate node names a suffix; some quantizers emit collisions."""
    seen = set()
    renamed = 0
    for node in model.graph.node:
        if node.name in seen:
            renamed += 1
            node.name = "%s__dup%d" % (node.name, renamed)
        seen.add(node.name)
    return renamed


def build_reader(input_name, shape, samples):
    from onnxruntime.quantization import CalibrationDataReader

    class RandomReader(CalibrationDataReader):
        def __init__(self):
            self._items = iter([
                {input_name: np.random.rand(*shape).astype(np.float32)}
                for _ in range(samples)
            ])

        def get_next(self):
            return next(self._items, None)

    return RandomReader()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("target")
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--no-fix-split", action="store_true")
    args = parser.parse_args()

    import onnx

    model = onnx.load(args.source)
    if not args.no_fix_split:
        count = fix_multi_output_split(model)
        print("已改写多输出 Split: %d" % count)
    dedupe_node_names(model)
    staged = args.target + ".staged.onnx"
    onnx.save(model, staged)

    from quark.onnx import A8W8_QCONFIG, ModelQuantizer

    shape = [dim.dim_value or 1 for dim in model.graph.input[0].type.tensor_type.shape.dim]
    ModelQuantizer(A8W8_QCONFIG).quantize_model(
        staged, args.target, build_reader(model.graph.input[0].name, shape, args.samples))
    os.remove(staged)
    print("量化完成: %s" % args.target)


if __name__ == "__main__":
    sys.exit(main())
