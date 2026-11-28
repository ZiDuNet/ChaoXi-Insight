// Headless route smoke test: node tools/smoke_console.mjs
// Requires WF_SESSION and a running server on 127.0.0.1:10001.
import { spawn } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const routes = [
  "/console#/videoAccess",
  "/console#/gam/countManagement",
  "/console#/gam/arrangeDetail?algorithmId=34",
  "/console#/eventQuery/alarmRecord",
  "/console#/bigScreen/warnningScreen",
];
const bin = "/home/wushuo/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell";
const port = 9533 + Math.floor(Math.random() * 100);
const profile = mkdtempSync(join(tmpdir(), "smoke-prof-"));
const child = spawn(bin, [
  "--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`,
  "--no-sandbox", "--disable-gpu", "--window-size=1600,1000", "about:blank",
], { stdio: "ignore" });
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

try {
  let target;
  for (let index = 0; index < 60 && !target; index++) {
    try { target = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json(); }
    catch { await sleep(200); }
  }
  if (!target) throw new Error("devtools unavailable");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  const problems = [];
  const captured = [];
  const bodies = new Map();
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.id && pending.has(message.id)) {
      const { resolve, reject } = pending.get(message.id);
      pending.delete(message.id);
      message.error ? reject(new Error(JSON.stringify(message.error))) : resolve(message.result);
    }
    if (message.method === "Runtime.exceptionThrown") {
      const details = message.params.exceptionDetails || {};
      problems.push("JS " + JSON.stringify(details).slice(0, 800));
    }
    if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
      problems.push("LOG " + message.params.entry.text.slice(0, 160));
    }
    if (message.method === "Network.responseReceived") {
      const response = message.params.response;
      if (response.url.includes("/gtw/")) {
        captured.push({ requestId: message.params.requestId, url: response.url,
                        postData: bodies.get(message.params.requestId) || "" });
      }
      if (response.status >= 400 && /\/(gtw|workflow)\//.test(response.url)) {
        problems.push(`HTTP ${response.status} ${response.url}`);
      }
    }
    if (message.method === "Network.requestWillBeSent" && message.params.request.url.includes("/gtw/")) {
      bodies.set(message.params.requestId, message.params.request.postData || "");
    }
  };
  await new Promise((resolve) => (ws.onopen = resolve));
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const next = ++id;
    pending.set(next, { resolve, reject });
    ws.send(JSON.stringify({ id: next, method, params }));
  });
  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    const next = ++id;
    pending.set(next, { resolve, reject });
    ws.send(JSON.stringify({ id: next, sessionId, method, params }));
  });
  await call("Network.enable");
  await call("Runtime.enable");
  await call("Log.enable");
  await call("Network.setCookie", {
    name: "ChaoXiInsightSessionID", value: process.env.WF_SESSION || "",
    domain: "127.0.0.1", path: "/",
  });
  await call("Emulation.setDeviceMetricsOverride", {
    width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  for (const route of routes) {
    problems.length = 0;
    captured.length = 0;
    bodies.clear();
    await call("Page.navigate", { url: `http://127.0.0.1:10001${route}` });
    await sleep(5000);
    for (const item of captured.splice(0)) {
      try {
        const body = await call("Network.getResponseBody", { requestId: item.requestId });
        const parsed = JSON.parse(body.body);
        if (parsed.resCode === 0) {
          problems.push(`${item.url} -> ${parsed.resMsg?.[0]?.msgText || "resCode 0"} ${item.postData || ""}`);
        }
      } catch { /* body no longer available */ }
    }
    const body = await call("Runtime.evaluate", {
      expression: "document.body.innerText.slice(0,120).replace(/\\s+/g,' ')", returnByValue: true,
    });
    console.log(route, problems.length ? "FAIL" : "OK", problems.slice(0, 4));
    console.log("  ", body.result?.value || "");
  }
  ws.close();
} finally {
  child.kill("SIGKILL");
}
