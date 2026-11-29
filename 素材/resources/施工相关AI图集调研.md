# 施工相关 AI 图集调研

调研日期：2026-11-19  
范围：公开可查看、可下载或可申请获取的工程/施工图像数据集，重点关注施工安全与施工质量。本文仅整理信息和入口，未下载数据集。

> 注意：页面可访问或文件可下载，不代表数据可自由商用。训练、再分发或商用前，应核对数据集本身的许可、原始图像版权和引用要求。

## 施工安全

| 数据集 | 内容与规模 | 标注/适用任务 | 获取入口与许可 |
|---|---|---|---|
| [OSHA-driven Safety Dataset](https://www.openconstruction.org/datasets/detail.html?id=OSHA-safety) | 约 55,594 张图像，28 类，包括安全帽、反光背心、安全鞋、脚手架、围栏、机械、火烟等 | 目标框；适合安全合规和现场危险目标检测 | [OpenConstruction 数据页](https://www.openconstruction.org/datasets/detail.html?id=OSHA-safety) 提供 [GitHub 数据源](https://github.com/amr21006/PhD_Safety_Management_Object_Detection)。许可需在数据仓库中进一步核实。 |
| [Construction Site Safety Dataset](https://www.openconstruction.org/datasets/detail.html?id=Weak_and_Self_supervision) | 7,435 张图像，4 类：工人、安全帽、安全带、吊钩 | 多边形分割标注；适合远距离监控场景 | [GitHub 数据源](https://github.com/kmk0119804/Weak_and_Self-supervision)；OpenConstruction 目录标注 MIT。 |
| [CPPE：Construction Personal Protective Equipment Dataset](https://www.openconstruction.org/datasets/detail.html?id=CPPE) | 932 张图像，3 类：安全帽、背心、工人 | 目标框；适合快速试验 PPE 检测 | [GitHub 数据源](https://github.com/ruoxinx/PPE-Detection-Pose)；许可为 CC BY-NC 4.0（署名、非商业）。 |
| [ConstructionSite 10k](https://www.openconstruction.org/datasets/detail.html?id=ConstructionSite-10k) | 10,013 张施工现场图像 | 图像描述、视觉问答、目标框；适用于施工现场理解及多模态模型任务 | [Hugging Face 数据集](https://huggingface.co/datasets/LouisChen15/ConstructionSite)；许可为 CC BY-NC 4.0（署名、非商业）。 |

## 施工质量与结构表面缺陷

| 数据集 | 内容与规模 | 标注/适用任务 | 获取入口与许可 |
|---|---|---|---|
| [Concrete Cracks Image Dataset（CCID）](https://data.mendeley.com/datasets/fgjy2s3nk7) | 2,126 张混凝土图像，分为有裂缝和无裂缝两类 | 图像分类；适合裂缝筛查 | Mendeley Data 页面可查看和下载；许可为 CC BY 4.0。 |
| [Dataset for continuity-preserving crack detection](https://www.openconstruction.org/datasets/detail.html?id=TOPO-Loss-Crack) | 7,710 张图像，裂缝与背景两类 | 像素级掩码；适合裂缝检测/分割 | [OpenConstruction 数据页](https://www.openconstruction.org/datasets/detail.html?id=TOPO-Loss-Crack) 指向 [Zenodo 数据记录](https://doi.org/10.5281/zenodo.6769028)；目录标注 CC BY 4.0。 |
| [混凝土结构表面缺陷病害训练图库集](https://www.nbsdc.cn/general/dataDetail?id=66606cd0195d266d328f3692&type=1) | 约 2.6 GB、2,145 个文件；包含箱梁表面的裂缝、网状裂缝、剥落、蜂窝、麻面等病害图像 | jpg、txt、xml 等文件；适合桥梁混凝土表面病害识别 | 国家基础学科公共科学数据中心页面可查看详情。页面许可和具体下载条件需打开后核对。 |
| [CDR-dataset](https://github.com/Malo818/CDR-dataset) | 混凝土表面 12 类缺陷：模板错位/变形、裂缝、渗水、夹杂、漏浆、气孔、麻面、空洞、蜂窝、缺角、露筋等 | 按缺陷类别组织图像；适合多类别缺陷分类 | GitHub 仓库提供数据说明和下载方式；目前未确认到明确的数据许可，使用前需检查仓库是否提供授权。 |

## 初步筛选建议

- **施工安全检测**：先看 OSHA-driven Safety Dataset，类别较多；若重点是远距离监控和分割，可看 Construction Site Safety Dataset。
- **裂缝分割**：先看 7,710 张像素级标注的数据集。
- **多种混凝土表面缺陷**：先看国家数据中心图库集或 CDR-dataset；注意确认下载条件和授权。
- **桥梁场景、中文说明**：国家基础学科公共科学数据中心的混凝土结构表面缺陷图库较相关。

## 覆盖范围与限制

目前整理到的数据主要覆盖 PPE/现场风险识别，以及混凝土、桥梁表面病害。钢筋绑扎、模板安装、混凝土浇筑、构件尺寸偏差等施工工序质量数据相对少见；本列表未确认到同时满足“公开下载、标注清晰、许可明确”的综合性图集。
