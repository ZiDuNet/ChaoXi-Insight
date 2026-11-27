# web-portal —— vibecam 内部理解门户

给内部销售、售前、研发与项目同学的**统一理解入口**：五张海报 + 一页门户 + 一页术语对照，回答三个问题——这是什么、为什么这么设计、边界在哪。

纯静态站点：零依赖、零构建、可离线打开、可内网直接分享。

## 怎么打开

| 方式 | 命令 / 操作 |
| --- | --- |
| 本地文件 | 双击 `web-portal/index.html` |
| 起服务（推荐，剪贴板复制功能可用） | `python3 -m http.server -d web-portal 7801`，再访问 `http://127.0.0.1:7801/` |

> 复制话术按钮依赖 `navigator.clipboard`，在 `file://` 下可能被浏览器禁用；其余内容不受影响。

## 内容结构

| 文件 | 内容 |
| --- | --- |
| `index.html` | 门户首页：Hero、三种讲法（15 秒 / 2 分钟 / 对客户）、五张海报入口、五个数字、五条常见误解、出处 |
| `poster-01-what.html` | P-01 监控室里不用再坐人 —— 这是什么，含告警报告样例 |
| `poster-02-three-layers.html` | P-02 贵的事少做，便宜的事多做 —— 为什么必须三层（图纸风） |
| `poster-03-alert.html` | P-03 报警之前先过一遍审 —— 一条告警的六步，含一次驳回实例 |
| `poster-04-assets.html` | P-04 137 项不是 137 个模型 —— 家底方格图、A/B/C 分档、场景预设 |
| `poster-05-limits.html` | P-05 先说不能的 —— 能做 / 做不到 / 得先定、机位体检示例、四条口径 |
| `glossary.html` | 术语对照：14 个词 + 常见错说法 |
| `assets/` | `base.css`（token 与门户骨架）、`poster.css`（纸张系统）、`portal.css`（门户组件）、`portal.js`（仅复制按钮） |

## 改内容的三条规矩

1. **数字只从 registry 来**。137 / 24 / 20 / 753 / A68·B45·C1 全部出自 `registry/hazard-items.yaml` 与 `registry/knowledge/`。要改数字，先改注册表，再回来改海报，两处不一致比错数字更伤。
2. **海报一张只讲一件事**，标题就是结论句。新增海报沿用 `P-0X` 编号与侧边书脊，`index.html` 与各页的「上一张 / 下一张」同步更新。
3. **口径以 `docs/SPEC.md` 为准**。海报上的「能 / 不能 / 得先定」任何一个字变了，先改 SPEC，再改海报，并在 `docs/chat/` 留档。

## 导出 PNG（发群、贴 PPT）

海报页带裸图模式：URL 加 `?bare=1` 去掉站点头栏与页脚，只留纸张。用 Chrome headless 按 A4 竖版 2 倍导出：

```bash
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
for pair in "01:poster-01-what" "02:poster-02-three-layers" "03:poster-03-alert" "04:poster-04-assets" "05:poster-05-limits"; do
  n=${pair%%:*}; f=${pair##*:}
  "$CHROME" --headless=new --disable-gpu --hide-scrollbars \
    --user-data-dir=.tmp/chrome-profile --window-size=1240,1754 \
    --force-device-scale-factor=2 --virtual-time-budget=3000 \
    --screenshot="marketing/image/portal/vibecam-poster-$n.png" \
    "file://$PWD/web-portal/$f.html?bare=1"
done
```

产出 2480 × 3508 PNG（A4 300dpi），落在 `marketing/image/portal/`。

## 打印

直接浏览器打印：`@page` 已按 A4 竖版设定，每张海报独占一页，站点头栏与页脚自动隐藏。

## 设计约定

- **纸**：混凝土灰 `#D8D4CB`；图纸蓝 `#10425C`（仅 P-02）；沥青黑 `#1F1F1C`（仅 P-03）。
- **响色**：安全黄 `#F1C400` 全站只有一个用途——标出结论（默认开启项、研判这一环、底线）。
- **字体分工**：黑体（PingFang SC）说“我们的判断”；宋体（Songti SC）只用于引图集原文，字体本身承担“这是原文”的信息；Avenir Next Condensed 只用于编号与数字。
- **书脊**：左侧竖排 `P-0X`，让五张成为一套；海报内部尺寸全部用 `cqw`，缩放时版式不散。
- **不做的**：不使用圆角卡片、渐变装饰、阴影堆叠；所有线条与色块都对应信息（分档、分组、机位格子）。