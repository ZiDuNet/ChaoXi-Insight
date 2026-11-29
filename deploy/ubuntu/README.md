# Ubuntu 开发环境

此包默认面向 Ubuntu 22.04/24.04，支持 x86_64 和 ARM64。

生产交付优先使用 [统一部署指南](../README_CN.md)：支持 Docker Compose、
Debian/RHEL 系主机安装，并覆盖 NVIDIA / AMD / Rockchip 三平台。

## 首次安装

```bash
chmod +x deploy/ubuntu/setup.sh deploy/ubuntu/run.sh
./deploy/ubuntu/setup.sh
```

安装脚本会：

1. 根据 CPU 架构选择对应的 ZLM 程序；
2. 将 `config.json` 中的 Windows 路径转换为 Ubuntu 路径；
3. 创建 `.venv` 并安装 `requirements-linux.txt`；
4. 选择数据库引擎并写入 `deploy/ubuntu/db.env`（默认 SQLite；选 PostgreSQL 时额外安装 `requirements-pg.txt`）；
5. 备份 SQLite 数据库、执行数据库迁移/建库和 Django 检查。

数据库引擎在安装时确定：

```bash
# 交互选择（推荐）
./deploy/ubuntu/setup.sh

# 无人值守：直接指定引擎
CHAOXI_DB_ENGINE=postgresql \
CHAOXI_DB_URL='postgresql://user:pass@127.0.0.1:5432/chaoxi_insight' \
./deploy/ubuntu/setup.sh
```

生成的 `db.env` 同时被 `run.sh` 和 systemd 单元（`EnvironmentFile=`）读取，
所以 systemd 部署无需再手改 unit 文件。切换引擎等同于换库，迁移见项目根 `README.md`
的「数据库：SQLite / PostgreSQL 双引擎」一节。

## AMD 平台

AMD Ryzen AI MAX+ 395 的安装、量化与实测数据见 [AMD_DEPLOY.md](AMD_DEPLOY.md)。

## 启动模式

```bash
./deploy/ubuntu/run.sh all       # 仅开发/现场兼容：Web 同时拥有分析
./deploy/ubuntu/run.sh web-dev   # 仅 Web/媒体，不创建分析 owner
```

`web-dev` 同样默认走 gunicorn；只想用 Django 热重载时显式设置
`CHAOXI_WEB_SERVER=runserver`。

生产部署必须使用双进程：

```bash
install -d -m 700 "$HOME/.local/state/chaoxi-insight"
export CHAOXI_RUNTIME_DIR="$HOME/.local/state/chaoxi-insight"
export CHAOXI_ANALYSIS_SOCKET="$CHAOXI_RUNTIME_DIR/analysis.sock"

# 终端 A：分析运行进程（pipeline、推理池、告警 outbox）
./deploy/ubuntu/run.sh analysis

# 终端 B：Web/媒体进程（gunicorn + 8 线程，HTTP、SIP、ZLM、录像恢复）
BIND=127.0.0.1:10001 ./deploy/ubuntu/run.sh web
```

`web` 默认用 `gunicorn` 的 `gthread` 单进程、8 线程模式：

```bash
CHAOXI_WEB_SERVER=runserver ./deploy/ubuntu/run.sh web   # 临时回退 Django 开发服务器
CHAOXI_WEB_THREADS=16 ./deploy/ubuntu/run.sh web        # 页面并发更高时调线程
```

`web` 必须设置 `CHAOXI_ANALYSIS_SOCKET`，并通过 Unix socket 代理分析请求；Web 进程
不会创建真实 `AnalysisManager`，因此重启 Web 不会停止分析。`analysis` 不绑定
HTTP/SIP/RTSP 端口。`web-dev` 只启动 Web 与媒体，并明确禁止在 Web 内创建分析 owner，
布控启动会提示分析运行服务不可用。`all` 仅作为开发及回退模式，会明确警告 Web
同时拥有分析。

## 巡检与压测

```bash
curl -H "Safe: $SAFE_KEY" http://127.0.0.1:10001/analysis/openMetrics
```

返回 Prometheus 文本：每路是否健康、分析 FPS、心跳年龄、shed、帧环分配、
推理积压、批处理次数、显存、告警队列与投递重试。可直接接 Prometheus/Grafana。
没有 `Safe` 头且未登录时返回 401/403，不暴露摄像头信息。

批处理要配合动态模型：静态 ONNX 会自动把批上限压到 1。「小模型」页对 `.pt` 模型
点击「动态批」可导出可合并推理的 ONNX，切换前会记录模型版本，可回滚。

`run.sh` 关闭热重载，避免修改代码时中断布控。不要把 gunicorn 改成多 Worker：
ZLM/SIP 启动锁、SQLite 连接和媒体恢复都是进程内资源，多 Worker 会重复启动服务。
并发不足时增加 `CHAOXI_WEB_THREADS`，或把反向代理放在前面。SIP 与媒体由
Web/媒体进程启动；媒体 API 就绪后恢复转发和录像。Web 和分析进程都以同一用户
运行、共用数据库和 `CHAOXI_RUNTIME_DIR`，并保持各自单实例。

## systemd

仓库提供 `chaoxi-insight-analysis.service` 与 `chaoxi-insight-web.service` 模板。
按现场路径修改 `User`、`WorkingDirectory` 和 `StateDirectory` 后：

```bash
sudo cp deploy/ubuntu/chaoxi-insight-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now chaoxi-insight-analysis chaoxi-insight-web
```

分析服务先启动；Web 通过 `Wants=` 与启动顺序依赖分析服务，但系统不会因为 Web
重启而重启分析。不要把分析 socket 目录设为共享可写，也不要将其暴露到网络。`CHAOXI_NODE_ID`
可设置节点标识；SQLite 模式下 `CHAOXI_DB_PATH` 可指定数据库文件，PostgreSQL 模式使用
`db.env` 中的连接参数。

切回 `all` 模式前，先停止独立分析进程，再在未设 `CHAOXI_ANALYSIS_SOCKET` 的环境
启动 Web。配置、压测结果与边界见项目根目录 `REALTIME_RUNTIME_DELIVERY_CN.md`。

## ZLM 动态库检查

如果流媒体无法启动，执行：

```bash
ldd zlm/bin.x86.gcc9.4/chaoxi_insight_zlm | grep "not found"
```

ARM64 环境将路径换成 `zlm/bin.arm.gcc9.4`。显示 `libssl` 缺失时，需要安装与目标 Ubuntu 版本及 CPU 架构匹配的 OpenSSL 运行库；不要直接混用其他发行版的软件包。

## 端口

- Django 管理端：TCP `10001`
- ZLM HTTP：TCP `10002`
- RTSP：TCP `10554`
- RTMP：TCP `10935`
- GB28181 SIP：UDP `15060`
- RTP 媒体：UDP `30001-40000`

开发机可在内网直接访问。正式暴露到公网前，请更换 `config.json` 和 SIP 中的默认密钥，使用 HTTPS 反向代理，并且不要把 ZLM HTTP 管理接口直接开放。
