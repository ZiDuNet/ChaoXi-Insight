(() => {
  "use strict";

  const app = document.getElementById("workflowApp");
  if (!app) return;

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => [...document.querySelectorAll(selector)];
  const state = {
    bootstrap: null, current: null, graph: null, selected: null, edgeSelected: null, lastDeletion: null,
    connectionDrag: null, chainMode: true, chainInsertIndex: null, undoStack: [],
    inspectorError: null, validation: null,
    binding: null, bindings: [], bindingRuntime: null, deadLetterCount: 0, deadLetters: [],
    bindingGeometry: {}, bindingSlots: new Map(),
    bindingSelected: new Set(),
    bindingOverrides: {},
    bindingGraph: null, bindingGraphVersion: null, geometryEditor: null,
    bindingSaved: null, bindingVersionValue: "", bindingStreamValue: "", bindingWorkflowValue: "",
    bindManySelected: new Set(), cameraOverview: [], cameraFilter: "all", cameraSearch: "", cameraTotal: 0,
    bindingCameraTouched: false,
    bindingStream: null,
    eventPage: 1, samplePage: 1, sampleRows: [], trialTimer: null, integrations: null,
    eventImage: { original: "", annotated: "", view: "annotated" },
    releaseDismissed: 0,
    debug: { open: false, token: null, trace: [], warnings: [], selected: null, result: null,
      bindings: [], running: false, sourceKey: "", previewUrl: "", geometry: {},
      draw: { slot: null, shape: "polygon", mode: "rect", points: [], rectPending: null,
        hover: null, finished: false } },
  };
  const canvas = $("#workflowCanvas");
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const canEdit = app.dataset.canEdit === "true";
  const initialPanel = app.dataset.panel || "editor";
  const initialWorkflowId = Number(app.dataset.workflowId || 0);
  const templateMap = new Map();
  const nodeIdMap = new Map();
  const reverseNodeIdMap = new Map();
  const flowState = { importing: false };
  const MAPPABLE_KINDS = new Set(["text", "textarea", "key", "path", "value"]);
  const PALETTE_GROUP_HELP = {
    "业务": "常用业务场景：一个节点内部自动完成跟踪+区域+规则，不需要手动接「多帧跟踪」「区域在场」。",
    "输入": "视频帧或时间触发入口",
    "视觉": "YOLO 检测、跟踪、裁剪与视觉大模型",
    "后处理": "高级：需要自定义跟踪/区域/规则组合时使用；常用场景优先用上方「业务」节点。",
    "控制": "触发、过滤、分支、去重、节流与汇合",
    "数据": "第三方系统与知识库查询",
    "动作": "入库、计数、告警、通知与样本收集",
  };
  const PORT_TYPE_LABELS = {
    image: "图像", objects: "目标框", tracks: "轨迹", presence: "区域在场",
    fact: "事实", data: "结构化数据", event: "业务事件", alarm: "告警", same: "任意数据",
  };
  const SAMPLING_MIN_FPS = 0.2;
  const SAMPLING_MAX_FPS = 12;
  const PATH_LABELS = {
    vision: "视觉大模型", fields: "提取字段", scenes: "场景判定", summary: "摘要",
    status: "判定", score: "置信度", reason: "判定依据",
    data: "结构化数据", count: "计数", metric: "计数指标", total: "总数",
    direction: "方向", labels: "类别", objects: "目标", label: "类别", box: "检测框",
    track_id: "轨迹", region: "区域", fact: "事实", kind: "类型", seconds: "持续时长",
    knowledge: "知识库", references: "引用", title: "标题", text: "内容", query: "查询",
    lookup: "外部查询", record: "查询记录", event: "事件", id: "编号", severity: "级别",
    sample: "样本", branches: "分支", predictions: "预测", subject: "目标",
  };
  const FIELD_KEY_LABELS = {
    box_code: "卷烟条码", barcode: "条码", plate_number: "车牌号", person_name: "人员姓名",
    item_count: "物品数量", order_code: "单号", is_smoking: "是否吸烟",
  };
  const SCENE_KEY_LABELS = {
    smoking: "吸烟", blocked_exit: "通道堵塞", unsafe: "危险情况", patrol_issue: "巡检异常",
    carrying: "搬箱出门", carrying_box: "搬箱", issue: "异常情况", fire: "明火",
    intrusion: "入侵", fall: "人员倒地", no_helmet: "未戴安全帽",
  };
  const VLM_FIELD_TYPES = { text: "文本", number: "数字", boolean: "布尔", enum: "枚举" };
  const VLM_SCENE_TEMPLATES = [
    { key: "smoking", label: "吸烟", prompt: "画面中是否有人正在吸烟？仅手持烟盒不算，看不清输出 unknown。" },
    { key: "no_helmet", label: "未戴安全帽", prompt: "画面中是否存在进入作业区域但未佩戴安全帽的人员？" },
    { key: "fall", label: "人员倒地", prompt: "画面中是否有人倒地或明显失去行动能力？" },
    { key: "fire", label: "明火", prompt: "画面中是否出现明火或可见烟雾？" },
    { key: "intrusion", label: "入侵", prompt: "画面中是否有人或车辆进入未授权区域？" },
  ];
  // Suggested next hops per output type.  The first entries are the nodes
  // operators most often want after this kind of data, which keeps the
  // "可接" hint short and useful instead of alphabetical noise.
  const CONNECTION_PRIORITY = {
    objects: ["crop", "track", "filter", "presence", "object_gate", "appear", "detect", "detect_async"],
    tracks: ["line", "direction", "presence", "track", "crop", "object_gate", "appear"],
    image: ["motion", "detect", "detect_async", "vlm", "crop"],
    presence: ["area", "dwell", "density", "absence"],
    fact: ["condition", "record", "alarm", "notify", "review"],
    data: ["condition", "record", "alarm", "notify"],
    event: ["notify", "record", "review", "sample"],
    alarm: ["notify", "review", "record"],
  };
  const CONNECTION_GROUP_ORDER = { "视觉": 0, "后处理": 1, "控制": 2, "数据": 3, "动作": 4, "输入": 5 };
  const CHAIN_PALETTE_FALLBACK = [
    { key: "motion", type: "motion", label: "画面变化过滤", tone: "vision",
      description: "先判断画面是否变化，减少无效检测。", ports: "画面 → 画面", icon: "motion" },
    { key: "detect", type: "detect", label: "目标检测", tone: "vision",
      description: "识别画面里的人、车等目标。", ports: "画面 / 目标裁剪 → 目标", icon: "detect" },
    { key: "zone_rule", type: "intrusion", label: "区域规则", tone: "business",
      description: "按入侵、越线、停留等业务规则判断。", ports: "目标 / 轨迹 → 事实", icon: "area" },
    { key: "vlm", type: "vlm", label: "视觉大模型", tone: "ai",
      description: "理解画面，或判断是否命中业务场景。", ports: "画面 / 目标 → 结论", icon: "vlm" },
    { key: "condition", type: "condition", label: "条件分支", tone: "control",
      description: "根据字段值决定「是 / 否」继续。", ports: "结论 / 事实 → 是 / 否", icon: "condition" },
    { key: "lookup", type: "lookup", label: "外部数据查询", tone: "data",
      description: "查询库存、单据等外部业务数据。", ports: "事实 → 数据", icon: "lookup" },
    { key: "knowledge", type: "knowledge", label: "知识库检索", tone: "data",
      description: "检索业务规则，为判断补充依据。", ports: "文本 / 事实 → 片段", icon: "knowledge" },
    { key: "count", type: "count", label: "计数统计", tone: "action",
      description: "按总计、小时或区域累计目标数量。", ports: "目标 / 事实 → 数值", icon: "count" },
    { key: "output", type: "record", label: "事件输出", tone: "output",
      description: "保存事件、告警、推送或训练样本。", ports: "任意 → 结束", icon: "record" },
  ];
  const CHAIN_FIELD_LAYOUT = {
    motion: ["sensitivity"],
    detect: ["model", "labels", "min_score", "image"],
    zone_rule: ["region", "labels", "scope", "grace"],
    vlm: ["model", "mode", "prompt", "image"],
    condition: ["path", "op", "value"],
    lookup: ["connector", "query", "path", "flag"],
    knowledge: ["collection", "query", "path"],
    count: ["metric", "period", "direction", "labels"],
    output: ["kind", "title", "status", "evidence"],
  };
  const typeLabel = (type) => PORT_TYPE_LABELS[type] || type || "未知数据";
  let flow = null;

  function toast(message, error = false, action = null) {
    const element = $("#workflowToast");
    element.replaceChildren(document.createTextNode(message));
    if (action) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "workflow-toast-action";
      button.textContent = action.label || "撤销";
      button.addEventListener("click", () => {
        element.hidden = true;
        action.onClick?.();
      });
      element.append(button);
    }
    element.hidden = false;
    element.style.borderColor = error ? "#d92d20" : "#98a2b3";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { element.hidden = true; }, action ? 8000 : 4200);
  }

  function askConfirm(message) {
    return new Promise((resolve) => confirmDialog(message, () => resolve(true), () => resolve(false)));
  }

  async function request(action, query = {}, body = null) {
    const url = body === null ? `/workflow/api?${new URLSearchParams({ action, ...query })}` : "/workflow/api";
    const response = await fetch(url, body === null ? { credentials: "same-origin" } : {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(body),
    });
    const result = await response.json().catch(() => ({ ok: false, error: `HTTP ${response.status}` }));
    if (!response.ok || !result.ok) throw new Error(result.error || `HTTP ${response.status}`);
    return result.data;
  }

  function option(select, value, label) {
    const item = document.createElement("option");
    item.value = value ?? "";
    item.textContent = label;
    select.append(item);
    return item;
  }

  function setOptions(select, items, label, value, placeholder = "") {
    const previous = select.value;
    select.replaceChildren();
    if (placeholder) option(select, "", placeholder);
    for (const item of items || []) {
      const node = option(select, item[value], label(item));
      if (item.problems?.length) {
        node.disabled = true;
        node.textContent += " · 不可运行";
        node.title = item.problems.join("；");
      }
    }
    if (previous && [...select.options].some((item) => item.value === previous && !item.disabled)) {
      select.value = previous;
    } else if (select.selectedOptions[0]?.disabled) {
      const usable = [...select.options].find((item) => item.value && !item.disabled);
      select.value = usable ? usable.value : "";
    }
  }

  function escape(value) {
    return String(value ?? "").replace(/[&<>"']/g, (character) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[character]));
  }

  function slug(text) {
    return String(text || "node").normalize("NFKD").replace(/[^a-zA-Z0-9_-]+/g, "_").replace(/^_|_$/g, "").slice(0, 38) || "node";
  }

  function fieldKeyLabel(key) {
    for (const node of state.graph?.nodes || []) {
      const meta = node.config?.field_meta?.[key];
      if (meta?.label) return meta.label;
    }
    return FIELD_KEY_LABELS[key] || null;
  }

  function sceneKeyLabel(key) {
    for (const node of state.graph?.nodes || []) {
      const scene = (node.config?.scenes || []).find((item) => item?.key === key);
      if (scene?.label) return scene.label;
    }
    return SCENE_KEY_LABELS[key] || null;
  }

  function prettyPath(path) {
    const raw = String(path ?? "");
    if (!raw) return raw;
    const parts = raw.split(".");
    const out = [];
    for (let index = 0; index < parts.length; index += 1) {
      const key = parts[index];
      if (/^\d+$/.test(key)) {
        out.push(`#${Number(key) + 1}`);
        continue;
      }
      let label = null;
      if (parts[0] === "vision" && parts[1] === "fields" && index === 2) label = fieldKeyLabel(key);
      else if (parts[0] === "vision" && parts[1] === "scenes" && index === 2) label = sceneKeyLabel(key);
      else if (parts[0] === "data" && parts[1] === "fact" && index === 2) label = FACT_LABELS[key] || null;
      else label = PATH_LABELS[key] || null;
      if (!label) return raw;
      out.push(label);
    }
    return out.join(" › ");
  }

  function clampSamplingFps(value) {
    const fps = Number(value);
    if (!Number.isFinite(fps) || fps <= 0) return 0.5;
    return Math.min(SAMPLING_MAX_FPS, Math.max(SAMPLING_MIN_FPS, fps));
  }

  function rateToFps(seconds, frames) {
    const interval = Number(seconds);
    const count = Number(frames);
    if (!Number.isFinite(interval) || interval <= 0 || !Number.isFinite(count) || count < 1) return null;
    return Math.round((count / interval) * 1000) / 1000;
  }

  function fpsToRate(value) {
    const fps = clampSamplingFps(value);
    if (fps <= 1) return { seconds: Math.round((1 / fps) * 100) / 100, frames: 1 };
    if (Number.isInteger(fps)) return { seconds: 1, frames: fps };
    for (let frames = 2; frames <= 24; frames += 1) {
      const seconds = frames / fps;
      if (Number.isInteger(seconds) && seconds <= 60) return { seconds, frames };
    }
    for (let frames = 2; frames <= 24; frames += 1) {
      const seconds = Math.round((frames / fps) * 10) / 10;
      if (Math.abs(seconds * fps - frames) < 0.01) return { seconds, frames };
    }
    return { seconds: 2, frames: Math.max(1, Math.round(fps * 2)) };
  }

  function formatSamplingFps(value) {
    const fps = clampSamplingFps(value);
    return `≈ ${Number(fps.toFixed(2))} 帧/秒`;
  }

  function formatSamplingRate(value) {
    const { seconds, frames } = fpsToRate(value);
    return `每 ${seconds} 秒 ${frames} 帧`;
  }

  function readSampling(prefix) {
    const seconds = Number($(`#${prefix}FpsSeconds`)?.value);
    const frames = Number($(`#${prefix}FpsFrames`)?.value);
    const raw = rateToFps(seconds, frames);
    if (raw === null) {
      const hint = $(`#${prefix}FpsHint`);
      if (hint) hint.textContent = "请填写大于 0 的秒数和至少 1 帧";
      return null;
    }
    const fps = clampSamplingFps(raw);
    const secret = $(`#${prefix}Fps`);
    if (secret) secret.value = String(Math.round(fps * 1000) / 1000);
    const hint = $(`#${prefix}FpsHint`);
    if (hint) hint.textContent = formatSamplingFps(fps) + (raw !== fps ? "（已按 0.2–12 帧/秒限制）" : "");
    return fps;
  }

  function setSampling(prefix, value) {
    const { seconds, frames } = fpsToRate(value);
    const secondsInput = $(`#${prefix}FpsSeconds`);
    const framesInput = $(`#${prefix}FpsFrames`);
    if (secondsInput) secondsInput.value = String(seconds);
    if (framesInput) framesInput.value = String(frames);
    const secret = $(`#${prefix}Fps`);
    if (secret) secret.value = String(Math.round(clampSamplingFps(value) * 1000) / 1000);
    const hint = $(`#${prefix}FpsHint`);
    if (hint) hint.textContent = formatSamplingFps(value);
  }

  function defaultConfig(type) {
    const definition = state.bootstrap.nodes[type];
    const resources = state.bootstrap.resources || {};
    const resourceKey = { model: "model", vlm: "vlm", connector: "connector", dataset: "dataset" };
    return Object.fromEntries(Object.entries(definition.fields).map(([key, field]) => {
      let value = structuredClone(field.default);
      const kind = resourceKey[field.kind];
      if ((value === null || value === undefined || value === "") && kind) {
        const first = (resources[kind] || [])[0];
        if (first) value = first.id;
      }
      return [key, value];
    }));
  }

  function cloneGraph(graph) {
    return structuredClone(graph);
  }

  function uniqueNodeId(type) {
    const base = slug(type);
    let index = state.graph.nodes.length + 1;
    let candidate = `${base}_${index}`;
    while (state.graph.nodes.some((item) => item.id === candidate)) candidate = `${base}_${++index}`;
    return candidate;
  }

  function newGraph(template = null) {
    state.lastDeletion = null;
    state.graph = cloneGraph(template || templateMap.get("blank") || { schema: 1, nodes: [], edges: [] });
    state.current = null;
    state.selected = null;
    resetDebugState();
    $("#workflowName").value = template ? template.label || "新流程" : "新流程";
    state.bootstrap.nodes.frame && setMessage("新建草稿");
    renderEditor();
    if (!state.chainMode) {
      resetCanvasView();
      requestAnimationFrame(() => fitCanvas(.85));
    }
    updateGuide();
    populateVersions();
    markSaved();
  }

  function setMessage(text) {
    $("#workflowState").textContent = text;
  }

  function graphSignature() {
    return JSON.stringify({ name: $("#workflowName").value.trim(), graph: state.graph });
  }

  function markSaved() {
    state.savedSignature = graphSignature();
  }

  function hasUnsavedChanges() {
    return Boolean(state.graph && state.savedSignature && graphSignature() !== state.savedSignature);
  }

  function bindingSignature() {
    return JSON.stringify({
      id: state.binding,
      stream: $("#bindingStream")?.value || "",
      name: $("#bindingName")?.value.trim() || "",
      fps: $("#bindingFps")?.value || "",
      enabled: Boolean($("#bindingEnabled")?.checked),
      version: $("#bindingVersion")?.value || "",
      geometry: state.bindingGeometry,
      overrides: state.bindingOverrides,
    });
  }

  function markBindingSaved() {
    state.bindingSaved = bindingSignature();
  }

  function hasPendingGeometry() {
    const editor = state.geometryEditor;
    if (!editor?.slot) return false;
    if (editor.rectPending) return true;
    if (!editor.points.length) return false;
    const shapes = slotShapes(state.bindingGeometry[editor.slot]);
    const current = editor.index === null || editor.index >= shapes.length ? null : shapes[editor.index];
    return JSON.stringify(current) !== JSON.stringify(editor.points);
  }

  function bindingDirty() {
    return Boolean(state.bindingSaved && (bindingSignature() !== state.bindingSaved || hasPendingGeometry()));
  }

  function selectedNode() {
    return state.graph?.nodes.find((item) => item.id === state.selected);
  }

  function loadWorkflow(item) {
    state.lastDeletion = null;
    state.current = item.id;
    state.graph = cloneGraph(item.draft || { schema: 1, nodes: [], edges: [] });
    state.selected = null;
    resetDebugState();
    $("#workflowName").value = item.name;
    $("#workflowSelect").value = String(item.id);
    $("#workflowSelect").dataset.revision = String(item.revision);
    if ($("#bindingWorkflow")) $("#bindingWorkflow").value = String(item.id);
    populateVersions(item);
    renderEditor();
    if (state.chainMode) {
      requestAnimationFrame(() => {
        const first = state.graph?.nodes?.find((node) => node.type !== "frame");
        if (first) scrollChainNode(first.id);
      });
    } else if (needsWrapping(state.graph)) {
      autoLayout(true);
    } else {
      resetCanvasView();
      requestAnimationFrame(() => {
        if (canvas.offsetParent !== null) fitCanvas(.85);
      });
    }
    updateGuide();
    const published = (item.versions || []).find((version) => version.id === item.active_version)?.number;
    if (!published) setMessage(`未发布 · 草稿 r${item.revision}`);
    else if (item.draft_changed) setMessage(`已发布 v${published} · 草稿有未发布修改（r${item.revision}）`);
    else setMessage(`已发布 v${published} · 与线上一致`);
    markSaved();
  }

  function populateWorkflows() {
    const select = $("#workflowSelect");
    setOptions(select, state.bootstrap.workflows, (item) => item.name, "id", "选择流程");
    if (state.current) select.value = String(state.current);
  }

  function latestVersion(workflow) {
    return (workflow?.versions || []).reduce((best, item) => (!best || item.number > best.number ? item : best), null);
  }

  function releaseStats(workflow) {
    const rows = workflow?.binding_versions || [];
    const latest = latestVersion(workflow);
    const staleRows = latest ? rows.filter((row) => row.number < latest.number) : [];
    return {
      rows, latest, staleRows,
      total: rows.reduce((sum, row) => sum + row.count, 0),
      stale: staleRows.reduce((sum, row) => sum + row.count, 0),
    };
  }

  function versionBreakdown(rows, latestNumber) {
    if (!rows.length) return "暂无布控";
    return rows.map((row) => `v${row.number}×${row.count}${latestNumber && row.number < latestNumber ? "(待升级)" : ""}`).join(" · ");
  }

  function renderVersionSummary(workflow) {
    const summary = $("#versionSummary");
    if (!summary) return;
    if (!workflow) {
      summary.textContent = "尚未选择流程";
      return;
    }
    if (!(workflow.versions || []).length) {
      summary.textContent = "尚未发布任何版本";
      return;
    }
    const stats = releaseStats(workflow);
    const active = workflow.versions.find((item) => item.id === workflow.active_version);
    summary.replaceChildren(
      make("b", "", `已发布 ${workflow.versions.length} 个版本`),
      document.createTextNode(` · 新建布控默认 ${active ? `v${active.number}` : "未设置"}`),
      document.createElement("br"),
      document.createTextNode(`布控 ${stats.total} 条：${versionBreakdown(stats.rows, stats.latest?.number)}`),
    );
  }

  function renderReleaseBanner(workflow = state.bootstrap?.workflows.find((item) => item.id === state.current)) {
    const banner = $("#workflowReleaseBanner");
    if (!banner) return;
    const stats = releaseStats(workflow);
    if (!workflow || !stats.latest || !stats.stale || state.releaseDismissed === stats.latest.number) {
      banner.hidden = true;
      return;
    }
    const rows = stats.staleRows.map((row) => `v${row.number}×${row.count}`).join(" · ");
    $("#workflowReleaseTitle").textContent = `v${stats.latest.number} 已发布，但还没有部署`;
    $("#workflowReleaseText").textContent =
      `该流程共 ${stats.total} 条布控，其中 ${stats.stale} 条仍在旧版本运行（${rows}）。部署后会按新版本重新校验区域。`;
    banner.hidden = false;
  }

  function populateVersions(workflow) {
    const current = workflow || state.bootstrap.workflows.find((item) => item.id === state.current);
    const select = $("#versionSelect");
    setOptions(select, current?.versions || [], (item) => `v${item.number} · ${new Date(item.published_at).toLocaleString()}`, "id", "已发布版本");
    renderVersionSummary(current);
    populateBindingVersions(current);
    renderReleaseBanner(current);
  }

  function populateBindingVersions(workflow) {
    const select = $("#bindingVersion");
    setOptions(select, workflow?.versions || [], (item) => `v${item.number}`, "id", "选择版本");
  }

  function populateBindingWorkflows() {
    const select = $("#bindingWorkflow");
    if (!select) return;
    setOptions(select, state.bootstrap.workflows || [], (item) => item.name, "id", "选择流程");
    if (state.current) select.value = String(state.current);
  }

  function bindManyWorkflow() {
    const id = Number($("#bindManyWorkflow")?.value || 0);
    return (state.bootstrap.workflows || []).find((item) => item.id === id) || null;
  }

  function populateBindMany() {
    const select = $("#bindManyWorkflow");
    if (!select) return;
    const previous = Number(select.value || 0) || Number(state.current || 0);
    setOptions(select, state.bootstrap.workflows || [], (item) => item.name, "id", "选择流程");
    if (previous && [...select.options].some((item) => Number(item.value) === previous && !item.disabled)) {
      select.value = String(previous);
    }
    populateBindManyVersions();
  }

  function populateBindManyVersions() {
    const workflow = bindManyWorkflow();
    const select = $("#bindManyVersion");
    if (!select) return;
    setOptions(select, workflow?.versions || [], (item) => `v${item.number}`, "id", "选择版本");
    const active = (workflow?.versions || []).find(
      (item) => item.id === workflow.active_version && !item.problems?.length);
    const usable = active || (workflow?.versions || []).find((item) => !item.problems?.length);
    if (usable) select.value = String(usable.id);
    renderBindManyList();
  }

  function bindManyCameras() {
    const workflowId = Number($("#bindManyWorkflow")?.value || 0);
    const overview = new Map((state.cameraOverview || []).map((row) => [Number(row.stream_id), row]));
    return (state.bootstrap.resources.cameras || []).map((camera) => {
      const row = overview.get(Number(camera.id));
      return {
        id: Number(camera.id),
        name: camera.nickname || camera.name || `#${camera.id}`,
        alias: camera.nickname && camera.name && camera.nickname !== camera.name ? camera.name : "",
        analysis: Boolean(camera.analysis_enabled),
        bound: Boolean(workflowId && (row?.workflow_ids || []).includes(workflowId)),
      };
    });
  }

  function bindManyVisible() {
    const search = ($("#bindManySearch")?.value || "").trim().toLowerCase();
    return bindManyCameras().filter((camera) =>
      !search || `${camera.name} ${camera.alias} ${camera.id}`.toLowerCase().includes(search));
  }

  function updateBindManyCount() {
    const count = $("#bindManyCount");
    if (!count) return;
    const selected = [...state.bindManySelected].filter((id) =>
      bindManyCameras().some((camera) => camera.id === id && !camera.bound));
    count.textContent = `已选 ${selected.length} 路`;
    const submit = $("#bindManySubmit");
    if (submit) submit.disabled = !selected.length;
  }

  function renderBindManyList() {
    const root = $("#bindManyList");
    if (!root) return;
    const rows = bindManyVisible();
    root.replaceChildren();
    if (!rows.length) {
      root.append(make("p", "wf-muted-text", "没有匹配的摄像头。"));
      updateBindManyCount();
      return;
    }
    for (const camera of rows) {
      const label = make("label", `wf-camera-check${camera.bound ? " is-bound" : ""}`);
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = String(camera.id);
      box.disabled = camera.bound;
      box.checked = camera.bound || state.bindManySelected.has(camera.id);
      box.addEventListener("change", () => {
        if (box.checked) state.bindManySelected.add(camera.id);
        else state.bindManySelected.delete(camera.id);
        updateBindManyCount();
      });
      const copy = make("span", "wf-camera-check-copy");
      const notes = [camera.analysis ? "分析中" : "未启用分析", camera.bound ? "已绑定此流程" : ""]
        .filter(Boolean).join(" · ");
      copy.append(make("strong", "", camera.name), make("span", "", notes));
      if (camera.alias) label.title = `设备编号：${camera.alias}`;
      label.append(box, copy);
      root.append(label);
    }
    updateBindManyCount();
    const hint = $("#bindManyHint");
    if (hint) {
      hint.textContent = "选择摄像头后创建；已绑定同一流程的摄像头会标灰并跳过。每路摄像头的区域仍需在布控页各自绘制。";
    }
  }

  function bindManyResult(payload) {
    const root = $("#bindManyResult");
    if (!root) return;
    root.replaceChildren();
    const created = payload.created || [], skipped = payload.skipped || [];
    if (created.length) {
      const block = make("div", "wf-bind-many-outcome is-success");
      block.append(make("strong", "", `已创建 ${created.length} 路布控`));
      for (const row of created) {
        const slots = (row.missing_slots || []).join("、");
        block.append(make("span", "", `${row.stream_name} → ${row.name}${slots ? ` · 待画区域：${slots}` : ""}`));
      }
      root.append(block);
    }
    if (skipped.length) {
      const block = make("div", "wf-bind-many-outcome is-warning");
      block.append(make("strong", "", `跳过 ${skipped.length} 路`));
      for (const row of skipped) {
        block.append(make("span", "", `${row.stream_name}：${row.reason}`));
      }
      root.append(block);
    }
  }

  function renderPalette() {
    const palette = $("#workflowPalette");
    palette.replaceChildren();
    const query = ($("#paletteSearch")?.value || "").trim().toLowerCase();
    const groups = new Map();
    for (const [type, definition] of Object.entries(state.bootstrap.nodes)) {
      if (type === "frame" || type === "observe" || type === "interval") continue;
      if (query && !`${definition.label} ${definition.description || ""} ${definition.detail || ""} ${type} ${nodePortSummary(definition)}`
        .toLowerCase().includes(query)) continue;
      if (!groups.has(definition.group)) groups.set(definition.group, []);
      groups.get(definition.group).push([type, definition]);
    }
    const groupOrder = ["业务", "输入", "视觉", "控制", "后处理", "数据", "动作"];
    const ordered = [...groups.entries()].sort((left, right) => {
      const leftIndex = groupOrder.indexOf(left[0]);
      const rightIndex = groupOrder.indexOf(right[0]);
      return (leftIndex < 0 ? 99 : leftIndex) - (rightIndex < 0 ? 99 : rightIndex);
    });
    for (const [group, values] of ordered) {
      const details = document.createElement("details");
      details.className = `workflow-group${group === "后处理" ? " is-advanced" : ""}`;
      details.open = Boolean(query) || group !== "后处理";
      const heading = document.createElement("summary");
      heading.className = "workflow-group-title";
      const name = document.createElement("span");
      name.textContent = group;
      const count = document.createElement("span");
      count.className = "workflow-group-count";
      count.textContent = String(values.length);
      heading.append(name);
      if (group === "业务") {
        const badge = document.createElement("em");
        badge.className = "workflow-group-badge";
        badge.textContent = "推荐";
        heading.append(badge);
      }
      heading.append(count);
      details.append(heading);
      const note = PALETTE_GROUP_HELP[group];
      if (note) {
        const help = document.createElement("p");
        help.className = "workflow-group-note";
        help.textContent = note;
        details.append(help);
      }
      for (const [type, definition] of values) {
        const button = document.createElement("button");
        button.type = "button";
        button.innerHTML = `<span class="wf-pi-icon">${nodeIconSvg(type)}</span>` +
          `<span class="wf-pi-copy"><strong>${escape(definition.label)}</strong>` +
          `<small>${escape(definition.description || type)}</small>` +
          `<span class="wf-pi-ports">${escape(nodePortSummary(definition))}</span></span>` +
          `<span class="wf-pi-add">＋</span>`;
        button.disabled = !canEdit;
        button.title = `${definition.label} · ${definition.description || type}\n${nodePortSummaryTitle(definition)}`;
        button.dataset.nodeType = type;
        button.addEventListener("click", () => addNode(type));
        details.append(button);
      }
      palette.append(details);
    }
    if (!palette.childElementCount) {
      const empty = document.createElement("p");
      empty.className = "workflow-palette-empty";
      empty.textContent = query ? "没有匹配的节点" : "暂无可添加节点";
      palette.append(empty);
    }
    if (state.bootstrap.nodes.observe && !query) {
      const definition = state.bootstrap.nodes.observe;
      const button = document.createElement("button");
      button.type = "button";
      button.innerHTML = `<span class="wf-pi-icon">${nodeIconSvg("observe")}</span>` +
        `<span class="wf-pi-copy"><strong>${escape(definition.label)}</strong>` +
        `<small>需要跨帧保留状态时使用，采样帧率在 AI 布控设置</small>` +
        `<span class="wf-pi-ports">${escape(nodePortSummary(definition))}</span></span>` +
        `<span class="wf-pi-add">＋</span>`;
      button.disabled = !canEdit;
      button.title = `连续视频输入\n${nodePortSummaryTitle(definition)}`;
      button.addEventListener("click", () => addNode("observe"));
      palette.prepend(button);
    }
    if (state.bootstrap.nodes.interval && !query) {
      const definition = state.bootstrap.nodes.interval;
      const button = document.createElement("button");
      button.type = "button";
      button.innerHTML = `<span class="wf-pi-icon">${nodeIconSvg("interval")}</span>` +
        `<span class="wf-pi-copy"><strong>${escape(definition.label)}</strong>` +
        `<small>独立时间入口：到点把当前摄像头画面送入下一节点</small>` +
        `<span class="wf-pi-ports">${escape(nodePortSummary(definition))}</span></span>` +
        `<span class="wf-pi-add">＋</span>`;
      button.disabled = !canEdit;
      button.title = `定时触发 · 独立入口\n${nodePortSummaryTitle(definition)}`;
      button.addEventListener("click", () => addNode("interval"));
      palette.prepend(button);
    }
  }

  function renderTemplates() {
    const root = $("#workflowTemplates");
    root.replaceChildren();
    for (const template of state.bootstrap.templates) {
      templateMap.set(template.key, template.graph);
      const button = document.createElement("button");
      button.className = "workflow-template-card";
      button.type = "button";
      button.disabled = !canEdit;
      const title = document.createElement("strong");
      title.innerHTML = escape(template.label) + (template.tags || []).map((tag) =>
        `<em class="wf-template-tag">${escape(tag)}</em>`).join("");
      const hint = document.createElement("span");
      hint.textContent = template.description || "载入后可自由修改";
      button.append(title, hint);
      button.addEventListener("click", () => applyTemplate(template).catch((error) => toast(error.message, true)));
      root.append(button);
    }
  }

  async function applyTemplate(template) {
    if (hasUnsavedChanges() &&
        !(await askConfirm("当前画布有未保存修改，载入模板会丢弃这些修改。确定继续？"))) return false;
    state.lastDeletion = null;
    state.graph = cloneGraph(template.graph);
    // Templates describe the shape of a flow, not which tenant resources to
    // use. Prefill a model that actually exposes the template's labels so it
    // can run right away instead of failing with "检测模型：需要填写".
    const resources = state.bootstrap?.resources || {};
    const models = resources.model || [];
    const defaultVlm = (resources.vlm || [])[0]?.id;
    for (const item of state.graph.nodes || []) {
      if (!item.config) item.config = {};
      if ((item.type === "detect" || item.type === "detect_async") && !item.config.model && models.length) {
        const wanted = item.config.labels || [];
        const labelsOf = (model) => {
          let labels = model.labels;
          if (typeof labels === "string") {
            try { labels = JSON.parse(labels); } catch { labels = []; }
          }
          return Array.isArray(labels) ? labels : [];
        };
        const match = models.find((model) => wanted.length &&
          wanted.every((name) => labelsOf(model).includes(name)));
        item.config.model = (match || models[0]).id;
      }
      if (item.type === "vlm" && !item.config.model && defaultVlm) item.config.model = defaultVlm;
    }
    state.current = null;
    state.selected = null;
    if ($("#workflowSelect")) {
      $("#workflowSelect").value = "";
      $("#workflowSelect").dataset.revision = "";
    }
    populateVersions();
    $("#workflowName").value = template.label;
    renderEditor();
    if (!state.chainMode) {
      if ((state.graph.nodes || []).length > 2) {
        autoLayout(true);
      } else {
        resetCanvasView();
        requestAnimationFrame(() => fitCanvas(.85));
      }
    } else if ((state.graph.nodes || []).length) {
      requestAnimationFrame(() => scrollChainNode(state.graph.nodes[0].id));
    }
    updateGuide();
    setMessage(`已载入模板「${template.label}」，保存后发布`);
    renderCanvasStart();
    return true;
  }

  function updateGuide() {
    const guide = $("#workflowGuide");
    if (!guide || !state.bootstrap) return;
    const nodes = state.graph?.nodes || [];
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    const steps = {
      template: Boolean(state.current || nodes.length > 1),
      design: nodes.length > 1 && (state.graph?.edges || []).length > 0,
      publish: Boolean(workflow && (workflow.versions || []).length),
    };
    let current = null;
    for (const item of $$("#workflowGuide [data-step]")) {
      const done = Boolean(steps[item.dataset.step]);
      if (!done && !current) current = item.dataset.step;
      item.classList.toggle("is-done", done);
      item.classList.toggle("is-current", false);
    }
    const active = current && guide.querySelector(`[data-step="${current}"]`);
    if (active) active.classList.add("is-current");
    renderCanvasStart();
  }

  function renderCanvasStart() {
    const card = $("#canvasStart");
    if (!card) return;
    let dismissed = false;
    try { dismissed = sessionStorage.getItem("chaoxi.workflow.startDismissed") === "1"; } catch (_) {}
    const nodes = state.graph?.nodes || [];
    card.hidden = dismissed || Boolean(state.current) || nodes.length > 1;
    if (card.hidden) return;
    const root = $("#canvasStartTemplates");
    if (root.childElementCount) return;
    for (const key of ["area", "line", "dual_trigger", "event_timer", "warehouse"]) {
      const template = state.bootstrap.templates.find((item) => item.key === key);
      if (!template) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.disabled = !canEdit;
      const title = document.createElement("strong");
      title.innerHTML = escape(template.label) + (template.tags || []).map((tag) =>
        `<em class="wf-template-tag">${escape(tag)}</em>`).join("");
      const hint = document.createElement("span");
      hint.textContent = template.description || "";
      button.append(title, hint);
      button.addEventListener("click", () => {
        applyTemplate(template).then((applied) => { if (applied) card.hidden = true; })
          .catch((error) => toast(error.message, true));
      });
      root.append(button);
    }
  }

  function updateBindingNotice() {
    const notice = $("#bindingNotice");
    if (!notice || !state.bootstrap) return;
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    if (!workflow) {
      notice.hidden = false;
      notice.textContent = "还没有选择业务流程。请先在「流程画布」新建或载入一个模板。";
      return;
    }
    if (!(workflow.versions || []).length) {
      notice.hidden = false;
      notice.textContent = `流程「${workflow.name}」还没有已发布版本。请先回到「流程画布」点击发布版本，再回来布控。`;
      return;
    }
    notice.hidden = true;
  }

  function nodeSummary(item, definition) {
    const config = item.config || {};
    const compact = (value, length = 28) => String(value || "").replace(/\s+/g, " ").slice(0, length);
    if (item.type === "frame") return "摄像头视频输入";
    if (item.type === "observe") return "跨帧连续处理入口";
    if (item.type === "motion") {
      const sensitivity = Number(config.sensitivity);
      return Number.isFinite(sensitivity)
        ? `变化面积 ≥ ${Math.round(sensitivity * 100)}% 才继续`
        : "画面变化时才继续";
    }
    if (item.type === "detect" || item.type === "detect_async") {
      const labels = Array.isArray(config.labels) ? config.labels : [];
      return labels.length ? `${labels.slice(0, 2).join(" / ")}${labels.length > 2 ? ` 等 ${labels.length} 类` : ""}`
        : "未选择检测类别 · 运行时会拒绝";
    }
    if (item.type === "vlm") {
      const mode = visionModeOf(item);
      const label = { understand: "画面理解", judge: "场景判定", both: "理解 + 判定" }[mode];
      const counts = [];
      if (mode === "understand" || mode === "both") counts.push(`${(config.fields_out || []).length} 个字段`);
      if (mode === "judge" || mode === "both") counts.push(`${(config.scenes || []).length} 个场景`);
      return counts.length ? `${label} · ${counts.join(" / ")}` : label;
    }
    if (item.type === "count") return config.metric || "未设置计数指标";
    if (item.type === "object_gate") return "有目标 / 无目标";
    if (item.type === "lookup") return config.query || "外部只读查询";
    if (item.type === "knowledge") return config.collection || "知识库检索";
    if (item.type === "alarm") {
      const severity = { info: "提示", warning: "警告", critical: "严重" }[config.severity] || "告警";
      return config.require_review ? `${severity} · 需人工复核` : `${severity} · 自动确认`;
    }
    if (item.type === "record") return config.status === "pending" ? "写入事件 · 待复核" : "写入事件时间线";
    if (item.type === "notify") return config.policy === "reviewed" ? "复核后通知" : "确认后通知";
    if (item.type === "review") return "提交人工复核";
    if (item.type === "sample") return "收集为训练样本";
    if (item.type === "track") return "多帧轨迹编号";
    if (item.type === "crop") return "逐目标裁剪";
    if (item.type === "scene") return "按视觉场景分流";
    if (item.type === "condition") return "按字段值分支";
    if (item.type === "merge") return config.mode === "all" ? "两路都到齐才继续" : "任一路触发就继续";
    if (item.type === "interval") {
      if ((config.mode || "interval") === "daily") return `每天 ${config.at || "未设置时刻"}`;
      const seconds = Number(config.seconds || 0);
      if (!seconds) return "未设置触发间隔";
      if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`;
      if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`;
      return `每 ${seconds} 秒`;
    }
    if (item.type === "cooldown") return "冷却时间内去重";
    if (item.type === "count_gate") return "同一轨迹只计一次";
    if (item.type === "presence") return config.region ? `区域 ${config.region}` : "未绑定区域";
    if (item.type === "intrusion") {
      const scope = config.scope === "track" ? "逐目标" : "区域占用";
      return config.region ? `区域 ${config.region} · ${scope}` : "未绑定区域";
    }
    if (item.type === "zone_density") {
      return config.region ? `区域 ${config.region} · ≥ ${Number(config.count) || 0} 人` : "未绑定区域";
    }
    if (item.type === "zone_dwell") {
      return config.region ? `区域 ${config.region} · ≥ ${Number(config.seconds) || 0} 秒` : "未绑定区域";
    }
    if (item.type === "zone_absence") {
      return config.region ? `区域 ${config.region} · 无人 ≥ ${Number(config.seconds) || 0} 秒` : "未绑定区域";
    }
    if (item.type === "line_crossing") {
      return config.line ? `方向线 ${config.line}` : "未绑定方向线";
    }
    if (item.type === "line") {
      const line = config.line ? `方向线 ${config.line}` : "未绑定方向线";
      return config.region ? `${line} · 限定 ${config.region}` : line;
    }
    if (item.type === "direction") return config.region ? `区域 ${config.region}` : "未绑定区域";
    if (item.type === "area") {
      const scope = config.scope === "track" ? "逐目标" : "区域占用";
      const grace = Number(config.grace);
      return Number.isFinite(grace) ? `${scope} · 清空确认 ${grace} 秒` : scope;
    }
    if (item.type === "dwell") return `滞留 ≥ ${Number(config.seconds) || 0} 秒`;
    if (item.type === "density") return `人数 ≥ ${Number(config.count) || 0}`;
    if (item.type === "absence") return `离岗 ≥ ${Number(config.seconds) || 0} 秒`;
    if (item.type === "filter") return Array.isArray(config.labels) && config.labels.length ? config.labels.join(" / ") : "按类别与置信度";
    const value = Object.entries(config).find(([key, entry]) => !["title", "kind", "input_map", "metadata"].includes(key) &&
      entry !== null && entry !== "" && (!Array.isArray(entry) || entry.length));
    if (!value) return "未配置";
    const [key, entry] = value;
    const text = Array.isArray(entry) ? entry.slice(0, 3).join(", ")
      : entry && typeof entry === "object" ? `已配置 ${Object.keys(entry).length} 项` : compact(entry);
    return `${definition.fields[key]?.label || key}：${text}`;
  }

  function visionModeOf(item) {
    const config = item.config || {};
    if (config.mode && config.mode !== "auto") return config.mode;
    const hasFields = (config.fields_out || []).length > 0;
    const hasScenes = (config.scenes || []).length > 0;
    if (hasFields && hasScenes) return "both";
    if (hasScenes) return "judge";
    if (hasFields) return "understand";
    return "both";
  }

  function nodeTitle(item, definition) {
    const title = item.config.title || item.config.kind || definition.label;
    if (item.type === "alarm" && !/告警$/.test(title)) return `${title}告警`;
    return title;
  }

  function outputPortEntries(definition) {
    const help = definition?.output_help || {};
    return Object.entries(definition?.outputs || {}).map(([name, type], index) => ({
      name, type, index: index + 1,
      label: help[name]?.label || name,
      detail: help[name]?.detail || "",
    }));
  }

  function outputPortInfo(item, port) {
    const definition = state.bootstrap?.nodes?.[item?.type];
    if (!definition) return null;
    return outputPortEntries(definition).find((entry) => entry.name === port) || null;
  }

  function inputTypesOf(definition) {
    return Array.isArray(definition?.input_types)
      ? definition.input_types.filter((type) => typeof type === "string") : [];
  }

  function inputTypeLabel(definition, type) {
    const entry = definition?.input_help?.[type];
    if (typeof entry === "string" && entry.trim()) return entry.trim();
    if (entry && typeof entry === "object") {
      const label = entry.label || entry.name || entry.title;
      if (typeof label === "string" && label.trim()) return label.trim();
    }
    return typeLabel(type);
  }

  function inputTypeDetail(definition, type) {
    const entry = definition?.input_help?.[type];
    if (!entry || typeof entry !== "object") return "";
    const detail = entry.detail || entry.description || entry.hint;
    return typeof detail === "string" ? detail.trim() : "";
  }

  function targetTypeSet(value) {
    if (!Array.isArray(value)) return null;
    const known = value.filter((type) => typeof type === "string" && state.bootstrap?.nodes?.[type]);
    if (!value.length) return new Set();
    return known.length ? new Set(known) : null;
  }

  // Contract precedence: per-port targets → flat compat list → derive from
  // input_types.  The per-port list is what makes "检测结果" (out) and
  // "检测异常" (error) recommend different next hops.
  function allowedTargetTypes(definition, port) {
    const byPort = definition?.allowed_targets_by_port;
    if (byPort && typeof byPort === "object" && !Array.isArray(byPort)) {
      const scoped = targetTypeSet(byPort[port]);
      if (scoped) return scoped;
    }
    const flat = definition?.allowed_targets;
    if (Array.isArray(flat)) {
      const listed = targetTypeSet(flat);
      if (listed) return listed;
    } else if (flat && typeof flat === "object") {
      // Older payloads keyed the list by port name; keep that shape working.
      let value = flat[port];
      if (value && !Array.isArray(value) && typeof value === "object") value = Object.values(value).flat();
      const legacy = targetTypeSet(value);
      if (legacy) return legacy;
    }
    return null;
  }

  // "same" outputs carry whatever type the node received.  Resolve that
  // through incoming edges so a passthrough port is checked against real data.
  function outputTypesFor(sourceItem, port, seen = new Set()) {
    const definition = state.bootstrap?.nodes?.[sourceItem?.type];
    const type = definition?.outputs?.[port];
    if (!type) return new Set();
    if (type !== "same") return new Set([type]);
    if (!sourceItem?.id || seen.has(sourceItem.id)) return new Set();
    seen.add(sourceItem.id);
    const types = new Set();
    for (const edge of state.graph?.edges || []) {
      if (edge.target !== sourceItem.id) continue;
      const upstream = state.graph?.nodes?.find((node) => node.id === edge.source);
      if (!upstream) continue;
      for (const item of outputTypesFor(upstream, edge.output, seen)) types.add(item);
    }
    return types;
  }

  function targetAccepts(sourceItem, port, targetItem) {
    if (!sourceItem || !targetItem || !port || sourceItem.id === targetItem.id) return false;
    const sourceDef = state.bootstrap?.nodes?.[sourceItem.type];
    const targetDef = state.bootstrap?.nodes?.[targetItem.type];
    if (!sourceDef || !targetDef) return false;
    const accepted = inputTypesOf(targetDef);
    if (!accepted.length) return false;
    const allowed = allowedTargetTypes(sourceDef, port);
    if (allowed) return allowed.has(targetItem.type);
    const types = outputTypesFor(sourceItem, port);
    if (!types.size) return true;
    return accepted.some((type) => types.has(type));
  }

  function connectionTargets(sourceItem, port) {
    if (!sourceItem || !port) return [];
    const sourceDef = state.bootstrap?.nodes?.[sourceItem.type];
    if (!sourceDef) return [];
    const allowed = allowedTargetTypes(sourceDef, port);
    const types = outputTypesFor(sourceItem, port);
    const key = types.size === 1 ? [...types][0] : types.size ? "" : "same";
    const preferred = CONNECTION_PRIORITY[key] || [];
    const targets = [];
    for (const [type, definition] of Object.entries(state.bootstrap?.nodes || {})) {
      if (type === sourceItem.type) continue;
      const accepted = inputTypesOf(definition);
      if (!accepted.length) continue;
      if (allowed) {
        if (!allowed.has(type)) continue;
      } else if (types.size && !accepted.some((item) => types.has(item))) continue;
      const rank = preferred.indexOf(type);
      targets.push({ type, label: definition.label || type, group: definition.group || "",
        rank: rank < 0 ? 999 : rank, size: accepted.length });
    }
    targets.sort((left, right) => left.rank - right.rank || left.size - right.size
      || ((CONNECTION_GROUP_ORDER[left.group] ?? 9) - (CONNECTION_GROUP_ORDER[right.group] ?? 9))
      || left.label.localeCompare(right.label, "zh"));
    return targets;
  }

  function connectionIssue(sourceItem, targetItem, port) {
    if (!sourceItem || !targetItem || !port) return null;
    const sourceDef = state.bootstrap?.nodes?.[sourceItem.type];
    const targetDef = state.bootstrap?.nodes?.[targetItem.type];
    if (!sourceDef || !targetDef) return null;
    const accepted = inputTypesOf(targetDef);
    if (!accepted.length) return null;
    const types = outputTypesFor(sourceItem, port);
    const allowed = allowedTargetTypes(sourceDef, port);
    if (allowed) {
      if (allowed.has(targetItem.type)) return null;
      const typeMatch = types.size && accepted.some((type) => types.has(type));
      return {
        types: types.size ? [...types] : [sourceDef.outputs?.[port]].filter(Boolean),
        accepted,
        suggestions: connectionTargets(sourceItem, port).slice(0, 3),
        blocked: Boolean(typeMatch),
      };
    } else {
      if (!types.size) return null;
      if (accepted.some((type) => types.has(type))) return null;
    }
    return {
      types: types.size ? [...types] : [sourceDef.outputs?.[port]].filter(Boolean),
      accepted,
      suggestions: connectionTargets(sourceItem, port).slice(0, 3),
    };
  }

  function connectionTypeError(sourceItem, targetItem, port) {
    const issue = connectionIssue(sourceItem, targetItem, port);
    if (!issue) return "";
    const sourceDef = state.bootstrap.nodes[sourceItem.type];
    const targetDef = state.bootstrap.nodes[targetItem.type];
    const sourceType = issue.types[0] || sourceDef.outputs?.[port] || "";
    const accepted = issue.accepted.map((type) => typeLabel(type)).join(" / ");
    const suggestions = issue.suggestions.map((entry) => entry.label).join("、");
    if (issue.blocked) {
      return `「${sourceDef.label}」.${port} 不能接到「${targetDef.label}」；`
        + `该端口只允许连接：${suggestions || "无兼容节点"}。`;
    }
    return `「${sourceDef.label}」.${port}（${typeLabel(sourceType)}）不能接到「${targetDef.label}」（需要 ${accepted}）`
      + (suggestions ? `；可接：${suggestions}` : "") + "。";
  }

  function connectionHintText(sourceItem, port, targetItem) {
    const sourceDef = state.bootstrap.nodes[sourceItem.type];
    const targetDef = state.bootstrap.nodes[targetItem.type];
    const types = outputTypesFor(sourceItem, port);
    const rawType = sourceDef.outputs?.[port] || "";
    const sourceType = types.size ? [...types][0] : rawType;
    const current = typeLabel(rawType || sourceType);
    const needs = inputTypesOf(targetDef)
      .map((type) => inputTypeLabel(targetDef, type)).join(" / ")
      || "不接收上游输入";
    const issue = connectionIssue(sourceItem, port, targetItem);
    const suggestions = connectionTargets(sourceItem, port).slice(0, 3)
      .map((entry) => entry.label).join("、") || "没有兼容的下游节点";
    if (issue?.blocked) {
      return `当前端口是 ${current}，该端口不允许连接到「${targetDef.label}」；可接：${suggestions}。`;
    }
    if (targetAccepts(sourceItem, port, targetItem)) {
      return `当前端口是 ${current}，松手即可接到「${targetDef.label}」（接受 ${needs}）。`;
    }
    return `当前端口是 ${current}，目标节点需要 ${needs}；可接：${suggestions}。`;
  }

  function nodePortSummary(definition) {
    const inputs = inputTypesOf(definition);
    const outputs = [...new Set(Object.values(definition?.outputs || {}))];
    const inputText = !inputs.length ? "入口" : inputs.length >= 8 ? "任意" : inputs.map(typeLabel).join("/");
    const outputText = !outputs.length ? "—"
      : outputs.map((type) => (type === "same" ? "任意" : typeLabel(type))).join("/");
    return `${inputText} → ${outputText}`;
  }

  function nodePortSummaryTitle(definition) {
    const inputs = inputTypesOf(definition).map((type) => `${typeLabel(type)}（${type}）`).join("、") || "流程入口";
    const outputs = Object.entries(definition?.outputs || {})
      .map(([port, type]) => `${port}：${typeLabel(type)}`).join("、") || "无输出";
    return `输入：${inputs}\n输出：${outputs}`;
  }

  const NODE_ICON_PATHS = {
    intrusion: '<path d="M12 3l7 3v6c0 4-3 7-7 9-4-2-7-5-7-9V6z"/><path d="M12 9v4M12 16h.01"/>',
    zone_density: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.8"/><circle cx="15" cy="10" r="1.8"/><path d="M6 16c.6-1.6 2-2.4 3-2.4s2.4.8 3 2.4M12 16c.6-1.6 2-2.4 3-2.4s2.4.8 3 2.4"/>',
    zone_dwell: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="12" cy="12" r="4"/><path d="M12 10v2l1.5 1"/>',
    zone_absence: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="12" cy="10" r="2"/><path d="M8 17c1-2 7-2 8 0M4 4l16 16"/>',
    line_crossing: '<path d="M4 20L20 4"/><circle cx="5" cy="19" r="1.6"/><circle cx="19" cy="5" r="1.6"/><path d="M8 9l2 2M14 13l2 2"/>',
    frame: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M10 9l5 3-5 3z"/>',
    observe: '<path d="M4 7h16M4 12h10M4 17h7"/><path d="M17 12l3 3-3 3"/>',
    motion: '<path d="M3 12h4l2-6 4 12 2-6h6"/>',
    detect: '<path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><rect x="8" y="8" width="8" height="8" rx="1"/>',
    detect_async: '<path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><rect x="7" y="7" width="6" height="6" rx="1"/><rect x="11" y="11" width="6" height="6" rx="1"/>',
    filter: '<path d="M3 5h18l-7 8v5l-4 2v-7z"/>',
    object_gate: '<path d="M4 6h6v6H4zM14 12h6v6h-6z"/><path d="M10 9h2a2 2 0 0 1 2 2"/>',
    appear: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="2.6"/>',
    track: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
    crop: '<path d="M4 8V4h4M16 4h4v4M20 16v4h-4M8 20H4v-4"/><rect x="8" y="8" width="8" height="8"/>',
    presence: '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="12" cy="11" r="2"/><path d="M8 16c1-2 7-2 8 0"/>',
    area: '<path d="M12 3l8 5v8l-8 5-8-5V8z"/>',
    line: '<path d="M4 20L20 4"/><circle cx="5" cy="19" r="1.6"/><circle cx="19" cy="5" r="1.6"/>',
    direction: '<path d="M4 12h14"/><path d="M13 7l5 5-5 5"/>',
    dwell: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
    density: '<circle cx="7" cy="8" r="2"/><circle cx="17" cy="8" r="2"/><path d="M3 18c0-2 2-4 4-4s4 2 4 4M13 18c0-2 2-4 4-4s4 2 4 4"/>',
    absence: '<circle cx="12" cy="8" r="3"/><path d="M5 20c0-4 3-7 7-7s7 3 7 7M3 3l18 18"/>',
    interval: '<circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2M9 2h6"/>',
    cooldown: '<circle cx="12" cy="12" r="8"/><path d="M12 6v6l4 2M18.5 5.5L21 3M21 8V3h-5"/>',
    count_gate: '<path d="M8 4L6 20M18 4l-2 16M4 9h16M3 15h16"/>',
    condition: '<path d="M4 6h6v12h10"/><path d="M15 13l5 5-5 5"/>',
    merge: '<path d="M4 6h5v12h11M4 18h5"/><path d="M15 13l5 5-5 5"/>',
    vlm: '<path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8zM18 16l.9 2.1L21 19l-2.1.9L18 22l-.9-2.1L15 19l2.1-.9z"/>',
    scene: '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 12l9 5 9-5M3 16l9 5 9-5"/>',
    lookup: '<ellipse cx="12" cy="5" rx="7" ry="3"/><path d="M5 5v6c0 1.7 3.1 3 7 3s7-1.3 7-3V5M5 11v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
    knowledge: '<path d="M4 5a2 2 0 0 1 2-2h12v18H6a2 2 0 0 1-2-2z"/><path d="M8 3v18M11 8h4"/>',
    record: '<path d="M6 3h9l3 3v15H6z"/><path d="M14 3v4h4M9 11h6M9 15h6"/>',
    count: '<path d="M5 4l-1 16M15 4l-1 16M3 9h14M2 15h14"/>',
    review: '<path d="M5 3h14v18l-7-4-7 4z"/><path d="M9 11l2 2 4-4"/>',
    alarm: '<path d="M12 3l9 17H3z"/><path d="M12 9v5M12 17h.01"/>',
    notify: '<path d="M3 11l18-8-8 18-2-8z"/>',
    sample: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="2"/><path d="M3 17l5-4 4 3 4-5 5 6"/>',
  };

  function nodeIconSvg(type) {
    const paths = NODE_ICON_PATHS[type] || '<path d="M12 3l9 9-9 9-9-9z"/>';
    return `<svg class="wf-node-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
  }

  function nodeCardHtml(item, definition) {
    const title = escape(nodeTitle(item, definition));
    const summary = escape(nodeSummary(item, definition) || "未配置");
    const ports = outputPortEntries(definition);
    const triggerRoot = ["frame", "observe", "interval"].includes(item.type)
      && !(state.graph?.edges || []).some((edge) => edge.target === item.id);
    const triggerBadge = triggerRoot
      ? `<span class="workflow-node-trigger">${item.type === "interval" ? "时间入口" : "视频入口"}</span>` : "";
    const shownPorts = ports.slice(0, 3);
    const legend = ports.length > 1
      ? `<div class="workflow-node-card-ports">${shownPorts.map((port) =>
        `<span title="输出 ${port.index}：${escape(port.label)}"><b>${port.index}</b>${escape(port.label)}</span>`).join("")}`
        + `${ports.length > shownPorts.length ? `<span title="其余 ${ports.length - shownPorts.length} 个输出请在节点上悬停查看">+${ports.length - shownPorts.length}</span>` : ""}</div>`
      : "";
    return `<div class="workflow-node-card${triggerRoot ? " is-trigger-root" : ""}" data-group="${escape(definition.group)}">` +
      `<div class="workflow-node-icon">${nodeIconSvg(item.type)}</div>` +
      `<div class="workflow-node-title" title="${title}">${title}</div>${triggerBadge}` +
      `<div class="workflow-node-sub">${summary}</div>${legend}</div>`;
  }

  function chainPalette() {
    let raw = state.bootstrap?.palette || state.bootstrap?.node_palette;
    if (raw && !Array.isArray(raw) && !raw.groups && raw.items) raw = raw.items;
    const fallback = new Map(CHAIN_PALETTE_FALLBACK.map((item) => [item.key, item]));
    let items = [];
    if (Array.isArray(raw)) {
      items = raw.map((item) => typeof item === "string" ? fallback.get(item) : item).filter(Boolean);
    } else if (raw?.groups && Array.isArray(raw.groups)) {
      items = raw.groups.flatMap((group) => (group.items || group.nodes || []).map((item) =>
        typeof item === "string" ? item : { group: group.label || group.name, ...item }));
    } else if (raw && typeof raw === "object") {
      items = Object.entries(raw).map(([key, item]) =>
        typeof item === "string" ? { ...fallback.get(key), label: item } : { key, ...item });
    }
    if (!items.length) items = CHAIN_PALETTE_FALLBACK;
    return items.map((item, index) => {
      const key = String(item.key || item.id || item.type || `node_${index}`);
      const base = fallback.get(key) || {};
      const type = String(item.type || item.node_type || item.engine_type || key);
      return {
        key,
        type,
        label: String(item.label || item.name || base.label || type),
        description: String(item.description || item.desc || item.help || base.description || ""),
        ports: String(item.ports || item.port_summary || base.ports || ""),
        tone: String(item.tone || item.color || base.tone || "neutral"),
        icon: String(item.icon || base.icon || type),
      };
    });
  }

  function chainPaletteEntry(key) {
    return chainPalette().find((item) => item.key === key) || null;
  }

  function chainVisualKey(item) {
    if (!item) return "";
    if (item.chain_key && chainPaletteEntry(item.chain_key)) return item.chain_key;
    if (item.type === "record") return "output";
    if (["intrusion", "line_crossing", "zone_density", "zone_dwell", "zone_absence"].includes(item.type)) {
      return "zone_rule";
    }
    return chainPaletteEntry(item.type) ? item.type : "";
  }

  function chainDisplay(item) {
    const visual = chainPaletteEntry(chainVisualKey(item));
    const definition = state.bootstrap?.nodes?.[item?.type];
    return {
      visual,
      title: visual?.label || (definition ? nodeTitle(item, definition) : item?.type || "节点"),
      description: visual?.description || definition?.description || "",
      ports: visual?.ports || (definition ? nodePortSummary(definition) : ""),
      definition,
    };
  }

  function chainFieldLayout(item) {
    const key = chainVisualKey(item);
    if (key === "output" && item?.type === "alarm") {
      return ["kind", "title", "severity", "require_review"];
    }
    return CHAIN_FIELD_LAYOUT[key] || null;
  }

  function chainSequenceInfo() {
    const nodes = state.graph?.nodes || [];
    const edges = state.graph?.edges || [];
    const byId = new Map(nodes.map((item) => [item.id, item]));
    const incoming = new Map(nodes.map((item) => [item.id, []]));
    const outgoing = new Map(nodes.map((item) => [item.id, []]));
    for (const edge of edges) {
      if (!byId.has(edge.source) || !byId.has(edge.target)) continue;
      outgoing.get(edge.source).push(edge.target);
      incoming.get(edge.target).push(edge.source);
    }
    const positionValue = (item) => Number(item.x || 0) * 10000 + Number(item.y || 0);
    const ready = nodes.filter((item) => !incoming.get(item.id).length)
      .sort((left, right) => positionValue(left) - positionValue(right)
        || String(left.id).localeCompare(String(right.id)));
    const order = [];
    const degree = new Map(nodes.map((item) => [item.id, incoming.get(item.id).length]));
    while (ready.length) {
      const item = ready.shift();
      order.push(item);
      for (const target of outgoing.get(item.id) || []) {
        degree.set(target, degree.get(target) - 1);
        if (degree.get(target) === 0) {
          ready.push(byId.get(target));
          ready.sort((left, right) => positionValue(left) - positionValue(right)
            || String(left.id).localeCompare(String(right.id)));
        }
      }
    }
    for (const item of nodes) if (!order.includes(item)) order.push(item);
    const entry = order.find((item) => ["frame", "observe"].includes(item.type)
      && !incoming.get(item.id).length)
      || order.find((item) => ["frame", "observe"].includes(item.type)) || null;
    const sequence = order.filter((item) => item.id !== entry?.id);
    const chainNodes = [entry, ...sequence].filter(Boolean);
    const internal = edges.filter((edge) =>
      chainNodes.some((item) => item.id === edge.source)
      && chainNodes.some((item) => item.id === edge.target));
    let linear = true;
    if (chainNodes.length > 1) {
      for (let index = 1; index < chainNodes.length; index += 1) {
        const previous = chainNodes[index - 1];
        const current = chainNodes[index];
        if (!edges.some((edge) => edge.source === previous.id && edge.target === current.id)) {
          linear = false;
          break;
        }
      }
      if (internal.length !== chainNodes.length - 1) linear = false;
    }
    return { order, sequence, entry, chainNodes, linear, incoming, outgoing };
  }

  function chainNodeCard(item, index, info) {
    const display = chainDisplay(item);
    const definition = display.definition;
    const card = make("article", "wf-chain-node");
    card.dataset.nodeId = item.id;
    card.dataset.tone = display.visual?.tone || "neutral";
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.setAttribute("aria-label", `${display.title}。点击配置，使用节点内箭头调整顺序，Delete 删除`);
    card.classList.toggle("is-selected", state.selected === item.id);
    if (state.inspectorError?.node === item.id) card.classList.add("is-invalid");
    const trace = debugTraceState(item.id);
    if (trace) {
      card.classList.add(trace.state === "error" ? "is-debug-error"
        : trace.state === "skipped" ? "is-debug-skipped" : "is-debug-ok");
      if (state.debug.selected === item.id) card.classList.add("is-debug-current");
    }
    const top = make("div", "wf-chain-node-top");
    const icon = make("span", "wf-chain-node-icon");
    icon.innerHTML = nodeIconSvg(display.visual?.icon || item.type);
    const copy = make("div", "wf-chain-node-copy");
    const eyebrow = make("span", "wf-chain-node-eyebrow",
      definition?.group || (display.visual?.tone === "output" ? "动作" : "业务"));
    const title = make("strong", "wf-chain-node-title", display.title);
    title.title = display.title;
    const description = make("p", "wf-chain-node-desc", display.description || "配置这个节点的业务参数。");
    const ports = make("span", "wf-chain-node-port-summary", display.ports || nodePortSummary(definition));
    copy.append(eyebrow, title, description, ports);
    const actions = make("div", "wf-chain-node-actions");
    const up = make("button", "wf-chain-node-move", "↑");
    up.type = "button";
    up.title = "上移一位";
    up.setAttribute("aria-label", "上移一位");
    up.disabled = !canEdit || !info.linear || index <= 0;
    up.addEventListener("click", (event) => {
      event.stopPropagation();
      moveChainNode(item.id, -1);
    });
    const down = make("button", "wf-chain-node-move", "↓");
    down.type = "button";
    down.title = "下移一位";
    down.setAttribute("aria-label", "下移一位");
    down.disabled = !canEdit || !info.linear || index >= info.sequence.length - 1;
    down.addEventListener("click", (event) => {
      event.stopPropagation();
      moveChainNode(item.id, 1);
    });
    const remove = make("button", "wf-chain-node-remove", "×");
    remove.type = "button";
    remove.title = "删除节点";
    remove.setAttribute("aria-label", `删除${display.title}`);
    remove.disabled = !canEdit || item.type === "frame";
    remove.addEventListener("click", (event) => {
      event.stopPropagation();
      state.selected = item.id;
      state.edgeSelected = null;
      deleteSelected().catch((error) => toast(error.message, true));
    });
    actions.append(up, down, remove);
    top.append(icon, copy, actions);
    card.append(top);

    const inputs = inputTypesOf(definition);
    if (inputs.length) {
      const port = make("span", "wf-chain-port wf-chain-port-in");
      port.title = `输入：${inputs.map((type) => inputTypeLabel(definition, type)).join(" / ")}`;
      const label = make("span", "wf-chain-port-label wf-chain-port-label-in",
        inputs.length >= 8 ? "任意输入" : inputs.map((type) => inputTypeLabel(definition, type)).join(" / "));
      card.append(port, label);
    }
    const outputs = outputPortEntries(definition);
    if (outputs.length) {
      const step = outputs.length > 2 ? 21 : 24;
      const start = outputs.length === 1 ? 91 : 69;
      outputs.forEach((portInfo, outputIndex) => {
        const port = make("span", "wf-chain-port wf-chain-port-out");
        port.style.top = `${start + outputIndex * step}px`;
        port.title = `输出 ${portInfo.index}：${portInfo.label}`;
        const label = make("span", "wf-chain-port-label wf-chain-port-label-out", portInfo.label);
        label.style.top = `${start + outputIndex * step}px`;
        card.append(port, label);
      });
    }
    card.addEventListener("click", () => selectChainNode(item.id));
    card.addEventListener("keydown", (event) => {
      if (event.target !== card) return;
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectChainNode(item.id);
      }
    });
    return card;
  }

  function chainEndpoint(kind, title, description) {
    const card = make("div", `wf-chain-endpoint wf-chain-endpoint-${kind}`);
    const icon = make("span", "wf-chain-endpoint-icon", kind === "start" ? "▷" : "■");
    const copy = make("div", "");
    copy.append(make("strong", "", title), make("span", "", description));
    card.append(icon, copy);
    return card;
  }

  function appendChainLink(track, index, info) {
    const previous = index === 0 ? info.entry : info.sequence[index - 1];
    const previousDefinition = state.bootstrap?.nodes?.[previous?.type];
    const terminal = Boolean(previousDefinition && !Object.keys(previousDefinition.outputs || {}).length);
    const link = make("div", "wf-chain-link");
    link.append(make("span", "wf-chain-line"));
    const plus = make("button", "wf-chain-plus", "＋");
    plus.type = "button";
    plus.title = !info.linear ? "当前流程有分支，请在高级模式编辑"
      : terminal ? "这是终端节点，后面不能再插入" : "在这里插入节点";
    plus.setAttribute("aria-label", "插入节点");
    plus.disabled = !canEdit || !info.linear || terminal;
    plus.addEventListener("click", (event) => {
      event.stopPropagation();
      openChainPicker(index, plus);
    });
    link.append(plus, make("span", "wf-chain-line"));
    track.append(link);
  }

  function renderChainEditor() {
    const track = $("#workflowChainTrack");
    if (!track || !state.graph) return;
    const info = chainSequenceInfo();
    track.replaceChildren();
    track.append(chainEndpoint("start", "视频帧", info.entry ? "摄像头画面入口" : "保存时自动补齐入口"));
    appendChainLink(track, 0, info);
    info.sequence.forEach((item, index) => {
      track.append(chainNodeCard(item, index, info));
      appendChainLink(track, index + 1, info);
    });
    track.append(chainEndpoint("end", "结束", "流程执行完成"));
    $("#chainEmpty").hidden = info.sequence.length > 0;
    $("#chainSummary").textContent = info.sequence.length
      ? `${info.sequence.length} 个业务节点 · ${info.linear ? "线性执行链" : "包含分支，链式模式只读"}`
      : "从视频帧开始搭建一条业务链";
    const notice = $("#chainNotice");
    if (!info.linear) {
      notice.hidden = false;
      notice.textContent = "当前流程包含分支或并行入口。链式模式保留只读展示；要改分支请在顶部打开「高级模式」。";
    } else if (!info.entry) {
      notice.hidden = false;
      notice.textContent = "还没有视频帧入口。点击 ＋ 插入节点时会自动补齐「视频帧」。";
    } else {
      notice.hidden = true;
      notice.textContent = "";
    }
    if (state.inspectorError?.node) {
      const card = track.querySelector(`[data-node-id="${CSS.escape(state.inspectorError.node)}"]`);
      card?.classList.add("is-invalid");
    }
  }

  function scrollChainNode(id) {
    const card = $("#workflowChainTrack")?.querySelector(`[data-node-id="${CSS.escape(id)}"]`);
    card?.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
  }

  function selectChainNode(id) {
    state.selected = id;
    state.edgeSelected = null;
    state.inspectorError = null;
    renderChainEditor();
    selectFlowNode(id);
    renderInspector();
    scrollChainNode(id);
  }

  function renderChainNodePicker() {
    const root = $("#chainNodePickerList");
    if (!root) return;
    const query = ($("#chainNodeSearch")?.value || "").trim().toLowerCase();
    root.replaceChildren();
    const items = chainPalette().filter((item) =>
      !query || `${item.label} ${item.description} ${item.ports} ${item.key} ${item.type}`
        .toLowerCase().includes(query));
    for (const item of items) {
      const button = make("button", "wf-chain-picker-node");
      button.type = "button";
      button.dataset.tone = item.tone;
      const icon = make("span", "wf-chain-picker-icon");
      icon.innerHTML = nodeIconSvg(item.icon);
      const copy = make("span", "wf-chain-picker-copy");
      copy.append(make("strong", "", item.label), make("small", "", item.description));
      copy.append(make("span", "wf-chain-picker-ports", item.ports));
      button.append(icon, copy, make("span", "wf-chain-picker-add", "＋"));
      button.addEventListener("click", () => insertChainNode(item.key));
      root.append(button);
    }
    if (!items.length) {
      root.append(make("p", "wf-chain-picker-empty", "没有匹配的节点"));
    }
  }

  function openChainPicker(index, anchor) {
    if (!canEdit) return toast("需要管理员权限才能编辑流程", true);
    state.chainInsertIndex = index;
    const panel = $("#chainNodePicker");
    panel.hidden = false;
    $("#chainNodeSearch").value = "";
    renderChainNodePicker();
    const rect = anchor.getBoundingClientRect();
    const width = Math.min(392, window.innerWidth - 24);
    panel.style.width = `${width}px`;
    panel.style.left = `${Math.max(12, Math.min(window.innerWidth - width - 12, rect.left + rect.width / 2 - width / 2))}px`;
    const height = Math.min(panel.offsetHeight || 520, window.innerHeight - 32);
    const below = rect.bottom + 10;
    panel.style.top = `${below + height <= window.innerHeight - 12
      ? below : Math.max(12, rect.top - height - 10)}px`;
    requestAnimationFrame(() => $("#chainNodeSearch")?.focus({ preventScroll: true }));
  }

  function closeChainPicker() {
    $("#chainNodePicker").hidden = true;
    state.chainInsertIndex = null;
  }

  function pushUndo() {
    if (!state.graph) return;
    state.undoStack.push({
      graph: cloneGraph(state.graph),
      selected: state.selected,
      edgeSelected: state.edgeSelected ? structuredClone(state.edgeSelected) : null,
    });
    if (state.undoStack.length > 40) state.undoStack.shift();
  }

  function bestChainPort(source, target, preferred = null) {
    if (!source || !target) return null;
    const definition = state.bootstrap?.nodes?.[source.type];
    const ports = Object.keys(definition?.outputs || {});
    if (!ports.length) return null;
    if (preferred && ports.includes(preferred) && targetAccepts(source, preferred, target)) return preferred;
    return ports.find((port) => targetAccepts(source, port, target)) || ports[0];
  }

  function addChainEdge(source, target, preferred = null) {
    if (!source || !target || source.id === target.id) return;
    if (state.graph.edges.some((edge) => edge.source === source.id && edge.target === target.id)) return;
    const port = bestChainPort(source, target, preferred);
    if (!port) return;
    state.graph.edges.push({ source: source.id, output: port, target: target.id });
  }

  function ensureChainEntry() {
    const info = chainSequenceInfo();
    if (info.entry) return info.entry;
    const entry = { id: uniqueNodeId("frame"), type: "frame", x: 40, y: 80, config: defaultConfig("frame") };
    state.graph.nodes.unshift(entry);
    return entry;
  }

  function insertChainNode(key) {
    if (!canEdit) return;
    const visual = chainPaletteEntry(key);
    if (!visual) return toast("未知节点类型", true);
    const info = chainSequenceInfo();
    if (!info.linear) return toast("当前流程有分支，请先打开高级模式整理后再切回链式模式", true);
    const index = state.chainInsertIndex;
    if (index === null) return;
    const previousId = index === 0 ? info.entry?.id : info.sequence[index - 1]?.id;
    const nextId = info.sequence[index]?.id;
    if (info.sequence.length && index >= info.sequence.length) {
      const last = info.sequence[info.sequence.length - 1];
      const lastDefinition = state.bootstrap?.nodes?.[last?.type];
      if (!Object.keys(lastDefinition?.outputs || {}).length) {
        closeChainPicker();
        return toast("终端节点后面不能继续插入；请在终端节点之前插入，或在高级模式调整", true);
      }
    }
    pushUndo();
    const entry = ensureChainEntry();
    const previous = previousId
      ? state.graph.nodes.find((item) => item.id === previousId) : entry;
    const next = nextId ? state.graph.nodes.find((item) => item.id === nextId) : null;
    const engineType = visual.key === "output" && next?.type === "notify" ? "alarm" : visual.type;
    const previousX = Number(previous?.x || 0);
    const previousY = Number(previous?.y || 0);
    const item = {
      id: uniqueNodeId(engineType),
      type: engineType,
      chain_key: visual.key,
      x: previous ? previousX + 280 : 40,
      y: previousY,
      config: defaultConfig(engineType),
    };
    if (visual.key === "zone_rule" && engineType === "intrusion") {
      Object.assign(item.config, { region: item.config.region || "region", labels: item.config.labels || [],
        scope: item.config.scope || "region", grace: item.config.grace ?? 2 });
    } else if (visual.key === "output") {
      if (engineType === "alarm") {
        Object.assign(item.config, { kind: item.config.kind || "business_event",
          title: item.config.title || "业务事件", severity: item.config.severity || "warning",
          require_review: item.config.require_review === true });
      } else if (engineType === "record") {
        Object.assign(item.config, { kind: item.config.kind || "business_event",
          title: item.config.title || "业务事件", status: item.config.status || "observed",
          evidence: item.config.evidence !== false });
      }
    }
    state.graph.nodes.push(item);
    if (previous && next) {
      state.graph.edges = state.graph.edges.filter((edge) =>
        !(edge.source === previous.id && edge.target === next.id));
    }
    addChainEdge(previous, item);
    addChainEdge(item, next);
    state.selected = item.id;
    state.edgeSelected = null;
    state.inspectorError = null;
    closeChainPicker();
    renderEditor();
    requestAnimationFrame(() => scrollChainNode(item.id));
    toast(`已插入「${visual.label}」`);
  }

  function moveChainNode(id, delta) {
    if (!canEdit) return;
    const info = chainSequenceInfo();
    if (!info.linear) return toast("当前流程有分支，请打开高级模式调整", true);
    const chain = [info.entry, ...info.sequence].filter(Boolean);
    const index = chain.findIndex((item) => item.id === id);
    const targetIndex = index + delta;
    if (index < 0 || targetIndex < 0 || targetIndex >= chain.length) return;
    if (chain[index].type === "frame" || chain[targetIndex].type === "frame") {
      return toast("视频帧入口固定在链首", true);
    }
    pushUndo();
    const preferred = new Map(state.graph.edges
      .filter((edge) => chain.some((item) => item.id === edge.source)
        && chain.some((item) => item.id === edge.target))
      .map((edge) => [edge.source, edge.output]));
    const ids = new Set(chain.map((item) => item.id));
    state.graph.edges = state.graph.edges.filter((edge) => !(ids.has(edge.source) && ids.has(edge.target)));
    [chain[index], chain[targetIndex]] = [chain[targetIndex], chain[index]];
    for (let position = 1; position < chain.length; position += 1) {
      addChainEdge(chain[position - 1], chain[position], preferred.get(chain[position - 1].id));
    }
    state.selected = id;
    state.edgeSelected = null;
    renderEditor();
    requestAnimationFrame(() => scrollChainNode(id));
  }

  function refreshTriggerBadges() {
    for (const node of $$("#workflowCanvas .drawflow-node")) {
      const item = state.graph?.nodes.find((entry) => entry.id === flowBusinessId(node.id));
      const card = node.querySelector(".workflow-node-card");
      if (!item || !card) continue;
      const root = ["frame", "observe", "interval"].includes(item.type)
        && !(state.graph?.edges || []).some((edge) => edge.target === item.id);
      card.classList.toggle("is-trigger-root", root);
      let badge = card.querySelector(".workflow-node-trigger");
      if (!root) {
        badge?.remove();
        continue;
      }
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "workflow-node-trigger";
        card.querySelector(".workflow-node-title")?.after(badge);
      }
      badge.textContent = item.type === "interval" ? "时间入口" : "视频入口";
    }
  }

  function intervalText(config) {
    if ((config?.mode || "interval") === "daily") return `每天 ${config?.at || "未设置"}`;
    const seconds = Number(config?.seconds ?? 60);
    if (!Number.isFinite(seconds) || seconds <= 0) return "未设置间隔";
    if (seconds >= 60 && Math.abs(seconds / 60 - Math.round(seconds / 60)) < 1e-6) {
      const minutes = Math.round(seconds / 60);
      return minutes === 1 ? "每分钟" : `每 ${minutes} 分钟`;
    }
    return `每 ${seconds} 秒`;
  }

  // Trigger modes are defined by the gates a path actually crosses, not by
  // graph roots alone.  "视频输入 → 定时触发 → 大模型" is a timer flow, while
  // "视频输入 → YOLO → 目标出现" plus a timer branch is a real dual trigger.
  function triggerModel() {
    const nodes = state.graph?.nodes || [];
    const edges = state.graph?.edges || [];
    const byId = new Map(nodes.filter((item) => item?.id).map((item) => [item.id, item]));
    const outgoing = new Map([...byId.keys()].map((id) => [id, []]));
    const incoming = new Map([...byId.keys()].map((id) => [id, []]));
    for (const edge of edges) {
      if (!byId.has(edge.source) || !byId.has(edge.target)) continue;
      outgoing.get(edge.source).push(edge.target);
      incoming.get(edge.target).push(edge.source);
    }
    const sinks = new Set([...byId.keys()].filter((id) => !outgoing.get(id).length));
    const canReachSink = new Set(sinks);
    const pending = [...sinks];
    while (pending.length) {
      const current = pending.pop();
      for (const source of incoming.get(current) || []) {
        if (canReachSink.has(source)) continue;
        canReachSink.add(source);
        pending.push(source);
      }
    }
    const videoRoots = nodes.filter((item) => ["frame", "observe"].includes(item.type)
      && !incoming.get(item.id).length);
    const roots = [...videoRoots, ...nodes.filter((item) => item.type === "interval"
      && !incoming.get(item.id).length)];
    const reachable = new Set(roots.map((item) => item.id));
    const queue = roots.map((item) => item.id);
    while (queue.length) {
      const current = queue.pop();
      for (const target of outgoing.get(current) || []) {
        if (reachable.has(target)) continue;
        reachable.add(target);
        queue.push(target);
      }
    }
    const appearances = nodes.filter((item) => item.type === "appear"
      && reachable.has(item.id) && canReachSink.has(item.id));
    const timers = nodes.filter((item) => item.type === "interval"
      && reachable.has(item.id) && canReachSink.has(item.id));

    let plainVideo = false;
    if (videoRoots.length) {
      const seen = new Set(videoRoots.map((item) => item.id));
      const stack = videoRoots.map((item) => item.id);
      while (stack.length) {
        const current = stack.pop();
        if (sinks.has(current)) { plainVideo = true; break; }
        for (const target of outgoing.get(current) || []) {
          if (["interval", "appear"].includes(byId.get(target)?.type) || seen.has(target)) continue;
          seen.add(target);
          stack.push(target);
        }
      }
    }

    const entries = [];
    const downstreamText = (item) => {
      const targets = (outgoing.get(item.id) || []).map((id) => {
        const target = byId.get(id);
        return target ? (state.bootstrap.nodes[target.type]?.label || target.type) : "";
      }).filter(Boolean);
      if (!targets.length) return "尚未连接下游节点。";
      return `下游：${[...new Set(targets)].slice(0, 3).join("、")}${targets.length > 3 ? " 等" : ""}。`;
    };
    for (const item of videoRoots) {
      entries.push({ id: item.id, type: "video", badge: "视频",
        title: item.type === "observe" ? "连续视频输入" : "视频输入",
        detail: `逐帧执行；实际采样帧率在「AI 布控」按摄像头设置。${downstreamText(item)}` });
    }
    for (const item of appearances) {
      entries.push({ id: item.id, type: "event", badge: "事件",
        title: "目标出现触发",
        detail: `目标首次出现时只放行一次；持续存在不重复，离开约 ${item.config?.grace ?? 5} 秒后重新武装。${downstreamText(item)}` });
    }
    for (const item of timers) {
      entries.push({ id: item.id, type: "timer", badge: "定时",
        title: "定时触发",
        detail: `${intervalText(item.config || {})}；${(item.config?.mode || "interval") === "daily"
          ? "按服务器本地时间，计划时刻后 10 分钟内补触发一次。" : "从分析启动开始计时，到点放行当前摄像头画面。"}${downstreamText(item)}` });
    }
    const modes = [];
    if (plainVideo) modes.push("video");
    if (appearances.length) modes.push("event");
    if (timers.length) modes.push("timer");
    const parts = [];
    if (plainVideo) parts.push("视频帧");
    if (appearances.length) parts.push("目标出现");
    if (timers.length) parts.push(`定时（${[...new Set(timers.map((item) => intervalText(item.config || {})))].join("；")}）`);
    const label = modes.length >= 2 ? (modes.length === 2 ? "双触发" : "多触发")
      : modes[0] === "timer" ? "定时触发" : modes[0] === "event" ? "事件触发" : "";
    return { entries, modes, label, detail: parts.join(" + ") };
  }

  function setTriggerPopover(open) {
    const panel = $("#triggerPopover");
    if (!panel) return;
    panel.hidden = !open;
    $("#triggerSummary")?.setAttribute("aria-expanded", String(open));
    if (!open) return;
    const model = triggerModel();
    const list = $("#triggerPopoverList");
    list.replaceChildren();
    for (const entry of model.entries) {
      const row = make("button", "wf-trigger-row");
      row.type = "button";
      row.append(make("span", `wf-trigger-badge wf-trigger-badge-${entry.type}`, entry.badge));
      const copy = make("span", "wf-trigger-copy");
      copy.append(make("strong", "", entry.title), make("small", "", entry.detail));
      row.append(copy, make("span", "wf-trigger-locate", "定位 →"));
      row.title = `定位到${entry.title}`;
      row.addEventListener("click", () => {
        const item = state.graph.nodes.find((candidate) => candidate.id === entry.id);
        if (!item) return;
        state.selected = item.id;
        state.edgeSelected = null;
        renderInspector();
        selectFlowNode(item.id);
        revealNode(item);
        setTriggerPopover(false);
      });
      list.append(row);
    }
    const note = $("#triggerPopoverNote");
    note.textContent = model.modes.length >= 2
      ? "多条触发链默认各自独立运行。如果需要它们共用同一个视觉大模型，请在目标节点前先接「分支汇合」，否则第二条线无法直接连到已占用的输入端口。"
      : "如果还需要定时巡检，可以添加一个定时触发节点；把它直接连到视觉大模型或记录节点即可，不需要从 YOLO 后面拉线。";
  }

  function updateTriggerSummary() {
    const element = $("#triggerSummary");
    if (!element) return;
    const model = triggerModel();
    if (!model.entries.length) {
      element.hidden = true;
      state.triggerRoots = [];
      setTriggerPopover(false);
      return;
    }
    element.hidden = false;
    element.textContent = model.label ? `${model.label} · ${model.detail}` : "视频帧 · 逐帧执行";
    element.classList.toggle("is-multi", model.modes.length >= 2);
    element.title = model.modes.length >= 2
      ? "多条触发链可以并行；要汇合到同一个下游节点时使用「分支汇合」。点击查看触发方式和定位。"
      : "流程入口；实际采样帧率在「AI 布控」里按摄像头设置。点击查看触发方式和定位。";
    element.setAttribute("aria-expanded", String(!$("#triggerPopover")?.hidden));
    state.triggerRoots = model.entries.map((entry) => entry.id);
    if (!$("#triggerPopover")?.hidden) setTriggerPopover(true);
  }

  function nextNodePosition() {
    const zoom = flow?.zoom || 1;
    const rect = canvas.getBoundingClientRect();
    const paletteInset = $(".workflow-editor-shell")?.classList.contains("is-palette-hidden") ? 0 : 310;
    const viewLeft = -(flow?.canvas_x || 0) / zoom;
    const viewTop = -(flow?.canvas_y || 0) / zoom;
    const viewRight = (rect.width - (flow?.canvas_x || 0)) / zoom;
    const viewBottom = (rect.height - (flow?.canvas_y || 0)) / zoom;
    const startX = Math.max(20, Math.round(viewLeft + (30 + paletteInset) / zoom));
    const startY = Math.max(20, Math.round(viewTop + 30));
    const width = 232, height = 150, gap = 48;
    const occupied = state.graph.nodes.map((item) => ({ x: item.x || 0, y: item.y || 0 }));
    const scan = (limitRight, limitBottom) => {
      for (let row = 0; row < 30; row += 1) {
        for (let column = 0; column < 16; column += 1) {
          const x = startX + column * (width + gap);
          const y = startY + row * (height + gap);
          if (x > limitRight || y > limitBottom) continue;
          const collides = occupied.some((other) => x < other.x + width + gap && x + width + gap > other.x &&
            y < other.y + height + gap && y + height + gap > other.y);
          if (!collides) return { x, y };
        }
      }
      return null;
    };
    return scan(Math.round(viewRight - width - 18), Math.round(viewBottom - height - 18)) ||
      scan(Infinity, Infinity) || { x: startX, y: startY };
  }

  function addNode(type) {
    if (!canEdit) return;
    state.lastDeletion = null;
    const item = { id: uniqueNodeId(type), type, ...nextNodePosition(), config: defaultConfig(type) };
    state.graph.nodes.push(item);
    state.selected = item.id;
    state.edgeSelected = null;
    renderEditor();
    revealNode(item);
    // The palette is a floating overlay; on narrow screens it would hide the
    // node that was just added, so fold it away and let the canvas be visible.
    if (window.innerWidth < 1200 && !$(".workflow-editor-shell").classList.contains("is-palette-hidden")) {
      setPaletteHidden(true, false);
    }
  }

  function updateNodeText(card, item) {
    if (!card) return;
    const definition = state.bootstrap.nodes[item.type];
    if (card.classList.contains("wf-chain-node")) {
      const display = chainDisplay(item);
      const title = card.querySelector(".wf-chain-node-title");
      const body = card.querySelector(".wf-chain-node-desc");
      if (title) {
        title.textContent = display.title;
        title.title = display.title;
      }
      if (body) body.textContent = display.description || "配置这个节点的业务参数。";
      return;
    }
    const title = card.querySelector(".workflow-node-title");
    if (title) {
      title.textContent = nodeTitle(item, definition);
      title.title = title.textContent;
    }
    const body = card.querySelector(".workflow-node-sub");
    if (body) body.textContent = nodeSummary(item, definition) || "未配置";
  }

  // A node accepts one edge per input port.  When a second edge is dropped on
  // it (the classic "YOLO 触发 + 定时触发都要送 VLM" shape) offer to insert the
  // join node that the engine requires, instead of rejecting the connection.
  async function insertJoin(targetId, incoming) {
    const target = state.graph.nodes.find((item) => item.id === targetId);
    if (!target) return;
    const title = nodeTitle(target, state.bootstrap.nodes[target.type]);
    const ok = await askConfirm(
      `「${title}」已经有一个输入。\n\n`
      + "要让两路都触发它（例如 YOLO 识别链和定时巡检链都送视觉大模型），需要先汇合："
      + "会插入一个「分支汇合」节点，两路接进去，再从汇合接到这里。\n\n继续？");
    if (!ok) return;
    state.lastDeletion = null;
    const existing = state.graph.edges.filter((edge) => edge.target === targetId);
    const downstream = new Set([targetId]);
    const pending = [targetId];
    while (pending.length) {
      const current = pending.pop();
      for (const edge of state.graph.edges) {
        if (edge.source === current && !downstream.has(edge.target)) {
          downstream.add(edge.target);
          pending.push(edge.target);
        }
      }
    }
    const gap = 236;
    const x = Number(target.x || 0);
    const y = Number(target.y || 0);
    for (const item of state.graph.nodes) {
      if (downstream.has(item.id)) item.x = Number(item.x || 0) + gap;
    }
    const join = { id: uniqueNodeId("merge"), type: "merge", x, y, config: defaultConfig("merge") };
    state.graph.nodes.push(join);
    state.graph.edges = state.graph.edges.map((edge) =>
      existing.includes(edge) ? { ...edge, target: join.id } : edge);
    state.graph.edges.push({ source: incoming.source, output: incoming.output, target: join.id });
    state.graph.edges.push({ source: join.id, output: "out", target: targetId });
    state.selected = join.id;
    state.edgeSelected = null;
    renderEditor();
    revealNode(join);
    toast("已插入「分支汇合」：任一路触发都会继续。要求两路都到齐时，把汇合方式改成「等待所有输入」。");
  }

  function buildFlowDoc() {
    nodeIdMap.clear();
    reverseNodeIdMap.clear();
    const data = {};
    state.graph.nodes.forEach((item, index) => {
      const definition = state.bootstrap.nodes[item.type];
      const flowId = index + 1;
      nodeIdMap.set(item.id, flowId);
      reverseNodeIdMap.set(flowId, item.id);
      const inputs = definition.input_types.length ? { input_1: { connections: [] } } : {};
      const outputs = {};
      Object.keys(definition.outputs).forEach((port, portIndex) => {
        outputs[`output_${portIndex + 1}`] = { connections: [] };
      });
      data[flowId] = {
        id: flowId, name: item.type, html: nodeCardHtml(item, definition), typenode: false,
        inputs, outputs, pos_x: Number(item.x) || 0, pos_y: Number(item.y) || 0,
        class: "", data: { nodeId: item.id, type: item.type },
      };
    });
    for (const edge of state.graph.edges) {
      const sourceId = nodeIdMap.get(edge.source);
      const targetId = nodeIdMap.get(edge.target);
      if (!sourceId || !targetId || !data[sourceId] || !data[targetId]?.inputs.input_1) continue;
      const source = state.graph.nodes.find((item) => item.id === edge.source);
      const portIndex = Object.keys(state.bootstrap.nodes[source.type].outputs).indexOf(edge.output);
      if (portIndex < 0) continue;
      const outputClass = `output_${portIndex + 1}`;
      data[sourceId].outputs[outputClass].connections.push({ node: String(targetId), output: "input_1" });
      data[targetId].inputs.input_1.connections.push({ node: String(sourceId), input: outputClass });
    }
    return { drawflow: { Home: { data } } };
  }

  function flowBusinessId(flowId) {
    return reverseNodeIdMap.get(Number(flowId)) || null;
  }

  function flowPort(item, outputClass) {
    const definition = item && state.bootstrap.nodes[item.type];
    if (!definition) return null;
    return Object.keys(definition.outputs)[Number(String(outputClass).replace("output_", "")) - 1] || null;
  }

  function syncGraphFromFlow() {
    if (!flow || !state.graph) return;
    const data = flow.export().drawflow.Home.data;
    const businessByFlow = new Map();
    for (const [flowId, node] of Object.entries(data)) {
      const business = node.data?.nodeId || flowBusinessId(flowId);
      if (!business) continue;
      businessByFlow.set(Number(flowId), business);
      const item = state.graph.nodes.find((value) => value.id === business);
      if (item) {
        item.x = Math.round(node.pos_x || 0);
        item.y = Math.round(node.pos_y || 0);
      }
    }
    const edges = [];
    for (const [flowId, node] of Object.entries(data)) {
      const source = businessByFlow.get(Number(flowId));
      const item = state.graph.nodes.find((value) => value.id === source);
      if (!item) continue;
      const ports = Object.keys(state.bootstrap.nodes[item.type].outputs);
      for (const [outputClass, output] of Object.entries(node.outputs || {})) {
        const port = ports[Number(String(outputClass).replace("output_", "")) - 1];
        if (!port) continue;
        for (const connection of output.connections || []) {
          const target = businessByFlow.get(Number(connection.node));
          if (target) edges.push({ source, output: port, target });
        }
      }
    }
    const selected = state.edgeSelected;
    state.graph.edges = edges;
    state.edgeSelected = selected && edges.find((edge) => edge.source === selected.source &&
      edge.output === selected.output && edge.target === selected.target) || null;
  }

  function selectFlowNode(businessId) {
    if (!flow) return;
    if (flow.node_selected) flow.node_selected.classList.remove("selected");
    flow.node_selected = null;
    const flowId = nodeIdMap.get(businessId);
    const element = flowId && canvas.querySelector(`[id="node-${flowId}"]`);
    if (!element) return;
    element.classList.add("selected");
    flow.node_selected = element;
  }

  function revealNode(item) {
    if (!flow) return;
    if (state.chainMode) {
      scrollChainNode(item.id);
      return;
    }
    const rect = canvas.getBoundingClientRect();
    const width = 220 * flow.zoom;
    const height = 180 * flow.zoom;
    const inspector = $("#workflowInspector");
    const reserved = inspector?.classList.contains("is-open")
      ? Math.min(inspector.offsetWidth + 28, rect.width * .6) : 16;
    const x = flow.canvas_x + (item.x || 0) * flow.zoom;
    const y = flow.canvas_y + (item.y || 0) * flow.zoom;
    let deltaX = 0, deltaY = 0;
    if (x < 16) deltaX = 16 - x;
    else if (x + width > rect.width - reserved) deltaX = rect.width - reserved - (x + width);
    if (y < 16) deltaY = 16 - y;
    else if (y + height > rect.height - 16) deltaY = rect.height - 16 - (y + height);
    if (!deltaX && !deltaY) return;
    flow.canvas_x += deltaX;
    flow.canvas_y += deltaY;
    flow.zoom_refresh();
  }

  function renderEditor() {
    if (!state.graph || !flow) return;
    if (state.selected && !state.graph.nodes.some((item) => item.id === state.selected)) state.selected = null;
    if (state.edgeSelected && !state.graph.edges.some((edge) => edge.source === state.edgeSelected.source &&
        edge.output === state.edgeSelected.output && edge.target === state.edgeSelected.target)) {
      state.edgeSelected = null;
    }
    flowState.importing = true;
    try {
      flow.node_selected = null;
      flow.connection_selected = null;
      flow.import(buildFlowDoc(), false);
    } finally {
      flowState.importing = false;
    }
    decoratePorts();
    if (state.selected) selectFlowNode(state.selected);
    renderInspector();
    renderChainEditor();
    updateTriggerSummary();
    $("#deleteNode").disabled = !canEdit || (!state.selected && !state.edgeSelected);
    $("#zoomValue").textContent = `${Math.round(flow.zoom * 100)}%`;
    updateGuide();
    requestAnimationFrame(updateOverflowHint);
    if (state.debug?.open) {
      renderDebugGeometryTools();
      requestAnimationFrame(drawDebugBoxes);
    }
  }

  function setChainMode(advanced, focus = true) {
    state.chainMode = !advanced;
    const shell = $(".workflow-editor-shell");
    shell?.classList.toggle("is-chain-mode", state.chainMode);
    shell?.classList.toggle("is-advanced-mode", advanced);
    const chainPanel = $("#workflowChain");
    if (chainPanel) chainPanel.hidden = advanced;
    if (canvas) canvas.hidden = state.chainMode;
    $("#advancedMode").checked = advanced;
    $("#togglePalette").hidden = state.chainMode;
    $("#workflowChain").setAttribute("aria-hidden", String(advanced));
    if (state.chainMode) {
      setPaletteHidden(true, false);
      closeChainPicker();
      clearConnectionFeedback();
      renderEditor();
      if (focus && state.selected) requestAnimationFrame(() => scrollChainNode(state.selected));
    } else {
      renderEditor();
      requestAnimationFrame(() => {
        if (!canvas.offsetParent) return;
        fitCanvas(.85);
      });
    }
  }

  function decoratePorts() {
    for (const item of state.graph.nodes || []) {
      const flowId = nodeIdMap.get(item.id);
      const definition = state.bootstrap?.nodes?.[item.type];
      if (!flowId || !definition) continue;
      const element = canvas.querySelector(`[id="node-${flowId}"]`);
      if (!element) continue;
      element.tabIndex = 0;
      element.setAttribute("role", "button");
      element.setAttribute("aria-label", `${definition.label} ${item.id}。按 Enter 编辑，按 Delete 删除`);
      element.addEventListener("keydown", (event) => {
        if (event.target !== element) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          event.stopPropagation();
          state.selected = item.id;
          state.edgeSelected = null;
          selectFlowNode(item.id);
          renderInspector();
          revealNode(item);
        } else if ((event.key === "Delete" || event.key === "Backspace") && canEdit) {
          event.preventDefault();
          event.stopPropagation();
          state.selected = item.id;
          state.edgeSelected = null;
          deleteSelected();
        }
      });
      const input = element.querySelector(".inputs .input");
      if (input) {
        input.dataset.port = "输入";
        input.title = "输入：接收上一个节点的数据";
      }
      const outputs = outputPortEntries(definition);
      element.querySelectorAll(".outputs .output").forEach((port, index) => {
        const info = outputs[index];
        if (!info) return;
        port.dataset.port = `${info.index} · ${info.label}`;
        port.dataset.label = outputs.length > 1 ? `${info.index}·${info.label}` : info.label;
        if (outputs.length > 1) port.dataset.index = String(info.index);
        else delete port.dataset.index;
        port.title = `输出 ${info.index}：${info.label}（${info.name}）${info.detail ? `\n${info.detail}` : ""}`;
      });
    }
  }

  function connectionHintElement() {
    let element = $("#workflowConnectionHint");
    if (!element) {
      element = document.createElement("div");
      element.id = "workflowConnectionHint";
      element.className = "workflow-connection-hint";
      element.hidden = true;
      element.setAttribute("role", "status");
      ($(".workflow-canvas-panel") || canvas?.parentElement || document.body).append(element);
    }
    return element;
  }

  function clearConnectionFeedback() {
    state.connectionDrag = null;
    canvas?.classList.remove("is-connecting");
    for (const node of $$("#workflowCanvas .drawflow-node")) {
      node.classList.remove("is-compatible", "is-incompatible", "is-connection-source");
    }
    const hint = $("#workflowConnectionHint");
    if (hint) hint.hidden = true;
  }

  function applyConnectionFeedback(sourceItem, port) {
    for (const node of $$("#workflowCanvas .drawflow-node")) {
      const flowId = Number(String(node.id || "").replace("node-", ""));
      const business = flowBusinessId(flowId);
      const item = state.graph?.nodes?.find((entry) => entry.id === business);
      if (!item) continue;
      const compatible = targetAccepts(sourceItem, port, item);
      node.classList.toggle("is-compatible", compatible);
      node.classList.toggle("is-incompatible", !compatible);
      node.classList.toggle("is-connection-source", item.id === sourceItem.id);
    }
  }

  function updateConnectionHint(event) {
    const drag = state.connectionDrag;
    if (!drag) return;
    const hint = connectionHintElement();
    const under = document.elementFromPoint(event.clientX, event.clientY);
    const node = under?.closest?.(".drawflow-node");
    const business = node ? flowBusinessId(Number(String(node.id || "").replace("node-", ""))) : null;
    const targetItem = business ? state.graph?.nodes?.find((item) => item.id === business) : null;
    const sourceItem = state.graph?.nodes?.find((item) => item.id === drag.source);
    if (!targetItem || !sourceItem) {
      drag.hover = null;
      hint.hidden = true;
      return;
    }
    drag.hover = targetItem.id;
    const compatible = targetAccepts(sourceItem, drag.port, targetItem);
    hint.classList.toggle("is-compatible", compatible);
    hint.classList.toggle("is-incompatible", !compatible);
    hint.textContent = connectionHintText(sourceItem, drag.port, targetItem);
    const panel = hint.parentElement;
    const rect = panel.getBoundingClientRect();
    hint.hidden = false;
    const left = Math.max(8, Math.min(event.clientX - rect.left + 16, rect.width - hint.offsetWidth - 8));
    const top = Math.max(8, Math.min(event.clientY - rect.top + 18, rect.height - hint.offsetHeight - 8));
    hint.style.left = `${left}px`;
    hint.style.top = `${top}px`;
  }

  function connectionCancelMessage(drag) {
    if (!drag?.hover) return "";
    const sourceItem = state.graph?.nodes?.find((item) => item.id === drag.source);
    const targetItem = state.graph?.nodes?.find((item) => item.id === drag.hover);
    if (!sourceItem || !targetItem) return "";
    if (sourceItem.id === targetItem.id) return "不能将节点连接到自身。";
    const targetDef = state.bootstrap?.nodes?.[targetItem.type];
    if (!targetDef) return "";
    if (!inputTypesOf(targetDef).length) {
      return `「${targetDef.label}」不接收输入，不能作为连线目标。`;
    }
    const duplicate = (state.graph?.edges || []).some((edge) => edge.source === sourceItem.id
      && edge.output === drag.port && edge.target === targetItem.id);
    if (duplicate) return "";
    return connectionTypeError(sourceItem, targetItem, drag.port)
      || `暂时不能连接到「${targetDef.label}」。`;
  }

  function initFlowEditor() {
    if (flow) return true;
    if (!canvas || typeof window.Drawflow !== "function") {
      toast("画布组件未加载，请刷新页面重试", true);
      return false;
    }
    flow = new window.Drawflow(canvas);
    flow.zoom_min = .3;
    flow.zoom_max = 2;
    flow.zoom_value = .1;
    flow.editor_mode = canEdit ? "edit" : "view";
    flow.on("nodeSelected", (id) => {
      if (flowState.importing) return;
      const item = state.graph?.nodes.find((value) => value.id === flowBusinessId(id));
      state.selected = item?.id || null;
      state.edgeSelected = null;
      $("#deleteNode").disabled = !canEdit || !state.selected;
      renderInspector();
      // The inspector is a floating panel on the right.  Pan the canvas so the
      // node the operator just clicked never hides underneath it.
      if (item) revealNode(item);
    });
    flow.on("nodeUnselected", () => {
      if (flowState.importing || state.edgeSelected) return;
      state.selected = null;
      $("#deleteNode").disabled = true;
      renderInspector();
    });
    flow.on("nodeMoved", (id) => {
      if (flowState.importing) return;
      const item = state.graph?.nodes.find((value) => value.id === flowBusinessId(id));
      const node = flow.getNodeFromId(String(id));
      if (!item || !node) return;
      item.x = Math.round(node.pos_x || 0);
      item.y = Math.round(node.pos_y || 0);
    });
    flow.on("nodeRemoved", (id) => {
      if (flowState.importing) return;
      const business = flowBusinessId(id);
      if (!business) return;
      state.graph.nodes = state.graph.nodes.filter((item) => item.id !== business);
      state.graph.edges = state.graph.edges.filter((edge) => edge.source !== business && edge.target !== business);
      if (state.selected === business) state.selected = null;
      state.edgeSelected = null;
      setTimeout(renderEditor, 0);
    });
    flow.on("connectionStart", (event) => {
      if (flowState.importing) return;
      const sourceItem = state.graph?.nodes.find((item) => item.id === flowBusinessId(event.output_id));
      const port = flowPort(sourceItem, event.output_class);
      if (!sourceItem || !port) return;
      state.connectionDrag = { source: sourceItem.id, port };
      canvas.classList.add("is-connecting");
      const hint = connectionHintElement();
      hint.hidden = true;
      hint.textContent = "";
      applyConnectionFeedback(sourceItem, port);
    });
    flow.on("connectionCancel", () => {
      const message = connectionCancelMessage(state.connectionDrag);
      clearConnectionFeedback();
      if (message) toast(message, true);
    });
    flow.on("mouseUp", () => clearConnectionFeedback());
    flow.on("connectionCreated", (event) => {
      if (flowState.importing) return;
      clearConnectionFeedback();
      const source = flowBusinessId(event.output_id);
      const target = flowBusinessId(event.input_id);
      const sourceItem = state.graph.nodes.find((item) => item.id === source);
      const targetItem = state.graph.nodes.find((item) => item.id === target);
      const port = flowPort(sourceItem, event.output_class);
      let error = "";
      if (!sourceItem || !targetItem) error = "连线指向未知节点";
      else if (sourceItem.id === targetItem.id) error = "不能将节点连接到自身";
      else if (!port) error = "连线端口不存在";
      else if (targetItem.type === "frame") error = "视频输入节点不能接收连线";
      else if (targetItem.type !== "merge" && state.graph.edges.some((edge) => edge.target === targetItem.id)) {
        error = "join";
      }
      if (!error) error = connectionTypeError(sourceItem, targetItem, port);
      if (error === "join") {
        const incoming = { source, output: port, target: target };
        setTimeout(renderEditor, 0);
        insertJoin(target, incoming).catch((reason) => toast(reason.message, true));
        return;
      }
      if (error) {
        toast(error, true);
        setTimeout(renderEditor, 0);
        return;
      }
      syncGraphFromFlow();
      refreshTriggerBadges();
      renderInspector();
    });
    flow.on("connectionRemoved", () => {
      if (flowState.importing) return;
      state.edgeSelected = null;
      syncGraphFromFlow();
      refreshTriggerBadges();
      renderInspector();
    });
    flow.on("connectionSelected", (event) => {
      if (flowState.importing) return;
      const source = flowBusinessId(event.output_id);
      const target = flowBusinessId(event.input_id);
      const sourceItem = state.graph.nodes.find((item) => item.id === source);
      const port = flowPort(sourceItem, event.output_class);
      state.selected = null;
      state.edgeSelected = state.graph.edges.find((edge) => edge.source === source &&
        edge.target === target && edge.output === port) || null;
      $("#deleteNode").disabled = !canEdit || !state.edgeSelected;
      renderInspector();
    });
    flow.on("zoom", (level) => {
      $("#zoomValue").textContent = `${Math.round(level * 100)}%`;
      updateOverflowHint();
    });
    flow.on("translate", () => {
      updateOverflowHint();
    });
    flow.start();
    const extraClasses = [...canvas.classList].filter((name) => name !== "parent-drawflow");
    canvas.className = ["parent-drawflow", ...extraClasses].join(" ");
    canvas.addEventListener("wheel", (event) => {
      event.preventDefault();
      event.stopPropagation();
      zoomCanvas(flow.zoom * (event.deltaY < 0 ? 1.1 : 1 / 1.1), event.clientX, event.clientY);
    }, { passive: false, capture: true });
    document.addEventListener("mouseup", (event) => {
      if (!flow || (!flow.drag && !flow.connection && !flow.editor_selected)) return;
      flow.dragEnd(event);
    });
    document.addEventListener("mouseup", () => clearConnectionFeedback());
    canvas.addEventListener("mousemove", updateConnectionHint, true);
    return true;
  }

  function renderContractIssue(edge, sourceItem, sourceDef, targetDef, issue) {
    const bar = document.createElement("div");
    bar.className = "workflow-contract-error";
    bar.setAttribute("role", "alert");
    const title = document.createElement("strong");
    title.textContent = "连接类型不匹配";
    const body = document.createElement("p");
    const info = outputPortInfo(sourceItem, edge.output);
    const sourceType = issue.types[0] || sourceDef?.outputs?.[edge.output] || "";
    const accepted = issue.accepted.map((type) => inputTypeLabel(targetDef, type)).join(" / ");
    const alternatives = connectionTargets(sourceItem, edge.output).slice(0, 2)
      .map((entry) => entry.label);
    if (issue.blocked) {
      body.textContent = `上游「${sourceDef?.label || sourceItem.type}」的 ${edge.output}`
        + `${info?.label ? `·${info.label}` : ""} 输出是 ${typeLabel(sourceType)}，`
        + `但该端口不允许连接到「${targetDef?.label || "当前节点"}」；`
        + `可接：${alternatives.join("、") || "没有兼容的下游节点"}。`;
      bar.append(title, body);
      return bar;
    }
    const producers = [];
    for (const definition of Object.values(state.bootstrap.nodes)) {
      if (!Object.values(definition.outputs || {}).some((type) => issue.accepted.includes(type))) continue;
      if (!producers.includes(definition.label)) producers.push(definition.label);
      if (producers.length >= 2) break;
    }
    body.textContent = `上游「${sourceDef?.label || sourceItem.type}」的 ${edge.output}`
      + `${info?.label ? `·${info.label}` : ""} 输出是 ${typeLabel(sourceType)}，`
      + `但当前节点只接受 ${accepted}。修复：改接接受「${typeLabel(sourceType)}」的节点`
      + (alternatives.length ? `（如 ${alternatives.join("、")}）` : "")
      + (producers.length ? `，或把上游换成输出「${accepted}」的节点（如 ${producers.join("、")}）` : "")
      + "。";
    bar.append(title, body);
    return bar;
  }

  function renderConnectionContract(item, definition) {
    const section = document.createElement("section");
    section.className = "workflow-contract";
    const head = document.createElement("div");
    head.className = "workflow-contract-head";
    const title = document.createElement("strong");
    title.textContent = "连接契约";
    const note = document.createElement("span");
    note.textContent = "端口类型与上下游";
    head.append(title, note);
    section.append(head);

    const accepted = inputTypesOf(definition);
    const incoming = (state.graph?.edges || []).filter((edge) => edge.target === item.id);
    const inputBlock = document.createElement("div");
    inputBlock.className = "workflow-contract-block";
    const inputTitle = document.createElement("div");
    inputTitle.className = "workflow-contract-title";
    inputTitle.textContent = "输入";
    inputBlock.append(inputTitle);
    if (accepted.length) {
      const chips = document.createElement("div");
      chips.className = "workflow-contract-chips";
      for (const type of accepted) {
        const chip = document.createElement("code");
        chip.className = "workflow-contract-type";
        chip.textContent = inputTypeLabel(definition, type);
        chip.title = [type, inputTypeDetail(definition, type)].filter(Boolean).join(" · ")
          || `接受${typeLabel(type)}数据`;
        chips.append(chip);
      }
      inputBlock.append(chips);
    } else {
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = "流程入口，不接收上游数据。";
      inputBlock.append(empty);
    }
    const issues = [];
    if (incoming.length) {
      const list = document.createElement("div");
      list.className = "workflow-contract-upstreams";
      for (const edge of incoming) {
        const sourceItem = state.graph.nodes.find((node) => node.id === edge.source);
        if (!sourceItem) continue;
        const sourceDef = state.bootstrap.nodes[sourceItem.type];
        const info = outputPortInfo(sourceItem, edge.output);
        const types = outputTypesFor(sourceItem, edge.output);
        const issue = connectionIssue(sourceItem, item, edge.output);
        if (issue) issues.push({ edge, sourceItem, sourceDef, issue });
        const row = document.createElement("div");
        row.className = `workflow-contract-upstream${issue ? " is-error" : ""}`;
        const copy = document.createElement("div");
        copy.className = "workflow-contract-upstream-copy";
        const source = document.createElement("strong");
        source.textContent = sourceDef?.label || sourceItem.type;
        const port = document.createElement("code");
        const typeText = [...types].map((type) => typeLabel(type)).join(" / ")
          || typeLabel(sourceDef?.outputs?.[edge.output]);
        port.textContent = `${edge.output}${info?.label ? ` · ${info.label}` : ""}（${typeText}）`;
        copy.append(source, port);
        const status = document.createElement("span");
        status.className = `workflow-contract-status ${issue ? "is-error" : "is-ok"}`;
        status.textContent = issue ? "类型不匹配" : "✓ 兼容";
        row.append(copy, status);
        list.append(row);
      }
      inputBlock.append(list);
    } else if (accepted.length) {
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = "尚未连接上游，这个节点不会执行。";
      inputBlock.append(empty);
    }
    section.append(inputBlock);
    for (const entry of issues.slice(0, 2)) {
      section.append(renderContractIssue(entry.edge, entry.sourceItem, entry.sourceDef,
        state.bootstrap.nodes[item.type], entry.issue));
    }

    const outputBlock = document.createElement("div");
    outputBlock.className = "workflow-contract-block";
    const outputTitle = document.createElement("div");
    outputTitle.className = "workflow-contract-title";
    outputTitle.textContent = "输出";
    outputBlock.append(outputTitle);
    const ports = outputPortEntries(definition);
    if (!ports.length) {
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = "没有输出端口。";
      outputBlock.append(empty);
    }
    for (const port of ports) {
      const card = document.createElement("div");
      card.className = "workflow-contract-output";
      const portHead = document.createElement("div");
      portHead.className = "workflow-contract-output-head";
      const index = document.createElement("span");
      index.className = "workflow-contract-index";
      index.textContent = String(port.index);
      const name = document.createElement("strong");
      name.textContent = port.label;
      const type = document.createElement("code");
      type.textContent = typeLabel(port.type);
      type.title = port.name;
      portHead.append(index, name, type);
      card.append(portHead);
      if (port.detail) {
        const detail = document.createElement("p");
        detail.className = "workflow-contract-detail";
        detail.textContent = port.detail;
        card.append(detail);
      }
      const targets = connectionTargets(item, port.name);
      if (targets.length) {
        const next = document.createElement("div");
        next.className = "workflow-contract-next";
        const label = document.createElement("span");
        label.className = "workflow-contract-next-label";
        label.textContent = "下一步可接";
        next.append(label);
        for (const target of targets.slice(0, 8)) {
          const chip = document.createElement("span");
          chip.className = "workflow-contract-target";
          chip.textContent = target.label;
          chip.title = `${target.group ? `${target.group} · ` : ""}接受 ${target.type}`;
          next.append(chip);
        }
        if (targets.length > 8) {
          const more = document.createElement("span");
          more.className = "workflow-contract-target is-more";
          more.textContent = `+${targets.length - 8}`;
          more.title = targets.slice(8).map((target) => target.label).join("、");
          next.append(more);
        }
        card.append(next);
      } else {
        const empty = document.createElement("p");
        empty.className = "workflow-hint";
        empty.textContent = "没有可接受该输出的下游节点。";
        card.append(empty);
      }
      outputBlock.append(card);
    }
    section.append(outputBlock);
    return section;
  }

  function renderInspector() {
    const item = selectedNode();
    const root = $("#nodeInspector");
    const inspectorOpen = Boolean(item || state.edgeSelected);
    $("#workflowInspector").classList.toggle("is-open", inspectorOpen);
    $(".workflow-editor-shell")?.classList.toggle("has-inspector", inspectorOpen);
    root.replaceChildren();
    if (!item) {
      $("#inspectorTitle").textContent = state.edgeSelected ? "连线已选中" : "节点配置";
      if (state.edgeSelected) {
        const text = document.createElement("p");
        text.className = "workflow-hint";
        const sourceItem = state.graph.nodes.find((item) => item.id === state.edgeSelected.source);
        const targetItem = state.graph.nodes.find((item) => item.id === state.edgeSelected.target);
        const sourceLabel = state.bootstrap.nodes[sourceItem?.type]?.label || state.edgeSelected.source;
        const targetLabel = state.bootstrap.nodes[targetItem?.type]?.label || state.edgeSelected.target;
        const info = outputPortInfo(sourceItem, state.edgeSelected.output);
        text.textContent = `连接：「${sourceLabel}」输出 ${info ? `${info.index} ${info.label}` : state.edgeSelected.output}`
          + ` → 「${targetLabel}」输入`;
        text.title = `节点标识：${state.edgeSelected.source} → ${state.edgeSelected.target}`;
        const button = document.createElement("button");
        button.textContent = "删除这条连线";
        button.disabled = !canEdit;
        button.addEventListener("click", () => { state.graph.edges = state.graph.edges.filter((edge) => edge !== state.edgeSelected); state.edgeSelected = null; renderEditor(); });
        root.append(text, button);
      } else root.textContent = "选择节点编辑参数。";
      return;
    }
    const baseDefinition = state.bootstrap.nodes[item.type];
    const visual = chainPaletteEntry(chainVisualKey(item));
    const definition = {
      ...baseDefinition,
      label: visual?.label || baseDefinition.label,
      description: visual?.description || baseDefinition.description,
    };
    const flowId = nodeIdMap.get(item.id);
    const card = flowId && canvas.querySelector(`[id="node-${flowId}"] .workflow-node-card`);
    $("#inspectorTitle").textContent = definition.label;
    const idInput = fieldControl("节点标识", "text", item.id, null, false);
    idInput.input.readOnly = true;
    root.append(idInput.wrapper);
    if (definition.description) {
      const description = document.createElement("p");
      description.className = "workflow-inspector-description";
      description.textContent = definition.description;
      root.append(description);
    }
    if (state.inspectorError?.node === item.id) {
      const error = document.createElement("div");
      error.className = "workflow-inspector-error";
      error.setAttribute("role", "alert");
      error.textContent = state.inspectorError.message;
      root.append(error);
    }
    if (baseDefinition.description || baseDefinition.detail) {
      const help = document.createElement("details");
      help.className = "workflow-node-help";
      help.open = !state.chainMode;
      const summary = document.createElement("summary");
      summary.textContent = "节点说明";
      const body = document.createElement("p");
      body.className = "workflow-node-help-detail";
      body.textContent = [baseDefinition.description, baseDefinition.detail].filter(Boolean).join("\n\n");
      help.append(summary, body);
      root.append(help);
    }
    root.append(renderConnectionContract(item, definition));
    const debugState = debugTraceState(item.id);
    if (debugState) {
      const block = document.createElement("div");
      block.className = `workflow-node-debug is-${debugState.state}`;
      const reason = debugTraceReason(debugState);
      block.textContent = `上次调试：${debugState.state === "ran" ? "成功" : debugState.state === "error" ? "异常" : "跳过"}`
        + ` · ${debugState.ms} ms · 输出字段 ${debugOutputPaths(debugState).length} 个`
        + (reason ? ` · ${reason}` : "");
      if (reason) block.title = reason;
      root.append(block);
    }
    const outputPaths = debugState ? debugOutputPaths(debugState) : staticPaths(item);
    if (outputPaths.length) {
      const details = document.createElement("details");
      details.className = "workflow-output-fields";
      const summary = document.createElement("summary");
      summary.textContent = `输出字段 · ${outputPaths.length}`;
      const note = document.createElement("p");
      note.className = "workflow-hint";
      note.textContent = debugState
        ? "来自本次调试的真实输出，可在下游节点的输入映射中选择。"
        : "来自节点定义；运行一次调试后会补全实际返回字段。";
      const list = document.createElement("div");
      list.className = "workflow-output-list";
      for (const path of outputPaths.slice(0, 40)) {
        const chip = document.createElement("code");
        chip.textContent = prettyPath(path);
        chip.title = `${path}（点击复制字段路径）`;
        chip.addEventListener("click", async () => {
          try { await navigator.clipboard.writeText(path); toast(`已复制 ${path}`); }
          catch (_) { toast(path); }
        });
        list.append(chip);
      }
      details.append(summary, note, list);
      root.append(details);
    }
    const upstreamPaths = debugPathsFor(item.id);
    const basicWrappers = [];
    const advancedWrappers = [];
    const chainFieldKeys = state.chainMode ? chainFieldLayout(item) : null;
    const fieldEntries = Object.entries(definition.fields).sort((left, right) => {
      if (!chainFieldKeys) return 0;
      const leftIndex = chainFieldKeys.indexOf(left[0]);
      const rightIndex = chainFieldKeys.indexOf(right[0]);
      return (leftIndex < 0 ? 99 : leftIndex) - (rightIndex < 0 ? 99 : rightIndex);
    });
    for (const [key, spec] of fieldEntries) {
      if (key === "input_map" || key === "metadata") continue;
      if (item.type === "vlm" && (key === "scenes" || key === "fields_out")) continue;
      if (item.type === "interval" && ((item.config.mode || "interval") === "daily"
        ? key === "seconds" : key === "at")) continue;
      const config = state.bootstrap.resources;
      const wrapper = document.createElement("div");
      wrapper.className = `workflow-field${spec.required ? " is-required" : ""}`;
      const label = document.createElement("label");
      label.textContent = spec.label;
      if (spec.help) label.title = `${spec.label}：${spec.help}`;
      const control = createControl(key, spec, item.config[key], config, item.type, item.config);
      if (item.type === "vlm" && key === "mode") {
        const modeLabels = {
          auto: "自动（按下面配置推断）", understand: "画面理解（只提取字段）",
          judge: "场景判定（只判断是/否/不确定）", both: "理解 + 判定",
        };
        [...control.options].forEach((optionItem) => {
          if (modeLabels[optionItem.value]) optionItem.textContent = modeLabels[optionItem.value];
        });
      }
      control.id = `workflow-field-${item.id}-${key}`;
      label.id = `${control.id}-label`;
      label.htmlFor = control.id;
      wrapper.append(label);
      if ((spec.kind === "text" || spec.kind === "textarea") && upstreamPaths.length) {
        const picker = document.createElement("select");
        picker.className = "workflow-field-insert";
        picker.setAttribute("aria-label", `向${spec.label}插入上游字段`);
        option(picker, "", "插入上游字段…");
        for (const path of upstreamPaths.slice(0, 120)) option(picker, path.path, prettyPath(path.path));
        picker.addEventListener("change", () => {
          if (!picker.value) return;
          insertAtCursor(control, `{{${picker.value}}}`);
          picker.value = "";
          control.dispatchEvent(new Event("input", { bubbles: true }));
        });
        wrapper.append(picker);
      }
      const inlineError = document.createElement("p");
      inlineError.className = "workflow-field-inline-error";
      inlineError.hidden = true;
      wrapper.append(control, inlineError);
      if (spec.kind === "path" && upstreamPaths.length) {
        const listId = `workflow-paths-${item.id}-${key}`;
        control.setAttribute("list", listId);
        const list = document.createElement("datalist");
        list.id = listId;
        for (const path of upstreamPaths.slice(0, 160)) {
          const entry = document.createElement("option");
          entry.value = path.path;
          entry.label = prettyPath(path.path);
          list.append(entry);
        }
        wrapper.append(list);
      }
      const resourceKind = { model: "model", vlm: "vlm", connector: "connector", dataset: "dataset" }[spec.kind];
      if (resourceKind && !(state.bootstrap.resources[resourceKind] || []).length) {
        const target = {
          model: "「小模型管理」发布一个 YOLO 模型",
          vlm: "「大模型管理」添加一个视觉大模型",
          connector: "「数据接入」添加一个第三方连接器",
          dataset: "「训练样本」创建一个数据集",
        }[resourceKind];
        const hint = document.createElement("p");
        hint.className = "workflow-field-help";
        hint.textContent = `还没有可用资源，请先到${target}。`;
        wrapper.append(hint);
      }
      if (spec.kind === "ref") {
        const slots = new Set();
        for (const node of state.graph?.nodes || []) {
          if (node.id === item.id) continue;
          const nodeDefinition = state.bootstrap.nodes[node.type];
          for (const [fieldKey, fieldSpec] of Object.entries(nodeDefinition?.fields || {})) {
            if (fieldSpec.kind !== "ref" || fieldSpec.geometry !== spec.geometry) continue;
            const value = node.config?.[fieldKey];
            if (value) slots.add(value);
          }
        }
        if (slots.size) {
          const listId = `workflow-slots-${item.id}-${key}`;
          control.setAttribute("list", listId);
          const list = document.createElement("datalist");
          list.id = listId;
          for (const slot of slots) {
            const entry = document.createElement("option");
            entry.value = slot;
            list.append(entry);
          }
          wrapper.append(list);
        }
        const hint = document.createElement("p");
        hint.className = "workflow-field-hint";
        hint.textContent = `这里只填写槽位名；形状在「摄像头布控」中对着每路摄像头画面绘制同名${spec.geometry === "line" ? "方向线" : "区域"}。`
          + "区域在 YOLO 检测和跟踪之后判定，不会裁掉检测输入。"
          + (slots.size ? "可以从下拉里复用已有槽位名。" : "");
        wrapper.append(hint);
      }
      if (spec.help) {
        const help = document.createElement("p");
        help.className = "workflow-field-help";
        help.textContent = spec.help;
        wrapper.append(help);
      }
      if (item.type === "vlm" && key === "mode") {
        const modeHint = document.createElement("p");
        modeHint.className = "workflow-field-help";
        modeHint.textContent = {
          auto: "按下面已配置的字段/场景自动判断；都不配置时运行会拒绝。",
          understand: "只提取字段，适合“读出画面里的箱码/车牌/人数”。",
          judge: "只回答是/否/不确定，适合“有没有吸烟/有没有戴安全帽”。",
          both: "既提取字段又做场景判定，成本更高。",
        }[item.config.mode || "auto"] || "";
        wrapper.append(modeHint);
      }
      const forceAdvanced = Boolean(chainFieldKeys && !chainFieldKeys.includes(key));
      (spec.advanced || forceAdvanced ? advancedWrappers : basicWrappers).push(wrapper);
      if (control.dataset.controlKind === "yolo-labels") {
        control.setAttribute("aria-labelledby", label.id);
        control.querySelectorAll("input, select, textarea, button").forEach((input) => { input.disabled = !canEdit; });
      } else control.disabled = !canEdit;
      const update = (event) => {
        try {
          state.lastDeletion = null;
          if (state.inspectorError?.node === item.id) {
            state.inspectorError = null;
            root.querySelector(".workflow-inspector-error")?.remove();
            nodeCardFor(item.id)?.classList.remove("is-invalid");
          }
          item.config[key] = parseControl(control, spec.kind);
          const validityControl = control.dataset.controlKind === "yolo-labels" ? control.querySelector("input") : control;
          validityControl?.setCustomValidity("");
          inlineError.hidden = true;
          inlineError.textContent = "";
          wrapper.classList.remove("has-error");
          updateNodeText(card, item);
          if (item.type === "vlm" && key === "prompt") refreshVlmPreview(item);
          if (key === "model" && (item.type === "detect" || item.type === "detect_async")) renderInspector();
          if (key === "mode" && item.type === "vlm") renderInspector();
          if (key === "mode" && item.type === "interval") renderInspector();
        } catch (error) {
          const validityControl = control.dataset.controlKind === "yolo-labels" ? control.querySelector("input") : control;
          validityControl?.setCustomValidity(error.message);
          wrapper.classList.add("has-error");
          inlineError.textContent = error.message;
          inlineError.hidden = false;
          if (event.type === "change") toast(`${spec.label}：${error.message}`, true);
        }
      };
      if (control.dataset.controlKind === "yolo-labels") control.addEventListener("labelschange", update);
      else {
        control.addEventListener("input", update);
        control.addEventListener("change", update);
      }
    }
    for (const wrapper of basicWrappers) root.append(wrapper);
    if (advancedWrappers.length || state.chainMode) {
      const details = document.createElement("details");
      details.className = "workflow-field-advanced";
      const summary = document.createElement("summary");
      summary.textContent = `高级参数 · ${advancedWrappers.length}`;
      const note = document.createElement("p");
      note.className = "workflow-hint";
      note.textContent = advancedWrappers.length
        ? "默认值已适配大多数场景，不确定时保持默认即可。"
        : "当前节点没有额外高级参数，默认值已适配大多数场景。";
      details.append(summary, note, ...advancedWrappers);
      root.append(details);
    }
    const mapping = renderInputMap(item, definition);
    if (mapping) root.append(mapping);
    if (item.type === "interval") {
      const hint = document.createElement("p");
      hint.className = "workflow-hint";
      hint.textContent = (item.config.mode || "interval") === "daily"
        ? "按服务器本地时间（北京时间）在每天每个时刻放行一帧；计划时刻后 10 分钟内到达的画面会补触发，超过 10 分钟不补发。"
          + "定时分支可以和 YOLO 事件分支并存，也可以直接接「视觉大模型」做整点巡检。"
        : "从分析启动开始按固定间隔放行一帧。定时分支可以和 YOLO 事件分支并存："
          + "一条链由识别事件触发，另一条链直接接「视觉大模型」做周期巡检。";
      root.append(hint);
    }
    if (item.type === "detect" || item.type === "detect_async") {
      const labels = item.config.labels || [];
      if (!labels.length) {
        const hint = document.createElement("p");
        hint.className = "workflow-hint workflow-probe-hint";
        hint.textContent = "还没有选择检测类别。运行时会拒绝这个节点，不会把模型全部类别都当成目标；"
          + "请至少选择一个类别后再发布。";
        root.append(hint);
      }
    }
    if (item.type === "sample") {
      const metadata = renderMetadataMap(item);
      if (metadata) root.append(metadata);
    }
    if (item.type === "vlm") {
      renderVlmInspector(item, root, card);
    }
  }

  function vlmConfigProblems(item) {
    const mode = visionModeOf(item);
    const hasFields = Boolean((item.config.fields_out || []).length);
    const hasScenes = Boolean((item.config.scenes || []).length);
    const hasPrompt = Boolean((item.config.prompt || "").trim());
    const problems = [];
    if ((mode === "judge" || mode === "both") && !hasScenes) {
      problems.push("场景判定模式至少需要一个场景定义，否则不会输出命中结果。");
    }
    if (mode === "understand" && !hasFields && !hasPrompt) {
      problems.push("画面理解模式需要至少一个提取字段或一段提示词。");
    }
    if (mode === "both" && (!hasScenes || !hasFields)) {
      problems.push("理解 + 判定模式需要同时配置提取字段和场景定义。");
    }
    if (mode === "auto" && !hasScenes && !hasFields && !hasPrompt) {
      problems.push("自动模式还没有提示词、提取字段或场景，运行时会拒绝该节点。");
    }
    return problems;
  }

  function vlmPreviewText(item) {
    const config = item.config || {};
    const mode = visionModeOf(item);
    const modeLabel = { understand: "画面理解", judge: "场景判定", both: "理解 + 判定", auto: "自动" }[mode] || mode;
    const fields = (config.fields_out || []).map((key) => {
      const meta = config.field_meta?.[key] || {};
      const type = VLM_FIELD_TYPES[meta.type] || "文本";
      return `  - ${key}${meta.label ? `（${meta.label}，${type}）` : `（${type}）`}`;
    });
    const scenes = (config.scenes || []).map((scene) =>
      `  - ${scene.key || "未命名"}${scene.label ? `（${scene.label}）` : ""}：${scene.prompt || "未填写判定问题"}`);
    return [
      `使用方式：${modeLabel}`,
      `任务提示：${(config.prompt || "未填写").trim()}`,
      "输出结构：{ summary, fields, scenes }",
      "提取字段：",
      ...(fields.length ? fields : ["  - 无"]),
      "场景判定：",
      ...(scenes.length ? scenes : ["  - 无"]),
    ].join("\n");
  }

  function refreshVlmPreview(item) {
    const preview = $("#vlmPromptPreview");
    if (preview) preview.textContent = vlmPreviewText(item);
    const errors = $("#vlmConfigErrors");
    if (!errors) return;
    const problems = vlmConfigProblems(item);
    errors.replaceChildren();
    errors.hidden = !problems.length;
    for (const problem of problems) errors.append(make("p", "", problem));
  }

  function renderVlmScenesEditor(item, card) {
    const section = make("section", "wf-vlm-editor");
    const head = make("div", "wf-vlm-editor-head");
    head.append(make("strong", "", "场景定义"), make("span", "workflow-hint", "每个场景是一个可判定的问题"));
    section.append(head, make("p", "workflow-hint wf-vlm-editor-help",
      "例如 key=smoking、名称=吸烟、判定=画面中是否有人正在吸烟。"));
    const list = make("div", "wf-vlm-scene-list");
    const scenes = Array.isArray(item.config.scenes) ? item.config.scenes : [];
    scenes.forEach((scene, index) => {
      const row = make("div", "wf-vlm-scene-row");
      const top = make("div", "wf-vlm-scene-fields");
      const keyLabel = make("label", "", "场景标识");
      const keyInput = make("input", "wf-vlm-scene-key");
      keyInput.value = scene.key || "";
      keyInput.placeholder = "例如 smoking";
      keyInput.disabled = !canEdit;
      keyLabel.append(keyInput);
      const nameLabel = make("label", "", "中文名称");
      const nameInput = make("input", "wf-vlm-scene-label");
      nameInput.value = scene.label || "";
      nameInput.placeholder = "例如 吸烟";
      nameInput.disabled = !canEdit;
      nameLabel.append(nameInput);
      top.append(keyLabel, nameLabel);
      const promptLabel = make("label", "wf-vlm-scene-prompt-label", "判定问题");
      const promptInput = make("textarea", "wf-vlm-scene-prompt");
      promptInput.rows = 2;
      promptInput.value = scene.prompt || "";
      promptInput.placeholder = "画面中是否有人正在吸烟？仅手持烟盒不算。";
      promptInput.disabled = !canEdit;
      promptLabel.append(promptInput);
      const remove = make("button", "wf-text-btn", "删除");
      remove.type = "button";
      remove.disabled = !canEdit;
      const sync = () => {
        const target = (item.config.scenes || [])[index];
        if (!target) return;
        target.key = keyInput.value.trim();
        target.label = nameInput.value.trim();
        target.prompt = promptInput.value;
        updateNodeText(card, item);
        refreshVlmPreview(item);
      };
      keyInput.addEventListener("input", sync);
      nameInput.addEventListener("input", sync);
      promptInput.addEventListener("input", sync);
      remove.addEventListener("click", () => {
        item.config.scenes = (item.config.scenes || []).filter((_, itemIndex) => itemIndex !== index);
        renderInspector();
      });
      row.append(top, promptLabel, remove);
      list.append(row);
    });
    if (!scenes.length) {
      list.append(make("p", "workflow-hint wf-vlm-empty", "还没有场景，可从下方常用模板添加，或点「添加场景」手动填写。"));
    }
    section.append(list);
    const actions = make("div", "wf-vlm-editor-actions");
    const add = make("button", "wf-ghost", "＋ 添加场景");
    add.type = "button";
    add.disabled = !canEdit;
    add.addEventListener("click", () => {
      item.config.scenes = [...(item.config.scenes || []), { key: "", label: "", prompt: "" }];
      renderInspector();
      requestAnimationFrame(() => {
        const inputs = document.querySelectorAll(".wf-vlm-scene-row .wf-vlm-scene-key");
        inputs[inputs.length - 1]?.focus();
      });
    });
    actions.append(add);
    const templates = make("div", "wf-vlm-templates");
    templates.append(make("span", "workflow-hint", "常用模板："));
    for (const template of VLM_SCENE_TEMPLATES) {
      const button = make("button", "wf-vlm-template", template.label);
      button.type = "button";
      button.disabled = !canEdit;
      button.addEventListener("click", () => {
        const current = [...(item.config.scenes || [])];
        if (!current.some((entry) => entry.key === template.key)) current.push({ ...template });
        item.config.scenes = current;
        renderInspector();
      });
      templates.append(button);
    }
    section.append(actions, templates);
    return section;
  }

  function renderVlmFieldsEditor(item, card) {
    const section = make("section", "wf-vlm-editor");
    const head = make("div", "wf-vlm-editor-head");
    head.append(make("strong", "", "提取字段"), make("span", "workflow-hint", "字段标识用于下游 {{vision.fields.xxx}}"));
    section.append(head, make("p", "workflow-hint wf-vlm-editor-help",
      "字段标识使用英文 snake_case；中文说明和类型只用于提示词预览，后端按字段标识输出。"));
    const list = make("div", "wf-vlm-field-list");
    const keys = Array.isArray(item.config.fields_out) ? item.config.fields_out : [];
    keys.forEach((key, index) => {
      const meta = item.config.field_meta?.[key] || {};
      const row = make("div", "wf-vlm-field-row");
      const keyLabel = make("label", "", "字段标识");
      const keyInput = make("input", "wf-vlm-field-key");
      keyInput.value = key || "";
      keyInput.placeholder = "例如 box_code";
      keyInput.disabled = !canEdit;
      keyLabel.append(keyInput);
      const nameLabel = make("label", "", "中文说明");
      const nameInput = make("input", "wf-vlm-field-label");
      nameInput.value = meta.label || "";
      nameInput.placeholder = "例如 卷烟条码";
      nameInput.disabled = !canEdit;
      nameLabel.append(nameInput);
      const typeLabel = make("label", "", "类型");
      const typeSelect = document.createElement("select");
      typeSelect.className = "wf-vlm-field-type";
      typeSelect.disabled = !canEdit;
      for (const [value, label] of Object.entries(VLM_FIELD_TYPES)) option(typeSelect, value, label);
      typeSelect.value = VLM_FIELD_TYPES[meta.type] ? meta.type : "text";
      typeLabel.append(typeSelect);
      const remove = make("button", "wf-text-btn", "删除");
      remove.type = "button";
      remove.disabled = !canEdit;
      const sync = () => {
        const nextKey = keyInput.value.trim();
        const fields = [...(item.config.fields_out || [])];
        fields[index] = nextKey;
        item.config.fields_out = fields.filter((entry, entryIndex) => entry && fields.indexOf(entry) === entryIndex);
        const fieldMeta = { ...(item.config.field_meta || {}) };
        if (nextKey) fieldMeta[nextKey] = { label: nameInput.value.trim(), type: typeSelect.value };
        item.config.field_meta = fieldMeta;
        updateNodeText(card, item);
        refreshVlmPreview(item);
      };
      keyInput.addEventListener("input", sync);
      nameInput.addEventListener("input", sync);
      typeSelect.addEventListener("change", sync);
      remove.addEventListener("click", () => {
        item.config.fields_out = (item.config.fields_out || []).filter((_, itemIndex) => itemIndex !== index);
        renderInspector();
      });
      row.append(keyLabel, nameLabel, typeLabel, remove);
      list.append(row);
    });
    if (!keys.length) {
      list.append(make("p", "workflow-hint wf-vlm-empty", "还没有提取字段；画面理解模式下至少添加一个字段，或填写提示词。"));
    }
    section.append(list);
    const add = make("button", "wf-ghost", "＋ 添加字段");
    add.type = "button";
    add.disabled = !canEdit;
    add.addEventListener("click", () => {
      item.config.fields_out = [...(item.config.fields_out || []), `field_${(item.config.fields_out || []).length + 1}`];
      renderInspector();
      requestAnimationFrame(() => {
        const inputs = document.querySelectorAll(".wf-vlm-field-row .wf-vlm-field-key");
        inputs[inputs.length - 1]?.focus();
      });
    });
    section.append(add);
    return section;
  }

  function renderVlmInspector(item, root, card) {
    const mode = visionModeOf(item);
    const modeHint = make("p", "workflow-hint");
    modeHint.textContent = mode === "understand"
      ? "当前为画面理解：只按提取字段输出结构化结果，不判断场景是否命中；已配置的场景会保留但不参与调用。"
      : mode === "judge"
        ? "当前为场景判定：只输出每个场景的状态、置信度和原因，不提取字段；已配置的字段会保留但不参与调用。"
        : mode === "both"
          ? "当前为理解 + 判定：同时提取结构化字段，并逐项判定场景是否命中。"
          : "当前为自动：按下面已配置的字段和场景推断使用方式。";
    root.append(modeHint);
    root.append(renderVlmScenesEditor(item, card));
    root.append(renderVlmFieldsEditor(item, card));
    const preview = make("details", "wf-vlm-preview");
    preview.append(make("summary", "", "提示词预览"));
    const previewText = make("pre", "wf-vlm-preview-text");
    previewText.id = "vlmPromptPreview";
    previewText.textContent = vlmPreviewText(item);
    preview.append(previewText);
    root.append(preview);
    const errors = make("div", "workflow-config-errors");
    errors.id = "vlmConfigErrors";
    const problems = vlmConfigProblems(item);
    errors.hidden = !problems.length;
    for (const problem of problems) errors.append(make("p", "", problem));
    root.append(errors);
    const contract = make("details", "wf-vlm-contract");
    contract.append(make("summary", "", "输出 JSON 约定"));
    const contractJson = make("pre", "wf-vlm-contract-json");
    contractJson.textContent = [
      "{",
      '  "summary": "画面可见内容的简短摘要",',
      '  "fields": { "box_code": "读取到的值，读不到为 null" },',
      '  "scenes": {',
      '    "smoking": { "status": "hit | miss | unknown", "score": 0.0, "reason": "可见依据" }',
      "  }",
      "}",
    ].join("\n");
    contract.append(contractJson, make("p", "workflow-hint",
      "后端兼容 ```json 围栏和前后说明文字；缺少证据时 status 返回 unknown，字段返回 null，不猜测。"));
    root.append(contract);
    const importer = renderVlmImport(item);
    if (importer) root.append(importer);
  }

  function closeInspector() {
    state.selected = null;
    state.edgeSelected = null;
    if (flow) {
      if (flow.node_selected) flow.node_selected.classList.remove("selected");
      flow.node_selected = null;
      if (flow.connection_selected) flow.connection_selected.classList.remove("selected");
      flow.connection_selected = null;
    }
    renderInspector();
    $("#deleteNode").disabled = true;
  }

  function insertAtCursor(control, text) {
    const start = control.selectionStart ?? control.value.length;
    const end = control.selectionEnd ?? control.value.length;
    control.value = control.value.slice(0, start) + text + control.value.slice(end);
    control.selectionStart = control.selectionEnd = start + text.length;
    control.focus();
  }

  function debugTraceState(id) {
    return (state.debug.trace || []).find((item) => item.node === id) || null;
  }

  function debugTraceSummary(value) {
    if (!value || typeof value !== "object") return "无数据";
    const ports = Object.entries(value).filter(([, packets]) => Array.isArray(packets) && packets.length);
    if (!ports.length) return "无数据";
    const packet = ports[0][1][0];
    const count = ports.reduce((sum, [, packets]) => sum + packets.length, 0);
    let detail = "";
    if (packet?.vision?.summary) detail = packet.vision.summary;
    else if (packet?.fact?.kind) detail = `${packet.fact.kind} · ${packet.fact.region || packet.fact.label || ""}`;
    else if (Array.isArray(packet?.objects)) detail = `${packet.objects.length} 个目标`;
    else if (packet?.event?.title) detail = packet.event.title;
    else if (packet?.data?.fact?.kind) detail = packet.data.fact.kind;
    else if (packet && typeof packet === "object") {
      const key = Object.keys(packet).find((name) => !["input_map", "metadata"].includes(name));
      if (key) {
        try { detail = `${key}=${previewValue(packet[key])}`; } catch (_) {}
      }
    }
    return `${count} 条${detail ? ` · ${detail}` : ""}`;
  }

  function debugTraceReason(traceState) {
    if (!traceState) return "";
    for (const key of ["error", "message", "reason"]) {
      const value = traceState[key];
      if (typeof value === "string" && value.trim()) return value.trim();
      if (value && typeof value === "object") {
        const text = value.message || value.detail || value.reason;
        if (typeof text === "string" && text.trim()) return text.trim();
      }
    }
    return "";
  }

  function debugOutputData(traceState, key) {
    for (const packets of Object.values(traceState?.detail || {})) {
      for (const packet of packets || []) {
        if (packet && packet[key] !== undefined) return packet[key];
      }
    }
    return null;
  }

  function flattenValue(value, prefix, out) {
    if (out.length >= 180) return;
    if (Array.isArray(value)) {
      if (prefix) out.push(prefix);
      value.slice(0, 3).forEach((item, index) => {
        flattenValue(item, prefix ? `${prefix}.${index}` : String(index), out);
      });
      return;
    }
    if (value && typeof value === "object") {
      const keys = Object.keys(value).filter((key) => !key.startsWith("_"));
      if (!keys.length && prefix) out.push(prefix);
      for (const key of keys) flattenValue(value[key], prefix ? `${prefix}.${key}` : key, out);
      return;
    }
    if (prefix) out.push(prefix);
  }

  function debugOutputPaths(traceState) {
    const paths = [];
    for (const [port, packets] of Object.entries(traceState?.detail || {})) {
      flattenValue((packets || [])[0], "", paths);
    }
    return [...new Set(paths.filter((path) => path && !path.startsWith("_")))];
  }

  function upstreamNodeIds(id) {
    const incoming = new Map((state.graph?.nodes || []).map((item) => [item.id, []]));
    for (const edge of state.graph?.edges || []) {
      if (incoming.has(edge.target)) incoming.get(edge.target).push(edge.source);
    }
    const seen = new Set();
    const pending = [...(incoming.get(id) || [])];
    while (pending.length) {
      const current = pending.pop();
      if (seen.has(current)) continue;
      seen.add(current);
      pending.push(...(incoming.get(current) || []));
    }
    return [...seen];
  }

  function staticPaths(node) {
    const type = node.type;
    const config = node.config || {};
    const paths = [];
    const boxes = ["label", "score", "box", "track_id"];
    if (["detect", "detect_async", "track", "presence"].includes(type)) {
      paths.push("objects");
      boxes.forEach((key) => paths.push(`objects.0.${key}`));
    }
    if (type === "presence") paths.push("region");
    if (["detect", "detect_async"].includes(type)) paths.push("predictions");
    if (["area", "line", "direction", "dwell", "density", "absence"].includes(type)) {
      ["kind", "label", "track_id", "region", "box", "seconds", "direction", "count"].forEach((key) =>
        paths.push(`fact.${key}`));
    }
    if (type === "vlm") {
      const mode = visionModeOf(node);
      paths.push("vision.summary");
      if (mode === "understand" || mode === "both") {
        (config.fields_out || []).forEach((key) => paths.push(`vision.fields.${key}`));
      }
      if (mode === "judge" || mode === "both") {
        (config.scenes || []).forEach((scene) => {
          ["status", "score", "reason"].forEach((key) => paths.push(`vision.scenes.${scene.key}.${key}`));
        });
      }
    }
    if (type === "lookup") {
      paths.push("lookup.status", `lookup.${config.query || "value"}`, "lookup.record");
      (config.select || []).forEach((key) => paths.push(`lookup.record.${key}`));
    }
    if (type === "knowledge") paths.push("knowledge.query", "knowledge.references.0.title", "knowledge.references.0.text");
    if (type === "record") ["id", "kind", "title", "status"].forEach((key) => paths.push(`event.${key}`));
    if (type === "alarm") ["id", "kind", "title", "status", "severity"].forEach((key) => paths.push(`event.${key}`));
    if (type === "count") ["metric", "total", "direction", "labels"].forEach((key) => paths.push(`count.${key}`));
    if (type === "sample") ["id", "status"].forEach((key) => paths.push(`sample.${key}`));
    if (type === "merge") paths.push("branches");
    return paths;
  }

  function debugPathsFor(id) {
    const result = new Map();
    for (const source of upstreamNodeIds(id)) {
      const item = state.graph?.nodes.find((node) => node.id === source);
      if (!item) continue;
      const traceState = debugTraceState(source);
      const paths = traceState ? debugOutputPaths(traceState) : staticPaths(item);
      const label = nodeTitle(item, state.bootstrap.nodes[item.type]);
      for (const path of paths) {
        if (!result.has(path)) result.set(path, `${path} · ${label}`);
      }
    }
    return [...result.entries()].map(([path, label]) => ({ path, label }))
      .sort((left, right) => left.path.localeCompare(right.path));
  }

  function makeMapRow(value, targets, paths, listId) {
    const row = document.createElement("div");
    row.className = "workflow-map-row";
    const target = targets ? document.createElement("select") : document.createElement("input");
    target.className = "workflow-map-target";
    if (targets) {
      option(target, "", "选择参数");
      for (const [key, spec] of targets) {
        const item = option(target, key, spec.label || key);
        item.title = spec.help ? `${key} · ${spec.help}` : key;
      }
      target.value = value.target && targets.some(([key]) => key === value.target) ? value.target : "";
    } else {
      target.placeholder = "属性名，例如 box_code";
      target.value = value.target || "";
    }
    const source = document.createElement("input");
    source.className = "workflow-map-source";
    source.placeholder = "上游字段，例如 vision.fields.box_code";
    source.value = value.source || "";
    source.setAttribute("list", listId);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "workflow-map-remove";
    remove.textContent = "×";
    remove.title = "删除这条映射";
    row.append(target, source, remove);
    return { row, target, source, remove };
  }

  function addMapEditor({ body, editors, targets, paths, listId, onCommit, source, initial = null, silent = false }) {
    const value = initial ? { ...initial } : source ? { source } : {};
    const editor = makeMapRow(value, targets, paths, listId);
    editors.push(editor);
    body.append(editor.row);
    editor.remove.addEventListener("click", () => {
      editor.row.remove();
      const index = editors.indexOf(editor);
      if (index >= 0) editors.splice(index, 1);
      onCommit(editors);
    });
    editor.target.addEventListener("change", () => onCommit(editors));
    editor.source.addEventListener("input", () => onCommit(editors));
    if (!silent) {
      if (targets) editor.target.focus();
      else if (source) editor.source.focus();
    }
    if (!silent) onCommit(editors);
    return editor;
  }

  function mapSection(title, hint, rows, targets, paths, onCommit, hasUpstream = true) {
    const section = document.createElement("section");
    section.className = "workflow-map-section";
    const head = document.createElement("div");
    head.className = "workflow-map-head";
    const strong = document.createElement("strong");
    strong.textContent = title;
    const note = document.createElement("span");
    note.textContent = hint;
    head.append(strong, note);
    const body = document.createElement("div");
    body.className = "workflow-map-rows";
    const listId = `workflow-map-paths-${Math.random().toString(36).slice(2, 9)}`;
    const datalist = document.createElement("datalist");
    datalist.id = listId;
    for (const path of paths.slice(0, 160)) {
      const item = document.createElement("option");
      item.value = path.path;
      item.label = path.label;
      datalist.append(item);
    }
    const editors = [];
    for (const value of rows) {
      addMapEditor({ body, editors, targets, paths, listId, onCommit, initial: value, silent: true });
    }
    let quick = null;
    if (paths.length) {
      quick = document.createElement("div");
      quick.className = "workflow-map-quick";
      const label = document.createElement("span");
      label.textContent = "上游字段";
      quick.append(label);
      for (const path of paths.slice(0, 14)) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.textContent = prettyPath(path.path);
        chip.title = `${path.path} · ${path.label}；点击添加映射`;
        chip.addEventListener("click", () => {
          if (editors.some((editor) => editor.source.value.trim() === path.path)) {
            toast("这个字段已经映射过了");
            return;
          }
          addMapEditor({ body, editors, targets, paths, listId, onCommit, source: path.path });
        });
        quick.append(chip);
      }
      if (paths.length > 14) {
        const more = document.createElement("span");
        more.className = "workflow-map-more";
        more.textContent = `另有 ${paths.length - 14} 个字段，可在右侧输入框下拉选择`;
        quick.append(more);
      }
    }
    const add = document.createElement("button");
    add.type = "button";
    add.className = "workflow-map-add";
    add.textContent = "＋ 添加映射";
    add.addEventListener("click", () => {
      addMapEditor({ body, editors, targets, paths, listId, onCommit, source: null });
    });
    section.append(head, body);
    if (quick) section.append(quick);
    section.append(add, datalist);
    if (!paths.length) {
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = hasUpstream
        ? "上游节点还没有可识别字段。运行一次调试会补全实际字段；也可以手动输入路径。"
        : "先在上游接入一个节点，这里会列出它的输出字段。";
      section.append(empty);
    }
    return section;
  }

  function collectMap(editors) {
    const result = {};
    for (const editor of editors) {
      const target = editor.target.value.trim();
      const source = editor.source.value.trim();
      if (target && source && !result[target]) result[target] = source;
    }
    return result;
  }

  function renderInputMap(item, definition) {
    if (!definition.input_types.length) return null;
    const targets = Object.entries(definition.fields)
      .filter(([key, spec]) => key !== "input_map" && key !== "metadata" && MAPPABLE_KINDS.has(spec.kind));
    if (!targets.length) return null;
    const paths = debugPathsFor(item.id);
    const current = Object.entries(item.config.input_map || {}).map(([target, source]) => ({ target, source }));
    return mapSection("输入映射", "把上游字段直接填进节点参数；文本参数也可以用 {{字段}} 拼接。", current, targets, paths,
      (editors) => {
        item.config.input_map = collectMap(editors);
        updateNodeText(nodeCardFor(item.id), item);
      }, upstreamNodeIds(item.id).length > 0);
  }

  function renderMetadataMap(item) {
    const paths = debugPathsFor(item.id);
    const current = Object.entries(item.config.metadata || {}).map(([target, source]) => ({ target, source }));
    return mapSection("样本元数据映射", "这些字段会随图片一起存进训练样本，导出数据集时保留。", current, null, paths,
      (editors) => {
        item.config.metadata = collectMap(editors);
        updateNodeText(nodeCardFor(item.id), item);
      }, upstreamNodeIds(item.id).length > 0);
  }

  function renderVlmImport(item) {
    const traceState = debugTraceState(item.id);
    if (!traceState) return null;
    const vision = debugOutputData(traceState, "vision");
    if (!vision) return null;
    const mode = visionModeOf(item);
    const fields = mode === "understand" || mode === "both" ? Object.keys(vision.fields || {}) : [];
    const scenes = mode === "judge" || mode === "both" ? Object.keys(vision.scenes || {}) : [];
    if (!fields.length && !scenes.length) return null;
    const section = document.createElement("section");
    section.className = "workflow-vlm-import";
    const head = document.createElement("strong");
    head.textContent = "从调试结果导入";
    const note = document.createElement("p");
    note.className = "workflow-hint";
    note.textContent = vision.probe
      ? "本次调试让大模型以探索模式分析画面；导入后请再跑一次，确认字段稳定后发布。"
      : fields.length || scenes.length
        ? "大模型实际返回了这些字段和场景，可以一键加入节点配置，避免手填错名字。"
        : "本次调试没有返回字段或场景。";
    section.append(head, note);
    if (fields.length) {
      const row = document.createElement("div");
      row.className = "workflow-import-row";
      const sample = fields.slice(0, 4).map((key) => `${key}=${JSON.stringify(vision.fields[key])}`).join("，");
      const text = document.createElement("span");
      text.textContent = `字段：${sample}${fields.length > 4 ? " …" : ""}`;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `导入 ${fields.length} 个字段`;
      button.disabled = !canEdit;
      button.addEventListener("click", () => {
        importVisionSuggestion(item, { fields: vision.fields });
        toast("已把调试返回的字段加入提取字段");
      });
      row.append(text, button);
      section.append(row);
    }
    if (scenes.length) {
      const row = document.createElement("div");
      row.className = "workflow-import-row";
      const text = document.createElement("span");
      text.textContent = `场景：${scenes.slice(0, 4).join("、")}${scenes.length > 4 ? " …" : ""}`;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `导入 ${scenes.length} 个场景`;
      button.disabled = !canEdit;
      button.addEventListener("click", () => {
        importVisionSuggestion(item, { scenes: vision.scenes });
        toast("已把调试返回的场景加入场景定义，请确认判定描述");
      });
      row.append(text, button);
      section.append(row);
    }
    return section;
  }

  function importVisionSuggestion(item, vision) {
    if (!canEdit) return;
    const mode = visionModeOf(item);
    if (mode === "understand" || mode === "both") {
      const fields = new Set(item.config.fields_out || []);
      const fieldMeta = { ...(item.config.field_meta || {}) };
      for (const key of Object.keys(vision.fields || {})) {
        if (/^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$/.test(key) && fields.size < 64) fields.add(key);
        if (!fieldMeta[key]) fieldMeta[key] = { label: FIELD_KEY_LABELS[key] || "", type: "text" };
      }
      item.config.fields_out = [...fields];
      item.config.field_meta = fieldMeta;
    }
    if (mode === "judge" || mode === "both") {
      const scenes = [...(item.config.scenes || [])];
      const keys = new Set(scenes.map((scene) => scene.key));
      for (const [key, value] of Object.entries(vision.scenes || {})) {
        if (!keys.has(key) && /^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$/.test(key) && scenes.length < 16) {
          scenes.push({ key, label: SCENE_KEY_LABELS[key] || "", prompt: value?.prompt || `判断画面中是否出现「${key}」相关情况。` });
          keys.add(key);
        }
      }
      item.config.scenes = scenes;
    }
    updateNodeText(nodeCardFor(item.id), item);
    state.selected = item.id;
    selectFlowNode(item.id);
    renderInspector();
  }

  function nodeCardFor(id) {
    if (state.chainMode) {
      return $("#workflowChainTrack")?.querySelector(`[data-node-id="${CSS.escape(id)}"]`) || null;
    }
    const flowId = nodeIdMap.get(id);
    return flowId && canvas.querySelector(`[id="node-${flowId}"] .workflow-node-card`);
  }

  function setPaletteHidden(hidden, refit = true) {
    const shell = $(".workflow-editor-shell");
    shell.classList.toggle("is-palette-hidden", hidden);
    $("#togglePalette").textContent = hidden ? "＋ 添加节点" : "← 收起节点";
    $("#togglePalette").setAttribute("aria-expanded", String(!hidden));
    try { localStorage.setItem("chaoxi.workflow.paletteHidden.v3", hidden ? "1" : "0"); } catch (_) {}
    if (refit) requestAnimationFrame(() => fitCanvas());
  }

  function restorePalettePreference() {
    let hidden = true;
    try {
      const stored = localStorage.getItem("chaoxi.workflow.paletteHidden.v3");
      if (stored !== null) hidden = stored === "1";
    } catch (_) {}
    setPaletteHidden(hidden, false);
  }

  function togglePalette() {
    setPaletteHidden(!$(".workflow-editor-shell").classList.contains("is-palette-hidden"));
  }

  function toggleFocus() {
    const shell = $(".workflow-editor-shell");
    const active = shell.classList.toggle("is-focus");
    document.documentElement.classList.toggle("workflow-focus-active", active);
    $("#focusCanvas").textContent = active ? "退出专注" : "专注";
    $("#focusCanvas").setAttribute("aria-pressed", String(active));
    requestAnimationFrame(() => fitCanvas());
  }

  function createControl(key, spec, value, resources, nodeType, config) {
    let control;
    const resourceKind = { model: "model", vlm: "vlm", connector: "connector", dataset: "dataset" }[spec.kind];
    if (key === "labels" && (nodeType === "detect" || nodeType === "detect_async")) {
      control = createYoloLabelsControl(value, resources, config.model);
    } else if (spec.kind === "select") {
      control = document.createElement("select");
      for (const [optionValue, label] of Object.entries(spec.choices || {})) option(control, optionValue, label);
      control.value = value ?? spec.default ?? "";
    } else if (resourceKind) {
      control = document.createElement("select");
      option(control, "", "选择资源");
      for (const item of resources[resourceKind] || []) option(control, item.id, item.name);
      control.value = value ?? "";
    } else if (spec.kind === "bool") {
      control = document.createElement("input");
      control.type = "checkbox";
      control.checked = value === true;
    } else if (spec.kind === "tags") {
      control = document.createElement("input");
      control.type = "text";
      control.value = Array.isArray(value) ? value.join(", ") : "";
      control.placeholder = "以逗号分隔";
    } else if (spec.kind === "scenes") {
      control = document.createElement("textarea");
      control.rows = Math.max(4, Math.min(9, (value || []).length * 2 + 2));
      control.value = JSON.stringify(value || [], null, 2);
      control.spellcheck = false;
      control.placeholder = '[{"key":"smoking","prompt":"画面中是否存在明确的吸烟动作？"}]';
    } else if (spec.kind === "value") {
      control = document.createElement("input");
      control.type = "text";
      control.value = value == null ? "null" : typeof value === "string" ? JSON.stringify(value) : String(value);
    } else if (spec.kind === "textarea" || spec.kind === "text" && String(value || "").length > 120) {
      control = document.createElement("textarea");
      control.rows = spec.kind === "textarea" ? 4 : 2;
      control.value = value ?? "";
    } else if (spec.kind === "number" || spec.kind === "int") {
      control = document.createElement("input");
      control.type = "number";
      control.min = spec.min ?? "";
      control.max = spec.max ?? "";
      control.step = spec.kind === "int" ? "1" : "any";
      control.value = value ?? spec.default ?? "";
    } else {
      control = document.createElement("input");
      control.type = "text";
      control.maxLength = spec.kind === "path" ? 160 : spec.kind === "key" || spec.kind === "ref" ? 100 : 300;
      control.placeholder = spec.placeholder || "";
      control.value = value ?? "";
    }
    control.dataset.field = key;
    return control;
  }

  function modelLabels(resources, modelId) {
    const model = (resources.model || []).find((item) => String(item.id) === String(modelId));
    if (!model) return [];
    let labels = model.labels;
    if (typeof labels === "string") {
      try { labels = JSON.parse(labels); } catch { return []; }
    }
    return Array.isArray(labels) ? [...new Set(labels.filter((item) => typeof item === "string" && item.trim())
      .map((item) => item.trim()))] : [];
  }

  function createYoloLabelsControl(value, resources, modelId) {
    const control = document.createElement("div");
    control.className = "workflow-label-picker";
    control.dataset.controlKind = "yolo-labels";
    const selected = Array.isArray(value) ? [...new Set(value)] : [];
    control.dataset.value = JSON.stringify(selected);
    if (!modelId) {
      const hint = document.createElement("p");
      hint.className = "workflow-label-hint";
      hint.textContent = "请先选择检测模型。";
      control.append(hint);
      return control;
    }

    const labels = modelLabels(resources, modelId);
    const all = document.createElement("button");
    all.type = "button";
    all.className = "workflow-label-all";
    const allText = document.createElement("span");
    const allSelected = (current) => labels.length > 0 && labels.every((name) => current.includes(name));
    allText.textContent = allSelected(selected) ? `✓ 已选择全部 ${labels.length} 类` : `选择全部 ${labels.length} 类`;
    all.disabled = allSelected(selected);
    all.append(allText);
    control.append(all);
    all.addEventListener("click", () => {
      control.dataset.value = JSON.stringify(labels);
      control.dispatchEvent(new Event("labelschange", { bubbles: true }));
      renderInspector();
    });

    const unavailable = selected.filter((item) => !labels.includes(item));
    if (unavailable.length) {
      const warning = document.createElement("p");
      warning.className = "workflow-label-warning";
      warning.textContent = `以下已选类别不属于当前模型，切换模型后仍保留：${unavailable.join("、")}`;
      control.append(warning);
    }

    if (!labels.length) {
      const hint = document.createElement("p");
      hint.className = "workflow-label-hint";
      hint.textContent = selected.length ? "模型未提供类别清单，现有目标过滤仍然生效；可点击上方按钮改为检测全部目标。" :
        "此模型没有可选类别定义，将检测模型返回的全部目标。";
      control.append(hint);
      return control;
    }

    const search = document.createElement("input");
    search.type = "search";
    search.className = "workflow-label-search";
    search.placeholder = "搜索类别";
    search.setAttribute("aria-label", "搜索 YOLO 检测类别");
    search.addEventListener("input", () => renderOptions());
    const list = document.createElement("div");
    list.className = "workflow-label-options";
    control.append(search, list);

    const updateValue = (next) => {
      control.dataset.value = JSON.stringify(next);
      control.dispatchEvent(new Event("labelschange", { bubbles: true }));
    };
    const renderOptions = () => {
      const current = JSON.parse(control.dataset.value || "[]");
      const options = [...labels.map((name) => ({ name, unavailable: false })),
        ...current.filter((name) => !labels.includes(name)).map((name) => ({ name, unavailable: true }))];
      const query = search.value.trim().toLocaleLowerCase();
      list.replaceChildren();
      for (const item of options.filter((optionItem) => optionItem.name.toLocaleLowerCase().includes(query))) {
        const row = document.createElement("label");
        row.className = item.unavailable ? "workflow-label-option is-unavailable" : "workflow-label-option";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = current.includes(item.name);
        input.addEventListener("change", () => {
          const next = input.checked ? [...current, item.name] : current.filter((name) => name !== item.name);
          if (!next.length) {
            input.checked = true;
            toast("至少保留一个检测类别；需要全部类别时请使用「选择全部」。", true);
            return;
          }
          updateValue(next);
          renderOptions();
        });
        const text = document.createElement("span");
        text.textContent = item.unavailable ? `${item.name}（不属于当前模型）` : item.name;
        row.append(input, text);
        list.append(row);
      }
      if (!list.childElementCount) {
        const empty = document.createElement("p");
        empty.className = "workflow-label-hint";
        empty.textContent = "没有匹配的类别。";
        list.append(empty);
      }
    };
    renderOptions();
    return control;
  }

  function fieldControl(labelText, kind, value, options, editable) {
    const wrapper = document.createElement("div");
    wrapper.className = "workflow-field";
    const label = document.createElement("label");
    label.textContent = labelText;
    const input = document.createElement("input");
    input.type = kind;
    input.value = value ?? "";
    input.disabled = !editable;
    wrapper.append(label, input);
    return { wrapper, input };
  }

  function parseControl(control, kind) {
    if (kind === "bool") return control.checked;
    if (control.dataset.controlKind === "yolo-labels") return JSON.parse(control.dataset.value || "[]");
    if (kind === "int" || kind === "number") return control.value === "" ? null : Number(control.value);
    if (["model", "vlm", "connector", "dataset"].includes(kind)) return control.value === "" ? null : Number(control.value);
    if (kind === "tags") return control.value.split(",").map((item) => item.trim()).filter(Boolean);
    if (kind === "clock") {
      const times = [...new Set(control.value.split(",").map((item) => item.trim()).filter(Boolean))];
      if (!times.length) throw new Error("请填写至少一个时刻，例如 08:00");
      if (times.length > 24) throw new Error("最多填写 24 个时刻");
      const minutes = times.map((item) => {
        const match = /^(\d{1,2}):(\d{2})$/.exec(item);
        if (!match || Number(match[1]) > 23 || Number(match[2]) > 59) {
          throw new Error(`时刻 ${item} 不合法，应为 HH:MM（24 小时制）`);
        }
        return Number(match[1]) * 60 + Number(match[2]);
      });
      return [...new Set(minutes)].sort((left, right) => left - right)
        .map((item) => `${String(Math.floor(item / 60)).padStart(2, "0")}:${String(item % 60).padStart(2, "0")}`)
        .join(",");
    }
    if (kind === "scenes" || kind === "value") {
      let value;
      try { value = JSON.parse(control.value); } catch { throw new Error("请输入合法 JSON"); }
      if (kind === "scenes" && !Array.isArray(value)) throw new Error("场景定义必须是 JSON 列表");
      return value;
    }
    return control.value;
  }

  async function deleteSelected() {
    if (!canEdit) return;
    if (!state.edgeSelected && !state.selected) return;
    const label = state.edgeSelected ? "连线" : "节点";
    const item = state.selected ? state.graph.nodes.find((value) => value.id === state.selected) : null;
    const name = state.edgeSelected ? ""
      : `「${chainDisplay(item).title || state.bootstrap.nodes[item?.type]?.label || state.selected}」`;
    if (state.chainMode && item?.type === "frame") {
      return toast("视频帧是固定入口，请在高级模式编辑", true);
    }
    if (!state.edgeSelected && !(await askConfirm(
      `确定删除节点${name}？\n\n删除后可以用 Ctrl/Cmd+Z 撤销。`))) return;
    pushUndo();
    const info = chainSequenceInfo();
    const position = item ? info.sequence.findIndex((value) => value.id === item.id) : -1;
    const previous = position > 0 ? info.sequence[position - 1] : info.entry;
    const next = position >= 0 ? info.sequence[position + 1] : null;
    if (state.edgeSelected) {
      state.graph.edges = state.graph.edges.filter((item) => item !== state.edgeSelected);
      state.edgeSelected = null;
    } else if (state.selected) {
      const removed = state.selected;
      state.graph.nodes = state.graph.nodes.filter((item) => item.id !== removed);
      state.graph.edges = state.graph.edges.filter((edge) => edge.source !== removed && edge.target !== removed);
      state.selected = null;
      if (state.chainMode && info.linear && previous && next && previous.id !== removed && next.id !== removed) {
        addChainEdge(previous, next);
      }
    }
    state.inspectorError = null;
    renderEditor();
    toast(`已删除${label}${name}，可撤销`, false, { label: "撤销", onClick: undoDeletion });
  }

  function undoDeletion() {
    const snapshot = state.undoStack.pop();
    if (!snapshot && !state.lastDeletion) return toast("没有可撤销的操作", true);
    if (snapshot) {
      state.graph = snapshot.graph;
      state.selected = snapshot.selected;
      state.edgeSelected = snapshot.edgeSelected;
    } else {
      state.graph = state.lastDeletion.graph;
      state.selected = null;
      state.edgeSelected = null;
    }
    state.lastDeletion = null;
    state.inspectorError = null;
    renderEditor();
    toast("已撤销上一步操作");
  }

  function validateNodeFields() {
    const invalid = $("#nodeInspector").querySelector(":invalid");
    if (!invalid) return;
    const advanced = invalid.closest("details");
    if (advanced) advanced.open = true;
    invalid.reportValidity();
    throw new Error(`${invalid.labels[0]?.textContent || "节点参数"}：${invalid.validationMessage}`);
  }

  async function saveDraft() {
    if (!canEdit) return toast("需要管理员权限才能编辑", true);
    validateNodeFields();
    const draft = cloneGraph(state.graph);
    const payload = { action: "save", id: state.current, revision: Number($("#workflowSelect").dataset.revision || 0),
      name: $("#workflowName").value.trim(), description: "", graph: draft };
    const saved = await request("", {}, payload);
    state.current = saved.id;
    $("#workflowSelect").dataset.revision = String(saved.revision);
    let workflow = state.bootstrap.workflows.find((item) => item.id === saved.id);
    if (!workflow) state.bootstrap.workflows.push(workflow = { versions: [], active_version: null });
    Object.assign(workflow, { id: saved.id, name: saved.name, revision: saved.revision, draft,
      draft_changed: Boolean(saved.draft_changed) });
    populateWorkflows();
    $("#workflowSelect").value = String(saved.id);
    populateVersions(workflow);
    const savedWorkflow = state.bootstrap.workflows.find((item) => item.id === saved.id);
    const publishedNumber = saved.version_number || savedWorkflow?.versions?.[0]?.number;
    setMessage(publishedNumber
      ? (saved.draft_changed
        ? `草稿 r${saved.revision} 已保存 · v${publishedNumber} 仍在线，需重新发布`
        : `草稿 r${saved.revision} 已保存 · 与线上 v${publishedNumber} 一致`)
      : `草稿 r${saved.revision} 已保存 · 尚未发布`);
    toast("草稿已保存");
    updateGuide();
    markSaved();
    return saved;
  }

  function openSaveAsDialog() {
    if (!canEdit) return toast("需要管理员权限才能编辑", true);
    const dialog = $("#chainSaveAsDialog");
    dialog.hidden = false;
    const input = $("#chainSaveAsName");
    input.value = `${$("#workflowName").value.trim() || "新流程"} 副本`;
    input.focus({ preventScroll: true });
    input.select();
  }

  function closeSaveAsDialog() {
    $("#chainSaveAsDialog").hidden = true;
  }

  async function saveAsDraft() {
    if (!canEdit) return toast("需要管理员权限才能编辑", true);
    validateNodeFields();
    const name = $("#chainSaveAsName").value.trim();
    if (!name) throw new Error("请填写新任务名称");
    const saved = await request("", {}, {
      action: "save",
      id: null,
      revision: 0,
      name,
      description: "",
      graph: cloneGraph(state.graph),
    });
    closeSaveAsDialog();
    await refreshBootstrap();
    const fresh = state.bootstrap.workflows.find((item) => item.id === saved.id);
    if (!fresh) throw new Error("副本已保存，但列表刷新失败，请刷新页面");
    loadWorkflow(fresh);
    toast(`已另存为「${fresh.name}」`);
  }

  function exportWorkflowJson() {
    const name = ($("#workflowName").value.trim() || "workflow").replace(/[\\/:*?"<>|]+/g, "-");
    const documentData = {
      name: $("#workflowName").value.trim(),
      exported_at: new Date().toISOString(),
      graph: cloneGraph(state.graph),
    };
    const blob = new Blob([JSON.stringify(documentData, null, 2)], { type: "application/json" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `${name}.workflow.json`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    toast("已导出流程 JSON");
  }

  function focusValidationError(error) {
    if (!error?.node) return;
    const item = state.graph.nodes.find((node) => node.id === error.node);
    if (!item) return;
    state.selected = item.id;
    state.edgeSelected = null;
    state.inspectorError = { node: item.id, message: error.message || "节点校验失败" };
    renderEditor();
    selectFlowNode(item.id);
    renderInspector();
    if (state.chainMode) requestAnimationFrame(() => scrollChainNode(item.id));
    else requestAnimationFrame(() => revealNode(item));
  }

  async function validateWorkflow() {
    validateNodeFields();
    setMessage("正在校验…");
    const response = await fetch("/workflow/api", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify({ action: "validate_graph", graph: state.graph }),
    });
    const payload = await response.json().catch(() => ({ ok: false, error: `HTTP ${response.status}` }));
    const errors = payload.errors || payload.data?.errors || [];
    const warnings = payload.warnings || payload.data?.warnings || [];
    state.validation = { errors, warnings };
    if (errors.length) {
      const first = errors[0];
      focusValidationError(first);
      setMessage("校验未通过");
      toast(first.message || "流程校验未通过", true);
      return { ok: false, errors, warnings };
    }
    state.inspectorError = null;
    renderEditor();
    setMessage("校验通过 · 尚未保存");
    toast(warnings.length ? `校验通过，有 ${warnings.length} 条提示` : "校验通过，可以保存或发布");
    return { ok: true, errors: [], warnings };
  }

  async function publishWorkflow() {
    validateNodeFields();
    const current = state.bootstrap.workflows.find((item) => item.id === state.current);
    if (!current || current.name !== $("#workflowName").value.trim() ||
        JSON.stringify(current.draft) !== JSON.stringify(state.graph)) {
      await saveDraft();
    }
    const saved = await request("", {}, { action: "publish", id: state.current,
      revision: Number($("#workflowSelect").dataset.revision) });
    state.releaseDismissed = 0;
    await refreshBootstrap();
    loadWorkflow(state.bootstrap.workflows.find((item) => item.id === state.current));
    updateGuide();
    const stats = releaseStats(state.bootstrap.workflows.find((item) => item.id === state.current));
    if (saved.created === false) {
      toast(`内容没有变化，继续使用 v${saved.number}（未生成新版本）`);
    } else if (stats.stale) {
      toast(`已发布 v${saved.number}；${stats.stale} 条布控仍在旧版本，可点顶部横幅一键部署`);
    } else {
      toast(`已发布 v${saved.number}，下一步：去「AI 布控」创建布控`);
    }
  }

  async function deployLatestVersion() {
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    const latest = latestVersion(workflow);
    if (!workflow || !latest) throw new Error("没有可部署的版本");
    const result = await request("", {}, { action: "rollout", workflow: workflow.id, version: latest.id });
    await refreshBootstrap();
    const fresh = state.bootstrap.workflows.find((item) => item.id === workflow.id);
    state.releaseDismissed = latest.number;
    renderVersionSummary(fresh);
    populateBindingVersions(fresh);
    renderReleaseBanner(fresh);
    toast(result.bindings
      ? `已把 v${latest.number} 部署到 ${result.bindings} 条布控，已提交 ${result.reload_requested}/${result.streams} 路摄像头热更新`
      : `v${latest.number} 还没有任何布控需要部署`);
  }

  async function refreshBootstrap() {
    state.bootstrap = await request("bootstrap");
    state.bootstrap.can_edit = canEdit;
    state.bootstrap.workflows ||= [];
    populateWorkflows();
    populateBindingWorkflows();
    renderPalette();
    renderTemplates();
    populateResources();
  }

  function populateResources() {
    const cameras = state.bootstrap.resources.cameras || [];
    for (const id of ["bindingStream", "eventStream", "agentStream", "reportStream"]) {
      setOptions($(`#${id}`), cameras, (item) => `${item.nickname || item.name || `#${item.id}`}${item.analysis_enabled ? " · 分析中" : ""}`, "id",
        id === "eventStream" || id === "agentStream" || id === "reportStream" ? "全部摄像头" : "选择摄像头");
    }
    const cameraLabel = (item) => `${item.nickname || item.name || `#${item.id}`}${item.name && item.nickname && item.nickname !== item.name ? ` · ${item.name}` : ""}`;
    setOptions($("#bindingFilterStream"), cameras, cameraLabel, "id", "全部摄像头");
    setOptions($("#bindingCamera"), cameras, cameraLabel, "id", "选择摄像头");
    const models = state.bootstrap.resources.vlm || [];
    setOptions($("#reportModel"), models, (item) => item.name, "id", "不生成 AI 摘要");
    const hours = $("#reportHour");
    hours.replaceChildren();
    for (let hour = 0; hour < 24; hour += 1) option(hours, hour, `${String(hour).padStart(2, "0")}:00`);
    const datasets = state.bootstrap.resources.dataset || [];
    setOptions($("#sampleDataset"), datasets, (item) => item.name, "id", "全部数据集");
    renderDatasetList(datasets);
    populateBindingVersions();
    populateBindMany();
  }

  function renderDatasetList(datasets) {
    const root = $("#datasetList");
    if (!root) return;
    root.replaceChildren();
    if (!datasets.length) {
      root.append(make("p", "wf-muted-text", "还没有数据集。"));
      return;
    }
    for (const dataset of datasets) {
      const row = make("div", "wf-dataset-row");
      const copy = make("div");
      const labels = (dataset.labels || []).join("、") || "等待识别结果自动生成类别";
      copy.append(make("strong", "", dataset.name),
        make("span", "", `${labels} · ${dataset.samples || 0} 张样本`));
      const remove = make("button", "wf-text-btn", "删除");
      remove.type = "button";
      const blocked = Number(dataset.samples || 0) > 0 || Number(dataset.releases || 0) > 0;
      remove.disabled = blocked;
      remove.title = blocked ? "数据集里已经有样本或训练集版本，不能删除" : `删除数据集「${dataset.name}」`;
      remove.addEventListener("click", async () => {
        if (!(await askConfirm(`删除数据集「${dataset.name}」？删掉后需要重新创建。`))) return;
        try {
          await request("", {}, { action: "delete_dataset", id: dataset.id });
          toast(`数据集“${dataset.name}”已删除`);
          await refreshBootstrap();
          if ($("#sampleDataset").value === String(dataset.id)) $("#sampleDataset").value = "";
          await loadSamples(1);
        } catch (error) { toast(error.message, true); }
      });
      row.append(copy, remove);
      root.append(row);
    }
  }

  function populateBindingVersions(workflow = state.bootstrap.workflows.find((item) => item.id === state.current)) {
    setOptions($("#bindingVersion"), workflow?.versions || [], (item) => `v${item.number}`, "id", "选择版本");
    const active = (workflow?.versions || []).find((item) => item.id === workflow?.active_version);
    if (active && !active.problems?.length) $("#bindingVersion").value = String(active.id);
    state.bindingGraph = null;
    state.bindingGraphVersion = null;
    state.bindingSlots = new Map();
    renderBindingSlots();
    updateBindingVersionHint();
  }

  function updateBindingVersionHint() {
    const hint = $("#bindingVersionHint");
    if (!hint) return;
    const workflow = state.bootstrap?.workflows.find((item) => item.id === state.current);
    const chosen = Number($("#bindingVersion")?.value || 0);
    const chosenRow = (workflow?.versions || []).find((item) => item.id === chosen);
    if (!chosenRow) {
      hint.textContent = "选择这条布控要固定使用的版本。";
      return;
    }
    if (chosenRow.problems?.length) {
      hint.textContent = `v${chosenRow.number} 不可运行：${chosenRow.problems[0]}。请改选其他版本。`;
      return;
    }
    const current = state.bindings.find((item) => item.id === state.binding);
    const currentVersion = current ? (current.version_id ?? current.version) : null;
    if (current && currentVersion !== chosenRow.id) {
      hint.textContent = `保存后这条布控会从 v${current.version_number || "?"} 升级到 v${chosenRow.number}，并触发摄像头热更新。`;
    } else if (current) {
      hint.textContent = `这条布控固定运行 v${chosenRow.number}；之后发布新版本不会自动改变它。`;
    } else {
      hint.textContent = `新建布控将固定使用 v${chosenRow.number}；之后发布新版本不会自动影响它。`;
    }
  }

  async function selectView(name) {
    $$(".workflow-tabs [data-view]").forEach((button) => button.classList.toggle("is-active", button.dataset.view === name));
    $$(".workflow-view").forEach((panel) => panel.classList.toggle("is-active", panel.dataset.panel === name));
    if (name === "bindings") { updateBindingNotice(); await loadBindings(); }
    if (name === "editor") requestAnimationFrame(() => { if (flow) flow.zoom_refresh(); });
    if (name === "events") await loadEvents(1);
    if (name === "reports") await loadReports();
    if (name === "samples") await loadSamples(1);
    if (name === "integrations") await loadIntegrations();
  }

  async function loadCameraOverviewLegacy() {
    const root = $("#cameraOverview");
    if (!root) return;
    let cameras = [];
    let total = 0;
    try {
      const data = await request("overview");
      cameras = data.cameras || [];
      total = Number(data.camera_total || 0);
    } catch (error) {
      root.replaceChildren(errorState("摄像头概览加载失败", error.message, () => loadCameraOverview()));
      return;
    }
    renderCameraOverview(cameras, total);
  }

  function cameraRowsLegacy() {
    const bound = new Map((state.cameraOverview || []).map((row) => [Number(row.stream_id), row]));
    const rows = (state.bootstrap.resources.cameras || []).map((camera) => ({
      stream_id: Number(camera.id),
      stream_name: camera.nickname || camera.name || `#${camera.id}`,
      code: camera.name || "",
      analysis: Boolean(camera.analysis_enabled),
      bindings: 0, enabled: 0, missing: 0, broken: 0, workflows: [], last_event: null,
      ...(bound.get(Number(camera.id)) || {}),
    }));
    for (const row of bound.values()) {
      if (!rows.some((camera) => camera.stream_id === Number(row.stream_id))) {
        rows.push({ analysis: true, ...row });
      }
    }
    return rows;
  }

  function cameraMatchesLegacy(camera) {
    if (state.cameraFilter === "bound" && !camera.bindings) return false;
    if (state.cameraFilter === "unbound" && camera.bindings) return false;
    if (state.cameraFilter === "issue" &&
        !(camera.broken || camera.missing || camera.unobserved || (camera.bindings && !camera.enabled))) return false;
    const search = (state.cameraSearch || "").trim().toLowerCase();
    return !search || `${camera.stream_name} ${camera.code} ${camera.stream_id}`.toLowerCase().includes(search);
  }

  function healthLabel(health) {
    return ({
      ok: "正常观测", connecting: "正在连接", reconnecting: "正在重连",
      disconnected: "摄像头断连", stalled: "画面停滞", stopped: "分析未启动",
    })[health] || "未观测";
  }

  async function selectCameraLegacy(streamId) {
    if (bindingDirty() && !(await askConfirm("当前布控表单有未保存修改，切换摄像头会丢失这些修改。确定继续？"))) {
      return false;
    }
    clearBindingState();
    $("#bindingStream").value = String(streamId);
    await loadBindings().catch((error) => toast(error.message, true));
    state.bindingStreamValue = $("#bindingStream").value;
    state.bindingVersionValue = $("#bindingVersion").value;
    markBindingSaved();
    return true;
  }

  function renderCameraOverviewLegacy(cameras, total = 0) {
    const root = $("#cameraOverview");
    if (!root) return;
    state.cameraOverview = cameras;
    state.cameraTotal = Number(total || 0);
    syncCameraOptionLabels(cameras);
    const rows = cameraRows();
    const visible = rows.filter(cameraMatches);
    const counter = $("#cameraFilterCount");
    if (counter) counter.textContent = rows.length ? `${visible.length}/${rows.length} 路` : "";
    root.replaceChildren();
    if (!visible.length) {
      root.append(emptyState("没有匹配的摄像头", rows.length
        ? "换个筛选条件或清空搜索词。"
        : "先到「视频管理」添加摄像头，再回来布控。", "◎"));
      renderCameraDetail();
      return;
    }
    const selectedId = Number($("#bindingStream")?.value || 0);
    for (const camera of visible) {
      const tile = make("button", `wf-camera-row${camera.bindings ? "" : " is-unbound"}`);
      tile.type = "button";
      tile.dataset.stream = String(camera.stream_id);
      tile.classList.toggle("is-active", camera.stream_id === selectedId);
      const issue = Boolean(camera.broken || camera.missing || camera.unobserved);
      const dot = make("span", `wf-camera-row-dot${camera.bindings ? (camera.enabled ? " is-live" : " is-off") : ""}${issue ? " is-issue" : ""}`);
      dot.setAttribute("aria-hidden", "true");
      const main = make("span", "wf-camera-row-main");
      main.append(make("strong", "", camera.stream_name || `#${camera.stream_id}`));
      const meta = [];
      if (camera.code) meta.push(camera.code);
      if (!camera.bindings) meta.push(camera.analysis ? "分析已开启" : "未布控");
      else {
        meta.push(`${camera.enabled}/${camera.bindings} 条启用`);
        if (camera.missing) meta.push(`缺 ${camera.missing} 个区域`);
        else if (camera.broken) meta.push(`${camera.broken} 条版本异常`);
        else if (camera.unobserved) meta.push("未观测");
        else meta.push("配置完整");
      }
      main.append(make("small", "", meta.join(" · ")));
      tile.append(dot, main);
      if (camera.bindings) {
        tile.append(make("span", `wf-camera-row-badge${issue ? " is-issue" : ""}`, `${camera.enabled}/${camera.bindings}`));
      } else {
        tile.append(make("span", "wf-camera-row-badge is-unbound", "＋"));
      }
      tile.title = (camera.workflows || []).join("、") || camera.code || "";
      tile.addEventListener("click", async () => {
        if (!(await selectCamera(camera.stream_id))) return;
        document.querySelector(".wf-camera-detail")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
      root.append(tile);
    }
    renderCameraDetail();
  }

  function renderCameraDetailLegacy() {
    const rows = cameraRows();
    const selectedId = Number($("#bindingStream")?.value || 0);
    const camera = rows.find((item) => item.stream_id === selectedId) || null;
    const name = $("#cameraDetailName");
    const meta = $("#cameraDetailMeta");
    const dot = $("#cameraDetailDot");
    const create = $("#cameraNewBinding");
    if (name) name.textContent = camera ? (camera.stream_name || `#${camera.stream_id}`) : "选择一路摄像头";
    if (dot) {
      dot.className = "wf-camera-dot"
        + (camera?.bindings ? (camera.enabled ? " is-live" : " is-off") : "")
        + (camera?.broken || camera?.missing ? " is-issue" : "");
    }
    if (meta) {
      if (!camera) meta.textContent = "从左侧选择摄像头，查看已绑定流程和运行状态。";
      else {
        const parts = [];
        if (camera.code) parts.push(`设备 ${camera.code}`);
        if (!camera.bindings) parts.push("尚未布控");
        else {
          parts.push(`${camera.bindings} 条布控 · ${camera.enabled} 条启用`);
          if (camera.last_event) parts.push(`最近事件 ${shortTime(camera.last_event)}`);
        }
        const issues = [];
        if (camera.broken) issues.push(`${camera.broken} 条版本异常`);
        if (camera.missing) issues.push(`${camera.missing} 条缺区域`);
        if (camera.unobserved && camera.health && camera.health !== "ok") issues.push(healthLabel(camera.health));
        if (issues.length) parts.push(issues.join(" · "));
        meta.textContent = parts.join(" · ");
      }
    }
    if (create) create.disabled = !camera || !canEdit;
  }

  function syncCameraOptionLabelsLegacy(cameras) {
    const byId = new Map((cameras || []).map((row) => [Number(row.stream_id), row]));
    for (const id of ["bindingStream", "eventStream", "agentStream", "reportStream"]) {
      const select = $(`#${id}`);
      if (!select) continue;
      for (const opt of select.options) {
        if (!opt.value) continue;
        const row = byId.get(Number(opt.value));
        if (!row) continue;
        const base = opt.textContent.split(" · ")[0];
        let suffix = "";
        if (row.enabled && row.unobserved) {
          suffix = ` · ${row.health && row.health !== "ok" ? healthLabel(row.health) : "未观测"}`;
        } else if (row.enabled) suffix = " · 分析中";
        else if (row.bindings) suffix = " · 已停用";
        opt.textContent = base + suffix;
      }
    }
  }

  async function loadBindingsLegacy() {
    const select = $("#bindingStream");
    if (!select.value && select.options.length > 1) select.value = select.options[1].value;
    const stream = select.value;
    if (!stream) {
      $("#bindingRuntime").textContent = "请选择摄像头查看运行状态。";
      $("#bindingRuntime").classList.remove("is-running");
      if ($("#bindingCount")) $("#bindingCount").textContent = "当前摄像头暂无布控。";
      $("#bindingList").replaceChildren(emptyState("请选择摄像头", "选择一路摄像头后，这里会列出已绑定流程和运行状态。", "◎"));
      renderCameraDetail();
      return;
    }
    const token = (state.bindingRequest = (state.bindingRequest || 0) + 1);
    $("#bindingRuntime").textContent = "正在读取布控与运行状态…";
    $("#bindingRuntime").classList.remove("is-warning");
    let bindings, runtime;
    try {
      [bindings, runtime] = await Promise.all([
        request("binding", { stream }), request("status", { stream }),
      ]);
    } catch (error) {
      if (token !== state.bindingRequest || select.value !== stream) return;
      $("#bindingRuntime").textContent = `读取布控失败：${error.message}`;
      $("#bindingRuntime").classList.remove("is-running");
      $("#bindingList").replaceChildren(errorState("布控加载失败", error.message, () => loadBindings()));
      return;
    }
    if (token !== state.bindingRequest || select.value !== stream) return;
    state.bindings = bindings;
    state.bindingRuntime = runtime.streams?.[0] || null;
    state.deadLetterCount = Number(runtime.dead_letter || 0);
    state.deadLetters = Array.isArray(runtime.dead_letters) ? runtime.dead_letters : [];
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    if (workflow) workflow.binding_count = bindings.filter((item) => item.workflow === workflow.id).length;
    renderBindings();
    renderCameraDetail();
    try { await ensureBindingSlots(); }
    catch (error) { toast(`区域槽位读取失败：${error.message}`, true); }
    updateGuide();
    loadCameraOverview().catch(() => {});
    if (!state.bindingSaved) {
      state.bindingStreamValue = select.value;
      state.bindingWorkflowValue = $("#bindingWorkflow").value;
      state.bindingVersionValue = $("#bindingVersion").value;
      markBindingSaved();
    }
  }

  function formatAge(seconds) {
    const value = Math.max(0, Number(seconds || 0));
    if (!value) return "—";
    if (value < 60) return `${value} 秒`;
    if (value < 3600) return `${Math.floor(value / 60)} 分钟`;
    if (value < 86400) return `${Math.floor(value / 3600)} 小时 ${Math.floor((value % 3600) / 60)} 分`;
    return `${Math.floor(value / 86400)} 天`;
  }

  function streamHealthText(value) {
    return ({ ok: "在线", online: "在线", offline: "离线", connecting: "连接中",
      auth_failed: "认证失败", decode_failed: "解码失败", no_video: "没有画面" })[value]
      || (value ? String(value) : "状态未知");
  }

  function jobErrorText(error) {
    const text = String(error || "");
    if (text.startsWith("partial_failure:")) {
      if (/timeout/i.test(text)) return "外部调用超时，已完成节点的结果已保留";
      if (/provider|vlm|llm/i.test(text)) return "视觉大模型调用失败，已完成节点的结果已保留";
      return "部分节点失败，已完成节点的结果已保留";
    }
    if (text.includes("branch_join_timeout")) return "分支汇合等待超时";
    if (text.includes("image_decode_failed")) return "图片解码失败，视觉节点无法执行";
    if (text.includes("worker_interrupted")) return "任务被中断，等待自动重试";
    if (/timeout/i.test(text)) return "外部调用超时";
    return text.replace(/^[A-Za-z]+Error:\s*/, "").slice(0, 120) || "未知错误";
  }

  function jobOwnerText(item) {
    const workflow = item.workflow || "流程";
    const binding = item.binding || "未绑定";
    return workflow === binding ? workflow : `${workflow} · ${binding}`;
  }

  function runtimeMetric(label, value, hint, warning = false) {
    const card = make("div", `wf-runtime-metric${warning ? " is-warning" : ""}`);
    card.append(make("span", "", label), make("strong", "", value), make("small", "", hint || ""));
    return card;
  }

  function renderRuntimeStatus(status, runtime) {
    status.replaceChildren();
    status.classList.toggle("is-running", Boolean(runtime?.running));
    status.classList.remove("is-warning");
    if (!runtime?.running) {
      const head = make("div", "wf-runtime-head");
      head.append(make("strong", "", "分析未运行"));
      head.append(make("span", "", runtime?.status === "analysis_owner_unavailable"
        ? "分析进程未连接" : "等待分析进程"));
      status.append(head, make("p", "wf-runtime-note",
        "摄像头没有进入分析管线，布控不会产生事件。请检查视频流和启动配置。"));
      return;
    }
    const workflows = runtime.workflows || {};
    const bindings = Object.values(workflows.bindings || {});
    const knownIds = new Set((state.bindings || []).map((item) => item.id));
    const orphans = bindings.filter((item) => !knownIds.has(item.id));
    const brokenIds = new Set((state.bindings || [])
      .filter((item) => item.problems?.length).map((item) => item.id));
    const incompleteIds = new Set((state.bindings || [])
      .filter((item) => item.enabled && item.missing_slots?.length).map((item) => item.id));
    const ok = bindings.filter((item) => item.status === "ok" && !brokenIds.has(item.id)
      && !incompleteIds.has(item.id)).length;
    const jobs = runtime.workflow_jobs || {};
    const counts = jobs.counts || {};
    const queued = counts.queued || 0;
    const running = counts.running || 0;
    const retry = counts.retry || 0;
    const failed = counts.failed || 0;
    const waiting = Object.values(workflows.queues || {})
      .reduce((sum, item) => sum + Number(item.queued ?? item.pending ?? 0), 0);
    status.classList.toggle("is-warning",
      Boolean(failed || retry || jobs.partial || bindings.some((item) => item.status !== "ok")
        || incompleteIds.size || orphans.length));
    const head = make("div", "wf-runtime-head");
    head.append(make("span", "wf-runtime-dot"), make("strong", "", "分析运行中"),
      make("span", "", `摄像头 ${streamHealthText(runtime.stream_health)} · ${runtime.analysis_fps ?? 0} fps`));
    const metrics = make("div", "wf-runtime-metrics");
    metrics.append(
      runtimeMetric("布控", `${ok}/${bindings.length}`, bindings.length ? "正常观测" : "没有启用布控",
        bindings.length > 0 && ok < bindings.length),
      runtimeMetric("异步任务", `${queued} 排队 · ${running} 运行`, `重试 ${retry} · 失败 ${failed}`,
        Boolean(retry || failed)),
      runtimeMetric("调度队列", String(waiting), "等待落盘或执行"),
      runtimeMetric("待处理最久", formatAge(jobs.pending_age_seconds), `近 ${jobs.window_hours || 24} 小时`,
        Number(jobs.pending_age_seconds || 0) > 300),
    );
    status.append(head, metrics);
    if (orphans.length) {
      const notice = make("div", "wf-runtime-orphan");
      notice.append(make("span", "", `分析进程仍挂着 ${orphans.length} 条数据库中已不存在的布控，`
        + "可能是删除后没有热更新。它们会继续占用算力并产生事件。"));
      const button = make("button", "wf-ghost", "重载分析");
      button.disabled = !canEdit;
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await request("", {}, { action: "reload_stream", stream: Number($("#bindingStream").value) });
          toast("已请求重载分析进程");
          await loadBindings();
        } catch (error) {
          button.disabled = false;
          toast(error.message, true);
        }
      });
      notice.append(button);
      status.append(notice);
    }
    if (bindings.length) {
      const list = make("div", "wf-runtime-bindings");
      for (const item of bindings) {
        const orphan = !knownIds.has(item.id);
        const broken = Boolean((state.bindings || []).find((value) => value.id === item.id)?.problems?.length);
        const missing = (state.bindings || []).find((value) => value.id === item.id)?.missing_slots || [];
        const row = make("div", `wf-runtime-binding${item.status === "ok" && !broken && !missing.length && !orphan ? "" : " is-warning"}`);
        row.append(make("span", "", item.name || `布控 ${item.id}`));
        row.append(make("strong", "", orphan ? "运行时残留" : broken ? "配置异常" : missing.length ? "配置不完整"
          : item.status === "ok" ? "正常观测" : "未观测"));
        if (orphan) row.append(make("small", "", "数据库中已删除，重载分析后才会真正停止"));
        if (item.error && !broken) row.append(make("small", "", item.error));
        if (broken) row.append(make("small", "", "已发布版本有节点配置错误，运行时不会产出告警"));
        if (missing.length) row.append(make("small", "", `缺少区域 ${missing.join("、")}，相关节点会被跳过`));
        list.append(row);
      }
      status.append(list);
    }
    const recent = jobs.recent || [];
    const partial = jobs.partial_jobs || [];
    if (recent.length || partial.length) {
      const details = make("details", "wf-runtime-failures");
      details.open = Boolean(recent.length);
      details.append(make("summary", "", recent.length
        ? `失败与重试任务 ${recent.length + partial.length}`
        : `部分失败任务 ${partial.length}`));
      for (const item of recent) {
        const row = make("div", "wf-runtime-failure");
        const copy = make("div", "");
        copy.append(make("strong", "", `${jobOwnerText(item)} · ${item.status === "retry" ? "等待重试" : "失败"}`));
        copy.append(make("small", "", `${jobErrorText(item.error)} · ${formatAge(item.age_seconds)}前`));
        if (item.failures?.length) {
          copy.append(make("small", "", `失败节点 ${item.failures[0].node || "?"}`));
        }
        const retryButton = make("button", "wf-ghost", "重新排队");
        retryButton.disabled = !canEdit || !item.retryable;
        retryButton.addEventListener("click", () => {
          confirmDialog(`重新排队任务 ${item.id.slice(0, 8)}？\n\n已完成节点会跳过，未完成的外部调用可能再次执行。`, async () => {
            retryButton.disabled = true;
            try {
              await request("", {}, { action: "retry_job", id: item.id });
              toast("任务已重新排队");
              await loadBindings();
            } catch (error) {
              retryButton.disabled = false;
              toast(error.message, true);
            }
          });
        });
        row.append(copy, retryButton);
        details.append(row);
      }
      for (const item of partial) {
        const row = make("div", "wf-runtime-failure is-partial");
        const copy = make("div", "");
        copy.append(make("strong", "", `${jobOwnerText(item)} · 部分失败`));
        copy.append(make("small", "", `${jobErrorText(item.error)} · ${formatAge(item.age_seconds)}前`));
        if (item.failures?.length) copy.append(make("small", "", `失败节点 ${item.failures[0].node || "?"}`));
        row.append(copy);
        details.append(row);
      }
      status.append(details);
    }
  }

  function renderBindingsLegacy() {
    const root = $("#bindingList");
    root.replaceChildren();
    updateBindingFormMode();
    const ids = new Set(state.bindings.map((item) => item.id));
    for (const id of [...state.bindingSelected]) if (!ids.has(id)) state.bindingSelected.delete(id);
    const count = $("#bindingCount");
    if (count) count.textContent = state.bindings.length ? `共 ${state.bindings.length} 条布控，其中 ${state.bindings.filter((item) => item.enabled).length} 条启用。` : "当前摄像头暂无布控。";
    const status = $("#bindingRuntime");
    const runtime = state.bindingRuntime;
    renderRuntimeStatus(status, runtime);
    if (state.deadLetterCount) {
      const first = state.deadLetters[0];
      const when = first?.created_at ? new Date(Number(first.created_at) * 1000).toLocaleString("zh-CN", { hour12: false }) : "";
      const notice = make("div", "wf-runtime-orphan");
      notice.append(make("span", "", `异步队列有 ${state.deadLetterCount} 条死信`
        + (first ? `，最近一条：${first.error || "未知原因"}${when ? ` · ${when}` : ""}` : "")));
      status.append(notice);
    }
    if (!state.bindings.length) {
      root.append(emptyState("这路摄像头还没有布控", "选择业务流程和已发布版本，绘制区域后保存。", "◎"));
    }
    renderBindingUpgradeBanner();
    for (const item of state.bindings) {
      const row = make("article", "wf-binding-card");
      row.classList.toggle("is-selected", state.bindingSelected.has(item.id));
      const head = make("div", "wf-binding-head");
      const headMain = make("div", "wf-binding-head-main");
      if (canEdit) {
        const check = make("label", "wf-binding-check");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = state.bindingSelected.has(item.id);
        input.setAttribute("aria-label", `选择布控 ${item.name}`);
        input.addEventListener("change", () => {
          if (input.checked) state.bindingSelected.add(item.id); else state.bindingSelected.delete(item.id);
          row.classList.toggle("is-selected", input.checked);
          renderBindingBulk();
        });
        check.append(input);
        headMain.append(check);
      }
      headMain.append(make("h4", "", item.name), pill(item.enabled ? "已启用" : "已停用", item.enabled ? "success" : "muted"));
      head.append(headMain);
      const workflow = state.bootstrap.workflows.find((value) => value.id === item.workflow);
      const version = item.version_number || workflow?.versions.find((value) => value.id === item.version)?.number || "?";
      const meta = make("div", "wf-binding-version");
      const flowLabel = workflow?.name && workflow.name !== item.name ? `${workflow.name} · ` : "";
      meta.append(make("span", "", `${flowLabel}${item.fps} fps`),
        pill(`v${version}`, item.behind ? "warning" : "muted"));
      if (item.behind) meta.append(make("span", "", `最新 v${item.latest_number}`));
      else if ((workflow?.versions || []).length > 1) meta.append(pill("最新", "success"));
      row.append(head, meta);
      if (item.enabled) {
        const live = runtime?.workflows?.bindings?.[item.id];
        const broken = Boolean(item.problems?.length);
        const missing = item.missing_slots || [];
        const state = broken ? "配置异常，不会产告警"
          : missing.length ? `配置不完整，缺少 ${missing.join("、")}`
          : live?.status === "ok" ? "正常观测" : live ? "未观测" : "等待分析进程";
        const detail = live?.error && !broken ? `：${live.error}` : "";
        row.append(make("p", `wf-binding-runtime${!broken && !missing.length && live?.status === "ok" ? "" : " is-warning"}`,
          `运行状态：${state}${detail}`));
      }
      if (item.problems?.length) {
        const warning = make("p", "wf-binding-blocked",
          `该已发布版本存在配置异常，运行时会拒绝相关节点：${item.problems[0]}`
          + (item.problems.length > 1 ? ` 等 ${item.problems.length} 项` : ""));
        warning.title = item.problems.join("；");
        row.append(warning);
      }
      if (item.missing_slots?.length) {
        row.append(make("p", "wf-binding-missing",
          `待补区域：${item.missing_slots.join("、")} · 未绘制的节点在这条布控里会自动跳过`));
      }
      if (!item.enabled) {
        row.append(make("p", "wf-binding-stopped", "已停用：当前不分析画面、不产生事件，历史事件保留。"));
      }
      const buttons = make("div", "wf-binding-actions");
      const edit = make("button", "wf-ghost", "编辑区域");
      edit.addEventListener("click", async () => {
        if (bindingDirty() && !(await askConfirm("当前布控表单有未保存修改，切换到这条布控会丢失这些修改。确定继续？"))) return;
        openBindingModal(item.id);
      });
      if (item.behind) {
        const latest = (workflow?.versions || []).find((value) => value.number === item.latest_number);
        const upgrade = make("button", "wf-ghost wf-upgrade", `升级到 v${item.latest_number}`);
        upgrade.disabled = !canEdit || !latest;
        upgrade.addEventListener("click", async () => {
          if (!latest) return;
          try {
            const result = await request("", {}, { action: "upgrade_binding", id: item.id, version: latest.id });
            await refreshBootstrap();
            await loadBindings();
            toast(`「${item.name}」已升级到 v${result.version_number}${result.reload_requested ? "，已提交热更新" : ""}`);
          } catch (error) { toast(error.message, true); }
        });
        buttons.append(upgrade);
      }
      const toggle = make("button", `wf-ghost${item.enabled ? " is-danger" : " is-primary-ghost"}`,
        item.enabled ? "停用" : "启用");
      toggle.disabled = !canEdit;
      toggle.addEventListener("click", () => {
        if (!item.enabled) { toggleBinding(item, toggle); return; }
        confirmDialog(`停用布控「${item.name}」？\n\n停用后这路画面不再执行该流程，也不会产生事件和告警；历史记录保留。`,
          () => toggleBinding(item, toggle));
      });
      const toggleBinding = async (target, button) => {
        button.disabled = true;
        try {
          if (target.enabled) {
            const result = await request("", {}, { action: "unbind", id: target.id });
            toast(result.reload_requested ? "已停用布控，已提交热更新；可点「启用」恢复" : "已停用布控；可点「启用」恢复");
          } else {
            await request("", {}, { action: "bind", id: target.id, workflow: target.workflow, version: target.version,
              stream: target.stream_id, name: target.name, fps: target.fps, enabled: true,
              geometry: target.geometry || {}, overrides: target.overrides || {} });
            toast("已重新启用布控");
          }
          await loadBindings();
        } catch (error) { button.disabled = false; toast(error.message, true); }
      };
      const remove = make("button", "wf-ghost is-danger", "删除");
      remove.disabled = !canEdit;
      remove.addEventListener("click", () => {
        confirmDialog(`删除布控「${item.name}」？\n\n该布控会立即停止接收视频，历史事件保留，但删除后无法恢复。`,
          () => removeBinding(item));
      });
      const removeBinding = async (target) => {
        try {
          const result = await request("", {}, { action: "delete_binding", id: target.id });
          if (state.binding === target.id) {
            state.binding = null;
            $("#bindingName").value = "";
            updateBindingVersionHint();
          }
          await refreshBootstrap();
          await loadBindings();
          toast(`已删除布控「${target.name}」${result.reload_requested ? "，已提交热更新" : ""}`);
        } catch (error) { toast(error.message, true); }
      };
      const copy = make("button", "wf-ghost", "复制区域");
      copy.disabled = !canEdit;
      copy.addEventListener("click", () => { openCopyGeometry(row, item).catch((error) => toast(error.message, true)); });
      buttons.append(edit, copy, toggle, remove);
      row.append(buttons);
      root.append(row);
    }
    renderBindingBulk();
  }

  function updateBindingFormModeLegacy() {
    const title = $("#bindingFormTitle");
    const hint = $("#bindingFormHint");
    const reset = $("#clearBinding");
    if (!title || !hint) return;
    const streamId = Number($("#bindingStream")?.value || 0);
    const camera = (state.bootstrap?.resources?.cameras || []).find((item) => Number(item.id) === streamId);
    const cameraName = camera ? (camera.nickname || camera.name || `摄像头 #${streamId}`) : "";
    const current = state.bindings.find((item) => item.id === state.binding);
    if (current) {
      title.textContent = `编辑布控：${current.name}${cameraName ? ` · ${cameraName}` : ""}`;
      hint.textContent = "保存会更新这条布控并热更新摄像头，不会新建重复布控。";
      if (reset) reset.textContent = "取消";
    } else {
      title.textContent = cameraName ? `新建布控 · ${cameraName}` : "新建布控";
      hint.textContent = cameraName
        ? "这条布控只作用于该摄像头；同一摄像头可以再绑定其他流程，区域和采样帧率各自独立。"
        : "一个摄像头可以绑定多条流程，每条布控独立设置区域和采样帧率。";
      if (reset) reset.textContent = "取消";
    }
  }

  function renderBindingBulkLegacy() {
    const bar = $("#bindingBulk");
    if (!bar) return;
    const total = state.bindings.length;
    bar.hidden = !canEdit || !state.bindingSelected.size;
    $("#bindingBulkCount").textContent = `已选 ${state.bindingSelected.size} 条`;
    $("#bindingBulkDelete").disabled = !state.bindingSelected.size;
    const all = total > 0 && state.bindingSelected.size === total;
    const checkbox = $("#bindingSelectAll");
    checkbox.checked = all;
    checkbox.indeterminate = !all && state.bindingSelected.size > 0;
  }

  async function openCopyGeometryLegacy(card, target) {
    if (card.querySelector(".wf-copy-row")) return;
    const data = await request("overview");
    const sources = (data.bindings || []).filter((row) => row.workflow_id === target.workflow && row.id !== target.id);
    if (!sources.length) return toast("这个流程还没有其他布控可以复制区域", true);
    const wrap = document.createElement("div");
    wrap.className = "wf-copy-row";
    wrap.append(make("span", "", "从其他摄像头复制区域："));
    const select = document.createElement("select");
    for (const row of sources) {
      option(select, String(row.id), `${row.stream_name || `#${row.stream_id}`} · ${row.name}`);
    }
    const confirm = make("button", "wf-ghost", "复制到这里");
    const cancel = make("button", "wf-ghost", "取消");
    cancel.addEventListener("click", () => wrap.remove());
    confirm.addEventListener("click", async () => {
      confirm.disabled = true;
      try {
        const result = await request("", {}, { action: "copy_geometry", source: Number(select.value),
          targets: [target.id] });
        wrap.remove();
        if (state.binding === target.id) {
          state.bindingGeometry = structuredClone(result.copied?.[0]?.geometry || {});
        }
        await loadBindings();
        const missing = result.copied?.[0]?.missing_slots || [];
        toast(`已复制区域${missing.length ? `，仍需补画 ${missing.join("、")}` : ""}${result.reload_requested ? "，已提交热更新" : ""}`);
      } catch (error) {
        confirm.disabled = false;
        toast(error.message, true);
      }
    });
    wrap.append(select, confirm, cancel);
    card.append(wrap);
  }

  function renderBindingUpgradeBannerLegacy() {
    const banner = $("#bindingUpgradeBanner");
    if (!banner) return;
    const stale = state.bindings.filter((item) => item.behind);
    if (!stale.length) {
      banner.hidden = true;
      banner.replaceChildren();
      return;
    }
    const text = make("span", "", `${stale.length} 条布控仍在旧版本，不会自动升级。`);
    const apply = make("button", "", "全部升级");
    apply.disabled = !canEdit;
    apply.addEventListener("click", async () => {
      try {
        const targets = new Map();
        for (const item of stale) {
          const workflow = state.bootstrap.workflows.find((value) => value.id === item.workflow);
          const latest = (workflow?.versions || []).find((value) => value.number === item.latest_number);
          if (latest) targets.set(item.workflow, latest.id);
        }
        let upgraded = 0, streams = 0, reloaded = 0;
        for (const [workflowId, versionId] of targets) {
          const result = await request("", {}, { action: "rollout", workflow: workflowId, version: versionId });
          upgraded += result.bindings;
          streams += result.streams;
          reloaded += result.reload_requested;
        }
        await refreshBootstrap();
        await loadBindings();
        toast(`已升级 ${upgraded} 条布控，已提交 ${reloaded}/${streams} 路摄像头热更新`);
      } catch (error) { toast(error.message, true); }
    });
    banner.replaceChildren(text, apply);
    banner.hidden = false;
  }

  async function saveBindingLegacy() {
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    if (!workflow) throw new Error("请先保存并发布流程版本");
    const version = Number($("#bindingVersion").value || workflow.active_version || 0);
    if (!version) throw new Error("请先发布一个流程版本");
    await ensureBindingSlots();
    const geometry = {};
    const missing = [];
    for (const [name, meta] of state.bindingSlots) {
      const points = state.bindingGeometry[name];
      if (slotGeometryValid(points, meta.shape)) geometry[name] = points;
      else if (meta.required) missing.push(name);
    }
    const enabled = $("#bindingEnabled").checked;
    if (enabled && missing.length) {
      const proceed = await askConfirm(`还有 ${missing.length} 个区域没有绘制：${missing.join("、")}。\n\n`
        + "保存后这些区域对应的节点会被跳过，这条布控不会按完整规则生效。仍要保存吗？");
      if (!proceed) return;
    }
    const existing = state.bindings.find((item) => item.id === state.binding);
    const usedNames = new Set(state.bindings.filter((item) => item.id !== state.binding).map((item) => item.name));
    let fallbackName = existing?.name || workflow.name;
    if (!existing && usedNames.has(fallbackName)) {
      let suffix = 2;
      while (usedNames.has(`${workflow.name} ${suffix}`)) suffix += 1;
      fallbackName = `${workflow.name} ${suffix}`;
    }
    const fps = readSampling("binding");
    if (fps === null) throw new Error("请填写有效的采样频率（每 X 秒 N 帧）");
    const result = await request("", {}, { action: "bind", id: state.binding, workflow: workflow.id,
      version, stream: Number($("#bindingStream").value), name: $("#bindingName").value.trim() || fallbackName,
      fps, enabled, geometry,
      overrides: state.bindingOverrides });
    state.binding = result.id;
    const skipped = result.missing_slots?.length
      ? `；但缺少区域 ${result.missing_slots.join("、")}，对应规则不会生效` : "";
    toast(`布控已保存${skipped}${result.reload_requested ? "，已提交热更新" : "，暂未热更新摄像头"}`,
      Boolean(result.missing_slots?.length));
    await loadBindings();
    updateBindingVersionHint();
    markBindingSaved();
    closeBindingModal();
    window.setTimeout(() => loadBindings().catch(() => {}), 1800);
  }

  function clearBindingStateLegacy() {
    state.binding = null;
    state.bindingGeometry = {};
    state.bindingOverrides = {};
    state.bindingGraph = null;
    state.bindingGraphVersion = null;
    $("#bindingName").value = "";
    setSampling("binding", 2);
    $("#bindingEnabled").checked = true;
    updateBindingFormMode();
    updateBindingVersionHint();
  }

  async function resetBindingForm() {
    clearBindingState();
    try { await ensureBindingSlots(); }
    catch (error) { toast(`区域槽位读取失败：${error.message}`, true); }
    state.bindingVersionValue = $("#bindingVersion").value;
    markBindingSaved();
  }

  function graphGeometrySlots(graph) {
    const slots = new Map();
    for (const node of graph?.nodes || []) {
      const definition = state.bootstrap.nodes[node.type];
      if (!definition) continue;
      for (const [key, spec] of Object.entries(definition.fields || {})) {
        if (spec.kind !== "ref" || !spec.geometry) continue;
        const name = String(node.config?.[key] || "").trim();
        if (!name) continue;
        const shape = spec.geometry === "line" ? "line" : "polygon";
        const required = spec.required === true;
        const label = definition.label || node.type;
        if (slots.has(name) && slots.get(name).shape !== shape) {
          slots.set(name, { shape: "conflict", required, nodes: [label] });
        } else if (!slots.has(name)) {
          slots.set(name, { shape, required, nodes: [label] });
        } else {
          if (required) slots.get(name).required = true;
          if (!slots.get(name).nodes.includes(label)) slots.get(name).nodes.push(label);
        }
      }
    }
    return slots;
  }

  async function ensureBindingSlots() {
    const versionId = Number($("#bindingVersion").value || 0);
    if (!versionId) {
      state.bindingGraph = null;
      state.bindingGraphVersion = null;
      state.bindingSlots = new Map();
      renderBindingSlots();
      return;
    }
    if (state.bindingGraphVersion !== versionId) {
      const data = await request("version", { id: versionId });
      state.bindingGraph = data.graph;
      state.bindingGraphVersion = Number(data.id);
      state.bindingSlots = graphGeometrySlots(data.graph);
    }
    renderBindingSlots();
  }

  function renderBindingSlots() {
    const root = $("#bindingSlots");
    root.replaceChildren();
    $("#bindingGeometry").textContent = JSON.stringify(state.bindingGeometry, null, 2);
    const slots = [...state.bindingSlots.entries()];
    const hint = $("#bindingGeometryHint");
    if (!slots.length) {
      hint.textContent = state.bindingGraphVersion ? "当前版本不需要绘制区域或方向线。" :
        "选择已发布版本后显示需要绘制的槽位。";
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = "流程节点使用“布控区域/警戒线”后，这里会列出每个摄像头需要绘制的图形。";
      root.append(empty);
      renderBindingOverrides();
      return;
    }
    const missing = slots.filter(([name, meta]) => meta.required && !slotGeometryValid(state.bindingGeometry[name], meta.shape));
    hint.textContent = missing.length
      ? `还有 ${missing.length} 个必需槽位未绘制（${missing.map(([name]) => name).join("、")}），未绘制的节点会在这条布控里自动跳过。`
      : "每个槽位都可以画多个区域/警戒线，各自独立判定；未绘制的槽位会被跳过。";
    for (const [name, meta] of slots) {
      const shape = meta.shape;
      const shapes = slotShapes(state.bindingGeometry[name]);
      const drawn = shapes.length > 0 && shapes.every((item) => geometryValid(item, shape));
      const row = document.createElement("div");
      row.className = "workflow-geometry-slot";
      const info = document.createElement("div");
      info.className = "workflow-geometry-slot-info";
      const strong = document.createElement("strong");
      strong.textContent = name;
      const type = document.createElement("span");
      const kind = shape === "line" ? "方向线 · A→B" : shape === "polygon" ? "区域多边形" : "同名槽位类型冲突";
      const owners = meta.nodes?.length ? ` · 判定节点：${meta.nodes.join("、")}` : "";
      type.textContent = `${kind}${meta.required ? " · 必需" : " · 可选"}${shapes.length > 1 ? ` · 已画 ${shapes.length} 个` : ""}${owners}`;
      info.append(strong, type);
      const badge = document.createElement("span");
      badge.className = `workflow-geometry-state${drawn ? " is-ready" : ""}`;
      badge.textContent = drawn ? (shapes.length > 1 ? `已画 ${shapes.length} 个` : "已绘制") : "未绘制";
      const actions = document.createElement("span");
      actions.className = "workflow-geometry-slot-actions";
      const draw = document.createElement("button");
      draw.type = "button";
      draw.textContent = shapes.length ? "＋ 再加一个" : "绘制";
      draw.disabled = !canEdit || shape === "conflict" || !$("#bindingStream").value || shapes.length >= MAX_SLOT_SHAPES;
      draw.addEventListener("click", () => activateSlot(name, shape, null));
      actions.append(draw);
      if (shapes.length) {
        shapes.forEach((_item, index) => {
          const edit = document.createElement("button");
          edit.type = "button";
          edit.textContent = shapes.length > 1 ? `改 ${index + 1}` : "重新绘制";
          edit.disabled = !canEdit;
          edit.addEventListener("click", () => activateSlot(name, shape, index));
          actions.append(edit);
        });
        const clear = document.createElement("button");
        clear.type = "button";
        clear.textContent = "清空";
        clear.disabled = !canEdit;
        clear.addEventListener("click", () => {
          delete state.bindingGeometry[name];
          const editor = state.geometryEditor;
          if (editor?.slot === name) {
            editor.points = [];
            editor.index = null;
            editor.rectPending = null;
            editor.finished = false;
            redrawGeometry();
          }
          renderSlotTabs();
          renderBindingSlots();
        });
        actions.append(clear);
      }
      row.append(info, badge, actions);
      root.append(row);
    }
    renderBindingOverrides();
  }

  function geometryPointValid(point) {
    return Array.isArray(point) && point.length === 2 &&
      point.every((value) => typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1);
  }

  const OVERRIDABLE_KEYS = new Set(["min_score", "seconds", "grace", "iou", "count", "tolerance",
    "displacement", "angle", "direction", "once"]);

  function bindingOverrideFields(graph) {
    const rows = [];
    for (const node of graph?.nodes || []) {
      const definition = state.bootstrap.nodes[node.type];
      if (!definition) continue;
      const fields = [];
      for (const [key, spec] of Object.entries(definition.fields || {})) {
        if (!OVERRIDABLE_KEYS.has(key)) continue;
        fields.push({ key, spec });
      }
      if (fields.length) rows.push({ nodeId: node.id, nodeLabel: definition.label, fields });
    }
    return rows;
  }

  function renderBindingOverrides() {
    const root = $("#bindingOverrides");
    if (!root) return;
    root.replaceChildren();
    const hint = $("#bindingOverrideHint");
    const groups = bindingOverrideFields(state.bindingGraph);
    if (!state.bindingGraphVersion) {
      if (hint) hint.textContent = "选择已发布版本后，这里会列出这条布控可以单独调整的参数。";
      return;
    }
    if (!groups.length) {
      if (hint) hint.textContent = "当前版本没有可以按布控覆盖的参数。";
      return;
    }
    if (hint) hint.textContent = "只影响这条布控，不会修改流程本身；留空表示沿用流程默认值。阈值、区域、帧率都按摄像头独立。";
    for (const group of groups) {
      const heading = document.createElement("div");
      heading.className = "wf-override-group-title";
      heading.textContent = group.nodeLabel;
      heading.title = `节点标识：${group.nodeId}`;
      root.append(heading);
      for (const { spec, key } of group.fields) {
        const row = document.createElement("label");
        row.className = "wf-override-row";
        const name = document.createElement("span");
        name.textContent = spec.label || key;
        name.title = spec.help ? `${key} · ${spec.help}` : key;
        row.append(name);
        let control;
        if (spec.kind === "bool") {
          control = document.createElement("select");
          option(control, "", spec.default === true ? "默认（开启）" : "默认（关闭）");
          option(control, "true", "开启");
          option(control, "false", "关闭");
        } else if (spec.kind === "select") {
          control = document.createElement("select");
          const fallback = spec.default === undefined || spec.default === null ? "默认"
            : `默认（${spec.choices?.[spec.default] || spec.default}）`;
          option(control, "", fallback);
          for (const [value, label] of Object.entries(spec.choices || {})) option(control, value, label);
        } else {
          control = document.createElement("input");
          control.type = "number";
          control.step = spec.kind === "int" ? "1" : "0.05";
          if (spec.min !== undefined) control.min = String(spec.min);
          if (spec.max !== undefined) control.max = String(spec.max);
          control.placeholder = spec.default === undefined || spec.default === null ? "默认" : `默认 ${spec.default}`;
        }
        const current = state.bindingOverrides[group.nodeId]?.[key];
        control.value = current === undefined ? "" : String(current);
        control.dataset.key = key;
        control.dataset.node = group.nodeId;
        control.addEventListener("change", () => {
          const raw = control.value;
          const bucket = state.bindingOverrides[group.nodeId] || (state.bindingOverrides[group.nodeId] = {});
          if (raw === "") {
            delete bucket[key];
            if (!Object.keys(bucket).length) delete state.bindingOverrides[group.nodeId];
          } else if (spec.kind === "bool") bucket[key] = raw === "true";
          else if (spec.kind === "number" || spec.kind === "int") {
            const number = Number(raw);
            if (Number.isFinite(number)) bucket[key] = number;
          } else bucket[key] = raw;
        });
        row.append(control);
        root.append(row);
      }
    }
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "wf-ghost";
    reset.textContent = "清除全部覆盖";
    reset.disabled = !canEdit || !Object.keys(state.bindingOverrides).length;
    reset.addEventListener("click", () => {
      state.bindingOverrides = {};
      renderBindingOverrides();
    });
    root.append(reset);
  }

  function geometryValid(points, shape) {
    if (!Array.isArray(points) || !points.every(geometryPointValid)) return false;
    if (shape === "line") {
      return points.length === 2 &&
        (points[0][0] !== points[1][0] || points[0][1] !== points[1][1]);
    }
    if (shape !== "polygon" || points.length < 3) return false;
    if (new Set(points.map((point) => `${point[0].toFixed(6)},${point[1].toFixed(6)}`)).size !== points.length) return false;
    let area = 0;
    for (let index = 0; index < points.length; index += 1) {
      const left = points[index];
      const right = points[(index + 1) % points.length];
      area += left[0] * right[1] - right[0] * left[1];
    }
    return Math.abs(area) >= 1e-6;
  }

  const MAX_SLOT_SHAPES = 8;

  function slotShapes(value) {
    if (!Array.isArray(value) || !value.length) return [];
    return geometryPointValid(value[0]) ? [value] : value.filter((item) => Array.isArray(item) && item.length);
  }

  function slotGeometryValid(value, shape) {
    const shapes = slotShapes(value);
    return shapes.length > 0 && shapes.length <= MAX_SLOT_SHAPES &&
      shapes.every((item) => geometryValid(item, shape));
  }

  function cameraForBindingLegacy() {
    const id = Number($("#bindingStream").value || 0);
    return (state.bootstrap.resources.cameras || []).find((item) => Number(item.id) === id) || null;
  }

  function openBindingModalLegacy(bindingId = null) {
    const camera = cameraForBinding();
    if (!camera) return toast("请先选择摄像头", true);
    if (!camera.app || !camera.name) return toast("摄像头缺少视频流标识，无法打开画面", true);
    const binding = bindingId ? state.bindings.find((item) => item.id === bindingId) : null;
    state.binding = binding ? binding.id : null;
    state.bindingGeometry = structuredClone(binding?.geometry || {});
    state.bindingOverrides = structuredClone(binding?.overrides || {});
    const workflow = (binding && state.bootstrap.workflows.find((item) => item.id === binding.workflow))
      || state.bootstrap.workflows.find((item) => item.id === state.current)
      || state.bootstrap.workflows[0];
    if (workflow) {
      state.current = workflow.id;
      $("#bindingWorkflow").value = String(workflow.id);
      populateBindingVersions(workflow);
      const version = binding?.version || workflow.active_version;
      if (version) $("#bindingVersion").value = String(version);
    }
    $("#bindingName").value = binding?.name || "";
    setSampling("binding", binding?.fps || 2);
    $("#bindingEnabled").checked = binding ? Boolean(binding.enabled) : true;
    updateBindingFormMode();
    updateBindingVersionHint();
    $("#geometryMessage").textContent = "";
    $("#geometryMessage").className = "workflow-hint";
    $("#geometryPlaceholder").hidden = false;
    $("#geometryPlaceholder").textContent = "正在连接摄像头…";
    const dialog = $("#bindingModal .wf-binding-dialog");
    if (dialog) dialog.classList.remove("is-theater");
    if ($("#bindingTheater")) {
      $("#bindingTheater").textContent = "⛶ 放大画面";
      $("#bindingTheater").setAttribute("aria-pressed", "false");
    }
    $("#bindingModal").classList.add("is-open");
    $("#bindingModal").setAttribute("aria-hidden", "false");
    document.documentElement.classList.add("wf-binding-modal-open");
    const editor = {
      slot: null, shape: "polygon", index: null, camera, seq: 0, player: null,
      natural: { w: 0, h: 0 }, points: [], mode: "rect", rectPending: null,
      finished: false, hover: null, timer: null, videoTimer: null, error: "",
    };
    state.geometryEditor = editor;
    const canvas = $("#geometryCanvas");
    canvas.width = Math.max(1, Math.round(canvas.clientWidth || 640));
    canvas.height = Math.max(1, Math.round(canvas.clientHeight || 360));
    resetGeometryPlayerHost();
    updateGeometryTools();
    renderSlotTabs();
    loadGeometryVideo(editor).catch((error) => showGeometryError(error.message));
    ensureBindingSlots()
      .then(() => activateFirstSlot())
      .catch((error) => showGeometryError(error.message));
    markBindingSaved();
  }

  function activateFirstSlot() {
    const editor = state.geometryEditor;
    if (!editor) return;
    const entries = [...state.bindingSlots.entries()];
    if (!entries.length) {
      editor.slot = null;
      renderSlotTabs();
      updateGeometryTools();
      redrawGeometry();
      return;
    }
    const [name, meta] = entries[0];
    // 打开已有布控时把第一个已画图形载入编辑器，用户才能看到并微调；
    // 传 null 会当成“新画一个”，画布上反而是空的。
    const shapes = slotShapes(state.bindingGeometry[name]);
    activateSlot(name, meta.shape, shapes.length ? 0 : null);
  }

  function activateSlot(name, shape, index = null) {
    if (shape === "conflict") return toast("同名槽位在流程中定义了冲突的几何类型", true);
    const editor = state.geometryEditor;
    if (!editor) return;
    if (editor.slot && (editor.slot !== name || editor.index !== index)
        && geometryValid(editor.points, editor.shape)) {
      commitEditorGeometry();
    }
    const shapes = slotShapes(state.bindingGeometry[name]);
    const existing = index === null ? [] : structuredClone(shapes[index] || []);
    editor.slot = name;
    editor.shape = shape;
    editor.index = index;
    editor.points = existing;
    editor.mode = shape === "line" ? "line" : (existing.length && existing.length !== 4 ? "polygon" : "rect");
    editor.rectPending = null;
    editor.finished = existing.length > 0;
    editor.hover = null;
    editor.error = "";
    $("#geometryMessage").textContent = existing.length ? "已载入当前图形，可重新绘制或直接保存。" : "在画面上点击绘制；矩形点两个对角点，多边形逐点描边。";
    $("#geometryMessage").className = "workflow-hint";
    $("#geometryPlaceholder").hidden = Boolean(editor.player);
    renderSlotTabs();
    updateGeometryTools();
    redrawGeometry();
    renderBindingSlots();
  }

  function commitEditorGeometry() {
    const editor = state.geometryEditor;
    if (!editor?.slot || !geometryValid(editor.points, editor.shape)) return null;
    const shape = editor.points.map(([x, y]) => [Math.round(x * 1e6) / 1e6, Math.round(y * 1e6) / 1e6]);
    const shapes = slotShapes(state.bindingGeometry[editor.slot]);
    if (editor.index === null || editor.index >= shapes.length) {
      editor.index = shapes.length;
      shapes.push(shape);
    } else {
      shapes[editor.index] = shape;
    }
    state.bindingGeometry[editor.slot] = shapes.length === 1 ? shapes[0] : shapes;
    return editor.slot;
  }

  function renderSlotTabs() {
    const root = $("#bindingSlotTabs");
    if (!root) return;
    root.replaceChildren();
    const editor = state.geometryEditor;
    for (const [name, meta] of state.bindingSlots.entries()) {
      const drawn = slotGeometryValid(state.bindingGeometry[name], meta.shape);
      const button = make("button", "wf-slot-tab");
      button.type = "button";
      button.setAttribute("role", "tab");
      button.setAttribute("aria-selected", String(editor?.slot === name));
      button.classList.toggle("is-active", editor?.slot === name);
      button.classList.toggle("is-ready", drawn);
      button.append(make("span", "wf-slot-tab-name", name));
      button.append(make("span", "wf-slot-tab-state",
        drawn ? "已绘制" : (meta.required ? "未绘制 · 必需" : "未绘制")));
      button.addEventListener("click", () => activateSlot(name, meta.shape, null));
      root.append(button);
    }
    if (!state.bindingSlots.size) {
      root.append(make("span", "wf-slot-tabs-empty", "当前版本不需要绘制区域或方向线"));
    }
    const label = editor?.slot
      ? `${editor.shape === "line" ? "方向线" : "区域"} · ${editor.slot}`
      : "区域与方向线";
    $("#geometryMessage").title = label;
  }

  function closeBindingModal() {
    const editor = state.geometryEditor;
    if (editor) destroyGeometryPlayer(editor);
    state.geometryEditor = null;
    $("#bindingModal").classList.remove("is-open");
    $("#bindingModal").setAttribute("aria-hidden", "true");
    document.documentElement.classList.remove("wf-binding-modal-open");
    const placeholder = $("#geometryPlaceholder");
    if (placeholder) {
      placeholder.hidden = false;
      placeholder.textContent = "正在连接摄像头…";
    }
  }

  function destroyGeometryPlayer(editor) {
    if (!editor) return;
    editor.seq += 1;
    clearInterval(editor.timer);
    clearTimeout(editor.videoTimer);
    editor.timer = null;
    editor.videoTimer = null;
    if (editor.player) {
      try { editor.player.destroy(); } catch (_) {}
      editor.player = null;
    }
    resetGeometryPlayerHost();
  }

  function resetGeometryPlayerHost() {
    // EasyPlayer 会在容器上打标记，禁止同一个节点被二次初始化；换一个全新节点。
    const player = $("#geometryPlayer");
    if (!player) return;
    const fresh = document.createElement("div");
    fresh.id = player.id;
    fresh.className = player.className;
    player.replaceWith(fresh);
  }

  async function loadGeometryVideo(editor) {
    editor.seq += 1;
    const seq = editor.seq;
    editor.error = "";
    const stateLabel = $("#bindingCameraState");
    if (stateLabel) {
      stateLabel.textContent = "正在连接…";
      stateLabel.className = "wf-binding-camera-state";
    }
    const response = await fetch(`/stream/openPlayer?${new URLSearchParams({ app: editor.camera.app, name: editor.camera.name })}`,
      { credentials: "same-origin" });
    const result = await response.json().catch(() => null);
    if (state.geometryEditor !== editor || seq !== editor.seq) return;
    const stream = result?.info?.stream;
    if (!result || result.code !== 1000 || !stream) throw new Error("无法获取摄像头播放地址");
    if (Number(stream.is_online) !== 1) throw new Error("摄像头离线，无法绘制区域");
    const url = stream.wsMp4Url || stream.httpMp4Url || stream.wsFlvUrl || stream.httpFlvUrl;
    if (!url) throw new Error("摄像头没有可用播放地址");
    if (typeof window.EasyPlayerPro !== "function") throw new Error("播放器组件未加载，请刷新页面");
    editor.player = new window.EasyPlayerPro({
      container: $("#geometryPlayer"), videoBuffer: 0.2,
      decoder: "/static/lib/easyPlayer/js/decoder-pro.js", isResize: true,
      loadingText: "正在连接摄像头...", debug: false, useMSE: true, useWCS: false,
      hasAudio: false, isNotMute: true, showBandwidth: false,
      operateBtns: { fullscreen: false, screenshot: false, play: false, audio: false, ptz: false },
      timeout: 30, loadingTimeout: 30, heartTimeout: 30,
      loadingTimeoutReplay: false, heartTimeoutReplay: false,
      widthOrHeightChangeReplay: false, replayShowLoadingIcon: false, forceNoOffscreen: true,
    });
    editor.player.play(url);
    $("#geometryPlaceholder").hidden = true;
    if (stateLabel) {
      stateLabel.textContent = "画面已连接";
      stateLabel.className = "wf-binding-camera-state is-ok";
    }
    const syncSize = () => {
      if (state.geometryEditor !== editor || seq !== editor.seq) return;
      const video = document.querySelector("#geometryPlayer video");
      if (video?.videoWidth && video?.videoHeight) {
        editor.natural = { w: video.videoWidth, h: video.videoHeight };
        resizeGeometryCanvas();
        redrawGeometry();
        return;
      }
      editor.videoTimer = setTimeout(syncSize, 150);
    };
    syncSize();
    editor.timer = setInterval(() => {
      if (state.geometryEditor !== editor) { clearInterval(editor.timer); return; }
      resizeGeometryCanvas();
      redrawGeometry();
    }, 500);
  }

  function showGeometryError(message) {
    const editor = state.geometryEditor;
    if (!editor) return;
    editor.error = message;
    destroyGeometryPlayer(editor);
    const stateLabel = $("#bindingCameraState");
    if (stateLabel) {
      stateLabel.textContent = message;
      stateLabel.className = "wf-binding-camera-state is-error";
    }
    const placeholder = $("#geometryPlaceholder");
    placeholder.hidden = false;
    placeholder.textContent = message;
    $("#geometryMessage").textContent = message;
    $("#geometryMessage").className = "workflow-hint is-error";
    updateGeometryTools();
  }

  function resizeGeometryCanvas() {
    const editor = state.geometryEditor;
    const stage = $("#geometryStage");
    const canvas = $("#geometryCanvas");
    if (!editor || !stage || !canvas) return;
    const rect = stage.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) return;
    const box = { left: 0, top: 0, width: rect.width, height: rect.height };
    const ratio = editor.natural.w > 0 && editor.natural.h > 0 ? editor.natural.w / editor.natural.h : 0;
    if (ratio > 0) {
      if (rect.width / rect.height > ratio) {
        box.width = rect.height * ratio;
        box.left = (rect.width - box.width) / 2;
      } else {
        box.height = rect.width / ratio;
        box.top = (rect.height - box.height) / 2;
      }
    }
    canvas.style.left = `${box.left}px`;
    canvas.style.top = `${box.top}px`;
    canvas.style.width = `${box.width}px`;
    canvas.style.height = `${box.height}px`;
    const width = Math.max(1, Math.round(box.width));
    const height = Math.max(1, Math.round(box.height));
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
  }

  function redrawGeometry() {
    const editor = state.geometryEditor;
    const canvas = $("#geometryCanvas");
    if (!editor || !canvas) return;
    const context = canvas.getContext("2d");
    const width = canvas.width;
    const height = canvas.height;
    context.clearRect(0, 0, width, height);
    const points = editor.points.map(([x, y]) => [x * width, y * height]);
    const scale = Math.max(1, Math.round(Math.min(width, height) / 260));
    if (editor.shape === "line") {
      if (points.length) {
        context.beginPath();
        context.arc(points[0][0], points[0][1], 4 * scale, 0, Math.PI * 2);
        context.fillStyle = "#169f85";
        context.fill();
      }
      if (points.length === 2) {
        context.beginPath();
        context.moveTo(points[0][0], points[0][1]);
        context.lineTo(points[1][0], points[1][1]);
        context.strokeStyle = "#f59e0b";
        context.lineWidth = 2.5 * scale;
        context.stroke();
        const angle = Math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0]);
        const length = 12 * scale;
        context.beginPath();
        context.moveTo(points[1][0], points[1][1]);
        context.lineTo(points[1][0] - length * Math.cos(angle - 0.42), points[1][1] - length * Math.sin(angle - 0.42));
        context.lineTo(points[1][0] - length * Math.cos(angle + 0.42), points[1][1] - length * Math.sin(angle + 0.42));
        context.closePath();
        context.fillStyle = "#f59e0b";
        context.fill();
      }
      return;
    }
    if (points.length) {
      context.beginPath();
      context.moveTo(points[0][0], points[0][1]);
      for (const point of points.slice(1)) context.lineTo(point[0], point[1]);
      if (editor.finished && points.length >= 3) {
        context.closePath();
        context.fillStyle = "rgba(22,159,133,.22)";
        context.fill();
      } else if (editor.hover) {
        context.lineTo(editor.hover[0] * width, editor.hover[1] * height);
      }
      context.strokeStyle = "#169f85";
      context.lineWidth = 2.5 * scale;
      context.stroke();
      for (const point of points) {
        context.beginPath();
        context.arc(point[0], point[1], 4 * scale, 0, Math.PI * 2);
        context.fillStyle = "#fff";
        context.fill();
        context.strokeStyle = "#169f85";
        context.lineWidth = 2 * scale;
        context.stroke();
      }
    }
    if (editor.mode === "rect" && editor.rectPending && editor.hover) {
      const left = Math.min(editor.rectPending[0], editor.hover[0]) * width;
      const top = Math.min(editor.rectPending[1], editor.hover[1]) * height;
      const right = Math.max(editor.rectPending[0], editor.hover[0]) * width;
      const bottom = Math.max(editor.rectPending[1], editor.hover[1]) * height;
      context.setLineDash([6 * scale, 4 * scale]);
      context.strokeStyle = "#f59e0b";
      context.lineWidth = 1.5 * scale;
      context.strokeRect(left, top, right - left, bottom - top);
      context.setLineDash([]);
    }
  }

  function geometryClick(event) {
    const editor = state.geometryEditor;
    const canvas = $("#geometryCanvas");
    if (!editor || !canvas || editor.error) return;
    const rect = canvas.getBoundingClientRect();
    const point = [
      Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
      Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
    ];
    if (editor.mode === "line") {
      if (editor.points.length >= 2) editor.points = [];
      editor.points.push(point);
      editor.finished = editor.points.length === 2;
    } else if (editor.mode === "rect") {
      if (!editor.rectPending) {
        if (editor.finished) editor.points = [];
        editor.rectPending = point;
        editor.finished = false;
      } else {
        const [x1, y1] = editor.rectPending;
        const [x2, y2] = point;
        editor.points = [[Math.min(x1, x2), Math.min(y1, y2)], [Math.max(x1, x2), Math.min(y1, y2)],
          [Math.max(x1, x2), Math.max(y1, y2)], [Math.min(x1, x2), Math.max(y1, y2)]];
        editor.rectPending = null;
        editor.finished = true;
      }
    } else {
      if (editor.finished) return;
      editor.points.push(point);
    }
    redrawGeometry();
    updateGeometryTools();
  }

  function geometryMove(event) {
    const editor = state.geometryEditor;
    const canvas = $("#geometryCanvas");
    if (!editor || !canvas) return;
    const rect = canvas.getBoundingClientRect();
    editor.hover = [
      Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
      Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
    ];
    redrawGeometry();
  }

  function undoGeometryPoint() {
    const editor = state.geometryEditor;
    if (!editor) return;
    if (editor.rectPending) editor.rectPending = null;
    else editor.points.pop();
    editor.finished = false;
    redrawGeometry();
    updateGeometryTools();
  }

  function clearGeometryPoints() {
    const editor = state.geometryEditor;
    if (!editor) return;
    editor.points = [];
    editor.rectPending = null;
    editor.finished = false;
    redrawGeometry();
    updateGeometryTools();
  }

  function finishGeometryPoints() {
    const editor = state.geometryEditor;
    if (!editor) return;
    if (!geometryValid(editor.points, editor.shape)) {
      toast(editor.shape === "line" ? "方向线需要两个不同端点" : "区域至少需要三个不重合的点", true);
      return;
    }
    editor.finished = true;
    const slot = commitEditorGeometry();
    if (slot) toast(`图形已应用到「${slot}」，点「保存布控」后生效`);
    renderBindingSlots();
    renderSlotTabs();
    redrawGeometry();
    updateGeometryTools();
  }

  function setGeometryMode(mode) {
    const editor = state.geometryEditor;
    if (!editor || (editor.shape === "line" && mode !== "line") || (editor.shape !== "line" && mode === "line")) return;
    if (editor.mode !== mode) {
      editor.points = [];
      editor.rectPending = null;
      editor.finished = false;
    }
    editor.mode = mode;
    redrawGeometry();
    updateGeometryTools();
  }

  function updateGeometryTools() {
    const editor = state.geometryEditor;
    if (!editor) return;
    for (const [mode, selector] of [["rect", "#geometryModeRect"], ["polygon", "#geometryModePolygon"], ["line", "#geometryModeLine"]]) {
      const button = $(selector);
      button.classList.toggle("is-active", editor.mode === mode);
      button.disabled = !editor.slot || (editor.shape === "line" ? mode !== "line" : mode === "line");
    }
    const valid = geometryValid(editor.points, editor.shape);
    $("#geometryFinish").disabled = !editor.slot || editor.finished || !valid;
    const count = editor.points.length;
    let text;
    if (!editor.slot) text = "先在右侧选择要绘制的槽位";
    else if (editor.shape === "line") text = `方向线 ${count}/2 点 · 起点为 A，终点为 B`;
    else if (editor.mode === "rect") text = editor.rectPending ? "已定起点，点击对角点" : (editor.finished ? "矩形已闭合" : "点击两个对角点");
    else text = `${count} 个点${editor.finished ? " · 已闭合" : " · 点击“完成图形”闭合"}`;
    $("#geometryPoints").textContent = text;
  }

  const STATUS_META = {
    observed: ["已观察", "neutral"], pending: ["待复核", "warning"],
    confirmed: ["已确认", "success"], rejected: ["已排除", "muted"],
  };
  const SEVERITY_META = {
    info: ["提示", "neutral"], warning: ["警告", "warning"], critical: ["严重", "danger"],
  };
  const SCENE_META = { hit: ["命中", "success"], miss: ["未命中", "neutral"], unknown: ["无法判断", "warning"] };
  const FACT_LABELS = {
    entered_zone: "区域入侵", line_cross: "越线", direction: "方向判断", dwell: "滞留",
    density: "区域密度", absence: "离岗", presence: "区域在场",
  };
  const LOOKUP_REASONS = {
    connector_disabled: "连接器已停用", connector_unavailable: "外部系统不可用",
    connector_changed: "连接器配置已变化", connector_not_allowed: "域名未授权",
    connector_credential_unavailable: "凭据未配置", connector_response_limit: "外部返回过大",
    invalid_business_response: "外部返回格式不正确", invalid_code: "未读到有效单号",
    dry_run: "演练未访问外部系统",
  };

  function make(tag, className = "", text = null) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text !== null) item.textContent = text;
    return item;
  }

  function pill(text, tone = "neutral") {
    return make("span", `wf-pill wf-pill-${tone}`, text);
  }

  function statusPill(status) {
    const [label, tone] = STATUS_META[status] || [status || "未知", "neutral"];
    return pill(label, tone);
  }

  function severityPill(severity) {
    const [label, tone] = SEVERITY_META[severity] || [severity || "提示", "neutral"];
    return pill(label, tone);
  }

  function formatTime(value) {
    if (!value) return "—";
    return String(value).replace("T", " ").replace(/(\.\d+)?(Z|[+-]\d{2}:\d{2})?$/, "").slice(0, 19);
  }

  function shortTime(value) {
    const text = formatTime(value);
    if (!text) return text;
    // Keep the year when the event is not from the current year; operators
    // routinely compare incidents across long retention windows.  Seconds are
    // kept so several incidents in the same minute stay distinguishable.
    return text.startsWith(String(new Date().getFullYear()) + "-") && text.length >= 19
      ? text.slice(5, 19) : text.slice(0, 19);
  }

  function durationText(seconds) {
    const total = Math.max(0, Number(seconds) || 0);
    if (total < 60) return `${Math.round(total)} 秒`;
    if (total < 3600) return `${Math.round(total / 60)} 分钟`;
    return `${(total / 3600).toFixed(1)} 小时`;
  }

  function objectInsight(data) {
    const objects = Array.isArray(data?.objects) ? data.objects : [];
    const labels = new Map();
    let top = 0;
    for (const item of objects.slice(0, 500)) {
      const label = String(item.label || "未命名目标").trim() || "未命名目标";
      const score = Number(item.score) || 0;
      top = Math.max(top, score);
      const current = labels.get(label) || { count: 0, max: 0 };
      current.count += 1;
      current.max = Math.max(current.max, score);
      labels.set(label, current);
    }
    return { total: objects.length, top, labels: [...labels.entries()].sort((left, right) => right[1].count - left[1].count).slice(0, 6) };
  }

  function lookupInsight(lookup) {
    if (!lookup || !lookup.status) return null;
    const ignored = new Set(["status", "reason", "record"]);
    const queryKey = Object.keys(lookup).find((key) => !ignored.has(key));
    const query = queryKey ? `${queryKey}: ${String(lookup[queryKey] ?? "")}` : "";
    if (lookup.status === "found") {
      const record = lookup.record && typeof lookup.record === "object" ? lookup.record : {};
      return { tone: "success", title: "外部查询已找到记录", detail: query, values: Object.entries(record).slice(0, 6).map(([key, value]) => `${key}: ${value}`) };
    }
    if (lookup.status === "missing") return { tone: "warning", title: "外部查询未找到记录", detail: query, values: [] };
    return { tone: "unknown", title: "外部查询未完成", detail: LOOKUP_REASONS[lookup.reason] || lookup.reason || "未知原因", values: [] };
  }

  function eventSummary(row) {
    const data = row.data || {};
    const vision = data.vision || {};
    if (vision.summary) return String(vision.summary);
    const lookup = lookupInsight(data.lookup);
    if (lookup?.tone === "success") return `外部系统核验通过：${lookup.detail}`;
    if (lookup?.tone === "warning") return `外部系统未找到对应记录：${lookup.detail}`;
    const insight = objectInsight(data);
    if (insight.total) {
      const names = insight.labels.slice(0, 3).map(([label, value]) => `${label} ${value.count}`).join("、");
      const kindLabel = FACT_LABELS[data.fact?.kind || row.kind];
      return `${kindLabel ? `${kindLabel}，` : ""}检测到 ${insight.total} 个目标：${names}`;
    }
    if (data.fact?.kind) return `触发${FACT_LABELS[data.fact.kind] || data.fact.kind}事件。`;
    return row.title || "已记录业务事件";
  }

  function appendFacts(root, data) {
    const insight = objectInsight(data);
    if (insight.total) {
      const row = make("div", "wf-fact-row");
      row.append(pill(`共 ${insight.total} 个目标`, "object"));
      for (const [label, value] of insight.labels) {
        const chip = pill(`${label} ×${value.count}`, "object");
        chip.title = `最高置信度 ${Math.round(value.max * 100)}%`;
        row.append(chip);
      }
      if (insight.top) row.append(pill(`最高置信度 ${Math.round(insight.top * 100)}%`, "neutral"));
      root.append(row);
    }
    const lookup = lookupInsight(data.lookup);
    if (lookup) {
      const box = make("div", `wf-fact-box is-${lookup.tone}`);
      const copy = make("div", "wf-fact-copy");
      copy.append(make("strong", "", lookup.title));
      if (lookup.detail) copy.append(make("span", "", lookup.detail));
      box.append(make("i", "wf-fact-mark", lookup.tone === "success" ? "✓" : lookup.tone === "warning" ? "!" : "?"), copy);
      if (lookup.values.length) {
        const values = make("div", "wf-fact-values");
        for (const value of lookup.values) values.append(pill(value, "neutral"));
        box.append(values);
      }
      root.append(box);
    }
    const vision = data.vision || {};
    const scenes = Object.entries(vision.scenes || {});
    if (scenes.length) {
      const row = make("div", "wf-fact-row");
      row.append(make("span", "wf-fact-label", "AI 场景"));
      for (const [key, scene] of scenes) {
        const [label, tone] = SCENE_META[scene?.status] || [scene?.status || "未知", "neutral"];
        const chip = pill(`${sceneKeyLabel(key) || key} · ${label}`, tone);
        chip.title = `${key} · ${label}`;
        if (scene?.reason) chip.title = scene.reason;
        row.append(chip);
      }
      root.append(row);
    }
    const fields = Object.entries(vision.fields || {}).filter(([, value]) => value !== null && value !== "");
    if (fields.length) {
      const row = make("div", "wf-fact-row");
      row.append(make("span", "wf-fact-label", "提取字段"));
      for (const [key, value] of fields.slice(0, 8)) {
        const chip = pill(`${fieldKeyLabel(key) || key}: ${value}`, "neutral");
        chip.title = key;
        row.append(chip);
      }
      root.append(row);
    }
    const references = data.knowledge?.references || data.references || [];
    if (references.length) {
      const box = make("div", "wf-fact-box is-knowledge");
      const copy = make("div", "wf-fact-copy");
      copy.append(make("strong", "", `知识库引用 ${references.length} 条`));
      copy.append(make("span", "", references.slice(0, 3).map((item) => item.title).join(" · ")));
      box.append(make("i", "wf-fact-mark", "书"), copy);
      root.append(box);
    }
  }

  function technicalDetails(payload, label = "技术详情") {
    const details = make("details", "wf-tech");
    details.append(make("summary", "", label));
    details.append(make("pre", "wf-json", JSON.stringify(payload, null, 2)));
    return details;
  }

  function eventDataSummaryRows(data) {
    const rows = [];
    const fact = data.fact || {};
    if (fact.kind) rows.push(["类型", FACT_LABELS[fact.kind] || fact.kind]);
    if (fact.region) rows.push(["区域", String(fact.region)]);
    if (fact.direction) rows.push(["方向", String(fact.direction)]);
    if (fact.seconds != null) rows.push(["持续", durationText(fact.seconds)]);
    const trackId = data.track?.id ?? data.track_id ?? fact.track_id;
    if (trackId != null) rows.push(["轨迹", String(trackId)]);
    const insight = objectInsight(data);
    if (insight.top) rows.push(["置信度", `最高 ${Math.round(insight.top * 100)}%`]);
    if (data.count) rows.push(["计数", String(data.count.total ?? 0)]);
    if (data.vision?.summary) rows.push(["AI 摘要", String(data.vision.summary)]);
    return rows;
  }

  function eventDataDetails(data) {
    const details = make("details", "wf-tech wf-data-summary");
    details.append(make("summary", "", "数据摘要"));
    const rows = eventDataSummaryRows(data);
    if (rows.length) {
      const list = make("dl", "wf-data-summary-list");
      for (const [label, value] of rows) {
        const row = make("div", "wf-data-summary-row");
        row.append(make("dt", "", label), make("dd", "", value));
        list.append(row);
      }
      details.append(list);
    } else {
      details.append(make("p", "workflow-hint", "没有可读的结构化字段。"));
    }
    const raw = make("details", "wf-data-raw");
    raw.append(make("summary", "", "查看原始数据"), make("pre", "wf-json", JSON.stringify(data, null, 2)));
    details.append(raw);
    return details;
  }

  function setEventImageModalView(view) {
    const imageState = state.eventImage || {};
    const next = view === "original" && imageState.original ? "original" : "annotated";
    const src = next === "original" ? imageState.original : imageState.annotated;
    state.eventImage.view = next;
    const image = $("#eventImageModalImg");
    if (image) image.src = src || "";
    const detailImage = $("#eventDetailImage");
    if (detailImage && src) detailImage.src = src;
    for (const button of $$("#eventImageModalToggle [data-view], #eventDetailImageToggle [data-view]")) {
      button.classList.toggle("is-active", button.dataset.view === next);
    }
  }

  function openEventImageModal(row, view = "annotated") {
    const modal = $("#eventImageModal");
    if (!modal) return;
    const original = row.image || "";
    const annotated = row.image_annotated || row.image || "";
    state.eventImage = { original, annotated, view: view === "original" ? "original" : "annotated" };
    if (state.eventImage.view === "original" && !original) state.eventImage.view = "annotated";
    const caption = $("#eventImageCaption");
    if (caption) {
      caption.textContent = `${row.title || "业务事件"} · ${formatTime(row.occurred_at)}`
        + (row.camera ? ` · ${row.camera}` : "");
    }
    setEventImageModalView(state.eventImage.view);
    modal.hidden = false;
    document.documentElement.classList.add("wf-image-modal-open");
  }

  function closeEventImageModal() {
    const modal = $("#eventImageModal");
    if (modal) modal.hidden = true;
    document.documentElement.classList.remove("wf-image-modal-open");
  }

  function emptyState(title, hint, icon = "∅") {
    const block = make("div", "wf-empty");
    block.append(make("span", "wf-empty-icon", icon), make("strong", "", title), make("p", "", hint || ""));
    return block;
  }

  function errorState(title, error, retry) {
    const block = emptyState(title, error || "请稍后重试。", "!");
    if (retry) {
      const button = make("button", "wf-ghost", "重试");
      button.type = "button";
      button.addEventListener("click", retry);
      block.append(button);
    }
    return block;
  }

  function loadingState(text) {
    const block = make("div", "wf-loading");
    block.append(make("span", "wf-spinner"), make("span", "", text));
    return block;
  }

  function eventMeta(row) {
    const parts = [row.camera || "未关联摄像头", FACT_LABELS[row.kind] || row.kind || "业务事件"];
    if (row.workflow) parts.push(`流程：${row.workflow}${row.version_number ? ` v${row.version_number}` : ""}`);
    return make("div", "wf-event-meta", parts.join(" · "));
  }

  function eventCard(row) {
    const article = make("article", `wf-event-card is-${row.severity || "info"}`);
    article.append(make("span", "wf-event-stripe"));
    const body = make("div", "wf-event-body");
    const head = make("div", "wf-event-head");
    const title = make("h3", "", row.title || "业务事件");
    title.classList.add("wf-event-open");
    title.title = "查看事件详情与证据";
    title.addEventListener("click", () => openEventDetail(row));
    const badges = make("div", "wf-event-badges");
    badges.append(statusPill(row.status), severityPill(row.severity));
    if (row.alarm_id) badges.append(pill("已生成告警", "danger"));
    const headCopy = make("div", "wf-event-head-copy");
    headCopy.append(title, badges);
    const occurred = make("time", "wf-event-time", shortTime(row.occurred_at));
    occurred.title = `${formatTime(row.occurred_at)}（UTC+8）`;
    head.append(headCopy, occurred);
    body.append(head, eventMeta(row), make("p", "wf-event-summary", eventSummary(row)));
    const facts = make("div", "wf-event-facts");
    appendFacts(facts, row.data || {});
    if (facts.childElementCount) body.append(facts);
    const foot = make("div", "wf-event-foot");
    if (row.status === "pending" && canEdit) {
      const actions = make("div", "wf-event-actions");
      for (const [status, label, primary] of [["confirmed", "确认为真实事件", true], ["rejected", "排除误报", false]]) {
        const button = make("button", primary ? "wf-primary" : "wf-ghost", label);
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            await request("", {}, { action: "review_event", id: row.id, status });
            toast(status === "confirmed" ? "已确认事件" : "已排除事件");
            await loadEvents(state.eventPage);
          } catch (error) {
            button.disabled = false;
            toast(error.message, true);
          }
        });
        actions.append(button);
      }
      foot.append(actions);
    }
    const links = make("div", "wf-event-links");
    if (row.alarm_id) {
      const alarm = make("a", "wf-ghost", "查看报警与证据");
      alarm.href = `/alarm/index?focus=${encodeURIComponent(row.alarm_id)}`;
      links.append(alarm);
    }
    if (row.binding_name) {
      const camera = make("a", "wf-ghost", "在布控中查看");
      camera.href = `/workflow/bindings?stream=${encodeURIComponent(row.stream_id || "")}`;
      links.append(camera);
    }
    if (links.childElementCount) foot.append(links);
    foot.append(eventDataDetails(row.data || {}));
    body.append(foot);
    article.append(body);
    if (row.image || row.image_annotated) {
      const figure = make("figure", "wf-event-evidence");
      const image = make("img");
      const annotated = row.image_annotated || row.image;
      image.src = annotated; image.alt = "事件证据"; image.loading = "lazy";
      image.title = "点击查看大图";
      image.addEventListener("click", () => openEventImageModal(row, row.image_annotated ? "annotated" : "original"));
      figure.append(image);
      if (row.image_annotated && row.image) figure.append(make("span", "wf-event-evidence-tag", "识别图"));
      article.append(figure);
    }
    return article;
  }

  function openEventDetail(row) {
    const modal = $("#eventDetailModal");
    if (!modal) return;
    $("#eventDetailTitle").textContent = row.title || "业务事件";
    $("#eventDetailSubtitle").textContent = `${formatTime(row.occurred_at)} · ${row.camera || "全部摄像头"}`
      + (row.workflow ? ` · ${row.workflow}${row.version_number ? ` v${row.version_number}` : ""}` : "");
    const badges = $("#eventDetailBadges");
    badges.replaceChildren(statusPill(row.status), severityPill(row.severity));
    if (row.alarm_id) badges.append(pill("已生成告警", "danger"));
    $("#eventDetailSummary").textContent = eventSummary(row);
    const facts = $("#eventDetailFacts");
    facts.replaceChildren();
    appendFacts(facts, row.data || {});
    facts.hidden = !facts.childElementCount;
    const meta = $("#eventDetailMeta");
    meta.replaceChildren();
    const metaRows = [
      ["事件编号", row.id ? `#${row.id}` : "—"],
      ["摄像头", row.camera || "未关联"],
      ["业务类型", FACT_LABELS[row.kind] || row.kind || "业务事件"],
      ["流程", row.workflow ? `${row.workflow}${row.version_number ? ` v${row.version_number}` : ""}` : "—"],
      ["布控", row.binding_name || "—"],
      ["发生时间", formatTime(row.occurred_at)],
      ["复核状态", (STATUS_META[row.status] || [row.status || "未知"])[0]],
    ];
    for (const [label, value] of metaRows) {
      const wrap = make("div", "wf-event-detail-pair");
      wrap.append(make("dt", "", label), make("dd", "", value));
      meta.append(wrap);
    }
    const figure = $("#eventDetailFigure");
    const image = $("#eventDetailImage");
    const annotated = row.image_annotated || row.image;
    if (annotated) {
      state.eventImage = { original: row.image || "", annotated, view: "annotated" };
      image.src = annotated;
      figure.hidden = false;
      image.onclick = () => openEventImageModal(row, state.eventImage.view);
    } else {
      image.removeAttribute("src");
      figure.hidden = true;
      figure.classList.remove("is-zoomed");
    }
    const imageToggle = $("#eventDetailImageToggle");
    if (imageToggle) {
      imageToggle.hidden = !(row.image && row.image_annotated);
      for (const button of imageToggle.querySelectorAll("[data-view]")) {
        button.classList.toggle("is-active", button.dataset.view === "annotated");
      }
    }
    const actions = $("#eventDetailActions");
    actions.replaceChildren();
    if (row.status === "pending" && canEdit) {
      for (const [status, label, primary] of [["confirmed", "确认为真实事件", true], ["rejected", "排除误报", false]]) {
        const button = make("button", primary ? "wf-cta" : "wf-ghost", label);
        button.type = "button";
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            await request("", {}, { action: "review_event", id: row.id, status });
            toast(status === "confirmed" ? "已确认事件" : "已排除事件");
            modal.hidden = true;
            await loadEvents(state.eventPage);
          } catch (error) {
            button.disabled = false;
            toast(error.message, true);
          }
        });
        actions.append(button);
      }
    }
    if (row.alarm_id) {
      const alarm = make("a", "wf-ghost", "查看报警与证据");
      alarm.href = `/alarm/index?focus=${encodeURIComponent(row.alarm_id)}`;
      actions.append(alarm);
    }
    if (row.binding_name) {
      const camera = make("a", "wf-ghost", "在布控中查看");
      camera.href = `/workflow/bindings?stream=${encodeURIComponent(row.stream_id || "")}`;
      actions.append(camera);
    }
    const copy = make("button", "wf-ghost", "复制事件编号");
    copy.type = "button";
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(String(row.id));
        toast("事件编号已复制");
      } catch (_) { toast("复制失败，请手动选择编号", true); }
    });
    actions.append(copy);
    $("#eventDetailRaw").replaceChildren(
      eventDataDetails(row.data || {}),
      technicalDetails(row, "接口返回字段"),
    );
    modal.hidden = false;
  }

  function eventLine(row) {
    const line = make("div", "wf-event-line");
    line.append(make("span", `wf-severity-dot is-${row.severity || "info"}`));
    const copy = make("div", "wf-event-line-copy");
    copy.append(make("strong", "", row.title || "业务事件"), make("span", "", `${formatTime(row.occurred_at)} · ${row.camera || "全部摄像头"}`));
    line.append(copy, statusPill(row.status));
    return line;
  }

  function renderEventStats(stats, total) {
    const root = $("#eventStats"); root.replaceChildren();
    const status = stats?.status || {};
    const severity = stats?.severity || {};
    const items = [
      ["事件总数", total ?? 0, "按当前筛选条件"],
      ["待复核", status.pending || 0, "需要人工确认"],
      ["已确认", status.confirmed || 0, "已判定真实"],
      ["警告及以上", (severity.warning || 0) + (severity.critical || 0),
        `警告 ${severity.warning || 0} · 严重 ${severity.critical || 0}`],
      ["事件关联告警", stats?.alarms || 0, "当前筛选事件已生成告警；报警管理含全部报警"],
    ];
    for (const [label, value, hint] of items) {
      const card = make("div", "wf-stat");
      card.append(make("span", "", label), make("strong", "", String(value)), make("small", "", hint));
      root.append(card);
    }
  }

  function eventFilters(page) {
    const query = { page: String(page), size: "20", stream: $("#eventStream").value,
      status: $("#eventStatus").value, q: $("#eventQuery").value.trim() };
    if (state.focusEvent) query.id = state.focusEvent;
    if ($("#eventFrom").value) query.from = $("#eventFrom").value.replace("T", " ") + ":00";
    if ($("#eventTo").value) query.to = $("#eventTo").value.replace("T", " ") + ":00";
    return query;
  }

  async function loadEvents(page) {
    const root = $("#eventList");
    root.replaceChildren(loadingState("正在读取事件…"));
    let result;
    try { result = await request("events", eventFilters(page)); }
    catch (error) {
      root.replaceChildren(errorState("事件加载失败", error.message, () => loadEvents(page)));
      renderPager($("#eventPagingTop"), { total: 0 }, loadEvents);
      return;
    }
    state.eventPage = result.page;
    root.replaceChildren();
    renderEventStats(result.stats, result.total);
    if (state.focusEvent) {
      const banner = make("div", "wf-focus-banner");
      banner.append(make("span", "", result.total
        ? `正在定位事件 ${state.focusEvent}`
        : `没有找到事件 ${state.focusEvent}（可能已过保留期）`));
      const clear = make("button", "wf-ghost", "查看全部事件");
      clear.addEventListener("click", () => {
        clearEventFocus();
        loadEvents(1).catch((error) => toast(error.message, true));
      });
      banner.append(clear);
      root.append(banner);
    }
    if (!result.rows.length) {
      root.append(emptyState("没有符合条件的事件", "换一个时间范围、摄像头或状态再试。", "○"));
    } else {
      for (const row of result.rows) root.append(eventCard(row));
    }
    renderPager($("#eventPaging"), result, loadEvents);
    renderPager($("#eventPagingTop"), result, loadEvents);
  }

  function renderPager(root, result, callback) {
    root.replaceChildren();
    root.hidden = !result.total;
    if (!result.total) return;
    const size = result.page_size || 50;
    const pages = Math.max(1, Math.ceil(result.total / size));
    const label = make("span", "wf-pager-label", `${result.total} 条 · ${result.page}/${pages}`);
    const previous = make("button", "wf-ghost", "上一页");
    previous.disabled = result.page <= 1;
    previous.addEventListener("click", () => callback(result.page - 1));
    const next = make("button", "wf-ghost", "下一页");
    next.disabled = result.page >= pages;
    next.addEventListener("click", () => callback(result.page + 1));
    root.append(previous, label, next);
  }

  function agentStat(label, value, hint) {
    const card = make("div", "wf-agent-stat");
    card.append(make("span", "", label), make("strong", "", String(value)), make("small", "", hint));
    return card;
  }

  function renderAgentAnswer(data) {
    const root = $("#agentAnswer"); root.replaceChildren();
    document.querySelector(".wf-agent-page")?.classList.add("is-answered");
    const card = make("article", "wf-agent-card");
    const head = make("div", "wf-agent-card-head");
    head.append(make("span", "wf-agent-avatar", "AI"));
    const headCopy = make("div");
    headCopy.append(make("h3", "", "查询结论"), make("p", "", `${data.camera} · ${formatTime(data.start)} 至 ${formatTime(data.end)}`));
    head.append(headCopy);
    card.append(head, make("p", "wf-agent-answer", data.answer || "没有可用的查询结论。"));
    const coverage = data.coverage || {};
    const observed = Number(coverage.observed_seconds) || 0;
    const failed = Number(coverage.unobserved_seconds) || 0;
    const ratio = observed + failed ? observed / (observed + failed) : null;
    const stats = make("div", "wf-agent-stats");
    const metrics = Array.isArray(data.metrics) && data.metrics.length ? data.metrics : [
      { label: "业务事件", value: data.sources?.events ?? 0, hint: "事件时间线" },
      { label: "告警事件", value: data.sources?.alarms ?? 0, hint: "进入报警管理" },
      { label: "计数记录", value: data.sources?.count_records ?? 0, hint: "通行/越线计数" },
    ];
    for (const item of metrics.slice(0, 3)) stats.append(agentStat(item.label, item.value, item.hint));
    stats.append(agentStat("观测覆盖率", ratio === null ? "—" : `${Math.round(ratio * 100)}%`,
      `已观测 ${durationText(observed)}`));
    card.append(stats);
    const sourceLine = make("div", "wf-agent-scope");
    sourceLine.append(pill(`摄像头：${data.camera}`, "neutral"), pill(`范围：${shortTime(data.start)} — ${shortTime(data.end)}`, "neutral"),
      pill(`未观测 ${durationText(failed)}`, failed ? "warning" : "neutral"));
    card.append(sourceLine);
    const records = Array.isArray(data.records) ? data.records : [];
    const section = make("section", "wf-agent-records");
    const sectionHead = make("div", "wf-subhead");
    if (data.kind === "count") {
      sectionHead.append(make("h4", "", "计数口径"));
      section.append(sectionHead);
      const note = make("p", "workflow-hint", `该问题按计数记录回答，不展示事件明细；当前匹配 ${data.sources?.count_records ?? 0} 条计数记录。`);
      section.append(note);
    } else {
      sectionHead.append(make("h4", "", `命中事件（${records.length}）`));
      if (records.length) sectionHead.append(make("span", "", "展示最近 20 条"));
      section.append(sectionHead);
    }
    if (data.kind !== "count" && records.length) {
      const list = make("div", "wf-event-lines");
      for (const row of records) list.append(eventLine(row));
      section.append(list);
    } else if (data.kind !== "count") {
      section.append(emptyState("没有命中的明细事件",
        data.kind === "events" || data.kind === "pending"
          ? "该时段没有符合条件的事件记录。"
          : "答案可能来自计数汇总，或该时段没有事件记录。", "○"));
    }
    card.append(section);
    card.append(technicalDetails({ camera: data.camera, start: data.start, end: data.end, sources: data.sources, coverage }, "查看查询口径"));
    root.append(card);
  }

  async function askAgent(question = $("#agentQuestion").value.trim()) {
    if (!question) return;
    $("#agentQuestion").value = question;
    const root = $("#agentAnswer");
    root.replaceChildren(loadingState("正在查询事件、计数和观测覆盖率…"));
    try {
      const data = await request("agent", { q: question, stream: $("#agentStream").value });
      renderAgentAnswer(data);
      rememberAgentQuestion(question);
    } catch (error) {
      root.replaceChildren(errorState("查询失败", error.message, () => askAgent(question)));
      toast(error.message, true);
    }
  }

  const AGENT_HISTORY_KEY = "chaoxi.workflow.agent.history";

  function agentHistory() {
    try {
      const rows = JSON.parse(localStorage.getItem(AGENT_HISTORY_KEY) || "[]");
      return Array.isArray(rows) ? rows.filter((row) => row && row.q).slice(0, 6) : [];
    } catch { return []; }
  }

  function rememberAgentQuestion(question) {
    const rows = agentHistory().filter((row) => row.q !== question);
    rows.unshift({ q: question, at: new Date().toISOString() });
    try { localStorage.setItem(AGENT_HISTORY_KEY, JSON.stringify(rows.slice(0, 6))); } catch { /* 隐私模式下忽略 */ }
    renderAgentHistory();
  }

  function renderAgentHistory() {
    const root = $("#agentRecent");
    const list = $("#agentRecentList");
    if (!root || !list) return;
    const rows = agentHistory();
    root.hidden = !rows.length;
    list.replaceChildren();
    for (const row of rows) {
      const button = make("button", "wf-agent-recent-item");
      button.type = "button";
      button.dataset.question = row.q;
      const at = new Date(row.at);
      const pad = (number) => String(number).padStart(2, "0");
      const when = Number.isNaN(at.getTime()) ? "" :
        `${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`;
      button.append(make("span", "", row.q), make("small", "", when));
      list.append(button);
    }
  }

  function localDateTime(date, dayOffset = 0, hour = 0) {
    const value = new Date(date);
    value.setDate(value.getDate() + dayOffset);
    value.setHours(hour, 0, 0, 0);
    const pad = (number) => String(number).padStart(2, "0");
    return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}T${pad(value.getHours())}:${pad(value.getMinutes())}`;
  }

  function clearEventFocus() {
    if (!state.focusEvent) return;
    state.focusEvent = "";
    const url = new URL(window.location.href);
    url.searchParams.delete("event");
    history.replaceState(null, "", url);
  }

  function applyEventRange(range) {
    clearEventFocus();
    const today = new Date();
    const days = range === "7d" ? 7 : range === "30d" ? 30 : range === "yesterday" ? 2 : 1;
    const start = localDateTime(today, -(days - 1));
    const end = range === "yesterday" ? localDateTime(today) : localDateTime(today, 1);
    $("#eventFrom").value = start;
    $("#eventTo").value = end;
    $$("#eventQuickRanges [data-range]").forEach((button) =>
      button.classList.toggle("is-active", button.dataset.range === range));
    loadEvents(1).catch((error) => toast(error.message, true));
  }

  function scheduleCard(item) {
    const card = make("article", "wf-schedule-card");
    const top = make("div", "wf-schedule-top");
    const copy = make("div", "wf-schedule-copy");
    copy.append(make("h4", "", item.name), make("p", "", `${item.period === "daily" ? "日报" : "周报"} · 每天 ${String(item.hour).padStart(2, "0")}:00 生成`));
    const badges = make("div", "wf-schedule-badges");
    badges.append(pill(item.enabled ? "启用中" : "已暂停", item.enabled ? "success" : "muted"),
      pill(item.stream__nickname || item.stream__name || "全部摄像头", "neutral"));
    if (item.model_id) badges.append(pill("AI 摘要", "ai"));
    top.append(copy, badges);
    const meta = make("div", "wf-schedule-meta");
    meta.append(make("span", "", `上次生成：${item.last_run ? formatTime(item.last_run) : "尚未生成"}`));
    const actions = make("div", "wf-schedule-actions");
    const generate = make("button", "wf-primary", "立即生成");
    generate.addEventListener("click", async () => {
      generate.disabled = true;
      generate.textContent = "生成中…";
      try {
        const result = await request("", {}, { action: "generate_report", id: item.id });
        toast(result.created ? "已生成最近一期报告，可在下方查看" : "最近一期报告已存在，已为你刷新");
        await loadReports();
        const target = document.querySelector(`[data-report-key="${result.id}"]`);
        if (target) target.scrollIntoView({ block: "start", behavior: "smooth" });
      } catch (error) {
        generate.disabled = false;
        generate.textContent = "立即生成";
        toast(error.message, true);
      }
    });
    const edit = make("button", "wf-ghost", "编辑");
    edit.addEventListener("click", () => openReportPanel(item));
    const remove = make("button", "wf-ghost is-danger", "删除");
    remove.addEventListener("click", () => {
      confirmDialog(`删除报告计划「${item.name}」？已生成报告会保留。`, async () => {
        try { await request("", {}, { action: "delete_schedule", id: item.id }); toast("报告计划已删除"); await loadReports(); }
        catch (error) { toast(error.message, true); }
      });
    });
    actions.append(generate, edit, remove);
    meta.append(actions);
    card.append(top, meta);
    return card;
  }

  function reportCard(item) {
    const data = item.data || {};
    const events = Array.isArray(data.events) ? data.events : [];
    const counts = Array.isArray(data.counts) ? data.counts : [];
    const high = events.filter((event) => ["warning", "critical"].includes(event.severity)).length;
    const card = make("article", "wf-report-card");
    card.dataset.reportKey = item.key || item.pk || item.id || "";
    const head = make("div", "wf-report-head");
    const copy = make("div");
    copy.append(make("h3", "", item.schedule__name || "监控报告"),
      make("p", "", `${formatTime(item.start)} 至 ${formatTime(item.end)}`));
    const badges = make("div", "wf-report-badges");
    badges.append(pill(item.period === "weekly" ? "周报" : "日报", "neutral"));
    if (data.summary) badges.append(pill("含 AI 摘要", "ai"));
    if (item.stream__nickname || item.stream__name) badges.append(pill(item.stream__nickname || item.stream__name, "neutral"));
    head.append(copy, badges);
    const stats = make("div", "wf-report-stats");
    for (const [label, value, hint] of [["事件总数", data.event_total ?? 0, "报告周期内"],
      ["高等级事件", high, "警告与严重"], ["计数指标", counts.length, "已汇总指标"], ["明细条数", events.length, "最多 200 条"]]) {
      const stat = make("div");
      stat.append(make("span", "", label), make("strong", "", String(value)), make("small", "", hint));
      stats.append(stat);
    }
    card.append(head, stats);
    const summary = make("div", "wf-report-summary");
    if (data.summary) summary.append(make("h4", "", "AI 摘要"), make("p", "", data.summary));
    else if (data.summary_error) summary.append(make("p", "wf-warning-text", `AI 摘要生成失败：${data.summary_error}。事实数据仍然可用。`));
    else summary.append(make("p", "wf-muted-text", "本报告未启用 AI 摘要。"));
    card.append(summary);
    if (counts.length) {
      const row = make("div", "wf-fact-row wf-count-row");
      row.append(make("span", "wf-fact-label", "计数汇总"));
      for (const count of counts.slice(0, 10)) {
        const suffix = [count.direction, count.label].filter(Boolean).join("/");
        row.append(pill(`${count.metric}${suffix ? ` · ${suffix}` : ""}：${count.total ?? 0}`, "count"));
      }
      card.append(row);
    }
    const eventBlock = make("div", "wf-report-events");
    eventBlock.append(make("h4", "", `事件明细（${events.length}）`));
    if (events.length) {
      const table = make("div", "wf-report-event-list");
      for (const event of events.slice(0, 12)) {
        const line = make("div", "wf-report-event");
        line.append(make("span", "wf-report-event-time", shortTime(event.occurred_at)),
          make("span", "wf-report-event-title", event.title || event.kind || "事件"),
          statusPill(event.status), severityPill(event.severity));
        table.append(line);
      }
      eventBlock.append(table);
      if (events.length > 12) eventBlock.append(make("p", "wf-muted-text", `还有 ${events.length - 12} 条，请在事件时间线按时间范围查看。`));
    } else eventBlock.append(make("p", "wf-muted-text", "报告周期内没有事件记录。"));
    card.append(eventBlock);
    card.append(technicalDetails(item.data || {}, "原始报告数据"));
    return card;
  }

  function openReportPanel(item = null) {
    $("#reportFormPanel").hidden = false;
    $("#reportFormTitle").textContent = item ? "编辑报告计划" : "新建报告计划";
    $("#reportScheduleId").value = item?.id || "";
    $("#reportName").value = item?.name || "";
    $("#reportPeriod").value = item?.period || "daily";
    $("#reportHour").value = String(item?.hour ?? 8);
    $("#reportStream").value = item?.stream_id ? String(item.stream_id) : "";
    $("#reportModel").value = item?.model_id ? String(item.model_id) : "";
    $("#reportFormPanel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderReportSummary(result) {
    const root = $("#reportSummary"); root.replaceChildren();
    const enabled = result.schedules.filter((item) => item.enabled).length;
    const latest = result.reports[0];
    const withAi = result.schedules.filter((item) => item.model_id).length;
    const items = [["报告计划", result.schedules.length, `${enabled} 个启用`],
      ["已生成报告", result.reports.length, "最近 100 份"],
      ["最近生成", latest ? shortTime(latest.created_at) : "—", latest?.schedule__name || "暂无"],
      ["AI 摘要", withAi, "启用模型的计划"]];
    for (const [label, value, hint] of items) {
      const card = make("div", "wf-stat");
      card.append(make("span", "", label), make("strong", "", String(value)), make("small", "", hint));
      root.append(card);
    }
  }

  async function loadReports() {
    const schedulesRoot = $("#reportList");
    const reportsRoot = $("#reportResults");
    schedulesRoot.replaceChildren(loadingState("正在读取报告计划…"));
    reportsRoot.replaceChildren(loadingState("正在读取历史报告…"));
    let result;
    try { result = await request("reports"); }
    catch (error) {
      schedulesRoot.replaceChildren(errorState("报告计划加载失败", error.message, () => loadReports()));
      reportsRoot.replaceChildren(errorState("历史报告加载失败", error.message, () => loadReports()));
      return;
    }
    renderReportSummary(result);
    schedulesRoot.replaceChildren();
    if (!result.schedules.length) schedulesRoot.append(emptyState("还没有报告计划", "新建一个日报或周报计划，系统会按时间自动生成。", "◷"));
    else for (const item of result.schedules) schedulesRoot.append(scheduleCard(item));
    reportsRoot.replaceChildren();
    if (!result.reports.length) reportsRoot.append(emptyState("还没有生成过报告", "计划达到生成时间后，报告会出现在这里。", "▤"));
    else for (const item of result.reports) reportsRoot.append(reportCard(item));
  }

  function renderSampleStats(stats, total, datasetPath) {
    const root = $("#sampleStats"); root.replaceChildren();
    const data = stats || {};
    const items = [
      ["样本总数", total ?? 0, "当前筛选"],
      ["有目标", data.with_objects || 0, "已带 YOLO 标签"],
      ["负样本", data.negative || 0, "无目标画面"],
      ["数据集", data.datasets || 0, "按目录落盘"],
    ];
    for (const [label, value, hint] of items) {
      const card = make("div", "wf-stat");
      card.append(make("span", "", label), make("strong", "", String(value)), make("small", "", hint));
      root.append(card);
    }
    const path = $("#datasetPath");
    if (!path) return;
    path.hidden = !datasetPath;
    path.textContent = datasetPath ? `落盘目录：${datasetPath}` : "";
  }

  function sampleStatusPill(status) {
    const map = { pending: ["历史样本", "warning"], accepted: ["已入集", "success"], rejected: ["已排除", "muted"] };
    const [label, tone] = map[status] || [status, "neutral"];
    return pill(label, tone);
  }

  function sampleCard(item) {
    const card = make("article", "workflow-sample wf-sample-card is-readonly");
    const overlay = make("a", "workflow-sample-image");
    overlay.href = item.image;
    overlay.target = "_blank";
    overlay.rel = "noopener";
    overlay.title = "打开原图";
    const image = make("img"); image.src = item.image; image.alt = `训练样本 ${item.id}`; image.loading = "lazy";
    const badge = make("div", "wf-sample-badges");
    badge.append(sampleStatusPill(item.status), pill(`r${item.revision}`, "neutral"));
    overlay.append(image, badge);
    const body = make("div", "wf-sample-body");
    const meta = make("div", "wf-sample-meta");
    meta.append(make("strong", "", item.dataset), make("span", "", formatTime(item.created_at)));
    const camera = make("p", "wf-sample-camera",
      `${item.camera || "未知摄像头"} · ${item.width}×${item.height}`);
    const detections = make("div", "wf-sample-detections");
    const counts = new Map();
    for (const annotation of item.annotations || []) {
      counts.set(annotation.label, (counts.get(annotation.label) || 0) + 1);
    }
    if (!counts.size) detections.append(pill("负样本", "muted"));
    else for (const [label, count] of counts) detections.append(pill(`${label} ×${count}`, "success"));
    const labelFile = item.stored && item.stored.labels;
    const hint = make("p", "wf-sample-hint",
      labelFile ? `已写入 ${labelFile}` : "样本尚未落盘，等待收集节点执行。");
    const details = make("details", "wf-tech");
    details.append(make("summary", "", "YOLO 标签与来源"));
    details.append(make("pre", "wf-json", item.label_preview || "（空标签，负样本）"),
      make("pre", "wf-json", JSON.stringify({
        stored: item.stored, provenance: item.provenance, predictions: (item.predictions || []).slice(0, 8),
      }, null, 2)));
    body.append(meta, camera, detections, hint, details);
    card.append(overlay, body);
    return card;
  }

  async function loadSamples(page) {
    const root = $("#sampleList");
    root.replaceChildren(loadingState("正在读取训练样本…"));
    const dataset = $("#sampleDataset").value;
    const query = { page: String(page), dataset };
    let result;
    try { result = await request("samples", query); }
    catch (error) {
      root.replaceChildren(errorState("训练样本加载失败", error.message, () => loadSamples(page)));
      return;
    }
    state.sampleRows = result.rows;
    state.samplePage = result.page;
    renderSampleStats(result.stats, result.total, result.dataset_path);
    const download = $("#downloadDataset");
    download.hidden = !dataset || !result.total;
    const materialize = $("#materializeSamples");
    materialize.hidden = !dataset || !result.rows.some((item) => !item.stored || !item.stored.image);
    materialize.disabled = false;
    if (dataset) {
      download.href = `/workflow/dataset/${dataset}/archive`;
      download.download = `dataset-${dataset}.zip`;
    }
    root.replaceChildren();
    if (!result.rows.length) {
      root.append(emptyState("还没有训练样本",
        "在流程里加「收集训练样本」节点，命中后会按数据集自动落盘。", "▧"));
    } else for (const item of result.rows) root.append(sampleCard(item));
    renderPager($("#samplePaging"), result, loadSamples);
  }

  function connectorCard(item) {
    const card = make("article", "wf-connector-card");
    card.append(make("span", "wf-connector-icon", "⇄"));
    const body = make("div", "wf-connector-body");
    const head = make("div", "wf-connector-head");
    head.append(make("h4", "", item.name), pill(item.enabled ? "启用" : "停用", item.enabled ? "success" : "muted"));
    let host = item.url;
    try { const parsed = new URL(item.url); host = `${parsed.host}${parsed.pathname}`; } catch (_) {}
    body.append(head, make("p", "wf-connector-url", host));
    const foot = make("div", "wf-connector-foot");
    const credential = pill(item.token_env ? `密钥：${item.token_env}` : "无需凭据", item.token_env ? "neutral" : "muted");
    if (item.token_env) credential.title = item.token_env;
    const actions = make("div", "wf-card-actions");
    const edit = make("button", "wf-ghost", "编辑");
    edit.addEventListener("click", () => openConnectorPanel(item));
    const remove = make("button", "wf-ghost is-danger", "删除");
    remove.addEventListener("click", () => {
      confirmDialog(`删除连接器「${item.name}」？\n\n仍在引用它的流程会保留配置，但运行时无法查询。`, async () => {
        try {
          await request("", {}, { action: "delete_connector", id: item.id });
          toast("连接器已删除");
          loadIntegrations();
        } catch (error) {
          toast(error.message, true);
        }
      });
    });
    actions.append(edit, remove);
    foot.append(credential, actions);
    body.append(foot);
    card.append(body);
    return card;
  }

  function knowledgeCard(item) {
    const card = make("article", "wf-knowledge-card");
    const head = make("div", "wf-knowledge-head");
    head.append(make("h4", "", item.title), pill(item.enabled ? "启用" : "停用", item.enabled ? "success" : "muted"));
    const excerpt = String(item.text || "").replace(/\s+/g, " ").slice(0, 150);
    card.append(head, make("p", "", excerpt || "（无正文）"));
    const actions = make("div", "wf-card-actions");
    const edit = make("button", "wf-ghost", "编辑");
    edit.addEventListener("click", () => openKnowledgePanel(item));
    const remove = make("button", "wf-ghost is-danger", "删除");
    remove.addEventListener("click", () => {
      confirmDialog(`删除知识条目「${item.title}」？\n\n删除后，引用该集合的判定将不再检索这条规则。`, async () => {
        try {
          await request("", {}, { action: "delete_knowledge", id: item.id });
          toast("知识条目已删除");
          loadIntegrations();
        } catch (error) {
          toast(error.message, true);
        }
      });
    });
    actions.append(edit, remove);
    card.append(actions);
    return card;
  }

  function openConnectorPanel(item = null) {
    $("#knowledgePanel").hidden = true;
    $("#connectorPanel").hidden = false;
    $("#connectorFormTitle").textContent = item ? "编辑连接器" : "新增连接器";
    $("#connectorId").value = item?.id || "";
    $("#connectorName").value = item?.name || "";
    $("#connectorUrl").value = item?.url || "";
    $("#connectorTokenEnv").value = item?.token_env || "";
    $("#connectorEnabled").checked = item ? item.enabled : true;
    $("#connectorPanel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function openKnowledgePanel(item = null) {
    $("#connectorPanel").hidden = true;
    $("#knowledgePanel").hidden = false;
    $("#knowledgeFormTitle").textContent = item ? "编辑知识条目" : "新增知识条目";
    $("#knowledgeId").value = item?.id || "";
    $("#knowledgeCollection").value = item?.collection || "";
    $("#knowledgeTitle").value = item?.title || "";
    $("#knowledgeText").value = item?.text || "";
    $("#knowledgePanel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function loadIntegrations() {
    const connectors = $("#connectorList");
    const knowledge = $("#knowledgeList");
    connectors.replaceChildren(loadingState("正在读取连接器…"));
    knowledge.replaceChildren(loadingState("正在读取知识库…"));
    let result;
    try { result = await request("integrations"); }
    catch (error) {
      connectors.replaceChildren(errorState("连接器加载失败", error.message, () => loadIntegrations()));
      knowledge.replaceChildren(errorState("知识库加载失败", error.message, () => loadIntegrations()));
      return;
    }
    state.integrations = result;
    connectors.replaceChildren();
    if (!result.connectors.length) connectors.append(emptyState("还没有外部系统连接器", "新增一个只读接口，流程里的「第三方查询」节点就能核验出库单、库存等数据。", "⇄"));
    else for (const item of result.connectors) connectors.append(connectorCard(item));
    knowledge.replaceChildren();
    if (!result.knowledge.length) {
      knowledge.append(emptyState("知识库还是空的", "把业务规则、告警处置口径写进来，AI 判定时可以检索引用。", "▤"));
      return;
    }
    const groups = new Map();
    for (const item of result.knowledge) {
      if (!groups.has(item.collection)) groups.set(item.collection, []);
      groups.get(item.collection).push(item);
    }
    for (const [collection, items] of groups) {
      const section = make("section", "wf-knowledge-group");
      const head = make("div", "wf-knowledge-group-head");
      head.append(make("h4", "", collection), pill(`${items.length} 条`, "neutral"));
      const grid = make("div", "wf-knowledge-grid");
      for (const item of items) grid.append(knowledgeCard(item));
      section.append(head, grid);
      knowledge.append(section);
    }
  }

  function bindForm(selector, handler) {
    $(selector).addEventListener("submit", async (event) => {
      event.preventDefault();
      try { await handler(event); } catch (error) { toast(error.message, true); }
    });
  }

  function bindEvents() {
    setSampling("binding", 2);
    setSampling("bindMany", 2);
    for (const prefix of ["binding", "bindMany"]) {
      for (const suffix of ["Seconds", "Frames"]) {
        $(`#${prefix}Fps${suffix}`)?.addEventListener("input", () => readSampling(prefix));
        $(`#${prefix}Fps${suffix}`)?.addEventListener("change", () => readSampling(prefix));
      }
    }
    window.addEventListener("beforeunload", (event) => {
      if (!hasUnsavedChanges() && !bindingDirty()) return;
      event.preventDefault();
      event.returnValue = "";
    });
    $("#workflowSelect").addEventListener("change", async () => {
      const select = $("#workflowSelect");
      const workflow = state.bootstrap.workflows.find((item) => item.id === Number($("#workflowSelect").value));
      if (!workflow) return;
      if (hasUnsavedChanges() && !(await askConfirm("当前画布有未保存修改，切换流程会丢失这些修改。确定切换？"))) {
        select.value = String(state.current || "");
        return;
      }
      loadWorkflow(workflow);
    });
    $("#paletteSearch").addEventListener("input", renderPalette);
    $("#autoLayout").addEventListener("click", autoLayout);
    $("#advancedMode").addEventListener("change", (event) => setChainMode(event.currentTarget.checked));
    $("#chainValidate").addEventListener("click", () => validateWorkflow().catch((error) => toast(error.message, true)));
    $("#chainExport").addEventListener("click", exportWorkflowJson);
    $("#chainSaveAs").addEventListener("click", openSaveAsDialog);
    $("#chainSaveAsClose").addEventListener("click", closeSaveAsDialog);
    $("#chainSaveAsCancel").addEventListener("click", closeSaveAsDialog);
    $("#chainSaveAsDialog").addEventListener("click", (event) => {
      if (event.target === $("#chainSaveAsDialog")) closeSaveAsDialog();
    });
    $("#chainSaveAsForm").addEventListener("submit", (event) => {
      event.preventDefault();
      saveAsDraft().catch((error) => toast(error.message, true));
    });
    $("#chainNodePickerClose").addEventListener("click", closeChainPicker);
    $("#chainNodeSearch").addEventListener("input", renderChainNodePicker);
    document.addEventListener("pointerdown", (event) => {
      const picker = $("#chainNodePicker");
      if (picker && !picker.hidden && !event.target.closest("#chainNodePicker")
          && !event.target.closest(".wf-chain-plus")) closeChainPicker();
    });
    $("#editorMore").addEventListener("click", (event) => {
      event.stopPropagation();
      const menu = $("#editorMoreMenu");
      menu.hidden = !menu.hidden;
      $("#editorMore").setAttribute("aria-expanded", String(!menu.hidden));
    });
    document.addEventListener("click", (event) => {
      if (event.target.closest("#editorMoreMenu") || event.target.closest("#editorMore")) return;
      $("#editorMoreMenu").hidden = true;
      $("#editorMore").setAttribute("aria-expanded", "false");
    });
    $("#canvasStartClose").addEventListener("click", () => {
      $("#canvasStart").hidden = true;
      try { sessionStorage.setItem("chaoxi.workflow.startDismissed", "1"); } catch (_) {}
    });
    $("#canvasStartDetect").addEventListener("click", () => {
      $("#canvasStart").hidden = true;
      try { sessionStorage.setItem("chaoxi.workflow.startDismissed", "1"); } catch (_) {}
      addNode("detect");
    });
    $("#newWorkflow").addEventListener("click", async () => {
      if (hasUnsavedChanges() && !(await askConfirm("当前画布有未保存修改，新建流程会丢失这些修改。确定继续？"))) return;
      newGraph();
    });
    $("#saveWorkflow").addEventListener("click", () => saveDraft().catch((error) => toast(error.message, true)));
    $("#publishWorkflow").addEventListener("click", () => publishWorkflow().catch((error) => toast(error.message, true)));
    $("#debugWorkflow").addEventListener("click", () => setDebugOpen(!state.debug.open));
    $("#debugClose").addEventListener("click", () => setDebugOpen(false));
    const helpModal = $("#editorHelpModal");
    const setHelp = (open) => {
      helpModal.hidden = !open;
      if (open) $("#editorHelpClose").focus({ preventScroll: true });
    };
    $("#editorHelp").addEventListener("click", () => setHelp(true));
    $("#editorHelpClose").addEventListener("click", () => setHelp(false));
    $("#editorHelpDone").addEventListener("click", () => setHelp(false));
    helpModal.addEventListener("click", (event) => { if (event.target === helpModal) setHelp(false); });
    $("#debugSource").addEventListener("change", () => {
      const upload = $("#debugSource").value === "upload";
      $("#debugImageRow").hidden = !upload;
      $("#debugCameraRow").hidden = upload;
      if (!upload) {
        const image = $("#debugImagePreview");
        image.hidden = true;
        $("#debugPreviewEmpty").hidden = false;
        $("#debugPreviewEmpty").textContent = "点击「全流程运行」抓取摄像头当前画面";
      } else if (state.debug.previewUrl) {
        $("#debugImagePreview").hidden = false;
        $("#debugPreviewEmpty").hidden = true;
      }
    });
    $("#debugBinding").addEventListener("change", () => {
      const binding = state.debug.bindings.find((item) => String(item.id) === $("#debugBinding").value);
      if (binding) $("#debugCamera").value = String(binding.stream);
      state.debug.token = null;
      if (binding && !Object.keys(state.debug.geometry || {}).length) {
        state.debug.geometry = structuredClone(binding.geometry || {});
      }
      renderDebugGeometryTools();
      drawDebugBoxes();
    });
    $("#debugCamera").addEventListener("change", () => { state.debug.token = null; });
    $("#debugImage").addEventListener("change", () => {
      state.debug.token = null;
      const file = $("#debugImage").files[0];
      const image = $("#debugImagePreview");
      if (state.debug.previewUrl) URL.revokeObjectURL(state.debug.previewUrl);
      state.debug.previewUrl = "";
      if (!file) {
        image.removeAttribute("src");
        image.hidden = true;
        $("#debugPreviewEmpty").hidden = false;
        $("#debugPreviewEmpty").textContent = "尚未载入调试画面";
        return;
      }
      state.debug.previewUrl = URL.createObjectURL(file);
      image.src = state.debug.previewUrl;
      image.hidden = false;
      $("#debugPreviewEmpty").hidden = true;
      drawDebugBoxes();
    });
    $("#debugGeometrySlot").addEventListener("change", () => {
      const draw = state.debug.draw;
      draw.slot = $("#debugGeometrySlot").value || null;
      const meta = debugGeometrySlots().get(draw.slot);
      draw.shape = meta?.shape === "line" ? "line" : "polygon";
      draw.mode = draw.shape === "line" ? "line" : "rect";
      draw.points = [];
      draw.rectPending = null;
      draw.hover = null;
      draw.finished = false;
      updateDebugGeometryButtons();
      drawDebugBoxes();
    });
    $("#debugGeometryRect").addEventListener("click", () => setDebugDrawMode("rect"));
    $("#debugGeometryPolygon").addEventListener("click", () => setDebugDrawMode("polygon"));
    $("#debugGeometryLine").addEventListener("click", () => setDebugDrawMode("line"));
    $("#debugGeometryUndo").addEventListener("click", undoDebugPoint);
    $("#debugGeometryClear").addEventListener("click", clearDebugSlot);
    $("#debugBoxCanvas").addEventListener("click", debugGeometryClick);
    $("#debugBoxCanvas").addEventListener("mousemove", (event) => {
      const draw = state.debug.draw;
      if (!draw.slot || !draw.points.length) return;
      const point = debugCanvasPoint(event);
      if (!point) return;
      draw.hover = point;
      drawDebugBoxes();
    });
    $("#debugBoxCanvas").addEventListener("mouseleave", () => {
      state.debug.draw.hover = null;
      drawDebugBoxes();
    });
    $("#debugBoxCanvas").addEventListener("dblclick", (event) => {
      const draw = state.debug.draw;
      if (!draw.slot || draw.mode !== "polygon" || draw.points.length < 3) return;
      event.preventDefault();
      const last = draw.points[draw.points.length - 1];
      const previous = draw.points[draw.points.length - 2];
      if (last && previous && Math.abs(last[0] - previous[0]) < 0.002
          && Math.abs(last[1] - previous[1]) < 0.002) {
        draw.points.pop();
      }
      commitDebugShape();
      drawDebugBoxes();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || !state.debug.open) return;
      const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName) || event.target.isContentEditable;
      if (typing) return;
      const draw = state.debug.draw;
      if (!draw.slot || draw.mode !== "polygon" || draw.points.length < 3) return;
      event.preventDefault();
      commitDebugShape();
      drawDebugBoxes();
    });
    $("#debugRunAll").addEventListener("click", () => runDebug(null).catch((error) => toast(error.message, true)));
    $("#debugRunUntil").addEventListener("click", () => {
      if (!state.selected) return toast("请先在画布上点选一个节点，再运行「到选中节点」", true);
      return runDebug(state.selected).catch((error) => toast(error.message, true));
    });
    $("#debugRerun").addEventListener("click", () => runDebug(state.debug.result?.until || null)
      .catch((error) => toast(error.message, true)));
    window.addEventListener("resize", drawDebugBoxes);
    document.addEventListener("keydown", (event) => {
      const editorActive = $('.workflow-view[data-panel="editor"]').classList.contains("is-active");
      if (!editorActive) return;
      const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName) || event.target.isContentEditable;
      const modifier = event.ctrlKey || event.metaKey;
      if (modifier && event.key.toLowerCase() === "z" && !typing) {
        if (!state.undoStack.length && !state.lastDeletion) return;
        event.preventDefault();
        event.stopPropagation();
        undoDeletion();
        return;
      }
      if (event.key === "Escape" && !$("#chainNodePicker")?.hidden) {
        event.preventDefault();
        event.stopPropagation();
        closeChainPicker();
        return;
      }
      if (event.key === "Escape" && !$("#chainSaveAsDialog")?.hidden) {
        event.preventDefault();
        event.stopPropagation();
        closeSaveAsDialog();
        return;
      }
      if (!typing && (event.key === "Delete" || event.key === "Backspace") &&
          (state.selected || state.edgeSelected)) {
        event.preventDefault();
        event.stopPropagation();
        deleteSelected().catch((error) => toast(error.message, true));
      }
    }, true);
    $("#rollbackWorkflow").addEventListener("click", async () => {
      try {
        const result = await request("", {}, { action: "rollback", workflow: state.current, version: Number($("#versionSelect").value) });
        await refreshBootstrap(); loadWorkflow(state.bootstrap.workflows.find((item) => item.id === state.current));
        toast(`已切换运行版本 v${result.number}`);
      } catch (error) { toast(error.message, true); }
    });
    $("#rolloutWorkflow").addEventListener("click", async () => {
      if (!state.current || !$("#versionSelect").value) return toast("请选择流程版本", true);
      try {
        const result = await request("", {}, { action: "rollout", workflow: state.current,
          version: Number($("#versionSelect").value) });
        await refreshBootstrap();
        const fresh = state.bootstrap.workflows.find((item) => item.id === state.current);
        renderVersionSummary(fresh);
        populateBindingVersions(fresh);
        renderReleaseBanner(fresh);
        toast(`已更新 ${result.bindings} 条布控配置，已提交 ${result.reload_requested}/${result.streams} 路摄像头热更新`);
      } catch (error) { toast(error.message, true); }
    });
    $("#workflowReleaseApply").addEventListener("click", () => deployLatestVersion().catch((error) => toast(error.message, true)));
    $("#workflowReleaseDismiss").addEventListener("click", () => {
      const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
      const latest = latestVersion(workflow);
      state.releaseDismissed = latest?.number || 0;
      $("#workflowReleaseBanner").hidden = true;
    });
    $("#archiveWorkflow").addEventListener("click", () => {
      if (!state.current) return;
      confirmDialog("归档后会停止此流程的所有摄像头布控，是否继续？", async () => {
        try { await request("", {}, { action: "archive", id: state.current }); await refreshBootstrap(); newGraph(); toast("流程已归档"); }
        catch (error) { toast(error.message, true); }
      });
    });
    $("#deleteNode").addEventListener("click", () => deleteSelected().catch((error) => toast(error.message, true)));
    $("#triggerSummary").addEventListener("click", () => setTriggerPopover($("#triggerPopover").hidden));
    $("#triggerPopoverClose").addEventListener("click", () => setTriggerPopover(false));
    $("#addTimerTrigger").addEventListener("click", () => {
      setTriggerPopover(false);
      addNode("interval");
      toast("已添加定时触发；把它直接连到视觉大模型、采样或记录节点即可");
    });
    $("#triggerHelp").addEventListener("click", () => {
      setTriggerPopover(false);
      setHelp(true);
      requestAnimationFrame(() => $("#helpDualTrigger")?.scrollIntoView({ block: "center" }));
    });
    document.addEventListener("click", (event) => {
      if (event.target.closest("#triggerPopover") || event.target.closest("#triggerSummary")) return;
      setTriggerPopover(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !$("#triggerPopover")?.hidden) {
        event.stopPropagation();
        setTriggerPopover(false);
      }
    });
    $("#closeInspector").addEventListener("click", closeInspector);
    $("#togglePalette").addEventListener("click", togglePalette);
    $("#focusCanvas").addEventListener("click", toggleFocus);
    $("#zoomIn").addEventListener("click", () => flow && zoomCanvas(flow.zoom + flow.zoom_value));
    $("#zoomOut").addEventListener("click", () => flow && zoomCanvas(flow.zoom - flow.zoom_value));
    $("#zoomValue").addEventListener("click", () => flow && zoomCanvas(1));
    // Explicit "fit" may shrink further than automatic framing, but keep a
    // floor that still leaves ports and labels clickable on small screens.
    $("#fitCanvas").addEventListener("click", () => fitCanvas(.85));
    $("#overflowLeft").addEventListener("click", () => panToOverflow("left"));
    $("#overflowRight").addEventListener("click", () => panToOverflow("right"));
    $("#canvasOverflow").addEventListener("click", (event) => {
      if (event.target.closest("button")) return;
      autoLayout();
    });
    window.addEventListener("resize", () => {
      if (canvas.offsetParent !== null) updateOverflowHint();
    });
    $$(".workflow-tabs [data-view]").forEach((button) => button.addEventListener("click", () => selectView(button.dataset.view).catch((error) => toast(error.message, true))));
    $("#bindingStream").addEventListener("change", async (event) => {
      const select = event.currentTarget;
      const next = select.value;
      if (bindingDirty() && !(await askConfirm("当前布控表单有未保存修改，切换摄像头会丢失这些修改。确定继续？"))) {
        select.value = state.bindingStreamValue || "";
        return;
      }
      clearBindingState();
      state.bindingStreamValue = next;
      await loadBindings().catch((error) => toast(error.message, true));
      state.bindingVersionValue = $("#bindingVersion").value;
      markBindingSaved();
    });
    $("#bindingWorkflow").addEventListener("change", async (event) => {
      const select = event.currentTarget;
      const next = Number(select.value);
      const workflow = state.bootstrap.workflows.find((item) => item.id === next);
      if (!workflow) return;
      if (bindingDirty() && !(await askConfirm("当前布控表单有未保存修改，切换业务流程会丢失这些修改。确定继续？"))) {
        select.value = state.bindingWorkflowValue || "";
        return;
      }
      state.current = workflow.id;
      state.bindingWorkflowValue = String(workflow.id);
      clearBindingState();
      $("#workflowSelect").value = String(workflow.id);
      $("#workflowName").value = workflow.name;
      populateVersions(workflow);
      updateBindingNotice();
      await ensureBindingSlots().catch((error) => toast(error.message, true));
      activateFirstSlot();
      state.bindingVersionValue = $("#bindingVersion").value;
      markBindingSaved();
    });
    $("#bindingVersion").addEventListener("change", async (event) => {
      const select = event.currentTarget;
      const next = select.value;
      if ((Object.keys(state.bindingGeometry).length || Object.keys(state.bindingOverrides).length) &&
          !(await askConfirm("切换绑定版本会清空当前已绘制的区域和布控参数，确定继续？"))) {
        select.value = state.bindingVersionValue || "";
        return;
      }
      state.bindingVersionValue = next;
      state.bindingGraph = null;
      state.bindingGraphVersion = null;
      state.bindingOverrides = {};
      updateBindingVersionHint();
      await ensureBindingSlots().catch((error) => toast(error.message, true));
      activateFirstSlot();
    });
    $("#saveBinding").addEventListener("click", () => saveBinding().catch((error) => toast(error.message, true)));
    $("#loadBindings").addEventListener("click", () => loadBindings().catch((error) => toast(error.message, true)));
    $("#clearBinding").addEventListener("click", async () => {
      if (bindingDirty() && !(await askConfirm("当前布控有未保存修改，关闭后会丢失。确定继续？"))) return;
      closeBindingModal();
      await resetBindingForm();
    });
    $("#newBindingTop").addEventListener("click", async () => {
      if (bindingDirty() && !(await askConfirm("当前布控有未保存修改，新建布控会丢失这些修改。确定继续？"))) return;
      await resetBindingForm();
      await openBindingModal(null);
    });
    $("#bindManyOpen").addEventListener("click", async () => {
      $("#bindManyPanel").hidden = false;
      $("#bindManyResult").replaceChildren();
      renderChannelChecks("bindManyChannels", []);
      state.bindManySelected.clear();
      populateBindMany();
      await loadCameraOverview().catch(() => {});
      renderBindManyList();
      $("#bindManyPanel").scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
    $("#bindManyClose").addEventListener("click", () => {
      $("#bindManyPanel").hidden = true;
      $("#bindManyResult").replaceChildren();
    });
    $("#bindManyWorkflow").addEventListener("change", () => {
      state.bindManySelected.clear();
      populateBindManyVersions();
    });
    $("#bindManyVersion").addEventListener("change", () => {
      const select = $("#bindManyVersion");
      const row = (bindManyWorkflow()?.versions || []).find((item) => item.id === Number(select.value || 0));
      const hint = $("#bindManyHint");
      if (hint && row) {
        hint.textContent = `将固定使用 v${row.number}；之后发布新版本不会自动改变这些布控。`;
      }
    });
    $("#bindManySearch").addEventListener("input", () => renderBindManyList());
    $("#bindManyAll").addEventListener("click", () => {
      for (const camera of bindManyVisible()) {
        if (!camera.bound) state.bindManySelected.add(camera.id);
      }
      renderBindManyList();
    });
    $("#bindManyNone").addEventListener("click", () => {
      state.bindManySelected.clear();
      renderBindManyList();
    });
    $("#bindManySubmit").addEventListener("click", async () => {
      const workflow = bindManyWorkflow();
      const version = Number($("#bindManyVersion").value || 0);
      const streams = [...state.bindManySelected].filter((id) =>
        bindManyCameras().some((camera) => camera.id === id && !camera.bound));
      if (!workflow) { toast("请先选择要布控的业务流程", true); return; }
      if (!version) { toast("请选择可运行的流程版本", true); return; }
      if (!streams.length) { toast("请至少选择一路摄像头", true); return; }
      const button = $("#bindManySubmit");
      const label = button.textContent;
      button.disabled = true;
      button.textContent = `正在创建 ${streams.length} 路…`;
      try {
        const fps = readSampling("bindMany");
        if (fps === null) throw new Error("请填写有效的采样频率（每 X 秒 N 帧）");
        const channels = readChannelChecks("bindManyChannels");
        const result = await request("", {}, {
          action: "bind_many", workflow: workflow.id, version, streams,
          suffix: $("#bindManySuffix").value.trim(),
          fps,
          enabled: $("#bindManyEnabled").checked,
          channels: channels.length ? channels : undefined,
        });
        state.bindManySelected.clear();
        bindManyResult(result);
        await refreshBootstrap();
        await loadBindings();
        const created = (result.created || []).length;
        const skipped = (result.skipped || []).length;
        toast(`已创建 ${created} 路布控${skipped ? `，跳过 ${skipped} 路` : ""}`
          + (result.reload_requested ? "，已提交摄像头热更新" : ""), !created);
      } catch (error) {
        toast(error.message, true);
      } finally {
        button.disabled = false;
        button.textContent = label;
      }
    });
    $("#bindingFilterStream").addEventListener("change", () => {
      selectCamera(Number($("#bindingFilterStream").value || 0))
        .catch((error) => toast(error.message, true));
    });
    $("#bindingFilterStatus").addEventListener("change", () => renderBindings());
    $("#bindingSearch").addEventListener("input", () => renderBindings());
    $("#cameraSearch").addEventListener("input", (event) => {
      state.cameraSearch = event.target.value || "";
      renderCameraRail();
    });
    $("#cameraFilter").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-filter]");
      if (!button) return;
      state.cameraFilter = button.dataset.filter || "all";
      $("#cameraFilter").querySelectorAll("button[data-filter]").forEach((item) => {
        item.classList.toggle("is-active", item === button);
      });
      renderCameraRail();
    });
    $("#cameraNewBinding").addEventListener("click", async () => {
      if (bindingDirty() && !(await askConfirm("当前布控有未保存修改，新建布控会丢失这些修改。确定继续？"))) return;
      await resetBindingForm();
      await openBindingModal(null);
    });
    $("#bindingCamera").addEventListener("change", () => {
      switchBindingCamera(Number($("#bindingCamera").value || 0)).catch((error) => toast(error.message, true));
    });
    $("#bindingCameraRefresh").addEventListener("click", () => {
      const editor = state.geometryEditor;
      if (!editor?.camera) return;
      showGeometryError("正在重新连接摄像头…");
      loadGeometryVideo(editor).catch((error) => showGeometryError(error.message));
    });
    $("#bindingBulkClear").addEventListener("click", () => {
      state.bindingSelected.clear();
      renderBindings();
    });
    $("#bindingSelectAll").addEventListener("change", (event) => {
      state.bindingSelected.clear();
      if (event.target.checked) bindingVisibleRows().forEach((item) => state.bindingSelected.add(item.id));
      renderBindings();
    });
    $("#bindingBulkDelete").addEventListener("click", () => {
      const ids = [...state.bindingSelected];
      if (!ids.length) return;
      confirmDialog(`删除选中的 ${ids.length} 条布控？\n\n删除会立即停止对应画面分析，历史事件与告警保留，但删除后无法恢复。`, async () => {
        try {
          const result = await request("", {}, { action: "delete_bindings", ids });
          state.bindingSelected.clear();
          if (ids.includes(state.binding)) {
            state.binding = null;
            $("#bindingName").value = "";
          }
          await refreshBootstrap();
          await loadBindings();
          toast(`已删除 ${result.deleted} 条布控${result.reload_requested ? "，已提交热更新" : ""}`);
        } catch (error) { toast(error.message, true); }
      });
    });
    $("#bindingBulkDisable").addEventListener("click", () => {
      const ids = [...state.bindingSelected].filter((id) => state.bindings.find((item) => item.id === id)?.enabled);
      if (!ids.length) return;
      confirmDialog(`停用选中的 ${ids.length} 条布控？\n\n停用后对应画面不再执行这些流程，历史记录保留。`, async () => {
        try {
          const result = await request("", {}, { action: "disable_bindings", ids });
          state.bindingSelected.clear();
          await loadBindings();
          toast(`已停用 ${result.disabled} 条布控${result.reload_requested ? "，已提交热更新" : ""}`);
        } catch (error) { toast(error.message, true); }
      });
    });
    $("#bindingBulkEnable").addEventListener("click", () => {
      const ids = [...state.bindingSelected].filter((id) => !state.bindings.find((item) => item.id === id)?.enabled);
      if (!ids.length) return;
      confirmDialog(`启用选中的 ${ids.length} 条布控？\n\n启用后会重新接入对应画面并开始产生事件。`, async () => {
        try {
          const result = await request("", {}, { action: "enable_bindings", ids });
          state.bindingSelected.clear();
          await loadBindings();
          const missing = result.missing_slots || [];
          toast(`已启用 ${result.enabled} 条布控${missing.length ? `，${missing.length} 条仍需补画区域` : ""}`
            + (result.reload_requested ? "，已提交热更新" : ""), missing.length > 0);
        } catch (error) { toast(error.message, true); }
      });
    });
    $("#bindingModalClose").addEventListener("click", async () => {
      if (bindingDirty() && !(await askConfirm("当前布控有未保存修改，关闭后会丢失。确定继续？"))) return;
      closeBindingModal();
      await resetBindingForm();
    });
    $("#bindingTheater")?.addEventListener("click", () => {
      const dialog = $("#bindingModal .wf-binding-dialog");
      if (!dialog) return;
      const theater = dialog.classList.toggle("is-theater");
      const button = $("#bindingTheater");
      button.textContent = theater ? "⛶ 退出放大" : "⛶ 放大画面";
      button.setAttribute("aria-pressed", String(theater));
      requestAnimationFrame(() => {
        resizeGeometryCanvas();
        redrawGeometry();
      });
    });
    $("#geometryUndo").addEventListener("click", undoGeometryPoint);
    $("#geometryClear").addEventListener("click", clearGeometryPoints);
    $("#geometryFinish").addEventListener("click", finishGeometryPoints);
    $("#geometryModeRect").addEventListener("click", () => setGeometryMode("rect"));
    $("#geometryModePolygon").addEventListener("click", () => setGeometryMode("polygon"));
    $("#geometryModeLine").addEventListener("click", () => setGeometryMode("line"));
    $("#geometryCanvas").addEventListener("click", geometryClick);
    $("#geometryCanvas").addEventListener("mousemove", geometryMove);
    $("#geometryCanvas").addEventListener("mouseleave", () => {
      if (!state.geometryEditor) return;
      state.geometryEditor.hover = null;
      redrawGeometry();
    });
    document.addEventListener("keydown", async (event) => {
      if (event.key !== "Escape" || !state.geometryEditor) return;
      if (bindingDirty() && !(await askConfirm("当前布控有未保存修改，关闭后会丢失。确定继续？"))) return;
      closeBindingModal();
      await resetBindingForm();
    });
    $("#searchEvents").addEventListener("click", () => loadEvents(1).catch((error) => toast(error.message, true)));
    $("#exportEvents").addEventListener("click", () => {
      const query = eventFilters(1);
      delete query.page;
      delete query.size;
      const params = new URLSearchParams(Object.entries(query).filter(([, value]) => value));
      window.location.href = `/workflow/events/export?${params.toString()}`;
    });
    $("#eventDetailClose").addEventListener("click", () => { $("#eventDetailModal").hidden = true; });
    $("#eventDetailModal").addEventListener("click", (event) => {
      if (event.target === $("#eventDetailModal")) $("#eventDetailModal").hidden = true;
    });
    $("#eventImageClose")?.addEventListener("click", closeEventImageModal);
    $("#eventImageModal")?.addEventListener("click", (event) => {
      if (event.target === $("#eventImageModal")) closeEventImageModal();
    });
    for (const button of $$("#eventImageModalToggle [data-view], #eventDetailImageToggle [data-view]")) {
      button.addEventListener("click", () => setEventImageModalView(button.dataset.view));
    }
    $("#refreshEvents").addEventListener("click", () => loadEvents(state.eventPage).catch((error) => toast(error.message, true)));
    $("#resetEventFilters").addEventListener("click", () => {
      $("#eventStream").value = ""; $("#eventStatus").value = ""; $("#eventQuery").value = "";
      $("#eventFrom").value = ""; $("#eventTo").value = "";
      $$("#eventQuickRanges [data-range]").forEach((button) => button.classList.remove("is-active"));
      clearEventFocus();
      loadEvents(1).catch((error) => toast(error.message, true));
    });
    $$("#eventQuickRanges [data-range]").forEach((button) =>
      button.addEventListener("click", () => applyEventRange(button.dataset.range)));
    for (const id of ["eventFrom", "eventTo"]) {
      $(`#${id}`).addEventListener("change", () =>
        $$("#eventQuickRanges [data-range]").forEach((button) => button.classList.remove("is-active")));
    }
    for (const id of ["eventQuery", "eventFrom", "eventTo"]) {
      $(`#${id}`).addEventListener("keydown", (event) => {
        if (event.key === "Enter") { event.preventDefault(); loadEvents(1).catch((error) => toast(error.message, true)); }
      });
    }
    bindForm("#agentForm", async (event) => { event.preventDefault(); await askAgent(); });
    $$(".workflow-quick-questions [data-question]").forEach((button) => button.addEventListener("click", () => { $("#agentQuestion").value = button.dataset.question; askAgent(button.dataset.question).catch((error) => toast(error.message, true)); }));
    $("#agentExtras").addEventListener("click", (event) => {
      const button = event.target.closest("[data-question]");
      if (!button) return;
      $("#agentQuestion").value = button.dataset.question;
      askAgent(button.dataset.question).catch((error) => toast(error.message, true));
    });
    $("#clearAgentRecent").addEventListener("click", () => {
      try { localStorage.removeItem(AGENT_HISTORY_KEY); } catch { /* 隐私模式下忽略 */ }
      renderAgentHistory();
    });
    renderAgentHistory();
    $("#loadReports").addEventListener("click", () => loadReports().catch((error) => toast(error.message, true)));
    $("#newReportSchedule").addEventListener("click", () => openReportPanel());
    $("#closeReportPanel").addEventListener("click", () => { $("#reportFormPanel").hidden = true; });
    $("#saveReportSchedule").addEventListener("click", async () => {
      try { await request("", {}, { action: "schedule", id: $("#reportScheduleId").value ? Number($("#reportScheduleId").value) : null,
        name: $("#reportName").value, period: $("#reportPeriod").value,
        hour: Number($("#reportHour").value), stream: $("#reportStream").value ? Number($("#reportStream").value) : null,
        model: $("#reportModel").value ? Number($("#reportModel").value) : null });
        $("#reportFormPanel").hidden = true; $("#reportScheduleId").value = ""; toast("报告计划已保存"); await loadReports(); }
      catch (error) { toast(error.message, true); }
    });
    $("#clearReportSchedule").addEventListener("click", () => {
      $("#reportFormTitle").textContent = "新建报告计划";
      $("#reportScheduleId").value = ""; $("#reportName").value = ""; $("#reportPeriod").value = "daily";
      $("#reportHour").value = "8"; $("#reportStream").value = ""; $("#reportModel").value = "";
    });
    $("#loadSamples").addEventListener("click", () => loadSamples(1).catch((error) => toast(error.message, true)));
    $("#sampleDataset").addEventListener("change", () => loadSamples(1).catch((error) => toast(error.message, true)));
    $("#materializeSamples").addEventListener("click", async () => {
      const dataset = $("#sampleDataset").value;
      if (!dataset) return toast("请先选择数据集", true);
      const button = $("#materializeSamples");
      button.disabled = true;
      try {
        const result = await request("", {}, { action: "materialize_samples", dataset: Number(dataset) });
        toast(`已补写 ${result.materialized} 张样本到数据集目录`);
        await loadSamples(1);
      } catch (error) {
        toast(error.message, true);
      } finally {
        button.disabled = false;
      }
    });
    $("#toggleDatasetPanel").addEventListener("click", () => { $("#datasetPanel").hidden = !$("#datasetPanel").hidden; });
    $("#closeDatasetPanel").addEventListener("click", () => { $("#datasetPanel").hidden = true; });
    bindForm("#newDatasetForm", async () => {
      const result = await request("", {}, { action: "dataset", name: $("#newDatasetName").value,
        labels: $("#newDatasetLabels").value.split(",").map((item) => item.trim()).filter(Boolean) });
      toast(`数据集“${result.name}”已创建，检测类别会自动加入标签表`);
      await refreshBootstrap(); $("#sampleDataset").value = result.id;
      $("#newDatasetName").value = ""; $("#newDatasetLabels").value = "";
      await loadSamples(1);
    });
    $("#newConnector").addEventListener("click", () => openConnectorPanel());
    $("#closeConnectorPanel").addEventListener("click", () => { $("#connectorPanel").hidden = true; });
    $("#newKnowledge").addEventListener("click", () => openKnowledgePanel());
    $("#closeKnowledgePanel").addEventListener("click", () => { $("#knowledgePanel").hidden = true; });
    bindForm("#connectorForm", async () => {
      const result = await request("", {}, { action: "connector", id: Number($("#connectorId").value) || null,
        name: $("#connectorName").value, url: $("#connectorUrl").value, token_env: $("#connectorTokenEnv").value,
        enabled: $("#connectorEnabled").checked });
      $("#connectorPanel").hidden = true;
      toast(`连接器“${result.name}”已保存`); await loadIntegrations();
    });
    bindForm("#knowledgeForm", async () => {
      await request("", {}, { action: "knowledge", id: Number($("#knowledgeId").value) || null,
        collection: $("#knowledgeCollection").value, title: $("#knowledgeTitle").value, text: $("#knowledgeText").value });
      $("#knowledgePanel").hidden = true;
      toast("知识条目已保存"); await loadIntegrations();
    });
    $("#startTrial").addEventListener("click", () => runTrial().catch((error) => toast(error.message, true)));
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !$("#eventImageModal")?.hidden) { closeEventImageModal(); return; }
      if (event.key === "Escape" && !$("#eventDetailModal").hidden) { $("#eventDetailModal").hidden = true; return; }
      if (event.key === "Escape" && !$("#editorHelpModal").hidden) { $("#editorHelpModal").hidden = true; return; }
      const editorActive = $('.workflow-view[data-panel="editor"]').classList.contains("is-active");
      const modifier = event.ctrlKey || event.metaKey;
      if (modifier && event.key.toLowerCase() === "s" && editorActive) {
        event.preventDefault();
        saveDraft().catch((error) => toast(error.message, true));
        return;
      }
      if (modifier && event.key === "Enter" && editorActive && state.debug.open) {
        event.preventDefault();
        runDebug(event.shiftKey ? state.selected : null).catch((error) => toast(error.message, true));
        return;
      }
      const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName) || event.target.isContentEditable;
      if (modifier && event.key.toLowerCase() === "z" && editorActive && !typing) {
        event.preventDefault();
        undoDeletion();
        return;
      }
      if (event.key === "Escape") {
        if (!$("#chainNodePicker")?.hidden) closeChainPicker();
        else if (!$("#chainSaveAsDialog")?.hidden) closeSaveAsDialog();
        else if (flow?.connection) {
          flow.connectionCancel();
          clearConnectionFeedback();
          renderEditor();
        } else if ($(".workflow-editor-shell").classList.contains("is-focus")) toggleFocus();
        else if ($("#workflowInspector").classList.contains("is-open")) closeInspector();
        else if (!$("#editorMoreMenu").hidden) { $("#editorMoreMenu").hidden = true; $("#editorMore").setAttribute("aria-expanded", "false"); }
        return;
      }
      if (!editorActive || typing || !flow) return;
      if (event.key === "Delete" || event.key === "Backspace") {
        if (!state.selected && !state.edgeSelected) return;
        event.preventDefault();
        deleteSelected();
      } else if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        zoomCanvas(flow.zoom + flow.zoom_value);
      } else if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        zoomCanvas(flow.zoom - flow.zoom_value);
      } else if (event.key === "0") {
        event.preventDefault();
        zoomCanvas(1);
      } else if (event.key.toLowerCase() === "f") {
        event.preventDefault();
        fitCanvas(.85);
      }
    });
  }

  function fitCanvas(minScale = .85) {
    if (!flow) return;
    if (typeof minScale !== "number" || !Number.isFinite(minScale)) minScale = .85;
    const elements = [...canvas.querySelectorAll(".drawflow-node")];
    if (!elements.length) {
      flow.zoom = 1;
      flow.zoom_last_value = 1;
      flow.canvas_x = 0;
      flow.canvas_y = 0;
      flow.zoom_refresh();
      return;
    }
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const element of elements) {
      // Use the live drawflow node geometry: state.graph coordinates can be
      // stale after auto-layout, while these offsets are what users see.
      const x = parseFloat(element.style.left) || 0;
      const y = parseFloat(element.style.top) || 0;
      const width = element.offsetWidth || 232;
      const height = element.offsetHeight || 132;
      left = Math.min(left, x);
      top = Math.min(top, y);
      // Output port labels sit outside the node body; reserve room for them.
      right = Math.max(right, x + width + 96);
      bottom = Math.max(bottom, y + height);
    }
    const margin = 36;
    // The palette floats above the canvas; keep fitted content clear of it so
    // the first nodes are not hidden behind the node list.
    const palette = $(".workflow-palette");
    const paletteOpen = window.innerWidth >= 900 && palette && palette.offsetParent !== null;
    const insetLeft = paletteOpen ? Math.min(320, Math.round(rect.width * .42)) : 0;
    const availWidth = Math.max(240, rect.width - insetLeft);
    const fitted = Math.min(
      (availWidth - margin * 2) / Math.max(1, right - left),
      (rect.height - margin * 2) / Math.max(1, bottom - top));
    if (!Number.isFinite(fitted)) return;
    const scale = Math.max(minScale, Math.min(1.02, fitted));
    flow.zoom = scale;
    flow.zoom_last_value = scale;
    const contentWidth = (right - left) * scale;
    const contentHeight = (bottom - top) * scale;
    flow.canvas_x = contentWidth > availWidth - margin * 2
      ? insetLeft + margin - left * scale
      : insetLeft + (availWidth - contentWidth) / 2 - left * scale;
    flow.canvas_y = contentHeight > rect.height - margin * 2
      ? margin - top * scale
      : (rect.height - contentHeight) / 2 - top * scale;
    flow.zoom_refresh();
    updateOverflowHint();
  }

  function resetCanvasView() {
    if (!flow) return;
    const nodes = state.graph?.nodes || [];
    if (!nodes.length) {
      flow.zoom = 1;
      flow.zoom_last_value = 1;
      flow.canvas_x = 24;
      flow.canvas_y = 24;
      flow.zoom_refresh();
      return;
    }
    const rect = canvas.getBoundingClientRect();
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const item of nodes) {
      const element = canvas.querySelector(`[id="node-${nodeIdMap.get(item.id)}"]`);
      const width = element?.offsetWidth || 232;
      const height = element?.offsetHeight || 132;
      left = Math.min(left, item.x || 0);
      top = Math.min(top, item.y || 0);
      right = Math.max(right, (item.x || 0) + width);
      bottom = Math.max(bottom, (item.y || 0) + height);
    }
    const scale = .9;
    flow.zoom = scale;
    flow.zoom_last_value = scale;
    flow.canvas_x = 32 - left * scale;
    flow.canvas_y = Math.max(32, (rect.height - (bottom - top) * scale) / 2 - top * scale);
    flow.zoom_refresh();
    updateOverflowHint();
  }

  function autoLayout(silent = false) {
    if (!flow || !canEdit) return;
    state.lastDeletion = null;
    const nodes = state.graph?.nodes || [];
    if (nodes.length < 2) {
      if (!silent) toast("至少需要两个节点", true);
      return;
    }
    const byId = new Map(nodes.map((item) => [item.id, item]));
    const outgoing = new Map(nodes.map((item) => [item.id, []]));
    const indegree = new Map(nodes.map((item) => [item.id, 0]));
    for (const edge of state.graph.edges) {
      if (!byId.has(edge.source) || !byId.has(edge.target)) continue;
      outgoing.get(edge.source).push(edge.target);
      indegree.set(edge.target, (indegree.get(edge.target) || 0) + 1);
    }
    const level = new Map(nodes.map((item) => [item.id, 0]));
    const queue = nodes.filter((item) => !indegree.get(item.id)).map((item) => item.id);
    const seen = new Set(queue);
    for (let cursor = 0; cursor < queue.length; cursor += 1) {
      const current = queue[cursor];
      for (const target of outgoing.get(current) || []) {
        level.set(target, Math.max(level.get(target) || 0, (level.get(current) || 0) + 1));
        if (!seen.has(target)) { seen.add(target); queue.push(target); }
      }
    }
    for (const item of nodes) if (!seen.has(item.id)) level.set(item.id, 0);
    const rows = new Map();
    for (const item of nodes) {
      const column = level.get(item.id) || 0;
      if (!rows.has(column)) rows.set(column, []);
      rows.get(column).push(item);
    }
    const rect = canvas.getBoundingClientRect();
    // Keep the flow readable without forcing a 9-node chain off screen.  The
    // number of columns follows the available width; wrapping snakes back so
    // the connecting edge stays a short vertical hop instead of a long
    // diagonal across the canvas.
    // Reserve the floating palette width even when it is currently folded:
    // otherwise opening it after layout leaves the left-most trigger behind the
    // panel.  The extra space is cheap compared with a hidden entry node.
    const availableWidth = Math.max(360, rect.width - (window.innerWidth >= 900 ? 320 : 0));
    // 232px node + 48px breathing room (the port label lives inside the node,
    // so the spacing only has to clear the dots).  Keeping this inside the
    // fitted width means "自动整理" never leaves a node behind the inspector or
    // outside the viewport at the 85% readable floor.
    const maxColumns = Math.max(2, Math.min(7,
      Math.floor(((availableWidth - 72) / .85 - 268) / 280) + 1));
    // Preserve authored lanes (the usual event branch on one row, timer
    // branch on another) and wrap each lane independently.  Packing all
    // levels into one grid mixed unrelated branches and made dual-trigger
    // graphs look tangled even though every node was visible.
    const lanes = new Map();
    for (const item of nodes) {
      const key = Math.round(Number(item.y || 0) / 40);
      if (!lanes.has(key)) lanes.set(key, []);
      lanes.get(key).push(item);
    }
    const laneList = [...lanes.entries()].sort((left, right) => left[0] - right[0])
      .map((entry) => entry[1]);
    const useLanes = laneList.length >= 2 && laneList.length <= 6
      && laneList.filter((items) => items.length >= 2).length >= 2;
    if (useLanes) {
      let cursorY = 40;
      for (const items of laneList) {
        items.sort((left, right) => (level.get(left.id) || 0) - (level.get(right.id) || 0)
          || Number(left.x || 0) - Number(right.x || 0) || String(left.id).localeCompare(String(right.id)));
        const laneRows = Math.ceil(items.length / maxColumns);
        items.forEach((item, index) => {
          const wrap = Math.floor(index / maxColumns);
          const raw = index % maxColumns;
          const visualColumn = wrap % 2 === 0 ? raw : maxColumns - 1 - raw;
          item.x = 40 + visualColumn * 280;
          item.y = cursorY + wrap * 172;
        });
        cursorY += laneRows * 172 + 48;
      }
    } else {
      const ordered = [...rows.entries()].sort((left, right) => left[0] - right[0]);
      const columns = Math.max(1, Math.min(maxColumns, ordered.length));
      const wraps = new Map();
      for (const [column, items] of ordered) {
        const wrap = Math.floor(column / columns);
        wraps.set(wrap, Math.max(wraps.get(wrap) || 1, items.length));
      }
      const wrapBase = new Map();
      let cursorY = 40;
      for (const wrap of [...wraps.keys()].sort((left, right) => left - right)) {
        wrapBase.set(wrap, cursorY);
        cursorY += wraps.get(wrap) * 172 + 42;
      }
      for (const [column, items] of ordered) {
        const wrap = Math.floor(column / columns);
        const raw = column % columns;
        const visualColumn = wrap % 2 === 0 ? raw : columns - 1 - raw;
        items.forEach((item, index) => {
          item.x = 40 + visualColumn * 280;
          item.y = wrapBase.get(wrap) + index * 172;
        });
      }
    }
    renderEditor();
    fitCanvas();
    if (!silent) toast("已按连线关系整理节点");
  }

  // Older drafts and server-side templates are authored as one long row.
  // Wrapping them on open keeps every node reachable without asking the
  // operator to first discover the "自动整理" button.
  function needsWrapping(graph) {
    const nodes = graph?.nodes || [];
    if (nodes.length < 6) return false;
    const xs = new Set(nodes.map((item) => Math.round(Number(item.x || 0) / 40)));
    const ys = new Set(nodes.map((item) => Math.round(Number(item.y || 0) / 40)));
    return xs.size >= 6 && ys.size <= 2;
  }

  function zoomCanvas(target, clientX = null, clientY = null) {
    if (!flow) return;
    const previous = flow.zoom;
    const next = Math.max(flow.zoom_min, Math.min(flow.zoom_max, target));
    if (Math.abs(next - previous) < .0001) return;
    const rect = canvas.getBoundingClientRect();
    const pointX = (clientX ?? rect.left + rect.width / 2) - rect.left;
    const pointY = (clientY ?? rect.top + rect.height / 2) - rect.top;
    const flowX = (pointX - flow.canvas_x) / previous;
    const flowY = (pointY - flow.canvas_y) / previous;
    flow.zoom = next;
    flow.zoom_last_value = next;
    flow.canvas_x = pointX - flowX * next;
    flow.canvas_y = pointY - flowY * next;
    flow.zoom_refresh();
  }

  // Keep a small chip that tells users how many nodes are outside the current
  // viewport. Without it a 75% readable zoom looks like the flow is truncated.
  function updateOverflowHint() {
    const chip = $("#canvasOverflow");
    if (!chip || !flow) return;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
    let left = 0, right = 0, up = 0, down = 0;
    for (const element of canvas.querySelectorAll(".drawflow-node")) {
      const x = parseFloat(element.style.left) || 0;
      const y = parseFloat(element.style.top) || 0;
      const width = element.offsetWidth || 232;
      const height = element.offsetHeight || 132;
      const screenX = flow.canvas_x + x * flow.zoom;
      const screenY = flow.canvas_y + y * flow.zoom;
      const screenW = width * flow.zoom;
      const screenH = height * flow.zoom;
      if (screenX + screenW < 24) left += 1;
      else if (screenX > rect.width - 24) right += 1;
      else if (screenY + screenH < 12) up += 1;
      else if (screenY > rect.height - 12) down += 1;
    }
    const total = left + right + up + down;
    chip.hidden = total === 0;
    if (!total) return;
    const parts = [];
    if (left) parts.push(`左侧 ${left} 个`);
    if (right) parts.push(`右侧 ${right} 个`);
    if (up) parts.push(`上方 ${up} 个`);
    if (down) parts.push(`下方 ${down} 个`);
    $("#overflowText").textContent = `视口外 ${total} 个节点 · 点击自动整理`;
    $("#canvasOverflow").title = `视口外 ${total} 个节点（${parts.join(" · ")}）；点击按连线关系重新整理`;
    $("#overflowLeft").hidden = !left;
    $("#overflowRight").hidden = !right;
  }

  function panToOverflow(direction) {
    if (!flow) return;
    const rect = canvas.getBoundingClientRect();
    const nodes = [...canvas.querySelectorAll(".drawflow-node")].map((element) => {
      const x = parseFloat(element.style.left) || 0;
      const width = element.offsetWidth || 232;
      return { left: flow.canvas_x + x * flow.zoom, width: width * flow.zoom, x };
    });
    if (!nodes.length) return;
    if (direction === "right") {
      const target = nodes.filter((item) => item.left > rect.width - 24)
        .sort((a, b) => a.left - b.left)[0];
      if (!target) return;
      flow.canvas_x = 60 - target.x * flow.zoom;
    } else {
      const target = nodes.filter((item) => item.left + item.width < 24)
        .sort((a, b) => (b.left + b.width) - (a.left + a.width))[0];
      if (!target) return;
      flow.canvas_x = rect.width - 60 - (target.x * flow.zoom + target.width);
    }
    flow.zoom_refresh();
    updateOverflowHint();
  }

  function setDebugStatus(text, error = false) {
    const element = $("#debugStatus");
    element.textContent = text;
    element.style.color = error ? "#b42318" : "";
  }

  function setDebugOpen(open) {
    state.debug.open = open;
    const panel = $("#debugPanel");
    panel.classList.toggle("is-open", open);
    panel.setAttribute("aria-hidden", String(!open));
    $(".workflow-canvas-panel")?.classList.toggle("is-debugging", open);
    $("#debugWorkflow").classList.toggle("is-active", open);
    if (open) {
      if (!$(".workflow-editor-shell").classList.contains("is-palette-hidden")) setPaletteHidden(true, false);
      $("#canvasStart").hidden = true;
      loadDebugBindings().catch((error) => setDebugStatus(error.message, true));
      renderDebugGeometryTools();
      drawDebugBoxes();
      requestAnimationFrame(() => $("#debugRunAll")?.focus({ preventScroll: true }));
    }
  }

  function resetDebugState() {
    state.debug.token = null;
    state.debug.trace = [];
    state.debug.warnings = [];
    state.debug.selected = null;
    state.debug.result = null;
    state.debug.geometry = {};
    state.debug.draw = { slot: null, shape: "polygon", mode: "rect", points: [],
      rectPending: null, hover: null, finished: false };
    const image = $("#debugImagePreview");
    if (state.debug.previewUrl) URL.revokeObjectURL(state.debug.previewUrl);
    state.debug.previewUrl = "";
    image.removeAttribute("src");
    image.hidden = true;
    $("#debugPreviewEmpty").hidden = false;
    $("#debugPreviewEmpty").textContent = "尚未载入调试画面";
    $("#debugWarnings").hidden = true;
    setDebugStatus("上传一张图或抓取摄像头画面，逐步查看每个节点的输入输出。");
    renderDebugGeometryTools();
    renderDebugTimeline();
    renderDebugDetail();
    markDebugCanvas();
  }

  async function loadDebugBindings() {
    if (!state.current) return;
    const items = await request("debug_bindings", { workflow: state.current });
    state.debug.bindings = items;
    const bindingSelect = $("#debugBinding");
    const previous = bindingSelect.value;
    setOptions(bindingSelect, items,
      (item) => `${item.name} · ${item.stream_name} · v${item.version_number}`, "id", "不使用布控几何");
    if (previous && [...bindingSelect.options].some((item) => item.value === previous)) bindingSelect.value = previous;
    else if (items.length) bindingSelect.value = String(items[0].id);
    const cameraSelect = $("#debugCamera");
    const cameraPrevious = cameraSelect.value;
    setOptions(cameraSelect, state.bootstrap.resources.cameras,
      (item) => `${item.nickname || item.name}${item.analysis_enabled ? " · 分析中" : ""}`, "id", "选择摄像头");
    if (cameraPrevious && [...cameraSelect.options].some((item) => item.value === cameraPrevious)) {
      cameraSelect.value = cameraPrevious;
    } else if (bindingSelect.value) {
      const binding = items.find((item) => String(item.id) === bindingSelect.value);
      if (binding) cameraSelect.value = String(binding.stream);
    }
    const selected = items.find((item) => String(item.id) === bindingSelect.value);
    if (selected && !Object.keys(state.debug.geometry || {}).length) {
      state.debug.geometry = structuredClone(selected.geometry || {});
    }
    renderDebugGeometryTools();
    drawDebugBoxes();
  }

  function selectedDebugGeometry() {
    return state.debug.geometry || {};
  }

  function debugGeometrySlots() {
    return graphGeometrySlots(state.graph);
  }

  function debugSlotDisplay(name, shape) {
    const kind = shape === "line" ? "警戒线" : shape === "conflict" ? "同名槽位冲突" : "布控区域";
    return `${kind} · ${name || "未命名"}`;
  }

  function debugCanvasMetrics() {
    const image = $("#debugImagePreview");
    const canvas = $("#debugBoxCanvas");
    if (!image || !canvas) return null;
    const stage = image.parentElement;
    const rect = stage.getBoundingClientRect();
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(rect.width * ratio));
    canvas.height = Math.max(1, Math.round(rect.height * ratio));
    canvas.style.width = `${rect.width}px`;
    canvas.style.height = `${rect.height}px`;
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, rect.width, rect.height);
    if (!image.naturalWidth || image.hidden) {
      return { context, canvas, image, rect, drawWidth: 0, drawHeight: 0, offsetX: 0, offsetY: 0, scale: 1 };
    }
    const scale = Math.min(rect.width / image.naturalWidth, rect.height / image.naturalHeight);
    const drawWidth = image.naturalWidth * scale;
    const drawHeight = image.naturalHeight * scale;
    return { context, canvas, image, rect, drawWidth, drawHeight,
      offsetX: (rect.width - drawWidth) / 2, offsetY: (rect.height - drawHeight) / 2, scale };
  }

  function debugCanvasPoint(event) {
    const image = $("#debugImagePreview");
    const canvas = $("#debugBoxCanvas");
    if (!image?.naturalWidth || !canvas) return null;
    const rect = canvas.getBoundingClientRect();
    const scale = Math.min(rect.width / image.naturalWidth, rect.height / image.naturalHeight);
    const drawWidth = image.naturalWidth * scale;
    const drawHeight = image.naturalHeight * scale;
    const offsetX = (rect.width - drawWidth) / 2;
    const offsetY = (rect.height - drawHeight) / 2;
    const x = (event.clientX - rect.left - offsetX) / drawWidth;
    const y = (event.clientY - rect.top - offsetY) / drawHeight;
    if (x < 0 || x > 1 || y < 0 || y > 1) return null;
    return [Math.round(x * 1e6) / 1e6, Math.round(y * 1e6) / 1e6];
  }

  function updateDebugGeometryButtons() {
    const draw = state.debug.draw;
    for (const [mode, selector] of [["rect", "#debugGeometryRect"],
      ["polygon", "#debugGeometryPolygon"], ["line", "#debugGeometryLine"]]) {
      const button = $(selector);
      if (!button) continue;
      button.classList.toggle("is-active", draw.mode === mode);
      button.disabled = !draw.slot || (draw.shape === "line" ? mode !== "line" : mode === "line");
    }
    const undo = $("#debugGeometryUndo");
    if (undo) undo.disabled = !draw.slot;
    const clear = $("#debugGeometryClear");
    if (clear) clear.disabled = !draw.slot;
  }

  function renderDebugGeometryTools() {
    const root = $("#debugGeometryTools");
    if (!root) return;
    const slots = debugGeometrySlots();
    const select = $("#debugGeometrySlot");
    const actions = $("#debugGeometryActions");
    const hint = $("#debugGeometryHint");
    const note = $("#debugGeometryNote");
    root.hidden = false;
    if (!slots.size) {
      select.hidden = true;
      actions.hidden = true;
      note.hidden = true;
      hint.hidden = false;
      hint.textContent = "当前流程不需要区域/方向线";
      state.debug.draw.slot = null;
      state.debug.draw.shape = "polygon";
      updateDebugGeometryButtons();
      return;
    }
    select.hidden = false;
    actions.hidden = false;
    note.hidden = false;
    const previous = select.value;
    select.replaceChildren();
    for (const [name, meta] of slots.entries()) {
      const shape = meta.shape === "line" ? "line" : meta.shape === "polygon" ? "polygon" : "conflict";
      const item = document.createElement("option");
      item.value = name;
      item.dataset.shape = shape;
      item.disabled = shape === "conflict";
      item.textContent = debugSlotDisplay(name, shape);
      select.append(item);
    }
    const usable = [...select.options].filter((item) => !item.disabled);
    if (previous && usable.some((item) => item.value === previous)) select.value = previous;
    else if (usable.length) select.value = usable[0].value;
    if (!state.debug.draw.slot || !slots.has(state.debug.draw.slot)) {
      state.debug.draw.slot = select.value || null;
    }
    const meta = slots.get(state.debug.draw.slot);
    state.debug.draw.shape = meta?.shape === "line" ? "line" : "polygon";
    if (state.debug.draw.shape === "line") state.debug.draw.mode = "line";
    else if (state.debug.draw.mode === "line") state.debug.draw.mode = "rect";
    hint.hidden = false;
    hint.textContent = state.debug.draw.shape === "line"
      ? "当前：警戒线（方向线）" : "当前：布控区域（矩形或多边形）";
    updateDebugGeometryButtons();
  }

  function commitDebugShape() {
    const draw = state.debug.draw;
    if (!draw.slot || !geometryValid(draw.points, draw.shape)) return false;
    const shape = draw.points.map(([x, y]) => [Math.round(x * 1e6) / 1e6, Math.round(y * 1e6) / 1e6]);
    const shapes = slotShapes(state.debug.geometry[draw.slot]);
    shapes.push(shape);
    state.debug.geometry[draw.slot] = shapes.length === 1 ? shapes[0] : shapes;
    draw.points = [];
    draw.rectPending = null;
    draw.hover = null;
    draw.finished = false;
    return true;
  }

  function undoDebugPoint() {
    const draw = state.debug.draw;
    if (!draw.slot) return;
    if (draw.rectPending) {
      draw.rectPending = null;
      draw.points = [];
      draw.finished = false;
    } else if (draw.points.length) {
      draw.points.pop();
      draw.finished = false;
    } else {
      const shapes = slotShapes(state.debug.geometry[draw.slot]);
      shapes.pop();
      if (!shapes.length) delete state.debug.geometry[draw.slot];
      else state.debug.geometry[draw.slot] = shapes.length === 1 ? shapes[0] : shapes;
    }
    drawDebugBoxes();
  }

  function clearDebugSlot() {
    const draw = state.debug.draw;
    if (!draw.slot) return;
    delete state.debug.geometry[draw.slot];
    draw.points = [];
    draw.rectPending = null;
    draw.hover = null;
    draw.finished = false;
    drawDebugBoxes();
  }

  function setDebugDrawMode(mode) {
    const draw = state.debug.draw;
    if (!draw.slot) return;
    if ((draw.shape === "line") !== (mode === "line")) return;
    if (draw.mode !== mode) {
      draw.points = [];
      draw.rectPending = null;
      draw.hover = null;
      draw.finished = false;
    }
    draw.mode = mode;
    updateDebugGeometryButtons();
    drawDebugBoxes();
  }

  function debugGeometryClick(event) {
    const draw = state.debug.draw;
    if (!draw.slot || event.button !== 0) return;
    const point = debugCanvasPoint(event);
    if (!point) return;
    if (draw.mode === "line") {
      if (draw.points.length >= 2) draw.points = [];
      draw.points.push(point);
      if (draw.points.length === 2) commitDebugShape();
    } else if (draw.mode === "rect") {
      if (!draw.rectPending) {
        draw.rectPending = point;
        draw.points = [point];
        draw.finished = false;
      } else {
        const [x1, y1] = draw.rectPending;
        const [x2, y2] = point;
        draw.points = [
          [Math.min(x1, x2), Math.min(y1, y2)], [Math.max(x1, x2), Math.min(y1, y2)],
          [Math.max(x1, x2), Math.max(y1, y2)], [Math.min(x1, x2), Math.max(y1, y2)],
        ];
        draw.rectPending = null;
        commitDebugShape();
      }
    } else {
      draw.points.push(point);
      draw.finished = false;
    }
    drawDebugBoxes();
  }

  function drawDebugGeometry(context, metrics) {
    const { drawWidth, drawHeight, offsetX, offsetY } = metrics;
    const palette = ["#ff6d00", "#12b76a", "#7a5af8", "#2e90fa", "#f04438", "#0e9384"];
    let colorIndex = 0;
    const slots = debugGeometrySlots();
    const toPixels = (points) => points.map(([x, y]) => [offsetX + x * drawWidth, offsetY + y * drawHeight]);
    const label = (text, x, y, color) => {
      context.font = "11px sans-serif";
      const width = context.measureText(text).width;
      context.fillStyle = color;
      context.fillRect(x, Math.max(0, y - 15), width + 8, 15);
      context.fillStyle = "#fff";
      context.fillText(text, x + 4, Math.max(11, y - 4));
    };
    for (const [name, meta] of slots.entries()) {
      const color = palette[colorIndex % palette.length];
      colorIndex += 1;
      for (const shapePoints of slotShapes(state.debug.geometry[name])) {
        const points = toPixels(shapePoints);
        if (meta.shape === "line") {
          if (points.length < 2) continue;
          context.beginPath();
          context.moveTo(points[0][0], points[0][1]);
          context.lineTo(points[1][0], points[1][1]);
          context.strokeStyle = color;
          context.lineWidth = 2.5;
          context.stroke();
          const angle = Math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0]);
          context.beginPath();
          context.moveTo(points[1][0], points[1][1]);
          context.lineTo(points[1][0] - 10 * Math.cos(angle - 0.42), points[1][1] - 10 * Math.sin(angle - 0.42));
          context.lineTo(points[1][0] - 10 * Math.cos(angle + 0.42), points[1][1] - 10 * Math.sin(angle + 0.42));
          context.closePath();
          context.fillStyle = color;
          context.fill();
          label(debugSlotDisplay(name, "line"), points[0][0], points[0][1], color);
        } else {
          if (points.length < 3) continue;
          context.beginPath();
          context.moveTo(points[0][0], points[0][1]);
          for (const point of points.slice(1)) context.lineTo(point[0], point[1]);
          context.closePath();
          context.fillStyle = `${color}22`;
          context.fill();
          context.strokeStyle = color;
          context.lineWidth = 2;
          context.stroke();
          label(debugSlotDisplay(name, "polygon"), points[0][0], points[0][1], color);
        }
      }
    }
    const draw = state.debug.draw;
    if (!draw.slot) return;
    const points = toPixels(draw.points);
    if (draw.mode === "rect" && draw.rectPending && draw.hover) {
      const left = Math.min(draw.rectPending[0], draw.hover[0]) * drawWidth + offsetX;
      const top = Math.min(draw.rectPending[1], draw.hover[1]) * drawHeight + offsetY;
      const right = Math.max(draw.rectPending[0], draw.hover[0]) * drawWidth + offsetX;
      const bottom = Math.max(draw.rectPending[1], draw.hover[1]) * drawHeight + offsetY;
      context.setLineDash([6, 4]);
      context.strokeStyle = "#ff6d00";
      context.lineWidth = 1.5;
      context.strokeRect(left, top, right - left, bottom - top);
      context.setLineDash([]);
    }
    if (!points.length) return;
    context.strokeStyle = "#ff6d00";
    context.lineWidth = 2;
    context.beginPath();
    context.moveTo(points[0][0], points[0][1]);
    for (const point of points.slice(1)) context.lineTo(point[0], point[1]);
    if (draw.mode === "polygon" && draw.hover) {
      context.lineTo(offsetX + draw.hover[0] * drawWidth, offsetY + draw.hover[1] * drawHeight);
    }
    context.stroke();
    for (const point of points) {
      context.beginPath();
      context.arc(point[0], point[1], 4, 0, Math.PI * 2);
      context.fillStyle = "#fff";
      context.fill();
      context.strokeStyle = "#ff6d00";
      context.lineWidth = 1.5;
      context.stroke();
    }
  }

  function pathValue(value, path) {
    let current = value;
    for (const part of String(path || "").split(".")) {
      if (current && typeof current === "object" && part in current) current = current[part];
      else return undefined;
    }
    return current;
  }

  function pretty(value) {
    let text;
    try { text = JSON.stringify(value, null, 2); } catch (_) { text = String(value); }
    if (text == null) text = String(value);
    return text.length > 24000 ? text.slice(0, 24000) + "\n…（已截断）" : text;
  }

  function previewValue(value) {
    if (value === undefined) return "—";
    let text;
    try { text = typeof value === "string" ? value : JSON.stringify(value); } catch (_) { text = String(value); }
    if (text == null) text = "null";
    return text.length > 90 ? text.slice(0, 90) + "…" : text;
  }

  async function runDebug(until = null) {
    if (state.debug.running) return;
    if (!canEdit) return toast("只读账号不能运行调试", true);
    if (!state.graph?.nodes.length) return toast("先搭建流程再运行调试", true);
    if (until && !state.graph.nodes.some((item) => item.id === until)) {
      return toast("请先在画布上点选一个节点，再运行「到选中节点」", true);
    }
    const source = $("#debugSource").value;
    const file = $("#debugImage").files[0];
    if (source === "upload" && !file && !state.debug.token) {
      return toast("请选择一张调试图片", true);
    }
    const graph = cloneGraph(state.graph);
    state.debug.running = true;
    $("#debugRunAll").disabled = true;
    $("#debugRunUntil").disabled = true;
    $("#debugRerun").disabled = true;
    setDebugStatus("正在执行…");
    try {
      let response;
      if (source === "upload" && !file && state.debug.token) {
        response = await fetch("/workflow/debug", {
          method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
          body: JSON.stringify({ token: state.debug.token, graph, geometry: selectedDebugGeometry(),
            fps: Number($("#debugFps").value), until,
            live_vlm: $("#debugLiveVlm").checked, live_lookup: $("#debugLiveLookup").checked,
            probe_vlm: $("#debugProbeVlm").checked, force_timers: $("#debugForceTimers").checked }),
        });
      } else {
        const form = new FormData();
        form.set("graph", JSON.stringify(graph));
        form.set("geometry", JSON.stringify(selectedDebugGeometry()));
        form.set("fps", String(Number($("#debugFps").value)));
        form.set("live_vlm", $("#debugLiveVlm").checked ? "1" : "0");
        form.set("live_lookup", $("#debugLiveLookup").checked ? "1" : "0");
        form.set("probe_vlm", $("#debugProbeVlm").checked ? "1" : "0");
        form.set("force_timers", $("#debugForceTimers").checked ? "1" : "0");
        if (until) form.set("until", until);
        if (source === "camera") form.set("stream", $("#debugCamera").value);
        else form.set("image", file, file.name);
        response = await fetch("/workflow/debug", {
          method: "POST", credentials: "same-origin",
          headers: { "X-CSRFToken": csrf }, body: form,
        });
      }
      const payload = await response.json().catch(() => ({ ok: false, error: `HTTP ${response.status}` }));
      if (!response.ok || !payload.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      const result = payload.data;
      state.debug.token = result.token || state.debug.token;
      const image = $("#debugImagePreview");
      if (state.debug.previewUrl) URL.revokeObjectURL(state.debug.previewUrl);
      state.debug.previewUrl = "";
      image.src = `${result.image}?t=${Date.now()}`;
      image.hidden = false;
      $("#debugPreviewEmpty").hidden = true;
      image.onload = drawDebugBoxes;
      renderDebugResult(result);
    } catch (error) {
      setDebugStatus(error.message, true);
      toast(error.message, true);
      const match = String(error.message).match(/^([A-Za-z_][A-Za-z0-9_-]*)\s*·/);
      if (match && state.graph.nodes.some((item) => item.id === match[1])) {
        state.selected = match[1];
        state.inspectorError = { node: match[1], message: error.message };
        renderEditor();
        selectFlowNode(match[1]);
        renderInspector();
      }
    } finally {
      state.debug.running = false;
      $("#debugRunAll").disabled = false;
      $("#debugRunUntil").disabled = false;
      $("#debugRerun").disabled = false;
    }
  }

  function renderDebugResult(result) {
    state.debug.result = result;
    state.debug.trace = result.trace || [];
    state.debug.warnings = result.warnings || [];
    const failed = state.debug.trace.filter((item) => item.state === "error").length;
    setDebugStatus(`完成 · ${state.debug.trace.length} 个节点 · ${result.duration} ms`
      + (failed ? ` · ${failed} 个异常` : " · 全部成功"), failed > 0);
    const warningBox = $("#debugWarnings");
    warningBox.replaceChildren();
    const warnings = state.debug.warnings;
    warningBox.hidden = !warnings.length;
    if (warnings.length) {
      warningBox.append(make("span", "workflow-debug-warning-head", `运行提示 · ${warnings.length} 条`));
    }
    for (const warning of warnings.slice(0, 12)) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "workflow-debug-warning";
      const item = state.graph.nodes.find((node) => node.id === warning.node);
      row.textContent = item
        ? `${nodeTitle(item, state.bootstrap.nodes[item.type])}：${warning.message}`
        : `流程：${warning.message}`;
      row.addEventListener("click", () => {
        if (warning.node) selectDebugNode(warning.node);
      });
      warningBox.append(row);
    }
    renderDebugGeometryTools();
    renderDebugTimeline();
    markDebugCanvas();
    const target = result.until || result.failed?.[0] || state.debug.trace[0]?.node;
    if (target) selectDebugNode(target);
    drawDebugBoxes();
  }

  function renderDebugTimeline() {
    const root = $("#debugTimeline");
    root.replaceChildren();
    if (!state.debug.trace.length) {
      const empty = document.createElement("p");
      empty.className = "workflow-hint";
      empty.textContent = "运行后会在这里列出每个节点的执行结果。";
      root.append(empty);
      return;
    }
    state.debug.trace.forEach((stateItem, index) => {
      const item = state.graph.nodes.find((node) => node.id === stateItem.node);
      const button = document.createElement("button");
      button.type = "button";
      button.className = `workflow-debug-step is-${stateItem.state}`
        + (state.debug.selected === stateItem.node ? " is-selected" : "");
      const order = document.createElement("span");
      order.className = "workflow-debug-step-index";
      order.textContent = String(index + 1);
      const body = document.createElement("span");
      body.className = "workflow-debug-step-body";
      const title = document.createElement("strong");
      title.textContent = item ? nodeTitle(item, state.bootstrap.nodes[item.type]) : stateItem.type;
      const meta = document.createElement("small");
      const outputs = Object.values(stateItem.outputs || {}).reduce((sum, count) => sum + count, 0);
      meta.textContent = `${stateItem.state === "error" ? "异常" : stateItem.state === "skipped" ? "跳过" : "成功"}`
        + ` · 入 ${stateItem.input} · 出 ${outputs} · ${stateItem.ms} ms`;
      const summary = document.createElement("small");
      summary.className = "workflow-debug-step-summary";
      summary.textContent = `${debugTraceSummary(stateItem.inputs)} → ${debugTraceSummary(stateItem.detail)}`;
      summary.title = `${pretty(stateItem.inputs || {})}\n\n${pretty(stateItem.detail || {})}`;
      body.append(title, meta, summary);
      const reason = debugTraceReason(stateItem);
      if (reason) {
        const note = document.createElement("small");
        note.className = "workflow-debug-step-reason";
        note.textContent = reason;
        note.title = reason;
        body.append(note);
      }
      const status = document.createElement("span");
      status.className = "workflow-debug-step-status";
      status.textContent = stateItem.state === "error" ? "!" : stateItem.state === "skipped" ? "–" : "✓";
      button.append(order, body, status);
      button.addEventListener("click", () => selectDebugNode(stateItem.node));
      root.append(button);
    });
  }

  function selectDebugNode(id) {
    state.debug.selected = id;
    renderDebugTimeline();
    renderDebugDetail();
    markDebugCanvas();
    drawDebugBoxes();
  }

  function renderDebugDetail() {
    const root = $("#debugDetail");
    root.replaceChildren();
    const stateItem = debugTraceState(state.debug.selected);
    const item = state.graph.nodes.find((node) => node.id === state.debug.selected);
    if (!stateItem || !item) {
      const hint = document.createElement("p");
      hint.className = "workflow-hint";
      hint.textContent = "选择节点查看输入、输出和可映射字段。";
      root.append(hint);
      return;
    }
    const head = document.createElement("div");
    head.className = "workflow-debug-detail-head";
    const title = document.createElement("strong");
    title.textContent = `${nodeTitle(item, state.bootstrap.nodes[item.type])} · ${item.id}`;
    const open = document.createElement("button");
    open.type = "button";
    open.textContent = "在画布中编辑";
    open.addEventListener("click", () => {
      state.selected = item.id;
      selectFlowNode(item.id);
      renderInspector();
    });
    head.append(title, open);
    const runHere = document.createElement("button");
    runHere.type = "button";
    runHere.className = "workflow-debug-run-here";
    runHere.textContent = "运行到该节点";
    runHere.addEventListener("click", () => runDebug(item.id).catch((error) => toast(error.message, true)));
    const status = document.createElement("p");
    status.className = `workflow-debug-detail-status is-${stateItem.state}`;
    status.textContent = `${stateItem.state === "error" ? "异常" : stateItem.state === "skipped" ? "跳过" : "成功"}`
      + ` · ${stateItem.ms} ms · 输入 ${stateItem.input} 条`;
    root.append(head, runHere, status);
    const vision = debugOutputData(stateItem, "vision");
    const visionMode = item.type === "vlm" ? visionModeOf(item) : "";
    const visionFields = visionMode === "understand" || visionMode === "both"
      ? Object.keys(vision?.fields || {}) : [];
    const visionScenes = visionMode === "judge" || visionMode === "both"
      ? Object.keys(vision?.scenes || {}) : [];
    if (vision && item.type === "vlm" && (visionFields.length || visionScenes.length)) {
      const section = document.createElement("section");
      section.className = "workflow-vlm-import";
      const heading = document.createElement("strong");
      heading.textContent = vision.probe ? "大模型探索结果" : "大模型返回字段";
      const note = document.createElement("p");
      note.className = "workflow-hint";
      note.textContent = vision.probe
        ? "这是探索模式建议，导入后建议再跑一次确认字段稳定。"
        : "可以把本次返回的字段和场景固化为节点配置。";
      const summary = document.createElement("p");
      summary.className = "workflow-debug-vision-summary";
      summary.textContent = vision.summary || "";
      const list = document.createElement("p");
      list.className = "workflow-debug-vision-list";
      list.textContent = visionMode === "understand"
        ? `字段：${visionFields.join("、") || "无"}`
        : visionMode === "judge"
          ? `场景：${visionScenes.join("、") || "无"}`
          : `字段：${visionFields.join("、") || "无"} · 场景：${visionScenes.join("、") || "无"}`;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "wf-primary";
      button.textContent = "导入到该视觉节点";
      button.disabled = !canEdit;
      button.addEventListener("click", () => {
        importVisionSuggestion(item, vision);
        toast("已导入字段和场景，保存后会生效");
      });
      section.append(heading, note, summary, list, button);
      root.append(section);
    }
    const reason = debugTraceReason(stateItem);
    if (reason) {
      const error = document.createElement("pre");
      error.className = "workflow-debug-error";
      error.textContent = reason;
      root.append(error);
    }
    for (const [label, value] of [["输入", stateItem.inputs], ["输出", stateItem.detail]]) {
      if (!value || !Object.keys(value).length) continue;
      const section = document.createElement("section");
      section.className = "workflow-debug-json";
      const heading = document.createElement("h3");
      heading.textContent = label;
      section.append(heading);
      for (const [port, packets] of Object.entries(value)) {
        const sub = document.createElement("h4");
        const info = label === "输出" ? outputPortInfo(item, port) : null;
        sub.textContent = info ? `输出 ${info.index} · ${info.label}（${port}）` : port;
        const pre = document.createElement("pre");
        pre.textContent = pretty(packets);
        section.append(sub, pre);
      }
      root.append(section);
    }
    const paths = debugOutputPaths(stateItem);
    if (paths.length) {
      const section = document.createElement("section");
      section.className = "workflow-debug-paths";
      const heading = document.createElement("h3");
      heading.textContent = `可映射字段 · ${paths.length}`;
      section.append(heading);
      const first = Object.values(stateItem.detail || {})[0]?.[0];
      for (const path of paths.slice(0, 60)) {
        const row = document.createElement("div");
        row.className = "workflow-debug-path";
        const code = document.createElement("code");
        code.textContent = prettyPath(path);
        code.title = path;
        const sample = document.createElement("span");
        sample.textContent = previewValue(pathValue(first, path));
        const copy = document.createElement("button");
        copy.type = "button";
        copy.textContent = "复制";
        copy.addEventListener("click", async () => {
          try { await navigator.clipboard.writeText(path); toast(`已复制 ${path}`); }
          catch (_) { toast(path); }
        });
        row.append(code, sample, copy);
        section.append(row);
      }
      root.append(section);
    }
  }

  function debugBoxesFor(stateItem) {
    const boxes = [];
    for (const packets of Object.values(stateItem?.detail || {})) {
      for (const packet of packets || []) {
        for (const item of packet.objects || []) {
          if (Array.isArray(item.box)) boxes.push({ box: item.box, label: `${item.label || "目标"} ${item.score ?? ""}` });
        }
        if (packet.fact?.box) boxes.push({ box: packet.fact.box, label: `${packet.fact.label || packet.fact.kind || "事件"}` });
      }
    }
    return boxes;
  }

  function drawDebugBoxes() {
    const metrics = debugCanvasMetrics();
    if (!metrics) return;
    const { context, drawWidth, drawHeight, offsetX, offsetY } = metrics;
    if (!drawWidth || !drawHeight) return;
    drawDebugGeometry(context, metrics);
    const stateItem = debugTraceState(state.debug.selected);
    if (!stateItem || !state.debug.result) return;
    const sx = drawWidth / state.debug.result.width;
    const sy = drawHeight / state.debug.result.height;
    context.lineWidth = 2;
    const boxes = debugBoxesFor(stateItem);
    const labelled = new Set([...boxes]
      .sort((a, b) => (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]) -
        (a.box[2] - a.box[0]) * (a.box[3] - a.box[1]))
      .slice(0, 4));
    for (const item of boxes) {
      const [left, top, right, bottom] = item.box;
      context.strokeStyle = "#ff6d00";
      context.fillStyle = "rgba(255,109,0,.12)";
      context.fillRect(offsetX + left * sx, offsetY + top * sy, (right - left) * sx, (bottom - top) * sy);
      context.strokeRect(offsetX + left * sx, offsetY + top * sy, (right - left) * sx, (bottom - top) * sy);
      if (!labelled.has(item)) continue;
      context.font = "12px sans-serif";
      context.fillStyle = "#fff";
      const text = item.label.slice(0, 32);
      const metrics = context.measureText(text);
      context.fillStyle = "#ff6d00";
      context.fillRect(offsetX + left * sx, Math.max(0, offsetY + top * sy - 18), metrics.width + 8, 18);
      context.fillStyle = "#fff";
      context.fillText(text, offsetX + left * sx + 4, Math.max(12, offsetY + top * sy - 5));
    }
  }

  function markDebugCanvas() {
    if (!flow) return;
    canvas.querySelectorAll(".drawflow-node").forEach((element) => {
      element.classList.remove("is-debug-ok", "is-debug-error", "is-debug-skipped", "is-debug-current");
    });
    for (const item of state.debug.trace) {
      const flowId = nodeIdMap.get(item.node);
      const element = flowId && canvas.querySelector(`[id="node-${flowId}"]`);
      if (!element) continue;
      element.classList.add(item.state === "error" ? "is-debug-error"
        : item.state === "skipped" ? "is-debug-skipped" : "is-debug-ok");
      if (item.node === state.debug.selected) element.classList.add("is-debug-current");
    }
    for (const element of $$("#workflowChainTrack .wf-chain-node")) {
      element.classList.remove("is-debug-ok", "is-debug-error", "is-debug-skipped", "is-debug-current");
      const trace = state.debug.trace.find((entry) => entry.node === element.dataset.nodeId);
      if (!trace) continue;
      element.classList.add(trace.state === "error" ? "is-debug-error"
        : trace.state === "skipped" ? "is-debug-skipped" : "is-debug-ok");
      if (trace.node === state.debug.selected) element.classList.add("is-debug-current");
    }
  }

  async function runTrial() {
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    const file = $("#trialFile").files[0];
    if (!workflow?.active_version) throw new Error("请先发布流程");
    if (!file) throw new Error("请选择短视频");
    if (file.size > 48 * 1024 * 1024) throw new Error("视频不能超过 48 MiB");
    if (!$("#bindingVersion").value) $("#bindingVersion").value = String(workflow.active_version);
    await ensureBindingSlots();
    const missing = [...state.bindingSlots]
      .filter(([name, meta]) => meta.required && !slotGeometryValid(state.bindingGeometry[name], meta.shape))
      .map(([name]) => name);
    if (missing.length) throw new Error(`演练前请先绘制必需槽位：${missing.join("、")}`);
    $("#trialProgress").textContent = "上传并排队中…";
    const form = new FormData();
    form.set("workflow", String(workflow.id)); form.set("fps", String(Number($("#trialFps").value)));
    form.set("geometry", JSON.stringify(state.bindingGeometry));
    form.set("overrides", JSON.stringify(state.bindingOverrides));
    form.set("video", file, file.name);
    const response = await fetch("/workflow/trial", { method: "POST", credentials: "same-origin",
      headers: { "X-CSRFToken": csrf }, body: form });
    const resultData = await response.json().catch(() => ({ ok: false, error: `HTTP ${response.status}` }));
    if (!response.ok || !resultData.ok) throw new Error(resultData.error || `HTTP ${response.status}`);
    const result = resultData.data;
    $("#trialProgress").textContent = `演练 ${result.id} 已排队`;
    clearInterval(state.trialTimer);
    state.trialTimer = setInterval(async () => {
      try {
        const status = await request("trial", { id: result.id });
        $("#trialProgress").textContent = `演练状态：${status.status}${status.error ? ` · ${status.error}` : ""}`;
        if (status.status === "done") { clearInterval(state.trialTimer); renderTrial(status.result); }
        if (status.status === "failed") clearInterval(state.trialTimer);
      } catch (error) { clearInterval(state.trialTimer); toast(error.message, true); }
    }, 1000);
  }

  function renderTrial(result) {
    const root = $("#trialResult"); root.replaceChildren();
    const heading = document.createElement("p"); heading.textContent = `${result.frames} 个采样帧 · 视频 ${result.duration}s · 无生产副作用`;
    const table = document.createElement("table"); table.className = "workflow-trace-table";
    const header = document.createElement("tr"); header.innerHTML = "<th>帧</th><th>时间</th><th>执行轨迹</th>"; table.append(header);
    for (const sample of result.samples.slice(0, 90)) {
      const tr = document.createElement("tr"); const a = document.createElement("td"); a.textContent = sample.frame;
      const b = document.createElement("td"); b.textContent = sample.at;
      const c = document.createElement("td"); const pre = document.createElement("pre"); pre.textContent = JSON.stringify({ trace: sample.trace, outputs: sample.outputs }, null, 2); c.append(pre);
      tr.append(a, b, c); table.append(tr);
    }
    root.append(heading, table);
  }

  // ===== AI 布控：按摄像头归一的列表 + 弹窗编辑 =====
  function cameraLabel(camera) {
    return camera?.nickname || camera?.name || `#${camera?.id || ""}`;
  }

  function cameraForRow(streamId) {
    return (state.bootstrap?.resources?.cameras || [])
      .find((camera) => Number(camera.id) === Number(streamId)) || null;
  }

  function workflowForBinding(item) {
    return (state.bootstrap?.workflows || []).find((workflow) => workflow.id === item.workflow_id)
      || (state.bootstrap?.workflows || []).find((workflow) => workflow.id === item.workflow)
      || null;
  }

  function bindingActiveVersionNumber(item) {
    const workflow = workflowForBinding(item);
    const active = (workflow?.versions || []).find((version) => version.id === workflow.active_version);
    if (active) return active.number;
    return Number(item.latest_number || item.version_number || 0);
  }

  function bindingBehind(item) {
    return Number(item.version_number || 0) < bindingActiveVersionNumber(item);
  }

  function bindingHasProblem(item) {
    return Boolean((item.problems || []).length);
  }

  function bindingStatus(item) {
    if (bindingHasProblem(item)) return { key: "broken", label: "版本异常", tone: "danger" };
    if (!item.enabled) return { key: "disabled", label: "已停用", tone: "muted" };
    if ((item.missing_slots || []).length) return { key: "missing", label: "待补区域", tone: "warn" };
    if (item.observing) return { key: "enabled", label: "正常观测", tone: "ok" };
    return { key: "enabled", label: "未观测", tone: "warn" };
  }

  function selectedCameraId() {
    return Number($("#bindingStream")?.value || $("#bindingFilterStream")?.value || 0);
  }

  function cameraRows() {
    const bound = new Map((state.cameraOverview || []).map((row) => [Number(row.stream_id), row]));
    const rows = (state.bootstrap?.resources?.cameras || []).map((camera) => ({
      stream_id: Number(camera.id),
      stream_name: camera.nickname || camera.name || `#${camera.id}`,
      code: camera.name || "",
      analysis: Boolean(camera.analysis_enabled),
      bindings: 0, enabled: 0, missing: 0, broken: 0, unobserved: 0,
      health: "", workflows: [], last_event: null,
      ...(bound.get(Number(camera.id)) || {}),
    }));
    for (const row of bound.values()) {
      if (!rows.some((camera) => camera.stream_id === Number(row.stream_id))) {
        rows.push({ analysis: true, ...row });
      }
    }
    return rows.sort((left, right) => {
      if (Boolean(right.bindings) !== Boolean(left.bindings)) return right.bindings ? 1 : -1;
      return String(left.stream_name || "").localeCompare(String(right.stream_name || ""), "zh-CN");
    });
  }

  function cameraMatches(camera) {
    const filter = state.cameraFilter || "all";
    if (filter === "bound" && !camera.bindings) return false;
    if (filter === "unbound" && camera.bindings) return false;
    if (filter === "issue" && !(camera.broken || camera.missing || camera.unobserved
        || (camera.bindings && !camera.enabled))) return false;
    const search = (state.cameraSearch || "").trim().toLowerCase();
    return !search || `${camera.stream_name} ${camera.code} ${camera.stream_id}`.toLowerCase().includes(search);
  }

  function bindingVisibleRows() {
    const stream = selectedCameraId();
    const status = $("#bindingFilterStatus")?.value || "";
    const search = ($("#bindingSearch")?.value || "").trim().toLowerCase();
    return (state.bindings || []).filter((item) => {
      if (stream && Number(item.stream_id) !== stream) return false;
      if (status && bindingStatus(item).key !== status) return false;
      if (!search) return true;
      const workflow = workflowForBinding(item);
      return `${item.name} ${item.workflow_name || ""} ${workflow?.name || ""} ${item.stream_name || ""}`
        .toLowerCase().includes(search);
    }).sort((left, right) => Number(left.id) - Number(right.id));
  }

  function syncCameraSelects(cameras, selected) {
    for (const id of ["bindingStream", "bindingFilterStream"]) {
      const select = $(`#${id}`);
      if (!select) continue;
      select.replaceChildren();
      for (const camera of cameras) {
        const opt = document.createElement("option");
        opt.value = String(camera.stream_id);
        opt.textContent = camera.stream_name || `#${camera.stream_id}`;
        select.append(opt);
      }
      select.value = selected ? String(selected) : "";
    }
  }

  async function loadCameraOverview() {
    const data = await request("overview");
    state.cameraOverview = data.cameras || [];
    state.cameraTotal = Number(data.camera_total || 0);
    return data;
  }

  async function loadBindings(options = {}) {
    const body = $("#bindingList");
    if (body && !(state.bindings || []).length) {
      body.innerHTML = '<div class="wf-bind-loading">正在加载布控…</div>';
    }
    let data;
    try {
      data = await request("overview");
    } catch (error) {
      if (body) {
        body.innerHTML = `<div class="wf-bind-loading is-error"><strong>布控加载失败</strong>${escape(error.message)}</div>`;
      }
      return;
    }
    state.bindingOverview = data;
    state.cameraOverview = data.cameras || [];
    state.cameraTotal = Number(data.camera_total || 0);
    state.bindings = (data.bindings || []).map((item) => ({ ...item }));
    const ids = new Set(state.bindings.map((item) => item.id));
    for (const id of [...state.bindingSelected]) if (!ids.has(id)) state.bindingSelected.delete(id);

    const cameras = cameraRows();
    let selected = Number(options.selected || 0);
    if (!selected && state.bindingCameraTouched) selected = selectedCameraId();
    if (!selected || !cameras.some((camera) => camera.stream_id === selected)) {
      selected = cameras.find((camera) => camera.bindings)?.stream_id
        || cameras[0]?.stream_id || 0;
    }
    syncCameraSelects(cameras, selected);
    renderBindingOverview();
    renderCameraRail();
    renderCameraDetail();
    renderBindings();
    renderBindingUpgradeBanner();
  }

  async function selectCamera(streamId) {
    const id = Number(streamId || 0);
    if (!id) return false;
    state.bindingCameraTouched = true;
    if (id === selectedCameraId()) {
      renderCameraRail();
      renderCameraDetail();
      renderBindings();
      return true;
    }
    if (bindingDirty() && !(await askConfirm("切换摄像头会丢弃当前未保存的布控修改，确定继续？"))) {
      return false;
    }
    $("#bindingStream").value = String(id);
    if ($("#bindingFilterStream")) $("#bindingFilterStream").value = String(id);
    clearBindingState();
    await loadBindings({ selected: id });
    return true;
  }

  function renderCameraRail() {
    const root = $("#cameraOverview");
    if (!root) return;
    const rows = cameraRows();
    const visible = rows.filter(cameraMatches);
    const selected = selectedCameraId();
    const counter = $("#cameraFilterCount");
    if (counter) counter.textContent = rows.length ? `${visible.length}/${rows.length} 路` : "";
    const summary = $("#cameraRailSummary");
    if (summary) {
      const bound = rows.filter((camera) => camera.bindings).length;
      const enabled = rows.reduce((sum, camera) => sum + Number(camera.enabled || 0), 0);
      summary.textContent = `共 ${rows.length} 路 · ${bound} 路已布控 · ${enabled} 条启用`;
    }
    root.replaceChildren();
    if (!visible.length) {
      root.append(emptyState(rows.length ? "没有匹配的摄像头" : "还没有摄像头",
        rows.length ? "换个筛选条件或清空搜索词。" : "先到「视频管理」添加摄像头，再回来布控。", "◎"));
      return;
    }
    for (const camera of visible) {
      const tile = make("button", `wf-camera-row${camera.bindings ? "" : " is-unbound"}`);
      tile.type = "button";
      tile.dataset.stream = String(camera.stream_id);
      tile.classList.toggle("is-active", camera.stream_id === selected);
      const issue = Boolean(camera.broken || camera.missing || camera.unobserved);
      const dot = make("span", `wf-camera-row-dot${camera.bindings ? (camera.enabled ? " is-live" : " is-off") : ""}${issue ? " is-issue" : ""}`);
      dot.setAttribute("aria-hidden", "true");
      const main = make("span", "wf-camera-row-main");
      main.append(make("strong", "", camera.stream_name || `#${camera.stream_id}`));
      const meta = [];
      if (camera.code) meta.push(camera.code);
      if (!camera.bindings) {
        meta.push(camera.analysis ? "分析已开启" : "未布控");
      } else {
        meta.push(`${camera.enabled}/${camera.bindings} 条启用`);
        if (camera.broken) meta.push(`${camera.broken} 条版本异常`);
        else if (camera.missing) meta.push(`缺 ${camera.missing} 个区域`);
        else if (camera.unobserved) meta.push("未观测");
        else meta.push("配置完整");
      }
      main.append(make("small", "", meta.join(" · ")));
      tile.append(dot, main);
      tile.append(make("span", `wf-camera-row-badge${issue ? " is-issue" : ""}${camera.bindings ? "" : " is-unbound"}`,
        camera.bindings ? `${camera.enabled}/${camera.bindings}` : "＋"));
      tile.title = (camera.workflows || []).join("、") || camera.code || camera.stream_name || "";
      tile.addEventListener("click", () => {
        selectCamera(camera.stream_id).catch((error) => toast(error.message, true));
      });
      root.append(tile);
    }
  }

  function renderCameraDetail() {
    const camera = cameraRows().find((row) => row.stream_id === selectedCameraId()) || null;
    const name = $("#cameraDetailName");
    const meta = $("#cameraDetailMeta");
    const dot = $("#cameraDetailDot");
    const create = $("#cameraNewBinding");
    if (name) name.textContent = camera ? (camera.stream_name || `#${camera.stream_id}`) : "选择一路摄像头";
    if (dot) {
      dot.className = "wf-camera-dot"
        + (camera?.bindings ? (camera.enabled ? " is-live" : " is-off") : "")
        + (camera?.broken || camera?.missing ? " is-issue" : "");
    }
    if (meta) {
      if (!camera) {
        meta.textContent = "从左侧选择摄像头，查看已绑定流程和运行状态。";
      } else {
        const parts = [];
        if (camera.code) parts.push(`设备 ${camera.code}`);
        if (!camera.bindings) {
          parts.push("尚未布控");
        } else {
          parts.push(`${camera.bindings} 条布控 · ${camera.enabled} 条启用`);
          if (camera.last_event) parts.push(`最近事件 ${shortTime(camera.last_event)}`);
        }
        const issues = [];
        if (camera.broken) issues.push(`${camera.broken} 条版本异常`);
        if (camera.missing) issues.push(`${camera.missing} 条缺区域`);
        if (camera.unobserved && camera.health && camera.health !== "ok") issues.push(healthLabel(camera.health));
        if (issues.length) parts.push(issues.join(" · "));
        meta.textContent = parts.join(" · ");
      }
    }
    const link = $("#cameraLiveLink");
    if (link) {
      link.hidden = !camera;
      link.href = camera ? `/stream/live?stream_id=${camera.stream_id}` : "#";
    }
    if (create) create.disabled = !camera || !canEdit;
  }

  function renderBindingOverview() {
    const root = $("#bindingOverview");
    if (!root) return;
    const rows = state.bindings || [];
    const boundCameras = new Set(rows.map((item) => Number(item.stream_id)));
    const enabled = rows.filter((item) => item.enabled).length;
    const ok = rows.filter((item) => bindingStatus(item).key === "enabled" && item.observing).length;
    const missing = rows.filter((item) => (item.missing_slots || []).length).length;
    const broken = rows.filter((item) => bindingHasProblem(item)).length;
    const unobserved = rows.filter((item) => item.enabled && !item.observing
      && !bindingHasProblem(item) && !(item.missing_slots || []).length).length;
    const items = [
      ["摄像头", `${boundCameras.size}`, `共 ${state.cameraTotal || 0} 路`, ""],
      ["布控总数", `${rows.length}`, `${enabled} 条启用`, ""],
      ["正常观测", `${ok}`, "运行时正常", "is-ok"],
      ["待补区域", `${missing}`, "未绘制槽位", missing ? "is-warn" : ""],
      ["版本异常", `${broken}`, "需要处理", broken ? "is-danger" : ""],
      ["未观测", `${unobserved}`, "已启用但无画面", unobserved ? "is-warn" : ""],
    ];
    root.replaceChildren();
    for (const [label, value, sub, tone] of items) {
      const card = make("div", "wf-ov-item");
      card.append(make("span", "wf-ov-label", label),
        make("strong", `wf-ov-value ${tone}`.trim(), value),
        make("span", "wf-ov-sub", sub));
      root.append(card);
    }
  }

  function renderBindings() {
    const body = $("#bindingList");
    if (!body) return;
    const rows = bindingVisibleRows();
    const camera = cameraRows().find((item) => item.stream_id === selectedCameraId());
    body.replaceChildren();
    const empty = $("#bindingEmpty");
    if (empty) {
      empty.hidden = rows.length > 0;
      if (!rows.length) {
        const all = (state.bindings || []).filter((item) => Number(item.stream_id) === selectedCameraId());
        empty.innerHTML = all.length
          ? "<strong>没有匹配的布控</strong>换个状态或搜索词试试。"
          : camera
            ? `<strong>${escape(camera.stream_name || "这路摄像头")}还没有布控</strong>点击右上角「为此摄像头添加布控」，选择流程并绘制区域。`
            : "<strong>还没有布控</strong>点击右上角「添加布控」，选择摄像头并绘制区域。";
      }
    }
    for (const item of rows) {
      const status = bindingStatus(item);
      const workflow = workflowForBinding(item);
      const latest = bindingActiveVersionNumber(item);
      const behind = bindingBehind(item);
      const missing = item.missing_slots || [];
      const card = make("article", "wf-binding-card");
      card.classList.toggle("is-selected", state.bindingSelected.has(item.id));
      card.dataset.binding = String(item.id);

      const head = make("header", "wf-binding-card-head");
      if (canEdit) {
        const label = make("label", "wf-binding-check");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = state.bindingSelected.has(item.id);
        input.setAttribute("aria-label", `选择布控 ${item.name}`);
        input.addEventListener("change", () => {
          if (input.checked) state.bindingSelected.add(item.id);
          else state.bindingSelected.delete(item.id);
          card.classList.toggle("is-selected", input.checked);
          renderBindingBulk();
        });
        label.append(input);
        head.append(label);
      }
      const title = make("div", "wf-binding-card-title");
      title.append(make("h4", "", item.name || `布控 ${item.id}`),
        make("span", `wf-bind-tag is-${status.tone}`, status.label));
      head.append(title);
      const actions = make("div", "wf-binding-card-actions");
      const edit = make("button", "wf-ghost", missing.length ? "补画区域" : "编辑区域");
      edit.type = "button";
      edit.addEventListener("click", () => openBindingModal(item.id).catch((error) => toast(error.message, true)));
      actions.append(edit);
      const copy = make("button", "wf-ghost", "复制区域");
      copy.type = "button";
      copy.disabled = !canEdit;
      copy.addEventListener("click", () => openCopyGeometry(card, item).catch((error) => toast(error.message, true)));
      actions.append(copy);
      if (behind) {
        const upgrade = make("button", "wf-ghost wf-upgrade", `升级 v${latest}`);
        upgrade.type = "button";
        upgrade.disabled = !canEdit;
        upgrade.addEventListener("click", async () => {
          const target = (workflow?.versions || []).find((version) => version.number === latest);
          if (!target) return toast("找不到可升级的版本", true);
          upgrade.disabled = true;
          try {
            const result = await request("", {}, { action: "upgrade_binding", id: item.id, version: target.id });
            await refreshBootstrap();
            await loadBindings();
            toast(`「${item.name}」已升级到 v${result.version_number}`
              + (result.missing_slots?.length ? `，仍需补画 ${result.missing_slots.join("、")}` : "")
              + (result.reload_requested ? "，已提交热更新" : ""), Boolean(result.missing_slots?.length));
          } catch (error) {
            upgrade.disabled = false;
            toast(error.message, true);
          }
        });
        actions.append(upgrade);
      }
      const toggle = make("button", `wf-ghost${item.enabled ? " is-danger" : " is-primary-ghost"}`,
        item.enabled ? "停用" : "启用");
      toggle.type = "button";
      toggle.disabled = !canEdit;
      toggle.addEventListener("click", () => {
        const run = async () => {
          toggle.disabled = true;
          try {
            if (item.enabled) {
              const result = await request("", {}, { action: "unbind", id: item.id });
              toast(result.reload_requested ? "已停用布控，已提交热更新" : "已停用布控");
            } else {
              const result = await request("", {}, {
                action: "bind", id: item.id, workflow: item.workflow_id, version: item.version_id,
                stream: item.stream_id, name: item.name, fps: item.fps, enabled: true,
                geometry: item.geometry || {}, overrides: item.overrides || {},
              });
              toast(`已启用布控${result.missing_slots?.length ? `，仍需补画 ${result.missing_slots.join("、")}` : ""}`,
                Boolean(result.missing_slots?.length));
            }
            await loadBindings();
          } catch (error) {
            toggle.disabled = false;
            toast(error.message, true);
          }
        };
        if (!item.enabled) { run(); return; }
        confirmDialog(`停用布控「${item.name}」？\n\n停用后这路画面不再执行该流程，也不会产生事件和告警；历史记录保留。`, run);
      });
      actions.append(toggle);
      const remove = make("button", "wf-ghost is-danger", "删除");
      remove.type = "button";
      remove.disabled = !canEdit;
      remove.addEventListener("click", () => {
        confirmDialog(`删除布控「${item.name}」？\n\n该布控会立即停止接收视频，历史事件保留，但删除后无法恢复。`, async () => {
          try {
            const result = await request("", {}, { action: "delete_binding", id: item.id });
            state.bindingSelected.delete(item.id);
            if (state.binding === item.id) state.binding = null;
            await loadBindings();
            toast(`已删除布控「${item.name}」${result.reload_requested ? "，已提交热更新" : ""}`);
          } catch (error) { toast(error.message, true); }
        });
      });
      actions.append(remove);
      head.append(actions);
      card.append(head);

      const meta = make("div", "wf-binding-card-meta");
      meta.append(make("span", "wf-bind-tag is-muted", item.workflow_name || workflow?.name || "未命名流程"));
      meta.append(make("span", `wf-bind-tag${status.key === "broken" ? " is-danger" : " is-muted"}`,
        `v${item.version_number || "?"}`));
      meta.append(make("span", "wf-bind-tag is-muted",
        formatSamplingRate(item.fps)));
      const channelCount = (item.notification_channel_ids || []).length;
      if (channelCount) {
        meta.append(make("span", "wf-bind-tag is-muted", `渠道 ${channelCount} 个`));
      }
      if (missing.length) {
        meta.append(make("span", "wf-bind-tag is-warn", `缺 ${missing.length} 个区域`));
      } else if (Number(item.geometry_slots || 0) > 0) {
        meta.append(make("span", "wf-bind-tag is-ok", `${item.geometry_slots} 个已画`));
      } else {
        meta.append(make("span", "wf-bind-tag is-muted", "无需区域"));
      }
      if (behind) meta.append(make("span", "wf-bind-tag is-warn", `可升级 v${latest}`));
      card.append(meta);

      if (missing.length) {
        card.append(make("p", "wf-binding-missing",
          `待补区域：${missing.join("、")} · 未绘制的节点在这条布控里会自动跳过`));
      }
      if (item.problems?.length) {
        const warning = make("p", "wf-binding-blocked",
          `该已发布版本存在配置异常，运行时会拒绝相关节点：${item.problems[0]}`
          + (item.problems.length > 1 ? ` 等 ${item.problems.length} 项` : ""));
        warning.title = item.problems.join("；");
        card.append(warning);
      }
      if (!item.enabled) {
        card.append(make("p", "wf-binding-stopped", "已停用：当前不分析画面、不产生事件，历史事件保留。"));
      } else if (!item.observing) {
        card.append(make("p", "wf-binding-stopped",
          item.runtime_health && item.runtime_health !== "ok"
            ? `运行状态：${healthLabel(item.runtime_health)}` : "等待分析进程接入画面…"));
      }
      const foot = make("footer", "wf-binding-card-foot");
      foot.append(make("span", "", `最近更新 ${item.updated ? shortTime(item.updated) : "—"}`));
      foot.append(make("span", "", `布控 #${item.id}`));
      card.append(foot);
      body.append(card);
    }
    const count = $("#bindingCount");
    if (count) {
      const enabled = state.bindings.filter((item) => item.enabled).length;
      const missing = state.bindings.filter((item) => (item.missing_slots || []).length).length;
      count.textContent = `共 ${state.bindings.length} 条布控 · ${enabled} 条启用`
        + (missing ? ` · ${missing} 条待补区域` : "");
    }
    renderBindingBulk(rows);
  }

  function renderBindingBulk(rows = bindingVisibleRows()) {
    const selected = [...state.bindingSelected].filter((id) => state.bindings.some((item) => item.id === id));
    const count = $("#bindingBulkCount");
    if (count) count.textContent = selected.length ? `已选 ${selected.length} 条` : "未选择";
    const clear = $("#bindingBulkClear");
    if (clear) clear.hidden = !selected.length;
    const enable = $("#bindingBulkEnable");
    const disable = $("#bindingBulkDisable");
    const remove = $("#bindingBulkDelete");
    const selectedRows = selected.map((id) => state.bindings.find((item) => item.id === id)).filter(Boolean);
    if (enable) enable.disabled = !canEdit || !selectedRows.some((item) => !item.enabled);
    if (disable) disable.disabled = !canEdit || !selectedRows.some((item) => item.enabled);
    if (remove) remove.disabled = !canEdit || !selectedRows.length;
    const checkbox = $("#bindingSelectAll");
    if (checkbox) {
      const visibleIds = rows.map((item) => item.id);
      const selectedVisible = visibleIds.filter((id) => state.bindingSelected.has(id));
      checkbox.checked = visibleIds.length > 0 && selectedVisible.length === visibleIds.length;
      checkbox.indeterminate = selectedVisible.length > 0 && selectedVisible.length < visibleIds.length;
    }
  }

  function renderBindingUpgradeBanner() {
    const banner = $("#bindingUpgradeBanner");
    if (!banner) return;
    const stale = (state.bindings || []).filter((item) => bindingBehind(item));
    if (!stale.length) {
      banner.hidden = true;
      banner.replaceChildren();
      return;
    }
    const text = make("span", "", `${stale.length} 条布控仍在旧版本，不会自动升级。`);
    const apply = make("button", "", "全部升级到最新");
    apply.disabled = !canEdit;
    apply.addEventListener("click", async () => {
      apply.disabled = true;
      try {
        let upgraded = 0, streams = 0, reloaded = 0;
        const byWorkflow = new Map();
        for (const item of stale) {
          const workflow = workflowForBinding(item);
          const latest = (workflow?.versions || [])
            .find((version) => version.number === bindingActiveVersionNumber(item));
          if (latest) byWorkflow.set(item.workflow_id, latest.id);
        }
        for (const [workflowId, versionId] of byWorkflow) {
          const result = await request("", {}, { action: "rollout", workflow: workflowId, version: versionId });
          upgraded += result.bindings;
          streams += result.streams;
          reloaded += result.reload_requested;
        }
        await refreshBootstrap();
        await loadBindings();
        toast(`已升级 ${upgraded} 条布控，已提交 ${reloaded}/${streams} 路摄像头热更新`);
      } catch (error) {
        apply.disabled = false;
        toast(error.message, true);
      }
    });
    banner.replaceChildren(text, apply);
    banner.hidden = false;
  }

  function updateBindingFormMode() {
    const title = $("#bindingFormTitle");
    const hint = $("#bindingFormHint");
    const reset = $("#clearBinding");
    if (!title || !hint) return;
    const cameraId = Number($("#bindingCamera")?.value || $("#bindingStream")?.value || 0);
    const camera = cameraForRow(cameraId);
    const cameraName = camera ? cameraLabel(camera) : (cameraId ? `摄像头 #${cameraId}` : "");
    const current = state.bindings.find((item) => item.id === state.binding);
    if (current) {
      title.textContent = `编辑布控：${current.name}${cameraName ? ` · ${cameraName}` : ""}`;
      hint.textContent = "保存会更新这条布控并热更新摄像头，不会新建重复布控。";
    } else {
      title.textContent = cameraName ? `添加布控 · ${cameraName}` : "添加布控";
      hint.textContent = "一个摄像头可以绑定多条流程；每条布控独立设置区域、方向线和采样帧率。";
    }
    if (reset) reset.textContent = "取消";
  }

  function cameraForBinding() {
    const id = Number($("#bindingCamera")?.value || $("#bindingStream")?.value || 0);
    return (state.bootstrap?.resources?.cameras || [])
      .find((item) => Number(item.id) === id) || null;
  }

  async function switchBindingCamera(streamId) {
    if (!streamId) return;
    if (bindingDirty() && !(await askConfirm("切换摄像头会应用当前编辑中的区域到新的摄像头，确定继续？"))) {
      $("#bindingCamera").value = state.bindingStreamValue || "";
      return;
    }
    $("#bindingStream").value = String(streamId);
    const editor = state.geometryEditor;
    if (editor) destroyGeometryPlayer(editor);
    const camera = cameraForRow(streamId);
    if (!camera) {
      showGeometryError("摄像头不存在或无权访问");
      return;
    }
    state.geometryEditor = {
      slot: null, shape: "polygon", index: null, camera, seq: 0, player: null,
      natural: { w: 0, h: 0 }, points: [], mode: "rect", rectPending: null,
      finished: false, hover: null, timer: null, videoTimer: null, error: "",
    };
    const canvas = $("#geometryCanvas");
    canvas.width = Math.max(1, Math.round(canvas.clientWidth || 640));
    canvas.height = Math.max(1, Math.round(canvas.clientHeight || 360));
    resetGeometryPlayerHost();
    $("#geometryPlaceholder").hidden = false;
    $("#geometryPlaceholder").textContent = "正在连接摄像头…";
    updateGeometryTools();
    renderSlotTabs();
    loadGeometryVideo(state.geometryEditor).catch((error) => showGeometryError(error.message));
    updateBindingFormMode();
    state.bindingStreamValue = String(streamId);
    updateBindingVersionHint();
  }

  function renderChannelChecks(containerId, selectedIds) {
    const root = document.getElementById(containerId);
    if (!root) return;
    const channels = state.bootstrap?.resources?.notification_channel || [];
    const selected = new Set((selectedIds || []).map((value) => Number(value)));
    root.replaceChildren();
    if (!channels.length) {
      root.append(make("p", "wf-channel-empty", "还没有通知渠道，请先到「通知设置」新增。"));
      return;
    }
    for (const channel of channels) {
      const label = make("label", "wf-channel-check");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = String(channel.id);
      box.dataset.channelId = String(channel.id);
      box.checked = selected.has(Number(channel.id));
      const caption = channel.channel_type ? ` · ${channel.channel_type}` : "";
      const name = make("span", "", `${channel.name || `#${channel.id}`}${caption}`);
      name.title = "勾选后，该摄像头的告警会推送到这个渠道";
      label.append(box, name);
      root.append(label);
    }
  }

  function readChannelChecks(containerId) {
    const root = document.getElementById(containerId);
    if (!root) return [];
    return [...root.querySelectorAll('input[type="checkbox"][data-channel-id]')]
      .filter((box) => box.checked)
      .map((box) => Number(box.dataset.channelId))
      .filter((value) => Number.isInteger(value) && value > 0);
  }

  async function openBindingModal(bindingId = null) {
    let binding = null;
    if (bindingId) {
      binding = state.bindings.find((item) => item.id === bindingId) || null;
      if (binding) {
        try {
          const rows = await request("binding", { stream: binding.stream_id });
          binding = rows.find((item) => item.id === bindingId) || binding;
        } catch (error) {
          toast(`读取布控详情失败：${error.message}`, true);
        }
      }
    }
    if (bindingId && !binding) {
      toast("布控不存在或已删除", true);
      return;
    }
    const selectedFilter = Number($("#bindingFilterStream").value || 0);
    const cameraId = binding?.stream_id || selectedFilter
      || Number($("#bindingCamera").value || 0)
      || Number(state.bootstrap.resources.cameras[0]?.id || 0);
    if (!cameraId) return toast("请先添加摄像头", true);
    const camera = cameraForRow(cameraId);
    if (!camera) return toast("摄像头不存在或无权访问", true);
    $("#bindingCamera").value = String(cameraId);
    $("#bindingStream").value = String(cameraId);
    state.binding = binding ? binding.id : null;
    state.bindingGeometry = structuredClone(binding?.geometry || {});
    state.bindingOverrides = structuredClone(binding?.overrides || {});
    const workflow = (binding && (state.bootstrap.workflows.find((item) => item.id === binding.workflow_id)
      || state.bootstrap.workflows.find((item) => item.id === binding.workflow)))
      || state.bootstrap.workflows.find((item) => item.id === state.current)
      || state.bootstrap.workflows[0];
    if (workflow) {
      state.current = workflow.id;
      $("#bindingWorkflow").value = String(workflow.id);
      populateBindingVersions(workflow);
      const version = binding?.version_id || binding?.version || workflow.active_version;
      if (version) $("#bindingVersion").value = String(version);
    }
    $("#bindingName").value = binding?.name || "";
    setSampling("binding", binding?.fps || 2);
    $("#bindingEnabled").checked = binding ? Boolean(binding.enabled) : true;
    renderChannelChecks("bindingChannels", binding?.notification_channel_ids
      || camera?.notification_channel_ids || []);
    updateBindingFormMode();
    updateBindingVersionHint();
    $("#geometryMessage").textContent = "";
    $("#geometryMessage").className = "workflow-hint";
    $("#geometryPlaceholder").hidden = false;
    $("#geometryPlaceholder").textContent = "正在连接摄像头…";
    $("#bindingModal").classList.add("is-open");
    $("#bindingModal").setAttribute("aria-hidden", "false");
    document.documentElement.classList.add("wf-binding-modal-open");
    const editor = {
      slot: null, shape: "polygon", index: null, camera, seq: 0, player: null,
      natural: { w: 0, h: 0 }, points: [], mode: "rect", rectPending: null,
      finished: false, hover: null, timer: null, videoTimer: null, error: "",
    };
    state.geometryEditor = editor;
    const canvas = $("#geometryCanvas");
    canvas.width = Math.max(1, Math.round(canvas.clientWidth || 640));
    canvas.height = Math.max(1, Math.round(canvas.clientHeight || 360));
    resetGeometryPlayerHost();
    updateGeometryTools();
    renderSlotTabs();
    loadGeometryVideo(editor).catch((error) => showGeometryError(error.message));
    ensureBindingSlots()
      .then(() => activateFirstSlot())
      .catch((error) => showGeometryError(error.message));
    state.bindingStreamValue = String(cameraId);
    state.bindingWorkflowValue = workflow ? String(workflow.id) : "";
    state.bindingVersionValue = $("#bindingVersion").value;
    markBindingSaved();
  }

  function clearBindingState() {
    state.binding = null;
    state.bindingGeometry = {};
    state.bindingOverrides = {};
    state.bindingGraph = null;
    state.bindingGraphVersion = null;
    $("#bindingName").value = "";
    setSampling("binding", 2);
    $("#bindingEnabled").checked = true;
    renderChannelChecks("bindingChannels", []);
    updateBindingFormMode();
    updateBindingVersionHint();
  }

  async function saveBinding() {
    const workflow = state.bootstrap.workflows.find((item) => item.id === state.current);
    if (!workflow) throw new Error("请先保存并发布流程版本");
    const version = Number($("#bindingVersion").value || workflow.active_version || 0);
    if (!version) throw new Error("请先发布一个流程版本");
    const stream = Number($("#bindingStream").value || $("#bindingCamera").value || 0);
    if (!stream) throw new Error("请选择摄像头");
    await ensureBindingSlots();
    // 兼容旧弹窗的习惯：画完直接点「保存布控」就应该落盘，不需要先点
    // 「保存当前图形」。这里把当前编辑器里的图形提交到槽位后再统一校验。
    const editor = state.geometryEditor;
    if (editor?.rectPending) {
      throw new Error("矩形还没画完：请在画面上点击对角点");
    }
    if (editor?.slot && editor.points.length) {
      if (!geometryValid(editor.points, editor.shape)) {
        throw new Error(editor.shape === "line"
          ? "方向线还没画完：请点击两个不同的端点"
          : "区域还没画完：至少需要三个不重合的点");
      }
      commitEditorGeometry();
      editor.finished = true;
    }
    const geometry = {};
    const missing = [];
    for (const [name, meta] of state.bindingSlots) {
      const points = state.bindingGeometry[name];
      if (slotGeometryValid(points, meta.shape)) geometry[name] = points;
      else if (meta.required) missing.push(name);
    }
    const enabled = $("#bindingEnabled").checked;
    if (enabled && missing.length) {
      const proceed = await askConfirm(`还有 ${missing.length} 个区域没有绘制：${missing.join("、")}。\n\n`
        + "保存后这些区域对应的节点会被跳过，这条布控不会按完整规则生效。仍要保存吗？");
      if (!proceed) return;
    }
    const existing = state.bindings.find((item) => item.id === state.binding);
    const usedNames = new Set(state.bindings
      .filter((item) => item.id !== state.binding && Number(item.stream_id) === stream)
      .map((item) => item.name));
    let fallbackName = existing?.name || workflow.name;
    if (!existing && usedNames.has(fallbackName)) {
      let suffix = 2;
      while (usedNames.has(`${workflow.name} ${suffix}`)) suffix += 1;
      fallbackName = `${workflow.name} ${suffix}`;
    }
    const fps = readSampling("binding");
    if (fps === null) throw new Error("请填写有效的采样频率（每 X 秒 N 帧）");
    const result = await request("", {}, {
      action: "bind", id: state.binding, workflow: workflow.id, version, stream,
      name: $("#bindingName").value.trim() || fallbackName, fps,
      enabled, geometry, overrides: state.bindingOverrides,
      channels: readChannelChecks("bindingChannels"),
    });
    state.binding = result.id;
    const skipped = result.missing_slots?.length
      ? `；但缺少区域 ${result.missing_slots.join("、")}，对应规则不会生效` : "";
    toast(`布控已保存${skipped}${result.reload_requested ? "，已提交热更新" : "，暂未热更新摄像头"}`,
      Boolean(result.missing_slots?.length));
    await loadBindings();
    updateBindingVersionHint();
    markBindingSaved();
    closeBindingModal();
    window.setTimeout(() => loadBindings().catch(() => {}), 1800);
  }

  async function openCopyGeometry(card, target) {
    if (card.querySelector(".wf-copy-row")) return;
    const data = await request("overview");
    const sources = (data.bindings || [])
      .filter((row) => row.workflow_id === target.workflow_id && row.id !== target.id);
    if (!sources.length) return toast("这个流程还没有其他布控可以复制区域", true);
    const wrap = document.createElement("div");
    wrap.className = "wf-copy-row";
    wrap.append(make("span", "", "从其他摄像头复制区域："));
    const select = document.createElement("select");
    for (const row of sources) {
      option(select, String(row.id), `${row.stream_name || `#${row.stream_id}`} · ${row.name}`);
    }
    const confirm = make("button", "wf-ghost", "复制到这里");
    const cancel = make("button", "wf-ghost", "取消");
    cancel.addEventListener("click", () => wrap.remove());
    confirm.addEventListener("click", async () => {
      confirm.disabled = true;
      try {
        const result = await request("", {}, {
          action: "copy_geometry", source: Number(select.value), targets: [target.id],
        });
        wrap.remove();
        await loadBindings();
        const missing = result.copied?.[0]?.missing_slots || [];
        toast(`已复制区域${missing.length ? `，仍需补画 ${missing.join("、")}` : ""}`
          + (result.reload_requested ? "，已提交热更新" : ""));
      } catch (error) {
        confirm.disabled = false;
        toast(error.message, true);
      }
    });
    wrap.append(select, confirm, cancel);
    card.append(wrap);
  }

  async function boot() {
    if (!canEdit) {
      $("#publishWorkflow").disabled = true; $("#saveWorkflow").disabled = true;
      $("#newWorkflow").disabled = true; $("#archiveWorkflow").disabled = true;
      if ($("#newBindingTop")) $("#newBindingTop").disabled = true;
    }
    await refreshBootstrap();
    if (!initFlowEditor()) throw new Error("画布组件未加载");
    restorePalettePreference();
    bindEvents();
    setChainMode(false);
    const requested = initialWorkflowId
      ? state.bootstrap.workflows.find((item) => item.id === initialWorkflowId) : null;
    if (initialWorkflowId && !requested) {
      setMessage("流程不存在或已归档，正在返回列表…");
      toast("流程不存在或已归档，已返回列表", true);
      window.setTimeout(() => { window.location.replace("/workflow/index"); }, 900);
      return;
    }
    const initial = requested || state.bootstrap.workflows[0];
    if (initial) loadWorkflow(initial);
    else newGraph();
    const params = new URLSearchParams(window.location.search);
    state.focusEvent = params.get("event") || "";
    const focusStream = params.get("stream") || "";
    if (focusStream) {
      state.bindingCameraTouched = true;
      $("#bindingStream").value = focusStream;
      if ($("#bindingFilterStream")) $("#bindingFilterStream").value = focusStream;
      if ($("#eventStream")) $("#eventStream").value = focusStream;
    }
    if (initialPanel !== "editor") await selectView(initialPanel);
  }

  boot().catch((error) => { setMessage(error.message); toast(error.message, true); });
})();
