# cx-ws-vibecam

CxAiWorkstation 产品线下的新项目，代号 **vibecam**。

- 仓库：`git@codeup.aliyun.com:4dbim/Product/Chaoxi/CxAiWorkstation/cx-ws-vibecam.git`
- 组织：4dbim / Product / Chaoxi / CxAiWorkstation
- 本地路径：`~/Develop/app.cx-ai-vibecam`
- 当前阶段：**业务蓝图待确认**（见 [docs/SPEC.md](docs/SPEC.md)）

## 目录说明

| 目录 | 用途 |
| --- | --- |
| `docs/` | 项目文档根目录。`SPEC.md` 为核心指导文件 |
| `docs/chat/` | 业务对话原文留档，文件名 `{MMDD_HHmm}_{中文短名}.md` |
| `docs/plan/` | 复杂方案的技术设计文档，同上命名规则 |
| `skills/` | 项目自有 skill，每个 skill 一个子目录，内含 `SKILL.md` |
| `cli/` | CLI 代码根目录；可执行入口脚本放仓库根目录 |
| `web/` | 产品 Web 前端根目录（Next.js + Tailwind + react-query + zustand） |
| `web-portal/` | 内部理解门户（静态站点：五张海报 + 术语对照），离线可开 |
| `prompts/` | 程序中使用的提示词，按 `{name}.md` 存放 |
| `research/` | 调研产出，按主题建子目录集中存放 |
| `resources/` | 外部资源（模型、素材、数据集等） |
| `marketing/` | 市场宣发物料：`site/` 客户落地页、`image/` 长图与海报、`ppt/`、`article/` |
| `data/` | 运行期产生的数据、数据库、日志 |
| `.tmp/` | 临时文件唯一合法目录，内容不入库 |

## 工作约定

- 开工前先读 `docs/SPEC.md`；业务有变更先更新 `SPEC.md`。
- 任何业务对话确认后留档到 `docs/chat/`，并把文件名写进 commit message。
- 调试脚本、临时产物放 `.tmp/scripts-{场景}/` 与 `.tmp/output-{场景}/`，不要散落。

## 常用命令

```bash
# 内部理解门户（零依赖静态站点）
python3 -m http.server -d web-portal 7801   # 内部理解门户 http://127.0.0.1:7801/
python3 -m http.server -d marketing/site 7802   # 客户落地页 http://127.0.0.1:7802/
```
