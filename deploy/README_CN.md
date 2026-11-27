# 潮汐明鉴部署指南

目标：同一份代码运行在 NVIDIA、AMD（Ryzen AI MAX+ 395 / ROCm / XDNA）、
Rockchip RK3568/RK3588 以及普通 x86/ARM Linux 上。硬件探测、依赖选择、
视频解码和推理后端都通过同一套平台配置决定。

## 1. 部署方式怎么选

| 方式 | 适合场景 | 说明 |
| --- | --- | --- |
| Docker Compose | 产品交付、快速升级、隔离依赖 | 推荐；需要主机 Docker、对应 GPU 容器运行时 |
| 主机部署 | 瑞芯微等驱动深度耦合设备、离线包 | `deploy/linux/install.sh` 自动安装 |
| systemd | 已安装到 `/opt/chaoxi-insight` 的一体机 | 使用 `deploy/ubuntu/*.service` 模板 |

无论哪种方式，生产都由两个进程组成：

- `web`：HTTP、ZLM、GB28181 SIP、录像恢复、页面和媒体接口。
- `analysis`：解码、推理池、布控规则、告警 outbox。

两者通过 `CHAOXI_RUNTIME_DIR/analysis.sock` 通信。Web 重启不会中断分析；
不要把 Web 改成多 worker，它只启动一份媒体/SIP 资源。页面并发用 gunicorn 线程扩展。

## 2. Docker Compose

### 2.1 通用步骤

```bash
cp .env.example .env
# 编辑 .env：数据库、线程数、节点名
docker compose up -d --build
```

首次启动会从 `deploy/docker/config.default.json` 初始化
`/var/lib/chaoxi/config/config.json`。建议同时设置本机局域网地址：

```bash
CHAOXI_EXTERNAL_HOST=192.168.1.10
CHAOXI_SIP_IP=192.168.1.10
CHAOXI_PUBLIC_BASE_URL=http://192.168.1.10:10001
CHAOXI_MEDIA_PUBLIC_BASE_URL=http://192.168.1.10:10002
```

默认使用 SQLite。需要 PostgreSQL 时：

```bash
# .env
CHAOXI_DB_ENGINE=postgresql
CHAOXI_DB_PASSWORD=change-me-now

docker compose --profile pg up -d --build
```

查看状态：

```bash
docker compose ps
docker compose logs -f analysis web
docker compose exec analysis .venv/bin/python manage.py platform_check --probe
```

### 2.2 NVIDIA

前置条件：

- 主机安装 NVIDIA 驱动和 NVIDIA Container Toolkit。
- `nvidia-container-cli info` / `nvidia-smi` 正常。
- GB10 等 ARM 设备必须构建 `linux/arm64` 镜像，不能用 x86 镜像。

```bash
docker compose -f docker-compose.yml -f docker-compose.nvidia.yml up -d --build
```

需要 NVDEC 时，在 `.env` 设置：

```bash
INSTALL_NVDEC_FFMPEG=1
```

构建阶段会下载带 CUDA/NVDEC 的 FFmpeg；离线交付建议预先把它放进
`tools/ffmpeg/bin/`，或构建带该目录的镜像。

### 2.3 AMD Ryzen AI MAX+ 395

前置条件：

- 主机安装 `amdgpu`/ROCm 驱动，存在 `/dev/kfd` 与 `/dev/dri/renderD*`。
- XDNA NPU 存在 `/dev/accel/accel0`，并安装 XRT 与 Ryzen AI 运行库。

```bash
docker compose -f docker-compose.yml -f docker-compose.amd.yml up -d --build
```

AMD 覆盖文件默认挂载：

- `/opt/rocm` → ROCm 运行库
- `/opt/xilinx/xrt` → XRT
- `/opt/ryzen_ai` → VitisAI/vaip 配置

路径不同时在 `.env` 设置 `CHAOXI_XRT_DIR`、`CHAOXI_RYZEN_AI_DIR`。
该文件设置 `INSTALL_AMD_RUNTIME=1`，镜像内会安装 ROCm PyTorch 和独立 VitisAI venv。

### 2.4 Rockchip RK3568/RK3588

```bash
docker compose -f docker-compose.yml -f docker-compose.rockchip.yml up -d --build
```

Rockchip 覆盖文件共享宿主 `/dev` 和板载 `librknnrt.so`，因为不同板卡的
`/dev/video*`、MPP、RKNPU 节点差异很大。仅建议在专用一体机使用。
如果 `librknnrt.so` 不在 `/usr/lib`，修改覆盖文件中的挂载路径。
该覆盖文件固定使用 `python:3.11-slim-bookworm`，因为 RKNN 2.3.2 的
aarch64 wheel 目前只提供 cp311。

### 2.5 网络与端口

Compose 使用 `network_mode: host`，原因：

- GB28181 RTP 端口段（默认 UDP 20002–30000）。
- ZLM 的 RTSP/RTMP/RTC 与摄像头回源需要大量动态端口。
- 媒体直连地址必须与主机地址一致，bridge 模式会引入额外 NAT 问题。

因此仅支持 Linux 主机 Docker；Docker Desktop（Windows/macOS）请改用主机部署。

默认端口：

| 服务 | 端口 |
| --- | --- |
| Web | TCP 10001 |
| ZLM HTTP/WS | TCP 10002 |
| RTSP | TCP 10554 |
| RTMP | TCP 10935 |
| GB28181 SIP | UDP 15060 |
| GB28181 RTP | UDP 20002–30000 |

### 2.6 持久化

| Compose 卷 | 内容 |
| --- | --- |
| `chaoxi_config` | `config.json` |
| `chaoxi_db` | SQLite |
| `chaoxi_runtime` | analysis.sock、缓存、锁 |
| `chaoxi_upload` | 模型权重、上传文件 |
| `chaoxi_storage` | 告警图片、录像 |
| `chaoxi_logs` | 运行日志 |

升级镜像不会删除这些卷。备份至少覆盖 `chaoxi_config`、`chaoxi_db`、
`chaoxi_runtime`、`chaoxi_upload` 和 `chaoxi_storage`。其中
`chaoxi_runtime/workflows/weights` 保存已发布流程固定的检测权重；
丢失后布控仍会显示存在，但检测节点会因权重缺失而无法运行。
主机部署时对应备份项目根目录下的 `.runtime/workflows/`（可用
`CHAOXI_WORKFLOW_DIR` 覆盖）。

## 3. 主机部署

### 3.1 一键安装

支持 apt、dnf、yum、zypper 发行版，自动识别 x86_64/aarch64 和加速器：

```bash
chmod +x deploy/linux/*.sh
./deploy/linux/install.sh
```

安装脚本会：

1. 安装 Python 3.10+、FFmpeg、OpenCV 运行库和字体；
2. 按架构和加速器选择依赖清单；
3. 创建 `.venv`；
4. 生成 `deploy/linux/chaoxi.env` 和 `platform.env`；
5. 修正 `config.json` 的 ZLM/存储路径；
6. 自动建库、迁移、写入默认数据；
7. 打印平台探测结果。

AMD 运行时默认不安装，需要显式开启：

```bash
CHAOXI_INSTALL_AMD_RUNTIME=1 ./deploy/linux/install.sh
# 或
./deploy/linux/install.sh --amd-runtime
```

### 3.2 启动

```bash
# 终端 A
./deploy/linux/run.sh analysis

# 终端 B
./deploy/linux/run.sh web
```

开发时可用单进程：

```bash
./deploy/linux/run.sh web-dev
```

### 3.3 自检

```bash
./deploy/linux/check.sh
./deploy/linux/check.sh --json > platform.json
```

重点确认：

- 加速器：`nvidia` / `amd` / `rockchip` / `cpu`
- 视频解码：`ffmpeg_cuda` / `ffmpeg_vaapi` / `ffmpeg_rkmpp` / `ffmpeg_cpu`
- NPU：AMD XDNA、Rockchip RKNPU 或 none
- ZLM 二进制与当前架构一致

### 3.4 systemd

仓库已提供 `deploy/ubuntu/chaoxi-insight-web.service` 和
`chaoxi-insight-analysis.service`。按实际安装目录修改 `User`、
`WorkingDirectory`、`Environment` 后安装：

```bash
sudo cp deploy/ubuntu/chaoxi-insight-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now chaoxi-insight-analysis chaoxi-insight-web
```

如果使用 `deploy/linux/chaoxi.env`，把 unit 中的
`EnvironmentFile=` 指向该文件；分析服务必须先启动。

## 4. 平台能力矩阵

| 能力 | NVIDIA | AMD MAX+ 395 | RK3568/RK3588 | 通用 CPU |
| --- | --- | --- | --- | --- |
| 视频硬解 | NVDEC | VAAPI/VCN | MPP/rkmpp | 软解 |
| GPU 推理 | CUDA/TensorRT | ROCm/HIP | Mali 仅显示 | 无 |
| NPU 推理 | 无 | VitisAI XDNA | RKNN | 无 |
| 依赖 | `requirements-linux.txt` | 主依赖 + `requirements-amd.txt` 运行时 | `requirements-linux-arm64.txt` | `requirements-cpu.txt` |
| Compose 覆盖 | `.nvidia.yml` | `.amd.yml` | `.rockchip.yml` | 默认 |

平台识别代码在 `app/services/platform_profile.py`，统一命令：

```bash
.venv/bin/python manage.py platform_check --probe
.venv/bin/python manage.py platform_check --fix-config
.venv/bin/python manage.py platform_check --json
```

## 5. 常见问题

**NVIDIA 镜像里看不到 GPU**

确认使用 NVIDIA 覆盖文件，并且主机已安装 NVIDIA Container Toolkit。
GB10 是 ARM64，必须构建 ARM64 镜像。

**AMD 显示 VAAPI 但推理在 CPU**

检查 `/dev/kfd`、`/dev/dri/renderD*`、`/opt/rocm`。NPU 需要 XRT、
`vaip_config.json` 和 a8w8 量化模型；FP16/FP32 模型不会真正运行在 XDNA 上。

**RK3568 有设备节点但 FFmpeg 不硬解**

确认使用项目内 `tools/ffmpeg-rkmpp` 且探测结果包含 `h264_rkmpp`。
Docker 部署必须共享 `/dev` 并挂载板载 `librknnrt.so`。

**Web 启动但分析不可用**

检查 `CHAOXI_ANALYSIS_SOCKET` 是否存在、所属目录权限是否为 700，
以及 `analysis` 容器/进程是否健康。Web 不会自动代替分析进程。

**数据库切换后启动失败**

数据库引擎在安装时确定。SQLite 与 PostgreSQL 切换视为换库，
需要迁移 `tools/migrate_sqlite_to_pg.py` 或重新初始化；不要直接改环境变量后复用旧数据。
