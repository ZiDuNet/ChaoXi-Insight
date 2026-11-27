# ONNX → RKNN 转换脚本（x86 转换机）

板端（RK3568）只能跑 `rknn-toolkit-lite2`，模型转换需在 x86 Linux 上用
`rknn-toolkit2==2.3.2` 完成（与板载 `librknnrt 2.3.2` 版本必须一致）。

## 转换环境踩坑

- Python 3.11 venv
- `onnx==1.16.2`（1.22 缺 `onnx.mapping`，会报 AttributeError）
- `setuptools==80.10.2`（84 缺 `pkg_resources`）
- 输入模型：`20260705205352_yolo11n.onnx`（YOLO11n COCO 80 类）

## 脚本

| 脚本 | 用途 |
|---|---|
| `convert.py` | 基础 FP16 / INT8 转换（直接用仓库图片校准，INT8 输出会塌缩，仅作对照） |
| `convert_int8_real.py` | 用真实摄像头帧校准的 INT8（仍塌缩，作对照） |
| `convert_int8_fix.py` | opt0 / 16bit 量化实验（均失败：仍塌缩 / x86 非法指令） |
| `convert_hybrid.py` | 官方混合量化实验（塌缩，toolkit 限制多） |
| `split_onnx.py` | **关键修复**：删掉最后 Concat，把最终输出拆成 boxes/scores 两个输出 |
| `convert_split.py` | **生产脚本**：对拆分后的 ONNX 做 INT8 转换（真实帧校准） |

## 为什么必须拆分输出

YOLO11 检测头最后把 box（0~637）和类别分数（0~1）拼成一个输出张量。INT8
量化用整个张量的范围计算 scale≈2.5，类别分数全部舍入为 0 → “识别不出任何东西”。
拆成两个输出后各自量化，类别分数正常（实测 0.25~0.38）。

板端 `app/analysis/engines/rknn_engine.py::_merge_split_outputs()` 会把
(1,4,N) + (1,80,N) 两个输出自动拼回 (1,84,N)，后处理无感知。

## 复现（生产模型）

```bash
# 1) 采集真实帧（板端 rkmpp 硬解抓帧），生成 dataset_real.txt
# 2) x86 转换机
python split_onnx.py            # yolo11n_split.onnx
python convert_split.py         # yolo11n_int8_split.rknn
# 3) 拷回板端 static/upload/weight/ 并在 Web 注册：input 640x640, rknn/npu
```
