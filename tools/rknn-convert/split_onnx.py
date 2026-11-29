#!/usr/bin/env python3
"""Split final Concat into two outputs so box/cls quantize independently."""
import onnx
from onnx import helper, shape_inference
m = onnx.load("20260705205352_yolo11n.onnx")
g = m.graph
# remove final concat
nodes = [n for n in g.node if n.name != "/model.23/Concat_5"]
del g.node[:]
g.node.extend(nodes)
del g.output[:]
vi = {v.name: v for v in list(g.value_info) + list(g.output)}
for name in ["/model.23/Mul_2_output_0", "/model.23/Sigmoid_output_0"]:
    if name in vi:
        g.output.append(vi[name])
    else:
        g.output.append(helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, None))
m = shape_inference.infer_shapes(m)
onnx.checker.check_model(m)
onnx.save(m, "yolo11n_split.onnx")
print("saved yolo11n_split.onnx outputs:", [o.name for o in m.graph.output])
