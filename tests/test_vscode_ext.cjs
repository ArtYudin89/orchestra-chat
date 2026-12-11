"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const render = require("../vscode-ext/ui/render.js");
const bridge = require("../vscode-ext/ui/bridge.js");
const ext = require("../vscode-ext/extension.js");

function mountChat(fakeBridge, runtime = {}) {
  class Element {
    constructor(isSelect = false) {
      this.isSelect = isSelect;
      this.children = [];
      this.handlers = new Map();
      this.style = {};
      this.dataset = {};
      this.attrs = {};
      this.folds = [];
      this.scrollHeight = 100;
      this.scrollTop = 0;
      this.clientHeight = 100;
      this.writes = 0;
      this.classList = {
        toggle: (name, on) => this.classList[on ? "add" : "remove"](name),
        add: (name) => { this.className = [...new Set([...(this.className || "").split(" "), name])].join(" ").trim(); },
        remove: (name) => { this.className = (this.className || "").split(" ").filter((c) => c !== name).join(" "); },
        contains: (name) => (this.className || "").split(" ").includes(name),
      };
      this.selected = "";
    }
    set innerHTML(value) {
      this.html = value;
      this.replaceChildren();
      this.writes++;
      this.folds = [...value.matchAll(/<details class="fold(?: tools-group)?" data-fold-key="([^"]+)"( open)?>/g)]
        .map((m) => ({ dataset: { foldKey: m[1] }, open: Boolean(m[2]) }));
      for (const m of value.matchAll(/<button type="button" class="([^"]+)"([^>]*)>([^<]*)<\/button>/g)) {
        const button = new Element();
        button.className = m[1];
        button.textContent = m[3];
        button.dataset.toolIdx = m[2].match(/data-tool-idx="(\d+)"/)?.[1];
        this.appendChild(button);
      }
    }
    get innerHTML() { return this.html || ""; }
    replaceChildren(...nodes) {
      for (const child of this.children) child.parentNode = null;
      this.children = [];
      this.selected = "";
      for (const child of nodes) this.appendChild(child);
    }
    appendChild(child) {
      if (this.isSelect && !this.children.length) this.selected = child.value;
      child.remove();
      this.children.push(child);
      child.parentNode = this;
      return child;
    }
    insertBefore(child, next) {
      if (!next) return this.appendChild(child);
      child.remove();
      this.children.splice(this.children.indexOf(next), 0, child);
      child.parentNode = this;
      return child;
    }
    remove() {
      if (this.parentNode) {
        this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
        this.parentNode = null;
      }
    }
    get value() { return this.selected; }
    set value(value) {
      this.selected = this.isSelect && !this.children.some((child) => child.value === value) ? "" : value;
    }
    addEventListener(name, fn) { this.handlers.set(name, fn); }
    querySelectorAll(selector) {
      if (selector === ".tool-diff-btn") return this.children.filter((b) => b.closest(selector) === b);
      return selector === "details[open][data-fold-key]" ? this.folds.filter((f) => f.open) : [];
    }
    querySelector(selector) {
      for (const child of this.children) {
        if (child.closest(selector) === child) return child;
        const found = child.querySelector(selector);
        if (found) return found;
      }
      return null;
    }
    closest(selector) {
      if (selector.startsWith(".") && selector.slice(1).split(".").every((c) => (this.className || "").split(" ").includes(c))) return this;
      return this.parentNode?.closest(selector) || null;
    }
    setAttribute(key, value) { this.attrs[key] = value; }
    removeAttribute(key) { delete this.attrs[key]; delete this[key]; }
    select() {}
    showModal() { this.open = true; }
    close() { this.open = false; }
    getBoundingClientRect() { return { right: 80, bottom: 40, width: 180, height: 120 }; }
    focus() {}
  }
  const elements = new Map();
  const document = {
    handlers: new Map(),
    visibilityState: "visible",
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element(id.startsWith("sel-") || id === "project-filter"));
      return elements.get(id);
    },
    createElement: () => new Element(),
    querySelector: () => new Element(),
    addEventListener(name, fn) { this.handlers.set(name, fn); },
  };
  const source = fs.readFileSync(path.join(__dirname, "../vscode-ext/ui/app.js"), "utf8");
  elements.document = document;
  vm.runInNewContext(source, { document, URLSearchParams, setTimeout() {}, clearTimeout() {}, ...runtime, window: {
    OrchRender: render, OrchBridge: { createWebBridge: () => fakeBridge, createVsCodeBridge: () => fakeBridge },
    addEventListener() {}, ...runtime.window,
  } });
  return elements;
}

test("Claude model and effort choices survive switching models and saving a session", async () => {
  const efforts = ["low", "medium", "high", "xhigh", "max"];
  const [opus, sonnet, haiku] = ["opus", "sonnet", "haiku"].map((name) => `claude-${name}-5-5`);
  const models = [
    { provider: "codex", supported: true, available: true },
    { provider: "claude", supported: true, available: true, default_model: opus, default_effort: "xhigh",
      models: [opus, sonnet, haiku].map((id) => ({ id, efforts })) },
  ];
  const patches = [];
  const session = { id: "s_test", provider: "claude", status: "idle", model: opus, effort: "xhigh", mode: "default" };
  const fakeBridge = {
    getConfig: async () => ({ initialSessionId: session.id }),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    subscribeStream: () => () => {},
    async request(method, route, payload) {
      if (route === "/api/models") return { models };
      if (method === "PATCH") {
        assert.equal(route, "/api/sessions/s_test");
        const saved = { ...payload };
        patches.push(saved);
        Object.assign(session, saved);
        return { session: { ...session } };
      }
      return route === "/api/sessions/s_test" ? { session: { ...session }, messages: [] } : {};
    },
  };
  const elements = mountChat(fakeBridge);
  const settle = () => new Promise(setImmediate);
  await settle();
  const provider = elements.get("sel-provider");
  const model = elements.get("sel-model");
  const effort = elements.get("sel-effort");
  const change = (select, value) => {
    select.value = value;
    return select.handlers.get("change")();
  };
  assert.equal(provider.value, "claude", elements.get("banner").textContent);
  assert.equal(model.value, opus);
  assert.equal(effort.value, "xhigh");
  assert.deepEqual(effort.children.map((option) => option.value), efforts);
  change(model, sonnet);
  await settle();
  await change(effort, "max");
  change(model, haiku);
  await settle();
  assert.equal(model.value, haiku);
  assert.equal(effort.value, "max");
  assert.deepEqual(patches.map(({ model, effort }) => [model, effort]), [
    [sonnet, "xhigh"], [sonnet, "max"], [haiku, "max"],
  ]);

  await elements.get("btn-new-chat").handlers.get("click")();
  change(provider, "codex");
  change(provider, "claude");
  assert.equal(model.value, opus);
  assert.equal(effort.value, "xhigh");
  assert.equal(patches.length, 3);
});

test("Permission choices are scoped to a chat and rejected edits restore its saved mode", async () => {
  const session = { id: "s_codex", provider: "codex", status: "idle", mode: "manual" };
  const calls = [];
  const models = [["codex", "workspace"], ["claude", "accept-edits"]].map(([provider, extra]) => ({
    provider, supported: true, available: true,
    permission_modes: ["default", "manual", extra, "plan"].map((id) => ({ id, label: id, description: id })),
  }));
  const fakeBridge = {
    getConfig: async () => ({ initialSessionId: session.id }),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    subscribeStream: () => () => {},
    async request(method, route, payload) {
      if (route === "/api/models") return { models };
      if (route.endsWith("/handoff")) {
        calls.push({ ...payload });
        return {};
      }
      if (method === "PATCH") {
        calls.push({ ...payload });
        if (payload.mode === "workspace") throw new Error("Session busy");
        Object.assign(session, payload);
        return { session: { ...session } };
      }
      return route === "/api/sessions/s_codex"
        ? { session: { ...session }, messages: [{ role: "assistant", text: "Ready" }] } : {};
    },
  };
  const elements = mountChat(fakeBridge);
  await new Promise(setImmediate);
  const mode = elements.get("sel-mode");
  const provider = elements.get("sel-provider");
  assert.equal(mode.value, "manual");
  mode.value = "workspace";
  await mode.handlers.get("change")();
  assert.equal(mode.value, "manual");
  const handoffProvider = elements.get("sel-handoff-provider");
  handoffProvider.value = "claude";
  await elements.get("btn-handoff-go").handlers.get("click")();
  assert.equal(calls[1].mode, "default");
  mode.value = "plan";
  await mode.handlers.get("change")();
  assert.deepEqual(calls[0], { mode: "workspace" });
  assert.deepEqual(calls[2], { mode: "plan" });
  assert.equal(session.mode, "plan");
  await elements.get("btn-new-chat").handlers.get("click")();
  mode.value = "manual";
  provider.value = "claude";
  provider.handlers.get("change")();
  assert.equal(mode.value, "default");
  assert.deepEqual(mode.children.map((entry) => entry.value), ["default", "manual", "accept-edits", "plan"]);
});

test("Continue an IDE chat with the gateway default or a provider explicitly selected in the UI", async () => {
  const item = { provider: "antigravity", native_id: "ide", title: "IDE chat", requires_context_transfer: true };
  const opened = [];
  const models = [
    { provider: "antigravity", supported: true, available: true, default_model: "gemini-4-neon",
      default_effort: "xhigh", models: [{ id: "gemini-4-neon", efforts: ["xhigh"] }] },
    { provider: "codex", supported: true, available: true },
  ];
  const elements = mountChat({
    getConfig: async () => ({}),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    async request(method, route, body) {
      if (route === "/api/models") return { models };
      if (route.startsWith("/api/history?")) return { items: [item] };
      if (route === "/api/history/antigravity/ide/open" && method === "POST") opened.push({ ...body });
      return {};
    },
  });
  const settle = () => new Promise(setImmediate);
  await settle();
  elements.get("session-list").children.find((row) => row.className === "session-item").handlers.get("click")();
  await settle();
  const provider = elements.get("sel-provider");
  const resume = elements.get("btn-history-resume");
  assert.equal(provider.value, "codex");
  const transfer = elements.get("btn-history-handoff");
  assert.equal(resume.hidden, true);
  assert.equal(transfer.hidden, false);
  assert.equal(transfer.textContent, "Перенести контекст в Codex");
  await transfer.handlers.get("click")();
  assert.deepEqual(opened[0], { mode: "default", target_provider: "codex", model: "", effort: "" });
  provider.value = "antigravity";
  provider.handlers.get("change")();
  await elements.get("btn-history-handoff").handlers.get("click")();
  assert.deepEqual(opened[1], {
    mode: "default", target_provider: "antigravity", model: "gemini-4-neon", effort: "xhigh",
  });

  for (const value of ["codex", "antigravity"]) {
    provider.value = value;
    provider.handlers.get("change")();
  }
  assert.equal(transfer.textContent, "Перенести контекст в gemini-4-neon");
  await transfer.handlers.get("click")();
  assert.deepEqual(opened[2], opened[1]);
});

test("native history shows its settings and continues with what the selectors show", async () => {
  const model = "gemini-pro-orchestrator-argon";
  const item = { provider: "antigravity", profile: "antigravity", native_id: "test-agy", title: "Native chat",
    model, effort: "" };
  const qwen = { provider: "qwen", native_id: "test-qwen", title: "Qwen chat", model: "qwen4-max", effort: null };
  const opened = [];
  const elements = mountChat({
    getConfig: async () => ({}),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    async request(method, route, body) {
      if (route === "/api/models") return { models: [
        { provider: "antigravity", supported: true, available: true, default_model: "gemini-4-neon",
          default_effort: "high", models: [{ id: "gemini-4-neon", efforts: ["high", "xhigh"] },
            { id: model, label: "Orchestrator (Argon)", efforts: [] }] },
        { provider: "qwen", supported: true, available: true, default_model: "qwen4-max",
          models: [{ id: "qwen4-max", efforts: [] }] },
      ] };
      if (route.startsWith("/api/history?")) return { items: [item, qwen] };
      if (route.endsWith("/open") && method === "POST") opened.push({ ...body });
      return {};
    },
  });
  const settle = () => new Promise(setImmediate);
  await settle();
  const row = elements.get("session-list").children.find((node) => node.className === "session-item");
  assert.match(row.children[0].innerHTML, /gemini-pro-orchestrator-argon · без выбора усилия/);
  row.handlers.get("click")();
  await settle();
  assert.match(elements.get("history-bar-label").textContent, /gemini-pro-orchestrator-argon · без выбора усилия/);
  const selModel = elements.get("sel-model");
  const selEffort = elements.get("sel-effort");
  assert.equal(selModel.value, model);
  assert.equal(selModel.children.find((option) => option.value === model).textContent, "Orchestrator (Argon)");
  assert.equal(selEffort.value, "");
  assert.equal(selEffort.disabled, true);
  const resume = elements.get("btn-history-resume");
  await resume.handlers.get("click")();
  assert.deepEqual(opened[0], { mode: "default", target_provider: "antigravity", model, effort: "" });
  selModel.value = "gemini-4-neon";
  selModel.handlers.get("change")();
  assert.equal(selEffort.disabled, false);
  selEffort.value = "xhigh";
  await resume.handlers.get("click")();
  assert.deepEqual(opened[1], { mode: "default", target_provider: "antigravity", model: "gemini-4-neon", effort: "xhigh" });
  const qwenRow = elements.get("session-list").children.find((node) => node.children[0]?.innerHTML?.includes("Qwen chat"));
  assert.match(qwenRow.children[0].innerHTML, /qwen4-max · усилие не записано/);
  qwenRow.handlers.get("click")();
  await settle();
  assert.match(elements.get("history-bar-label").textContent, /qwen4-max · усилие не записано/);
  assert.equal(selEffort.value, "");
  await resume.handlers.get("click")();
  assert.deepEqual(opened[2], { mode: "default", target_provider: "qwen", model: "qwen4-max", effort: "" });
});

test("An interrupted empty turn is shown as a system message in the stream and on reopen", async () => {
  const message = "Ход прерван: истекло время ожидания разрешения (600 с) на «Edit».";
  const session = { id: "s_test", provider: "antigravity", status: "working", last_event_id: 2 };
  let receive;
  let messages = [];
  const elements = mountChat({
    getConfig: async () => ({ initialSessionId: session.id }),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    subscribeStream(_id, _after, handler) {
      receive = handler;
      return () => {};
    },
    async request(_method, route) {
      if (route.startsWith("/api/sessions?")) return { sessions: [session] };
      if (route === "/api/sessions/s_test") return { session: { ...session }, messages };
      return {};
    },
  });
  const settle = () => new Promise(setImmediate);
  await settle();
  receive({ event_id: 3, type: "permission_resolved", payload: { decision: "cancelled", request_id: "p_test" } });
  receive({ event_id: 4, type: "turn_done", payload: { stop_reason: "error", message_id: 9, system_message: message } });
  const timeline = elements.get("timeline");
  assert.equal(timeline.children.length, 1);
  assert.equal(timeline.children[0].className, "msg system");
  assert.match(timeline.children[0].innerHTML, /истекло время ожидания разрешения \(600 с\)/);
  await settle();

  messages = [{ id: 9, role: "system", text: message }];
  elements.get("session-list").children.find((row) => row.dataset.sessionId === session.id)
    .handlers.get("click")();
  await settle();
  assert.equal(timeline.children[0].className, "msg system");
  assert.match(timeline.children[0].innerHTML, /истекло время ожидания разрешения \(600 с\)/);
  receive({ event_id: 5, type: "turn_done", payload: { stop_reason: "error", message_id: 9, system_message: message } });
  assert.equal(timeline.children.length, 1);
});

test("Quota refresh handles 429, slow collections, and visible-only periodic reads", async () => {
  class Element {
    constructor(isSelect = false) {
      this.isSelect = isSelect;
      this.children = [];
      this.handlers = new Map();
      this.style = {};
      this.dataset = {};
      this.selected = "";
      this.disabled = false;
      this.classes = new Set();
      this.classList = { toggle: (name, on) => (on ? this.classes.add(name) : this.classes.delete(name)) };
    }
    setAttribute(key, value) { this[key] = value; }
    removeAttribute(key) { delete this[key]; }
    set innerHTML(_) { this.replaceChildren(); }
    replaceChildren() { this.children = []; this.selected = ""; }
    appendChild(child) {
      if (this.isSelect && !this.children.length) this.selected = child.value;
      this.children.push(child);
    }
    get value() { return this.selected; }
    set value(value) {
      this.selected = this.isSelect && !this.children.some((child) => child.value === value) ? "" : value;
    }
    addEventListener(name, fn) { this.handlers.set(name, fn); }
    focus() {}
  }
  const elements = new Map();
  const events = new Map();
  const document = {
    visibilityState: "visible",
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element(id.startsWith("sel-")));
      return elements.get(id);
    },
    createElement: () => new Element(),
    querySelector: () => new Element(),
    addEventListener(name, handler) { events.set(name, handler); },
  };
  let timer;
  let now = 0;
  let hostPush;
  let getAttempts = 0;
  let collecting = false;
  let failedGet = false;
  let refreshMode = "cooldown_no_error";
  const sampleProvider = { provider: "codex", status: "ok", windows: [{ id: "w", label: "Неделя", remaining_pct: 80 }] };
  const fakeBridge = {
    getConfig: async () => ({}),
    getState: () => ({}),
    onHostPush(handler) { hostPush = handler; },
    notifyStatus() {},
    subscribeStream: () => () => {},
    async request(method, route) {
      if (route === "/api/models") return { models: [{ provider: "codex", supported: true, available: true }] };
      if (route === "/api/quotas") {
        getAttempts += 1;
        if (failedGet) throw new Error("temporary connection loss");
        return { collecting, auto_seconds: 300, auto_after: 287, providers: [sampleProvider] };
      }
      if (method === "POST" && route === "/api/quotas/refresh") {
        const err = new Error("Шлюз ответил HTTP 429");
        err.status = 429;
        err.data = refreshMode === "cooldown_no_error"
          ? { collecting: false, retry_after: 42, providers: [sampleProvider] }
          : { collecting: true, retry_after: 15, error: "Обновление квот уже выполняется; повторно через 15 с.", providers: [sampleProvider] };
        throw err;
      }
      return {};
    },
  };
  const source = fs.readFileSync(path.join(__dirname, "../vscode-ext/ui/app.js"), "utf8");
  vm.runInNewContext(source, {
    document,
    URLSearchParams,
    Date: class extends Date { static now() { return now; } },
    setTimeout: (fn, ms) => { timer = { fn, ms }; return 1; },
    clearTimeout() { timer = null; },
    window: { OrchRender: render, OrchBridge: { createWebBridge: () => fakeBridge }, addEventListener() {} },
  });
  const settle = () => new Promise(setImmediate);
  await settle();

  const btn = elements.get("btn-refresh-quotas");
  const pills = elements.get("quota-pills");
  const banner = elements.get("banner");
  assert.equal(btn.disabled, false);
  assert.equal(timer.ms, 287000);

  await btn.handlers.get("click")();
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "Повторное обновление квот доступно через 42 с.");
  assert.equal(btn.disabled, false);

  refreshMode = "collecting_with_error";
  await btn.handlers.get("click")();
  assert.equal(banner.textContent, "Обновление квот уже выполняется; повторно через 15 с.");
  assert.equal(btn.disabled, true);
  assert.ok(btn.classes.has("spinning"));
  assert.ok(pills.children.some((c) => c.textContent === "Обновляю…"));

  collecting = true;
  for (let i = 0; i < 11; i++) {
    assert.equal(timer.ms, 6000);
    now += timer.ms;
    await timer.fn();
  }
  failedGet = true;
  await timer.fn();
  assert.equal(timer.ms, 6000);
  assert.equal(btn.disabled, true);
  failedGet = false;
  collecting = false;
  sampleProvider.windows[0].remaining_pct = 42;
  await timer.fn();
  assert.ok(pills.children.some((c) => c.textContent.includes("42%")));
  assert.equal(btn.disabled, false);
  assert.equal(timer.ms, 287000);

  const reads = getAttempts;
  document.visibilityState = "hidden";
  events.get("visibilitychange")();
  assert.equal(timer, null);
  now += 300000;
  hostPush("visibility", { visible: false });
  document.visibilityState = "visible";
  events.get("visibilitychange")();
  assert.equal(timer, null);
  assert.equal(getAttempts, reads);
  hostPush("visibility", { visible: true });
  assert.equal(timer.ms, 0);
  await timer.fn();
  assert.equal(getAttempts, reads + 1);
  assert.equal(timer.ms, 287000);
});

test("A quota reply lost while a VS Code webview is hidden expires", async () => {
  const messages = [];
  const host = bridge.createVsCodeBridge({ postMessage: (message) => messages.push(message) });
  await assert.rejects(host.request("GET", "/api/quotas", undefined, { timeoutMs: 15 }),
    /Истекло время ожидания/);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].payload.path, "/api/quotas");
});

test("Quota refresh can be retried after the gateway expires an in-flight collection", async () => {
  let collecting = true;
  let poll;
  const f = chatFixture({
    runtime: {
      Date: class extends Date { static now() { return 0; } },
      setTimeout(fn, ms) { if (ms === 6000) poll = fn; },
    },
    request(method, route) {
      if (method === "GET" && route === "/api/quotas") return { collecting, providers: [] };
      if (method === "POST" && route === "/api/quotas/refresh") return { collecting: true, providers: [] };
    },
  });
  await tick();
  const button = f.get("btn-refresh-quotas");
  assert.equal(button.disabled, true);
  collecting = false;
  await poll();
  assert.equal(button.disabled, false);
  await f.click("btn-refresh-quotas");
  assert.equal(button.disabled, true);
  assert.equal(f.calls.filter((c) => c.method === "POST" && c.route === "/api/quotas/refresh").length, 1);
});

test("PROJ-118 image validation, storage and file URI parsing", async () => {
  const payload = { mime: "image/png", base64: Buffer.from("image").toString("base64"), name: "screen.png" };
  assert.throws(() => ext.validateWebviewMessage({ type: "save_pasted_image", payload: { ...payload, mime: "image/svg+xml" } }));
  assert.throws(() => ext.validateWebviewMessage({ type: "save_pasted_image", payload: { ...payload, base64: "A".repeat(20 * 1024 * 1024 + 4) } }));
  assert.throws(() => ext.validateWebviewMessage({ type: "save_pasted_image", payload: { ...payload, base64: "!!!!" } }));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "orch-image-"));
  try {
    const result = await ext.savePastedImage(dir, payload);
    assert.equal(path.dirname(result.path), path.join(dir, ".local", "orch-gateway", "uploads"));
    assert.equal(fs.readFileSync(result.path, "utf8"), "image");
    assert.ok(result.previewDataUrl.startsWith("data:image/png;base64,"));
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
  assert.deepEqual(bridge.parseUriList("#comment\r\nfile:///C:/%D0%A2%D0%B5%D1%81%D1%82/a%20b.png\r\nhttps://example.org/a"), ["C:\\Тест\\a b.png"]);
});

test("queue API paths pass webview validation", () => {
  const base = `/api/sessions/s_${"a".repeat(32)}/queue/q_${"b".repeat(32)}`;
  for (const [method, apiPath] of [["DELETE", base], ["POST", base + "/send-now"]]) {
    const message = ext.validateWebviewMessage({ type: "api_request", reqId: "1", payload: { method, path: apiPath, body: {} } });
    assert.equal(message.payload.path, apiPath);
  }
});

test("renderMarkdown escapes XSS and rejects javascript: links", () => {
  const html = render.renderMarkdown(
    'Привет <script>alert(1)</script> [клик](javascript:alert(2)) и `<b>tag</b>`'
  );
  assert.ok(!html.includes("<script>"));
  assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(!html.includes("javascript:"));
  assert.ok(html.includes("&lt;b&gt;tag&lt;/b&gt;"));
});

// Check nesting, not just tag counts: browsers repair invalid list HTML silently.
function assertValidMarkdownLists(html) {
  const stack = [];
  for (const match of html.matchAll(/<(\/?)(ol|ul|li)\b[^>]*>/g)) {
    const [, closing, tag] = match;
    if (closing) {
      assert.equal(stack.pop(), tag, html);
    } else {
      if (tag === "li") assert.ok(["ol", "ul"].includes(stack.at(-1)), html);
      else if (stack.length) assert.equal(stack.at(-1), "li", html);
      stack.push(tag);
    }
  }
  assert.deepEqual(stack, [], html);
}

test("renderMarkdown keeps indented and unindented bullets inside ordered items", () => {
  for (const indent of ["", "  ", "    ", "\t"]) {
    const html = render.renderMarkdown(
      `1. **Review**\n${indent}- Task A\n${indent}- Task B\n\n2. **Links**\n${indent}- Commit\n\n3. **Closed**`
    );
    assert.equal(html, '<ol><li><strong>Review</strong><ul><li>Task A</li><li>Task B</li></ul></li><li><strong>Links</strong><ul><li>Commit</li></ul></li><li><strong>Closed</strong></li></ol>');
    assertValidMarkdownLists(html);
  }
});

test("renderMarkdown keeps loose ordered lists together", () => {
  const html = render.renderMarkdown("\n1. First\n\n\n2. Second\n\n3. Third\n\n");
  assert.equal(html, "<ol><li>First</li><li>Second</li><li>Third</li></ol>");
  assertValidMarkdownLists(html);
});

test("renderMarkdown preserves ordered starts, skips, repeats and backwards numbers", () => {
  const html = render.renderMarkdown("3. Third\n4. Fourth\n8. Eighth\n8. Again\n2. Second\n3. Third");
  assert.equal(html, '<ol start="3"><li>Third</li><li>Fourth</li><li value="8">Eighth</li><li value="8">Again</li><li value="2">Second</li><li>Third</li></ol>');
  assertValidMarkdownLists(html);
});

test("renderMarkdown preserves numbers across code, paragraphs, tables and headings", () => {
  for (const [separator, expected] of [
    ["```js\nconst x = '<script>';\n```", /<pre><code>const x = &#39;&lt;script&gt;&#39;;<\/code><\/pre>/],
    ["A paragraph", /<p>A paragraph<\/p>/],
    ["| A | B |\n| --- | --- |\n| x | y |", /<table class="md-table">/],
    ["## Heading", /<h3 class="md-h">Heading<\/h3>/],
  ]) {
    const html = render.renderMarkdown(`1. First\n\n${separator}\n\n2. Second\n3. Third`);
    assert.match(html, expected);
    assert.match(html, /<ol><li>First<\/li><\/ol>/);
    assert.ok(html.endsWith('<ol start="2"><li>Second</li><li>Third</li></ol>'), html);
    assertValidMarkdownLists(html);
  }
});

test("renderMarkdown supports ordered lists inside unordered lists", () => {
  const html = render.renderMarkdown("- Parent\n  3. Third\n  4. Fourth\n- Next");
  assert.equal(html, '<ul><li>Parent<ol start="3"><li>Third</li><li>Fourth</li></ol></li><li>Next</li></ul>');
  assertValidMarkdownLists(html);
});

test("renderMarkdown supports ordered lists inside ordered lists and multiple levels", () => {
  const html = render.renderMarkdown("1. Parent\n  1. Child\n    - Leaf\n      5. Deep\n      7. Skip\n  2. Child two\n2. Next");
  assert.equal(html, '<ol><li>Parent<ol><li>Child<ul><li>Leaf<ol start="5"><li>Deep</li><li value="7">Skip</li></ol></li></ul></li><li>Child two</li></ol></li><li>Next</li></ol>');
  assertValidMarkdownLists(html);
});

test("renderMarkdown closes nested lists before other blocks and on type changes", () => {
  for (const source of [
    "- Parent\n  - Child\n  3. Changed\n- Next",
    "1. Parent\n- Child\n  - Leaf\n\nParagraph",
    "1. Parent\n  2. Child\n```txt\ncode\n```\n2. Next",
    "- Parent\n  - Child\n\n## Heading",
    "- Parent\n  - Child\n\n| H |\n| --- |\n| V |",
  ]) assertValidMarkdownLists(render.renderMarkdown(source));
});

test("renderMarkdown list content stays escaped and retains inline links", () => {
  const html = render.renderMarkdown('3. <img src=x onerror=alert(1)>\n  - [bad](javascript:alert(2))\n4. [docs](https://example.com) and `src/main.js:12`\n5. **Bold** and *italic*');
  assert.doesNotMatch(html, /<img|javascript:/);
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.match(html, /class="ext-link" href="https:\/\/example.com"/);
  assert.match(html, /data-file-path="src\/main.js" data-file-line="12"/);
  assert.match(html, /<strong>Bold<\/strong> and <em>italic<\/em>/);
  assertValidMarkdownLists(html);
});

test("renderMarkdown emits only bounded integer list attributes", () => {
  const html = render.renderMarkdown("0003. Third\n0. Zero\n99999999999999999999999999999999. Huge");
  assert.match(html, /^<ol start="3">/);
  for (const match of html.matchAll(/(?:start|value)="([^"]*)"/g)) {
    assert.match(match[1], /^\d+$/);
    assert.ok(Number.isSafeInteger(Number(match[1])));
  }
  assertValidMarkdownLists(html);
});

test("renderMarkdown converts Windows and relative file:line references to clickable buttons", () => {
  const html = render.renderMarkdown(
    "Смотри C:/workspace/project/gateway/server.py:42 и `vscode-ext/extension.js:15` и https://example.com/a:1 и [клик](x/y.js:7)"
  );
  assert.ok(html.includes('data-file-path="C:/workspace/project/gateway/server.py"'));
  assert.ok(html.includes('data-file-line="42"'));
  assert.ok(html.includes('data-file-path="vscode-ext/extension.js"'));
  assert.ok(html.includes('data-file-line="15"'));
  assert.ok(!html.includes('data-file-path="https://example.com/a"'));
  // Ensure markdown local file link is NOT double-linkified with nested <button> inside data-file-path.
  assert.ok(html.includes('<button type="button" class="file-link" data-file-path="x/y.js" data-file-line="7">клик</button>'));
  assert.ok(!html.includes('data-file-path="<button'));
});

test("summarizeQuotaPill respects float boundaries, exhausted, stale, and zai label", () => {
  const ok = render.summarizeQuotaPill({
    provider: "zai",
    status: "ok",
    stale: false,
    windows: [
      { id: "5h", label: "5 ч", remaining_pct: 82.4, reset_at: "2026-12-02T12:00:00Z" },
      { id: "7d", label: "Неделя", remaining_pct: 95.0, reset_at: "2026-12-09T00:00:00Z" },
    ],
  });
  assert.equal(ok.label, "z.ai (GLM)");
  assert.equal(ok.tone, "ok");
  assert.equal(ok.text, "z.ai (GLM) 5ч 82.4% · нед 95%");

  const tiny = render.summarizeQuotaPill({
    provider: "codex",
    status: "ok",
    windows: [{ id: "w", label: "Неделя", remaining_pct: 0.004 }],
  });
  assert.equal(tiny.text, "Codex нед <0.01%");
  assert.equal(tiny.tone, "warn");

  const exhausted = render.summarizeQuotaPill({
    provider: "kimi",
    status: "exhausted",
    windows: [{ id: "5h", label: "5 ч", remaining_pct: 0 }],
  });
  assert.equal(exhausted.tone, "danger");
  assert.equal(exhausted.text, "Kimi 5ч 0%");

  const missing = render.summarizeQuotaPill({ provider: "qwen", status: "unavailable", windows: [] });
  assert.equal(missing.tone, "muted");
  assert.equal(missing.minRemaining, null);
});

test("quota row shows every window and statuses use five distinct badge colours", async () => {
  const windows = (entries) => entries.map(([id, remaining_pct, group]) => ({ id, remaining_pct, group }));
  const providers = [
    { provider: "claude", status: "exhausted", windows: windows([["five_hour", 0], ["seven_day", 49]]) },
    { provider: "factory", status: "ok", windows: windows([["five_hour", 100], ["weekly", 77], ["monthly", 49]]) },
    { provider: "google", status: "exhausted", windows: windows([
      ["gemini-5h", 14], ["gemini-weekly", 0], ["3p-5h", 100], ["3p-weekly", 75],
    ]) },
  ];
  const states = { idle: "ready", working: "working", awaiting_permission: "waiting", error: "error", stopped: "stopped" };
  const sessions = Object.keys(states).map((status) => ({ id: `s_${status}`, status, title: status, provider: "claude" }));
  const elements = mountChat({
    getConfig: async () => ({}), getState: () => ({}), onHostPush() {}, notifyStatus() {},
    subscribeStream: () => () => {},
    async request(_method, route) {
      if (route === "/api/quotas") return { providers };
      if (route.startsWith("/api/sessions?")) return { sessions };
      if (route === "/api/sessions/s_idle") return { session: sessions[0], messages: [] };
      return {};
    },
  });
  await new Promise(setImmediate);
  const pills = elements.get("quota-pills").children;
  assert.deepEqual(pills.map((pill) => [pill.textContent, pill.className]), [
    ["Claude 5ч 0% · нед 49%", "pill danger"], ["Factory Droid 5ч 100% · нед 77% · мес 49%", "pill ok"],
    ["Google Gemini 5ч 14% · нед 0%", "pill danger"], ["Google Claude+GPT 5ч 100% · нед 75%", "pill ok"],
  ]);
  assert.match(pills[1].title, /monthly: ост\. 49%/);
  const rows = elements.get("session-list").children.filter((row) => row.dataset.sessionId);
  assert.equal(rows.length, 5);
  for (const row of rows) {
    const state = row.dataset.sessionId.slice(2);
    assert.match(row.children[0].innerHTML, new RegExp(`class="chat-status ${states[state]}"`));
  }
  assert.equal(render.chatStatus("approval").tone, "waiting");
  assert.equal(render.chatStatus("running").tone, "working");
});

test("createSseParser handles split chunks, CRLF, split CR/LF, keepalive comments, and multi-line data", () => {
  const frames = [];
  const parser = bridge.createSseParser((f) => frames.push(f));
  parser.feed(": keepalive\r\n\r\nid: 7\r\nevent: text_delta\r\ndata: {\"a\":");
  assert.equal(frames.length, 0);
  parser.feed("1}\r");
  parser.feed("\n\r\nid: 8\nevent: turn_done\ndata: line1\ndata: line2\n\n");
  assert.equal(frames.length, 2);
  assert.deepEqual(frames[0], { event: "text_delta", id: "7", data: '{"a":1}' });
  assert.deepEqual(frames[1], { event: "turn_done", id: "8", data: "line1\nline2" });
});

test("validateWebviewMessage blocks disallowed types, bad paths, bad methods, and huge diffs", () => {
  assert.throws(() => ext.validateWebviewMessage({ type: "eval_js" }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "api_request", reqId: "1", payload: { method: "TRACE", path: "/api/health" },
  }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "api_request", reqId: "1", payload: { method: "GET", path: "/etc/passwd" },
  }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "api_request", reqId: "1", payload: { method: "GET", path: "/api/../secret" },
  }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "open_file", reqId: "1", payload: { path: "foo\0bar.py" },
  }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "sse_open", streamId: "bad/id", payload: { sessionId: "s_1" },
  }));
  assert.throws(() => ext.validateWebviewMessage({
    type: "show_diff", reqId: "1", payload: { beforeText: "x".repeat(2 * 1024 * 1024 + 5), afterText: "" },
  }));

  const ok = ext.validateWebviewMessage({
    type: "api_request", reqId: "r_1", payload: { method: "post", path: "/api/sessions", body: { provider: "codex" } },
  });
  assert.equal(ok.payload.method, "POST");
  assert.equal(ok.payload.path, "/api/sessions");
});

test("resolveSafeFilePath blocks relative traversal outside workspace and allows absolute/inside paths", () => {
  const ws = path.join(os.tmpdir(), "orch-ws-test");
  const inside = ext.resolveSafeFilePath("gateway/server.py", ws);
  assert.equal(inside, path.resolve(ws, "gateway", "server.py"));
  assert.throws(() => ext.resolveSafeFilePath("../../Windows/win.ini", ws));
  const abs = ext.resolveSafeFilePath("C:/workspace/project/app.py", ws);
  assert.ok(abs.toLowerCase().endsWith(path.join("project", "app.py")));
});

test("buildWebviewHtml injects strict nonce CSP without leaking tokens", () => {
  const tpl = fs.readFileSync(path.join(__dirname, "..", "vscode-ext", "ui", "index.html"), "utf8");
  const html = ext.buildWebviewHtml(
    tpl,
    { css: "vscode-webview://css", render: "vscode-webview://r", bridge: "vscode-webview://b", app: "vscode-webview://a" },
    "vscode-webview://src",
    "NONCE123"
  );
  assert.ok(html.includes("script-src 'nonce-NONCE123'"));
  assert.ok(html.includes("default-src 'none'"));
  assert.ok(!html.includes("<!--NONCE-->"));
  assert.ok(!html.includes("<!--CSP_META-->"));
});

test("GatewayClient proxies loopback HTTP+SSE with Bearer token and Last-Event-ID replay", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "orch-ext-test-"));
  const tokenPath = path.join(tmp, "orch-gateway.token");
  fs.writeFileSync(tokenPath, "deadbeef1234567890", "utf8");

  const seenHeaders = [];
  const server = http.createServer((req, res) => {
    seenHeaders.push({ url: req.url, auth: req.headers.authorization, host: req.headers.host, lastId: req.headers["last-event-id"] });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, service: "orch-gateway" }));
      return;
    }
    if (req.headers.authorization !== "Bearer deadbeef1234567890") {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "Unauthorized" }));
      return;
    }
    if (req.url.startsWith("/api/sessions/s_demo/stream")) {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('id: 6\nevent: text_delta\ndata: {"event_id":6,"type":"text_delta","payload":{"delta":"OK"}}\n\n');
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ models: [{ provider: "antigravity" }] }));
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;

  try {
    const client = new ext.GatewayClient({ port, tokenPath, autoStart: false });
    assert.equal(await client.checkHealth(), true);
    const models = await client.request("GET", "/api/models");
    assert.equal(models.models[0].provider, "antigravity");

    const received = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("SSE timeout")), 3000);
      const stop = client.openSseStream("s_demo", 5, (ev) => {
        clearTimeout(timer);
        stop();
        resolve(ev);
      });
    });
    assert.equal(received.event_id, 6);
    assert.equal(received.payload.delta, "OK");

    const streamReq = seenHeaders.find((h) => h.url.startsWith("/api/sessions/s_demo/stream"));
    assert.equal(streamReq.auth, "Bearer deadbeef1234567890");
    assert.equal(streamReq.lastId, "5");
    assert.equal(streamReq.host, `127.0.0.1:${port}`);
  } finally {
    server.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("WebBridge uses the Pult cookie and X-Pult, and receives SSE without a gateway token", async () => {
  const basePath = "/api/chat/v1/hosts/pc";
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push({ path: req.url, method: req.method, headers: req.headers });
    if (req.url === `${basePath}/api/sessions` && req.method === "POST") {
      res.writeHead(201, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ session: { id: "s_web", status: "idle" } }));
      return;
    }
    if (req.url.startsWith(`${basePath}/api/sessions/s_web/stream`)) {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('id: 11\nevent: text_delta\ndata: {"event_id":11,"type":"text_delta","payload":{"delta":"C2-OK"}}\n\n');
      res.end();
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;

  try {
    const wb = bridge.createWebBridge({
      basePath,
      fetchImpl(path, options) {
        assert.equal(options.credentials, "same-origin");
        assert.equal(options.redirect, "error");
        assert.ok(path.startsWith(basePath + "/api/"));
        return fetch(`http://127.0.0.1:${port}${path}`, options);
      },
      workspaceCwd: "C:/workspace/project",
    });
    const created = await wb.request("POST", "/api/sessions", { provider: "codex" });
    assert.equal(created.session.id, "s_web");

    const ev = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("WebBridge SSE timeout")), 3000);
      const stop = wb.subscribeStream("s_web", 10, (eventObj) => {
        clearTimeout(timer);
        stop();
        resolve(eventObj);
      });
    });
    assert.equal(ev.event_id, 11);
    assert.equal(ev.payload.delta, "C2-OK");
    assert.equal(requests[0].headers["x-pult"], "1");
    assert.equal(requests[1].headers["last-event-id"], "10");
    assert.equal(requests[1].headers["x-pult"], undefined);
    assert.ok(requests.every((r) => !r.headers.authorization && !/[?&](ticket|token)=/.test(r.path)));
  } finally {
    server.close();
  }
});

const tick = () => new Promise(setImmediate);

test("VS Code validates host registry, remote API paths and SSE identity", () => {
  const id = "s_" + "a".repeat(32);
  const remote = "/api/hosts/build_2/api";
  const api = (method, path) => ext.validateWebviewMessage({ type: "api_request", payload: { method, path } });
  for (const [method, path] of [["GET", "/api/hosts"], ["GET", "/api/hosts/quotas"],
    ["GET", remote + "/events"], ["POST", remote + `/sessions/${id}/messages`],
    ["GET", remote + `/sessions/${id}/stream?after=2`]]) {
    assert.equal(api(method, path).payload.path, path);
  }
  for (const path of [remote + "/hosts/remote/api/events", remote + "/design/status",
    remote + "/%2e%2e/models", remote + "/history/codex/..", remote + "/sessions/s_invalid",
    "/api/hosts/local/api/events", "/api/hosts/invalid%2Fid/api/events"]) {
    assert.throws(() => api("GET", path));
  }
  assert.throws(() => api("POST", "/api/hosts"));
  assert.throws(() => api("DELETE", remote + `/sessions/${id}/messages`));
  const sse = (payload) => ext.validateWebviewMessage({ type: "sse_open", streamId: "st_1", payload });
  assert.deepEqual(sse({ sessionId: id, hostId: "build_2", afterId: 9, expectedEpoch: "g_first" }).payload,
    { sessionId: id, hostId: "build_2", afterId: 9, expectedEpoch: "g_first" });
  assert.throws(() => sse({ sessionId: "global", hostId: "invalid/host" }));
  assert.throws(() => sse({ sessionId: id, hostId: "build_2", expectedEpoch: "g_first\r\n" }));
});

test("VS Code host switch routes RPC and SSE, hides Design Mode and uses the new epoch snapshot", async () => {
  let fromHost;
  const vmModule = { exports: {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../vscode-ext/ui/bridge.js"), "utf8"), {
    module: vmModule, window: { addEventListener: (_type, callback) => { fromHost = callback; } },
    setTimeout() {}, clearTimeout() {},
  });
  const registry = [
    { host_id: "desktop", local: true, online: true, label: "Рабочий ПК", attention_count: 0 },
    { host_id: "build", local: false, online: true, label: "Сборка", attention_count: 3 },
    { host_id: "offline", local: false, online: false, label: "Резерв" },
  ];
  const session = (suffix, title) => ({ id: "s_" + suffix.repeat(32), title, provider: "codex", status: "idle" });
  const local = session("a", "Локальный"), remote = session("b", "Удалённый"), fresh = session("c", "После запуска");
  const seen = [];
  const prefix = "/api/hosts/build";
  let remoteEpoch = "g_first";
  function receive(message) { fromHost({ data: message }); }
  const client = vmModule.exports.createVsCodeBridge({
    getState: () => ({}),
    setState() {},
    postMessage(raw) {
      assert.doesNotMatch(JSON.stringify(raw), /Authorization|Bearer|token_file/i);
      const message = ext.validateWebviewMessage(raw);
      seen.push(message);
      if (!message.reqId) return;
      let result = {};
      if (message.type === "get_config") result = { visible: true };
      if (message.type === "api_request") {
        const path = message.payload.path;
        const isRemote = path.startsWith(prefix);
        const route = isRemote ? path.slice(prefix.length) : path;
        const epoch = isRemote ? remoteEpoch : "g_local";
        const row = isRemote ? remote : local;
        if (route === "/api/hosts") result = { hosts: registry };
        if (route === "/api/health") result = { design_mode: true, epoch };
        if (route.startsWith("/api/sessions?")) result = { sessions: [row] };
        if (route === "/api/sessions/" + row.id) result = { session: row, epoch, stream_after_event_id: 7 };
      }
      queueMicrotask(() => receive({ type: "rpc_response", reqId: message.reqId, ok: true, result }));
    },
  });
  const elements = mountChat(client, { acquireVsCodeApi: () => ({}) });
  const get = (id) => elements.get(id);
  const rows = () => get("session-list").children.filter((row) => row.dataset.sessionId).map((row) => row.dataset.sessionId);
  await tick();
  const select = get("web-host");
  assert.equal(get("web-host-controls").hidden, false);
  assert.match(select.children[1].textContent, /В сети.*Требуют внимания: 3/);
  assert.match(select.children[2].textContent, /Нет связи/);
  assert.equal(select.value, "desktop");
  assert.equal(select.title, select.children[0].textContent);
  assert.equal(get("web-host-controls").hidden, false);
  assert.equal(get("btn-design").hidden, false);
  assert.ok(rows().includes(local.id));

  select.value = "build";
  await select.handlers.get("change")({ currentTarget: select });
  assert.equal(get("btn-design").hidden, true);
  assert.equal(get("design-panel").hidden, true);
  assert.ok(rows().includes(remote.id));
  assert.ok(!rows().includes(local.id));
  assert.ok(seen.some((msg) => msg.payload?.path === prefix + "/api/sessions/" + remote.id));
  const streams = () => seen.filter((msg) => msg.type === "sse_open" && msg.payload.hostId === "build");
  assert.ok(streams().some((msg) => msg.payload.sessionId === remote.id && msg.payload.expectedEpoch === "g_first"));
  const global = streams().find((msg) => msg.payload.sessionId === "global");
  const emit = (type, epoch, event_id, payload) => receive({ type: "sse_event", streamId: global.streamId,
    event: { type, epoch, host_id: "build", event_id, payload } });
  emit("snapshot", "g_first", 90, { sessions: [remote], through_event_id: 90 });
  emit("session_updated", "g_second", 1, { session: fresh });
  assert.ok(!rows().includes(fresh.id));
  remoteEpoch = "g_second";
  emit("snapshot", "g_second", 0, { sessions: [fresh], through_event_id: 0 });
  emit("session_updated", "g_second", 1, { session: remote });
  await tick();
  assert.ok(rows().includes(fresh.id));
  assert.ok(rows().includes(remote.id));
  assert.ok(streams().some((msg) => msg.payload.sessionId === remote.id && msg.payload.expectedEpoch === "g_second"));

  select.value = "desktop";
  await select.handlers.get("change")({ currentTarget: select });
  assert.equal(get("btn-design").hidden, false);
  assert.ok(rows().includes(local.id));
  assert.ok(!rows().includes(remote.id));
});

test("Extension Host SSE resumes a remote stream after the reset snapshot watermark", async () => {
  const requests = [];
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "orch-ext-remote-"));
  const tokenPath = path.join(tmp, "orch-gateway.token");
  fs.writeFileSync(tokenPath, "fixture-local-bearer");
  const server = http.createServer((req, res) => {
    requests.push({ path: req.url, headers: req.headers });
    const first = requests.length === 1;
    const event = { type: first ? "snapshot" : "session_updated", event_id: first ? 1 : 3,
      host_id: "build", epoch: "g_second", payload: first ? { through_event_id: 2, sessions: [] } : {} };
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(`id: ${event.event_id}\nevent: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let close;
  try {
    const client = new ext.GatewayClient({ port: server.address().port, tokenPath });
    await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => reject(new Error("remote SSE reconnect timed out")), 4000);
      close = client.openSseStream("global", 73, (event) => {
        if (event.type === "session_updated") {
          clearTimeout(deadline);
          close();
          resolve();
        }
      }, undefined, { hostId: "build", expectedEpoch: "g_first" });
    });
    assert.deepEqual(requests.map(({ path, headers }) => [path, headers["last-event-id"],
      headers["x-expected-epoch"], headers.authorization]), [
      ["/api/hosts/build/api/events", "73", "g_first", "Bearer fixture-local-bearer"],
      ["/api/hosts/build/api/events", "2", "g_second", "Bearer fixture-local-bearer"],
    ]);
  } finally {
    close?.();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
const clickEvent = () => ({ stopPropagation() {}, preventDefault() {} });

test("C2 selects a registered host and reports a 503 with its status", async () => {
  const paths = [], unavailable = [];
  const web = bridge.createWebBridge({ hostId: "second", onUnavailable: (text) => unavailable.push(text),
    async fetchImpl(path, options) {
      paths.push(path);
      assert.equal(options.credentials, "same-origin");
      if (path === "/api/chat/v1/hosts") return new Response(JSON.stringify({ hosts: [
        { host_id: "first", label: "Online", online: true }, { host_id: "second", label: "Offline", online: false },
      ] }));
      assert.equal(options.headers["X-Pult"], "1");
      return new Response(JSON.stringify({ error: "Шлюз хоста недоступен." }), { status: 503 });
    },
  });
  const config = await web.getConfig();
  assert.equal(config.hosts.length, 2);
  assert.equal(config.hostId, "second");
  await assert.rejects(web.request("PATCH", "/api/sessions/s_one", { title: "Draft" }), { status: 503 });
  assert.deepEqual(unavailable, ["Шлюз хоста недоступен."]);
  assert.deepEqual(paths, ["/api/chat/v1/hosts", "/api/chat/v1/hosts/second/api/sessions/s_one"]);
});

test("C2 mobile opens the list first and keeps a failed draft and its key across chat navigation", async () => {
  const session = { id: "s_mobile", provider: "codex", status: "idle" };
  let failed = false;
  const f = chatFixture({ kind: "web", sessions: [session, { id: "s_other" }],
    config: { basePath: "/api/chat/v1/hosts/pc", hostId: "pc", hosts: [{ host_id: "pc", label: "ПК", online: true }] },
    runtime: { window: { matchMedia: (query) => ({ matches: query === "(max-width: 760px)", addEventListener() {} }) } },
    request(method, route) {
      if (method !== "POST" || route !== "/api/sessions/s_mobile/messages") return undefined;
      if (failed) return { message_id: 9 };
      failed = true;
      throw Object.assign(new Error("Шлюз хоста недоступен."), { status: 503 });
    },
  });
  await tick();
  assert.match(f.get("shell").className, /web-ui/);
  assert.doesNotMatch(f.get("shell").className, /web-show-chat/);
  assert.equal(f.get("web-host-label").hidden, false);
  await f.row(session.id).handlers.get("click")();
  assert.match(f.get("shell").className, /web-show-chat/);
  const input = f.get("input-text");
  input.value = "Мобильный черновик";
  await f.click("btn-send");
  assert.equal(input.value, "Мобильный черновик");
  assert.match(f.get("banner").textContent, /Шлюз хоста недоступен/);
  f.click("btn-chat-back");
  assert.doesNotMatch(f.get("shell").className, /web-show-chat/);
  await f.row("s_other").handlers.get("click")();
  assert.equal(input.value, "");
  f.click("btn-chat-back");
  await f.row(session.id).handlers.get("click")();
  assert.equal(input.value, "Мобильный черновик");
  await f.click("btn-send");
  const [first, second] = f.calls.filter((call) => call.route === "/api/sessions/s_mobile/messages");
  assert.ok(first.body.idempotency_key);
  assert.equal(second.body.idempotency_key, first.body.idempotency_key);
  assert.equal(input.value, "");
  const css = fs.readFileSync(path.join(__dirname, "../vscode-ext/ui/app.css"), "utf8");
  assert.match(css, /@media \(max-width: 760px\)[\s\S]*\.web-ui\.web-show-chat \.sidebar \{ display: none; \}/);
  assert.match(css, /\.web-ui \.perm-actions button,[\s\S]*min-height: 44px/);
});

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function chatFixture({ sessions = [], items = [], models = [], quotas = [], workspaceCwd = "", taskTrackerUrl = "",
  request, runtime, saved = {}, config = {}, kind, hosts } = {}) {
  const stored = new Map(sessions.map((s) => [s.id, { provider: "codex", status: "idle", mode: "default", ...s }]));
  const fixture = { calls: [], streams: [], tabs: [], notices: [], statuses: [], externals: [], saved, stored };
  const fakeBridge = {
    kind,
    async getConfig() { return { workspaceCwd, taskTrackerUrl, ...config }; },
    ...(hosts ? { async listHosts() { return hosts; }, setHost(host) { fixture.host = host; } } : {}),
    async openInNewTab(sessionId, historyKey, title, status) { fixture.tabs.push({ sessionId, historyKey, title, status }); },
    async setTabsMode(enabled) { fixture.push("tabs_mode", { enabled }); },
    reportTabSession({ status, ...target }) {
      fixture.reportedTab = { ...target, status };
      fixture.saved.sessionTab = target;
    },
    async showDiff(before, after, title) { fixture.diff = [before, after, title]; },
    async openExternal(url) { fixture.externals.push(url); },
    async savePastedImage(payload) {
      fixture.image = payload;
      return { path: "C:/uploads/design-element.png", name: payload.name };
    },
    getState: () => fixture.saved,
    setState(value) { fixture.saved = value; },
    onHostPush(fn) { fixture.push = fn; },
    notifyStatus(text) { fixture.statuses.push(text); },
    notifyAttention(payload) { fixture.notices.push({ ...payload }); },
    subscribeGlobalEvents(fn) {
      fixture.global = fn;
      fixture.globalSubscriptions = (fixture.globalSubscriptions || 0) + 1;
      return () => {};
    },
    subscribeStream(id, after, emit, status) {
      const sub = { id, after, emit, status, closed: false };
      fixture.streams.push(sub);
      return () => { sub.closed = true; };
    },
    async request(method, route, body) {
      fixture.calls.push({ method, route, body: { ...body } });
      const override = request && request(method, route, body);
      if (override !== undefined) return override;
      if (route === "/api/models") return { models };
      if (route === "/api/quotas") return { providers: quotas };
      if (route.startsWith("/api/history?")) return { items };
      if (route.startsWith("/api/sessions?")) {
        const params = new URLSearchParams(route.split("?")[1]);
        const cwd = params.get("cwd");
        const scoped = [...stored.values()].filter((s) => !cwd || s.cwd === cwd);
        return { sessions: scoped.filter((s) => params.get("only_deleted") === "1" ? s.deleted_at :
          !s.deleted_at && (!s.archived || params.get("include_archived") === "1")).map((s) => ({ ...s })),
          archived_count: scoped.filter((s) => s.archived && !s.deleted_at).length,
          deleted_count: scoped.filter((s) => s.deleted_at).length };
      }
      if (route.endsWith("/dismiss-errors")) {
        const ids = [];
        for (const s of stored.values()) {
          if (s.status !== "error" || s.deleted_at || s.archived || (body?.cwd && body.cwd !== s.cwd)) continue;
          ids.push(s.id);
          Object.assign(s, { attention_dismissed_at: new Date().toISOString(), attention_dismissed_event_id: s.last_event_id });
        }
        return { session_ids: ids, dismissed: ids.length };
      }
      if (/\/(trash|restore)$/.test(route)) {
        const s = stored.get(route.split("/").at(-2));
        if (route.endsWith("/trash")) s.deleted_at = new Date().toISOString();
        else Object.assign(s, { archived: 0, deleted_at: "" });
        return { session: { ...s } };
      }
      if (route.endsWith("/sleep")) {
        const s = stored.get(route.split("/").at(-2));
        Object.assign(s, { sleeping: 1, slept_at: new Date().toISOString() });
        return { session: { ...s } };
      }
      const id = route.split("/").pop();
      if (stored.has(id)) {
        const s = stored.get(id);
        if (method === "PATCH") {
          Object.assign(s, body);
          if (body.read_reply_event_id && body.read_reply_event_id === s.unread_reply_event_id) s.unread_reply_event_id = 0;
          if (body.attention_dismissed) Object.assign(s, { attention_dismissed_at: new Date().toISOString(),
            attention_dismissed_event_id: s.last_event_id || 0 });
        }
        if (method === "DELETE") { stored.delete(id); return { ok: true }; }
        return { session: { ...s }, messages: [{ id: 1, role: "user", text: "history of " + id }] };
      }
      return {};
    },
  };
  const elements = mountChat(fakeBridge, runtime);
  fixture.elements = elements;
  fixture.get = (id) => elements.get(id);
  fixture.click = (id) => elements.get(id).handlers.get("click")(clickEvent());
  fixture.rows = () => elements.get("session-list").children.filter((row) => row.dataset.sessionId);
  fixture.row = (id) => fixture.rows().find((row) => row.dataset.sessionId === id);
  fixture.menu = (row, context = false) => {
    if (context) row.handlers.get("contextmenu")({ ...clickEvent(), clientX: 10, clientY: 20 });
    else row.querySelector(".session-menu-btn").handlers.get("click")(clickEvent());
    return fixture.get("session-context-menu");
  };
  fixture.action = (row, label, context) => {
    const button = fixture.menu(row, context).children.find((b) => b.textContent === label);
    assert.ok(button, label);
    return button.handlers.get("click")(clickEvent());
  };
  fixture.confirm = (host, choice) => host.querySelector(".session-confirm").children
    .find((b) => b.dataset.confirm === choice).handlers.get("click")(clickEvent());
  return fixture;
}

test("Design Mode overlay ignores synthetic clicks and never captures form controls or private nodes", () => {
  const { execFileSync } = require("node:child_process");
  const script = execFileSync("python", ["-X", "utf8", "-c",
    "from gateway.design_mode import overlay; print(overlay(set()))"], {
    cwd: path.join(__dirname, ".."), encoding: "utf8",
  });
  const handlers = new Map();
  const bindingCalls = [];
  const box = { x: 0, y: 0, left: 0, top: 0, right: 40, bottom: 20, width: 40, height: 20 };
  const publicText = { nodeType: 3, data: "Visible", parentElement: null, getRootNode: () => document };
  let protectedNodes = [];
  class Element {
    constructor(tag, isPrivate = false) {
      this.nodeType = 1;
      this.localName = tag;
      this.classList = [];
      this.isPrivate = isPrivate;
      this.style = { setProperty() {} };
    }
    get value() { throw new Error("The overlay read form data"); }
    getRootNode() { return document; }
    matches(selector) {
      return Boolean(this.closest(selector));
    }
    closest(selector) {
      return selector.includes("input") && (this.isPrivate || ["input", "textarea", "select"].includes(this.localName))
        ? this : null;
    }
    getAttribute() { return null; }
    getBoundingClientRect() { return box; }
    getClientRects() { return [box]; }
    querySelectorAll() { return []; }
    contains(node) { return node === publicText; }
  }
  const document = {
    createElement: (tag) => new Element(tag),
    querySelectorAll: (selector) => selector.includes("input") ? protectedNodes : [],
    createRange: () => ({ selectNodeContents() {}, getClientRects: () => [box] }),
    createTreeWalker: () => {
      const nodes = [publicText, ...protectedNodes, ...protectedNodes.map((parentElement) => ({
        nodeType: 3, parentElement, getRootNode: () => document,
        get data() { throw new Error("The overlay read protected text"); },
      }))];
      return { nextNode: () => nodes.shift() };
    },
    documentElement: { clientWidth: 700, clientHeight: 480 },
  };
  const window = { addEventListener: (name, handler) => handlers.set(name, handler) };
  const context = vm.createContext({ window, top: window, document, Element, NodeFilter: { SHOW_ELEMENT: 1, SHOW_TEXT: 4 },
    CSS: { escape: (value) => value }, innerWidth: 700, innerHeight: 480, scrollX: 0, scrollY: 0, devicePixelRatio: 1,
    location: { origin: "http://localhost", protocol: "http:", hostname: "localhost", href: "http://localhost/" },
    getComputedStyle: () => ({ getPropertyValue: () => "" }), orchDesignClick: (id) => bindingCalls.push(id),
  });
  vm.runInContext(script, context);
  const click = (el, isTrusted = true) => handlers.get("click")({
    isTrusted, button: 0, composedPath: () => [el], preventDefault() {}, stopImmediatePropagation() {},
  });
  const button = new Element("button");
  button.isConnected = true;
  publicText.parentElement = button;
  const password = new Element("input");
  const privateNode = new Element("span", true);
  for (const target of [password, new Element("textarea"), new Element("select"), privateNode]) click(target);
  click(button, false);
  assert.deepEqual(bindingCalls, []);
  protectedNodes = [password, privateNode];
  click(button);
  assert.deepEqual(bindingCalls, ["1"]);
  const capture = context.orchDesignRead(1);
  assert.equal(capture.unsafe, true);
  assert.equal(capture.text_snippet, "Visible");
});

test("Local Design Mode previews an SSE capture, then sends its comment and an image without replacing the draft", async () => {
  const session = { id: "s_design", title: "Review", provider: "codex", status: "idle" };
  const artifact = "d_" + "a".repeat(32);
  const base64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWZkAAAAASUVORK5CYII=";
  const element = { schema: "element/v1", url: "http://localhost:3100/view",
    selector: '<img src=x onerror="alert(1)">', artifact_id: artifact, styles: { color: "red" } };
  const request = (method, route) => {
    if (route === "/api/health") return { design_mode: true };
    if (route === "/api/design/status") return { running: false };
    if (route === "/api/design/start") return { running: true, url: element.url };
    if (route === "/api/design/stop") return { running: false };
    if (route === "/api/design/artifacts/" + artifact) return { mime: "image/png", base64 };
    if (method === "POST" && route.endsWith("/messages")) return { message_id: 2 };
  };
  const f = chatFixture({ kind: "vscode", runtime: { acquireVsCodeApi() {} }, sessions: [session], request });
  await tick();
  assert.equal(f.get("btn-design").hidden, false);
  await f.click("btn-design");
  f.get("design-url").value = element.url;
  await f.click("btn-design-start");
  assert.equal(f.get("btn-design-stop").disabled, false);
  f.global({ type: "snapshot", payload: { sessions: [session], through_event_id: 0 } });
  f.global({ type: "design_captured", event_id: 1, payload: { element, artifact_id: artifact } });
  await tick();
  assert.equal(f.get("design-preview").hidden, false);
  assert.equal(f.get("design-selector").textContent, element.selector);
  assert.equal(f.get("design-selector").writes, 0);
  assert.equal(f.get("design-image").children[0].src, "data:image/png;base64," + base64);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages")), false);
  f.get("input-text").value = "Черновик";
  f.get("design-comment").value = "Поменяй цвет";
  await f.click("btn-design-send");
  const send = f.calls.find((call) => call.route === "/api/sessions/s_design/messages");
  assert.match(send.body.text, /Поменяй цвет[\s\S]*element\/v1/);
  assert.equal(send.body.attachments[0].type, "image");
  assert.equal(send.body.attachments[0].path, "C:/uploads/design-element.png");
  assert.equal(f.image.base64, base64);
  assert.equal(f.get("input-text").value, "Черновик");
  assert.equal(f.get("design-preview").hidden, true);
  f.global({ type: "design_captured", event_id: 2, payload: { element: { ...element, artifact_id: null } } });
  await tick();
  await f.click("btn-design-dismiss");
  assert.equal(f.get("design-preview").hidden, true);
  assert.equal(f.calls.filter((call) => call.route.endsWith("/messages")).length, 1);
  await f.click("btn-design-stop");
  assert.equal(f.get("btn-design-stop").disabled, true);

  const remote = chatFixture({ kind: "web", sessions: [session], request, config: { basePath: "/mock" } });
  await tick();
  remote.global({ type: "snapshot", payload: { sessions: [session], through_event_id: 0 } });
  remote.global({ type: "design_captured", event_id: 1, payload: { element } });
  assert.equal(remote.get("btn-design").hidden, true);
  assert.equal(remote.calls.some((call) => call.route.startsWith("/api/design/")), false);
});

test("A completed chat refreshes while another chat changes and a third is removed", async () => {
  const first = { id: "s_finishing", title: "First", status: "working", last_event_id: 10,
    updated_at: "2026-12-07T12:10:00Z" };
  const other = { id: "s_background", title: "Other", status: "idle", last_event_id: 9,
    updated_at: "2026-12-07T12:09:00Z" };
  const removed = { id: "s_removed", title: "Removed" };
  const complete = { ...first, status: "idle", last_event_id: 12, updated_at: "2026-12-07T12:12:00Z" };
  let reload;
  const f = chatFixture({ sessions: [first, other, removed], request(_method, route) {
    if (reload && route.startsWith("/api/sessions?")) return reload.promise;
  } });
  await tick();
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [...f.stored.values()] } });
  reload = deferred();
  const stream = f.streams.find((s) => s.id === first.id);
  stream.emit({ type: "session_status", event_id: 11, payload: { status: "idle" } });
  stream.emit({ type: "turn_done", event_id: 12, payload: { stop_reason: "end_turn" } });
  f.global({ type: "session_updated", event_id: 2, payload: {
    session: { ...f.stored.get(other.id), status: "working", last_event_id: 13, updated_at: "2026-12-07T12:13:00Z" }
  } });
  f.global({ type: "session_deleted", event_id: 3, payload: { session_id: removed.id } });
  reload.resolve({ sessions: [{ ...f.stored.get(first.id), ...complete }, other, removed] });
  await tick();
  assert.equal(f.get("meta-status").textContent, "готов");
  assert.match(f.row(first.id).children[0].innerHTML, /chat-status ready/);
  assert.match(f.row(other.id).children[0].innerHTML, /chat-status working/);
  assert.equal(f.row(removed.id), undefined);
});

test("A late completion and list reply cannot clear the next queued turn", async () => {
  const first = { id: "s_queued", title: "Queued", status: "working", last_event_id: 10,
    updated_at: "2026-12-07T12:10:00Z" };
  const complete = { ...first, status: "idle", last_event_id: 12, updated_at: "2026-12-07T12:12:00Z" };
  let reload;
  const f = chatFixture({ sessions: [first], request(_method, route) {
    if (reload && route.startsWith("/api/sessions?")) return reload.promise;
  } });
  await tick();
  const session = f.stored.get(first.id);
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [{ ...session }] } });
  const next = { ...session, status: "working", last_event_id: 14, updated_at: "2026-12-07T12:14:00Z" };
  f.global({ type: "session_updated", event_id: 2, payload: { session: next } });
  reload = deferred();
  const stream = f.streams.find((s) => s.id === first.id);
  stream.emit({ type: "session_status", event_id: 11, payload: { status: "idle" } });
  assert.equal(f.get("meta-status").textContent, "работает");
  stream.emit({ type: "turn_done", event_id: 12, payload: { stop_reason: "end_turn" } });
  assert.equal(f.get("meta-status").textContent, "работает");
  reload.resolve({ sessions: [complete] });
  await tick();
  assert.equal(f.get("meta-status").textContent, "работает");
  assert.match(f.row(first.id).children[0].innerHTML, /chat-status working/);
});

test("Returning to a hidden chat window reloads a snapshot after a missed status", async () => {
  const first = { id: "s_focus", title: "Focus", status: "working", last_event_id: 10,
    updated_at: "2026-12-07T12:10:00Z" };
  const firstWindow = chatFixture({ sessions: [first] });
  const secondWindow = chatFixture({ sessions: [first] });
  const snapshot = (f, event_id, session) => f.global({
    type: "snapshot", event_id, payload: { sessions: [session] }
  });
  await tick();
  for (const f of [firstWindow, secondWindow]) snapshot(f, 1, { ...f.stored.get(first.id) });
  secondWindow.push("visibility", { visible: false });
  const complete = { ...first, status: "idle", last_event_id: 12, updated_at: "2026-12-07T12:12:00Z" };
  firstWindow.global({ type: "session_updated", event_id: 2, payload: { session: complete } });
  assert.match(firstWindow.row(first.id).children[0].innerHTML, /chat-status ready/);
  assert.match(secondWindow.row(first.id).children[0].innerHTML, /chat-status working/);
  secondWindow.push("visibility", { visible: true });
  assert.equal(secondWindow.globalSubscriptions, 2);
  snapshot(secondWindow, 2, complete);
  assert.equal(secondWindow.get("meta-status").textContent, "готов");
  assert.match(secondWindow.row(first.id).children[0].innerHTML, /chat-status ready/);
});

test("Late gateway and native history replies cannot replace the next chat or a new draft", async () => {
  const waiting = new Map();
  const a = { id: "s_a", title: "A" };
  const b = { id: "s_b", title: "B" };
  const item = { provider: "claude", native_id: "native", title: "Native" };
  const f = chatFixture({ sessions: [a, b], items: [item], request: (_m, route) => waiting.get(route)?.promise });
  await tick();
  const timeline = f.get("timeline");
  const oldStream = f.streams[0];
  const select = (id) => f.row(id).handlers.get("click")();
  const native = () => f.get("session-list").children.find((row) => row.dataset.historyId).handlers.get("click")();
  const source = "/api/sessions/s_a";
  const journal = "/api/history/claude/native?max_messages=100";
  for (const [path, open] of [[source, () => select(a.id)], [journal, native]]) {
    for (const next of ["chat", "draft"]) {
      const slow = deferred();
      waiting.set(path, slow);
      open();
      assert.equal(f.streams.at(-1).closed, true);
      if (next === "chat") await select(b.id);
      else f.click("btn-new-chat");
      slow.resolve({ session: a, messages: [{ role: "user", text: "late reply" }] });
      await tick();
      oldStream.emit({ type: "text_delta", payload: { delta: "stale" } });
      if (next === "chat") {
        assert.equal(f.get("meta-title").textContent, "B");
        assert.match(timeline.children[0].innerHTML, /history of s_b/);
      } else {
        assert.equal(f.get("meta-chat").hidden, true);
        assert.deepEqual(timeline.children, [f.get("welcome")]);
      }
      waiting.delete(path);
      await select(b.id);
    }
  }
});

function splitFixture(options = {}) {
  const parent = { id: "s_parent", title: "Родитель", provider: "claude", native_session_id: "parent" };
  const child = { id: "s_child", title: "Дочерний чат", status: "working", provider: "codex",
    link_kind: "peer", parent_native_key: "claude:parent", updated_at: "2026-12-07T08:00:00Z" };
  const older = { ...child, id: "s_older", title: "Первый вызов", updated_at: "2026-12-06T08:00:00Z" };
  const runtime = { window: { innerWidth: 1440 }, ...options.runtime };
  const f = chatFixture({ sessions: [parent, older, child], ...options, runtime });
  f.split = (id) => f.action(f.row(id), "Открыть во второй колонке");
  return f;
}

const raceModels = [
  { provider: "codex", label: "Codex", supported: true, available: true, default_model: "codex-fixture",
    models: [{ id: "codex-fixture", efforts: ["high"] }] },
  { provider: "claude", label: "Claude", supported: true, available: true, default_model: "claude-fixture",
    models: [{ id: "claude-fixture", efforts: [] }, { id: "claude-second", efforts: [] }] },
];

test("New chat sends worktree only when enabled for the selected Git folder", async () => {
  const cwd = "C:/repo", plain = "C:/plain";
  const f = chatFixture({ workspaceCwd: cwd, models: raceModels, runtime: { window: { innerWidth: 1440 } },
    request: (method, route) => {
      if (route.startsWith("/api/projects/git?")) return { is_git: new URLSearchParams(route.split("?")[1]).get("cwd") === cwd };
      if (route === "/api/projects") return { projects: [{ name: "Plain", cwd: plain }] };
      if (method === "POST" && route === "/api/sessions") return { session: { id: "s_created", provider: "codex", cwd } };
      return undefined;
    } });
  await tick();
  const choice = f.get("new-worktree");
  assert.equal(choice.disabled, false);
  assert.equal(f.get("btn-race").disabled, false);
  choice.checked = true;
  f.get("input-text").value = "Isolate the edit";
  await f.click("btn-send");
  assert.equal(f.calls.find((call) => call.method === "POST" && call.route === "/api/sessions").body.worktree, true);
  const projects = f.get("project-filter");
  projects.value = plain;
  projects.handlers.get("change")();
  await f.click("btn-new-chat");
  await tick();
  assert.equal(choice.checked, false);
  assert.equal(choice.disabled, true);
  assert.equal(f.get("btn-race").disabled, true);
  assert.equal(f.get("worktree-hint").textContent, "Папка без git: файлы общие");
});

test("Race posts both selected candidates and opens their worktrees in two columns", async () => {
  const cwd = "C:/repo";
  const sides = raceModels.map((item, index) => ({ id: "s_race_" + index, title: item.label,
    provider: item.provider, status: "working", cwd: "C:/orch-wt/" + index, project_cwd: cwd,
    worktree_path: "C:/orch-wt/" + index, worktree_branch: "orch/candidate" + index, worktree_base_sha: "base" }));
  const f = chatFixture({ workspaceCwd: cwd, models: raceModels, runtime: { window: { innerWidth: 1440 } },
    request: (_method, route) => {
      if (route.startsWith("/api/projects/git?")) return { is_git: true };
      if (route === "/api/races") {
        for (const session of sides) f.stored.set(session.id, session);
        return { sessions: sides, race_group_id: "r_fixture", base_sha: "base" };
      }
      return undefined;
    } });
  await tick();
  f.click("btn-race");
  assert.equal(f.get("race-dialog").open, true);
  f.get("sel-race-right-model").value = "claude-second";
  f.get("race-prompt").value = "Compare fixes";
  await f.get("race-form").handlers.get("submit")(clickEvent());
  const posted = f.calls.find((call) => call.route === "/api/races").body;
  assert.equal(posted.cwd, cwd);
  assert.equal(posted.prompt, "Compare fixes");
  assert.deepEqual(JSON.parse(JSON.stringify(posted.candidates)), [
    { provider: "codex", model: "codex-fixture" }, { provider: "claude", model: "claude-second" },
  ]);
  assert.equal(f.get("btn-split-view").attrs["aria-pressed"], "true");
  assert.equal(f.get("secondary-pane").hidden, false);
  assert.deepEqual(f.streams.filter((stream) => !stream.closed).map((stream) => stream.id).sort(), sides.map((s) => s.id));
  assert.equal(f.get("worktree-branch").textContent, "orch/candidate0");
  assert.equal(f.get("secondary-worktree-branch").textContent, "orch/candidate1");
  assert.equal(f.get("race-dialog").open, false);
});

test("Changes renders literal diff text and preserves a stale comment for explicit reattachment", async () => {
  const session = { id: "s_review", title: "Review", cwd: "C:/repo" };
  const unsafe = '<img src=x onerror="throw Error()">';
  let rev = "v1";
  const f = chatFixture({ sessions: [session], request: (_method, route) => {
    if (route.endsWith("/diff")) return { diff_rev: rev, untracked_files: ["new.txt"], files: [
      { path: "fix.txt", additions: 1, deletions: 0, hunks: [
        { old_start: 0, old_count: 0, new_start: 1, new_count: 1, lines: [
          { old_line: null, new_line: 1, line: 1, side: "new", kind: "+", text: unsafe, context_hash: rev + "-anchor" },
        ] },
      ] },
    ] };
    if (route.endsWith("/diff/comment")) {
      if (rev === "v1") {
        rev = "v2";
        throw Object.assign(new Error("Stale"), { status: 409, data: { stale: true, current_diff_rev: rev } });
      }
      return { ok: true };
    }
    return undefined;
  } });
  await tick();
  await f.click("btn-diff");
  const firstLine = f.get("diff-files").querySelector(".diff-line");
  assert.equal(firstLine.children[2].textContent, "+ " + unsafe);
  assert.equal(firstLine.writes, 0);
  firstLine.handlers.get("click")();
  const note = f.get("diff-notes").children[0].children[0];
  note.value = "Verify the name";
  note.handlers.get("input")();
  await f.click("btn-diff-send");
  assert.equal(f.get("diff-dialog").open, true);
  assert.equal(f.get("btn-diff-send").disabled, true);
  assert.match(f.get("diff-status").textContent, /устарел/);
  await f.click("btn-diff-refresh");
  const archived = f.get("diff-notes").children[0].children[0];
  assert.equal(archived.value, "Verify the name");
  assert.equal(archived.readOnly, true);
  f.get("diff-files").querySelector(".diff-line").handlers.get("click")();
  const nextNote = f.get("diff-notes").children[2].children[0];
  nextNote.value = archived.value;
  nextNote.handlers.get("input")();
  await f.click("btn-diff-send");
  const [first, second] = f.calls.filter((call) => call.route.endsWith("/diff/comment"));
  assert.equal(first.body.comments[0].diff_rev, "v1");
  assert.equal(second.body.comments[0].diff_rev, "v2");
  assert.equal(second.body.comments[0].context_hash, "v2-anchor");
  assert.equal(second.body.comments[0].text, "Verify the name");
  assert.ok(second.body.idempotency_key);
  assert.equal(f.get("diff-dialog").open, false);
});

test("Removing a dirty copy displays blockers before a separate force confirmation", async () => {
  const session = { id: "s_copy", cwd: "C:/orch-wt/copy", worktree_path: "C:/orch-wt/copy",
    worktree_branch: "orch/fixture", worktree_base_sha: "base" };
  const f = chatFixture({ sessions: [session], request: (_method, route, body) => {
    if (!route.endsWith("/worktree/remove")) return undefined;
    if (!body.force) throw Object.assign(new Error("Blocked"), { status: 409, data: {
      blockers: { active: false, dirty_files: ["fix.txt"], untracked_files: ["new.txt"], unmerged_commits: ["abc"] },
      confirm_token: "tok_dirty_1234",
    } });
    assert.equal(body.confirm_token, "tok_dirty_1234");
    const updated = { ...f.stored.get(session.id), worktree_path: "" };
    f.stored.set(session.id, updated);
    return { session: updated };
  } });
  await tick();
  f.click("btn-remove-worktree");
  assert.equal(f.calls.some((call) => call.route.endsWith("/worktree/remove")), false);
  await f.click("btn-worktree-confirm");
  assert.equal(f.get("worktree-remove-dialog").open, true);
  const blockers = f.get("worktree-blockers").children.filter((entry) => entry.children.length);
  assert.deepEqual(blockers.map((entry) => entry.children[0].textContent), ["fix.txt", "new.txt", "abc"]);
  assert.equal(f.get("btn-worktree-confirm").textContent, "Удалить с изменениями");
  await f.click("btn-worktree-confirm");
  assert.equal(f.get("worktree-remove-dialog").open, false);
  assert.equal(f.get("worktree-branch").textContent, "Копия удалена");
  assert.equal(f.get("btn-send").disabled, true);
});

test("Split button opens the freshest peer, row actions select only the second pane and tag it", async () => {
  const f = splitFixture();
  await tick();
  const left = f.get("timeline").children[0];
  await f.click("btn-split-view");
  assert.equal(f.get("secondary-title").textContent, "Дочерний чат");
  const child = f.streams.at(-1);
  assert.equal(child.id, "s_child");
  assert.equal(f.get("btn-split-view").attrs["aria-pressed"], "true");
  assert.equal(f.row(child.id).querySelector(".secondary-badge").hidden, false);
  assert.equal(f.row(child.id).querySelector(".secondary-badge").textContent, "2");
  await f.split("s_older");
  assert.equal(child.closed, true);
  assert.doesNotMatch(f.row(child.id).className, /active-secondary/);
  assert.match(f.row("s_older").className, /active-secondary/);
  assert.equal(f.get("timeline").children[0], left);
  assert.equal(f.streams[0].closed, false);
  f.click("btn-split-view");
  assert.equal(f.streams.at(-1).closed, true);
  assert.equal(f.get("secondary-pane").hidden, true);
});

test("Right SSE coalesces its own frames, keeps open folds and ignores superseded reads and streams", async () => {
  const frames = [], late = deferred();
  const f = splitFixture({ runtime: { requestAnimationFrame: (fn) => frames.push(fn) },
    request: (_m, route) => route === "/api/sessions/s_older" ? late.promise : undefined });
  await tick();
  const left = f.get("timeline").children[0];
  const opening = f.split("s_older");
  await f.split("s_child");
  late.resolve({ session: { id: "s_older" }, messages: [{ role: "user", text: "stale" }] });
  await opening;
  const right = f.get("secondary-timeline"), stream = f.streams.at(-1);
  assert.equal(stream.id, "s_child");
  assert.equal(f.streams.length, 2);
  const emit = (type, payload, event_id) => stream.emit({ type, payload, event_id });
  emit("thinking_delta", { delta: "Проверяю" }, 1);
  emit("tool_call", { call_id: "a", name: "Edit", before_text: "a", after_text: "b" }, 2);
  frames.shift()();
  const article = right.children[1];
  article.folds.forEach((fold) => { fold.open = true; });
  right.scrollHeight = 900; right.scrollTop = 20;
  emit("text_delta", { delta: "| файл |\n| --- |\n| ui/app.js:3 |" }, 3);
  emit("text_delta", { delta: "stale" }, 3);
  assert.equal(frames.length, 1);
  frames.shift()();
  assert.equal(article, right.children[1]);
  assert.match(article.innerHTML, /md-table/);
  assert.match(article.innerHTML, /file-link/);
  assert.doesNotMatch(article.innerHTML, /stale/);
  assert.ok(article.folds.every((fold) => fold.open));
  assert.equal(right.scrollTop, 20);
  assert.equal(f.get("btn-secondary-scroll-bottom").hidden, false);
  await article.querySelector(".tool-diff-btn").handlers.get("click")(clickEvent());
  assert.deepEqual(f.diff.slice(0, 2), ["a", "b"]);
  emit("turn_done", { message_id: 8 }, 4);
  assert.ok(article.querySelector(".copy-msg-btn"));
  assert.equal(left, f.get("timeline").children[0]);
  assert.equal(left.writes, 1);
  f.click("btn-secondary-close");
  emit("text_delta", { delta: "late" }, 5);
  assert.equal(frames.length, 0);
  assert.equal(stream.closed, true);
});

test("Right composer, interruption, queue and permission decisions target the visible chat", async () => {
  const f = splitFixture({ request: (_m, route, body) => {
    if (route.endsWith("/messages")) return { queued: body.delivery === "queue", message_id: 20 };
  } });
  await tick();
  await f.split("s_child");
  f.global({ type: "snapshot", payload: { sessions: [...f.stored.values()] } });
  const sub = f.streams.at(-1);
  const emit = (type, payload) => sub.emit({ type, payload });
  const input = f.get("secondary-input");
  input.value = "После проверки";
  await f.click("btn-secondary-queue");
  assert.equal(f.calls.at(-1).body.delivery, "queue");
  assert.equal(f.calls.at(-1).route, "/api/sessions/s_child/messages");
  await f.click("btn-secondary-stop");
  assert.equal(f.calls.at(-1).route, "/api/sessions/s_child/interrupt");
  for (const [index, option] of [[0, "allow_once"], [1, "reject_once"]]) {
    const p = { session_id: "s_child", request_id: "p" + index, tool: "Read" };
    emit("permission_request", p);
    f.global({ type: "permission_request", event_id: index + 1, payload: p });
    assert.equal(f.notices.length, 0);
    const tray = f.get("secondary-permissions-tray");
    await tray.children[0].querySelector(".perm-actions").children[index].handlers.get("click")();
    assert.equal(f.calls.at(-1).route, "/api/sessions/s_child/permission");
    assert.equal(f.calls.at(-1).body.option_id, option);
    assert.equal(tray.children.length, 0);
  }
  f.global({ type: "session_updated", event_id: 3, payload: { session: { ...f.stored.get("s_child"), status: "idle" } } });
  assert.equal(f.get("btn-secondary-send").hidden, false);
  assert.equal(f.get("secondary-status").textContent, render.chatStatus("idle").label);
  input.value = "Теперь";
  await input.handlers.get("keydown")({ key: "Enter", ctrlKey: true, preventDefault() {} });
  assert.equal(f.calls.at(-1).body.delivery, "default");
  assert.match(f.get("secondary-timeline").children.at(-1).innerHTML, /Теперь/);
  assert.equal(input.value, "");
});

test("Promotion swaps chats and drafts, deletion and direct selection retire duplicate subscriptions", async () => {
  const f = splitFixture();
  await tick();
  await f.split("s_child");
  f.get("input-text").value = "Для родителя";
  f.get("secondary-input").value = "Для ребёнка";
  await f.click("btn-secondary-promote");
  assert.equal(f.get("meta-title").textContent, "Дочерний чат");
  assert.equal(f.get("secondary-title").textContent, "Родитель");
  assert.equal(f.get("input-text").value, "Для ребёнка");
  assert.equal(f.get("secondary-input").value, "Для родителя");
  assert.deepEqual(f.streams.filter((s) => !s.closed).map((s) => s.id).sort(), ["s_child", "s_parent"]);
  await f.row("s_parent").handlers.get("click")();
  assert.equal(f.get("secondary-pane").hidden, true);
  await f.split("s_child");
  await f.action(f.row("s_child"), "Удалить…");
  await f.confirm(f.row("s_child"), "yes");
  assert.equal(f.streams.at(-1).closed, true);
  assert.equal(f.get("secondary-pane").hidden, true);
  await f.split("s_older");
  f.global({ type: "snapshot", payload: { sessions: [...f.stored.values()] } });
  f.global({ type: "session_deleted", event_id: 1, payload: { session_id: "s_older" } });
  assert.equal(f.streams.at(-1).closed, true);
  assert.equal(f.get("secondary-pane").hidden, true);
  assert.equal(f.get("meta-title").textContent, "Родитель");
});

test("Right history preview continues independently, shrinking suspends its stream and widening restores the draft", async () => {
  let resize;
  const item = { provider: "kimi", native_id: "j", title: "Архив CLI", model: "k2" };
  const f = splitFixture({ items: [item], runtime: { ResizeObserver: class {
    constructor(fn) { resize = fn; } observe() {}
  } }, request: (_m, route) => {
    if (route.startsWith("/api/history/kimi/j?")) return { messages: [{ role: "assistant", text: "Из журнала" }] };
    if (route.endsWith("/j/open")) return { session: { id: "s_older" } };
  } });
  await tick();
  const row = f.get("session-list").children.find((r) => r.dataset.historyId);
  await f.action(row, "Открыть во второй колонке", true);
  assert.match(row.className, /active-secondary/);
  assert.equal(f.get("secondary-history-bar").hidden, false);
  assert.equal(f.get("secondary-composer").hidden, true);
  assert.match(f.get("secondary-timeline").children[0].innerHTML, /Из журнала/);
  await f.click("btn-secondary-resume");
  assert.equal(f.get("secondary-composer").hidden, false);
  const sub = f.streams.at(-1);
  assert.equal(sub.id, "s_older");
  f.get("secondary-input").value = "Черновик";
  f.get("shell").clientWidth = 979;
  resize();
  assert.equal(sub.closed, true);
  f.get("shell").clientWidth = 980;
  resize();
  await tick();
  assert.equal(f.streams.at(-1).id, "s_older");
  assert.equal(f.streams.at(-1).closed, false);
  assert.equal(f.get("secondary-input").value, "Черновик");
  assert.equal(f.get("meta-title").textContent, "Родитель");
});

test("A live call opens its native journal in place when the peer appears in history", async () => {
  const parent = { id: "s_parent", title: "Родитель", provider: "claude" };
  const run = { source: "peer_run", run_id: "r_live", parent_gateway_id: parent.id, link_kind: "peer",
    provider: "codex", live_status: "working", title: "Проверка" };
  let recorded = false;
  const f = splitFixture({ sessions: [parent], request(_m, route) {
    if (route.startsWith("/api/history?")) return recorded ? { items: [{ ...run, native_id: "journal",
      source: "native", peer_run_id: run.run_id }] } : { active_peer_runs: [run] };
    if (route.startsWith("/api/history/codex/journal?")) return { messages: [{ role: "assistant", text: "Результат" }] };
  } });
  await tick();
  const left = f.get("timeline").children[0];
  recorded = true;
  await f.click("btn-split-view");
  assert.equal(f.get("secondary-history-bar").hidden, false);
  assert.match(f.get("secondary-timeline").children[0].innerHTML, /Результат/);
  assert.equal(f.get("timeline").children[0], left);
  assert.equal(f.streams.length, 1);
});

test("Empty split keeps the only chat open and switches to the next available gateway chat", async () => {
  const f = splitFixture({ sessions: [{ id: "a" }] });
  await tick();
  const primary = f.streams[0];
  await f.click("btn-split-view");
  assert.equal(f.get("secondary-welcome").textContent, "Выберите «Открыть во второй колонке» в меню чата.");
  assert.equal(f.get("secondary-composer").hidden, true);
  await f.click("btn-split-view");
  f.global({ type: "snapshot", payload: { sessions: [
    { id: "a", updated_at: "3" }, { id: "b", updated_at: "2" }, { id: "c", updated_at: "1" }] } });
  for (const id of ["b", "c"]) f.stored.set(id, { id, title: id });
  await f.row("b").handlers.get("click")();
  await f.click("btn-split-view");
  assert.equal(primary.closed, true);
  assert.equal(f.streams.at(-1).id, "c");
  assert.equal(f.get("meta-title").textContent, "b");
});

test("A burst uses one frame, preserves existing nodes and open folds, and respects the reader's scroll", async () => {
  const frames = [];
  const f = chatFixture({ sessions: [{ id: "s_live" }], runtime: { requestAnimationFrame: (fn) => frames.push(fn) } });
  await tick();
  const timeline = f.get("timeline");
  const history = timeline.children[0];
  const send = (type, payload) => f.streams[0].emit({ type, payload });
  timeline.scrollHeight = 800;
  timeline.clientHeight = 200;
  timeline.scrollTop = 590;
  send("thinking_delta", { delta: "Reason" });
  send("tool_call", { call_id: "call1", name: "Read", status: "in_progress" });
  frames.shift()();
  assert.equal(timeline.scrollTop, 800);
  const stream = timeline.children[1];
  stream.folds.forEach((fold) => { fold.open = true; });
  timeline.scrollTop = 100;
  for (let i = 0; i < 150; i++) send("text_delta", { delta: "x" });
  send("tool_call", { call_id: "call1", name: "Read", status: "done" });
  assert.equal(frames.length, 1);
  frames.shift()();
  assert.equal(stream.writes, 2);
  assert.equal(timeline.children[0], history);
  assert.equal(timeline.children[1], stream);
  assert.equal(history.writes, 1);
  assert.match(stream.innerHTML, /x{150}/);
  assert.deepEqual(stream.folds.map((fold) => [fold.dataset.foldKey, fold.open]), [["thinking", true], ["tool:call1", true]]);
  assert.equal(timeline.scrollTop, 100);
  assert.equal(f.get("btn-scroll-bottom").hidden, false);
  timeline.scrollTop = 600;
  timeline.handlers.get("scroll")();
  assert.equal(f.get("btn-scroll-bottom").hidden, true);
  timeline.scrollTop = 20;
  send("turn_done", { message_id: 3 });
  assert.equal(timeline.children[0], history);
  assert.equal(f.get("btn-scroll-bottom").hidden, false);
  f.click("btn-scroll-bottom");
  assert.equal(timeline.scrollTop, 800);
  assert.equal(f.get("btn-scroll-bottom").hidden, true);
});

test("Global status ordering, workspace scope, notification visibility and opening a chat from the host", async () => {
  const cwd = "C:/work";
  const idle = { id: "s_idle", cwd, title: "Чат", provider: "codex", status: "idle" };
  const rows = [idle, ...[
    ["s_err", "error", "5"], ["s_work", "working", "2"], ["s_wait", "awaiting_permission", "1"],
    ["s_start", "starting", "3"], ["s_out", "working", "4"],
  ].map(([id, status, updated_at]) => ({ ...idle, id, status, updated_at, cwd: id === "s_out" ? "D:/other" : cwd }))];
  const f = chatFixture({ workspaceCwd: cwd, sessions: rows });
  await tick();
  f.global({ type: "snapshot", event_id: 3, payload: { sessions: rows, through_event_id: 5, archived_count: 0,
    pending_permissions: [{ request_id: "p_sync", session_id: "s_wait", title: "Read", tool: "read" }] } });
  assert.deepEqual(f.get("session-list").children.map((r) => r.dataset.sessionId || r.textContent),
    ["Требуют внимания", "s_wait", "s_err", "Недавние чаты", "s_start", "s_work", "s_idle"]);
  assert.match(f.statuses.at(-1), /ждут: 1 · работают: 3/);
  assert.equal(f.notices[0].requestId, "p_sync");
  const permission = (id, event_id) => f.global({ type: "permission_request", event_id,
    payload: { request_id: "p_" + event_id, session_id: id, title: "Read", tool: "Read" } });
  permission("s_wait", 4);
  permission("s_idle", 6);
  assert.equal(f.notices.length, 1);
  permission("s_work", 7);
  f.elements.document.visibilityState = "hidden";
  permission("s_idle", 8);
  f.elements.document.visibilityState = "visible";
  f.push("visibility", { visible: false });
  permission("s_idle", 9);
  assert.deepEqual(f.notices.map((n) => n.sessionId), ["s_wait", "s_work", "s_idle", "s_idle"]);
  f.global({ type: "session_updated", event_id: 10, payload: { session: { ...rows[2], status: "idle" } } });
  f.global({ type: "session_deleted", event_id: 11, payload: { session_id: "s_err" } });
  assert.match(f.statuses.at(-1), /работают: 2/);
  assert.ok(!f.row("s_err"));
  f.push("open_session", { sessionId: "s_wait" });
  await tick();
  assert.equal(f.streams.at(-1).id, "s_wait");
});

test("Native history resume and transfer use their displayed providers, models and efforts", async () => {
  const entry = (provider) => ({ provider, supported: true, available: true, default_model: provider + "-model",
    default_effort: "high", models: [{ id: provider + "-model", efforts: ["high"] }] });
  const item = { provider: "claude", native_id: "native", model: "saved-model", effort: "low" };
  const f = chatFixture({ items: [item], models: [entry("claude"), entry("codex")] });
  await tick();
  f.get("session-list").children.find((r) => r.dataset.historyId).handlers.get("click")();
  await tick();
  assert.equal(f.get("btn-history-handoff").hidden, true);
  assert.equal(f.get("btn-history-resume").textContent, "Продолжить (Claude)");
  f.get("sel-provider").value = "codex";
  f.get("sel-provider").handlers.get("change")();
  assert.equal(f.get("btn-history-resume").hidden, false);
  assert.equal(f.get("btn-history-handoff").hidden, false);
  assert.equal(f.get("btn-history-handoff").textContent, "Передать в codex-model");
  await f.click("btn-history-resume");
  await f.click("btn-history-handoff");
  assert.deepEqual(f.calls.filter((c) => c.route.endsWith("/open")).map((c) => c.body), [
    { target_provider: "claude", model: "saved-model", effort: "low", mode: "default" },
    { target_provider: "codex", model: "codex-model", effort: "high", mode: "default" },
  ]);
});

test("Project scope and hide-sleeping persist, while sleep and wake update the same chat", async () => {
  const cwd = "C:/work", other = "D:/other";
  const sessions = [{ id: "s_a", cwd, provider: "antigravity" }, { id: "s_busy", cwd, status: "working" },
    { id: "s_other", cwd: other }];
  const options = { workspaceCwd: cwd, sessions, request: (_method, route) => route === "/api/projects" ? {
    projects: [{ project_id: "p_work", cwd, name: "work" }, { project_id: "p_other", cwd: other, name: "other" }],
  } : undefined };
  const f = chatFixture(options);
  await tick();
  assert.ok(!f.menu(f.row("s_busy")).children.some((button) => button.textContent === "Усыпить"));
  await f.action(f.row("s_a"), "Усыпить", true);
  assert.match(f.row("s_a").children[0].innerHTML, /Спит/);
  assert.ok(f.calls.some((c) => c.method === "POST" && c.route === "/api/sessions/s_a/sleep"));
  const toggle = f.get("hide-sleeping");
  toggle.checked = true;
  toggle.handlers.get("change")();
  assert.equal(f.row("s_a"), undefined);
  const asleep = { ...f.stored.get("s_a") };
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [asleep, sessions[1], sessions[2]] } });
  const awake = { ...asleep, sleeping: 0, slept_at: "", status: "working", last_event_id: 5 };
  Object.assign(f.stored.get("s_a"), awake);
  f.global({ type: "session_updated", event_id: 2, payload: { session: awake } });
  assert.ok(f.row("s_a"));
  const picker = f.get("project-filter");
  assert.deepEqual(picker.children.map((item) => item.value), ["", cwd, other]);
  picker.value = other;
  picker.handlers.get("change")();
  await tick();
  assert.deepEqual(f.rows().map((row) => row.dataset.sessionId), ["s_other"]);
  assert.equal(f.saved.sidebarFilters.projectCwd, other);
  assert.equal(f.saved.sidebarFilters.hideSleeping, true);
  const restored = chatFixture({ ...options, saved: f.saved });
  await tick();
  assert.equal(restored.get("project-filter").value, other);
  assert.equal(restored.get("hide-sleeping").checked, true);
  assert.deepEqual(restored.rows().map((row) => row.dataset.sessionId), ["s_other"]);
  await restored.click("filter-all");
  await tick();
  assert.equal(restored.rows().length, 3);
  assert.equal(restored.calls.some((c) => c.method === "DELETE"), false);
});

test("Cross-chat search debounces, follows native pages, and opens a text match safely", async () => {
  const timers = new Map();
  let timer = 0;
  const item = { session_id: "s_hit", provider: "codex", title: "Заголовок", snippet: "<img onerror=alert(1)>" };
  const native = { native_id: "native-found", provider: "claude", title: "Внешний чат", snippet: "Точное совпадение" };
  const f = chatFixture({ workspaceCwd: "C:/work", sessions: [
    { id: "s_first", cwd: "C:/work" }, { id: "s_hit", cwd: "C:/work" },
  ], request: (_method, route) => {
    if (route.startsWith("/api/search?")) {
      const params = new URLSearchParams(route.split("?")[1]);
      assert.equal(params.get("q"), "точный текст");
      assert.equal(params.get("cwd"), "C:/work");
      return params.has("offset") ? { items: [native] } : { items: [item], next_offset: 32 };
    }
    if (route.startsWith("/api/history/claude/native-found")) return { item: native, messages: [] };
  }, runtime: {
    setTimeout(fn, ms) { timers.set(++timer, { fn, ms }); return timer; },
    clearTimeout(id) { timers.delete(id); },
  } });
  await tick();
  const search = f.get("history-search");
  for (const query of ["точный", "точный текст"]) {
    search.value = query;
    search.handlers.get("input")();
  }
  assert.equal(f.calls.some((call) => call.route.startsWith("/api/search?")), false);
  async function fireSearchTimers() {
    for (const [id, task] of [...timers]) {
      if (task.ms !== 250) continue;
      timers.delete(id);
      await task.fn();
    }
    await tick();
  }
  await fireSearchTimers();
  await fireSearchTimers();
  const results = f.get("session-list").children.filter((child) => child.className === "session-item search-result");
  assert.equal(results.length, 2);
  assert.equal(results[0].children[1].textContent, item.snippet);
  assert.equal(results[0].children[1].innerHTML, "");
  await results[0].handlers.get("click")(clickEvent());
  assert.equal(f.streams.at(-1).id, "s_hit");
  await results[1].handlers.get("click")(clickEvent());
  assert.ok(f.calls.some((c) => c.route.startsWith("/api/history/claude/native-found")));
});

test("A background reply requires attention until its conversation is displayed", async () => {
  const first = { id: "s_first", status: "idle" };
  const running = { id: "s_reply", status: "working", last_event_id: 9, read_reply_event_id: 0 };
  const f = chatFixture({ sessions: [first, running] });
  await tick();
  const headings = () => f.get("session-list").children.filter((child) => child.className === "list-group-label")
    .map((child) => child.textContent);
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [first, running] } });
  assert.ok(!headings().includes("Требуют внимания"));
  const done = { ...running, status: "idle", last_event_id: 10, last_reply_event_id: 10 };
  Object.assign(f.stored.get(done.id), done);
  f.global({ type: "session_updated", event_id: 2, payload: { session: done } });
  assert.ok(headings().includes("Требуют внимания"));
  f.elements.document.visibilityState = "hidden";
  await f.row(done.id).handlers.get("click")(clickEvent());
  assert.equal(f.calls.some((call) => call.body.read_reply_event_id), false);
  f.elements.document.visibilityState = "visible";
  f.elements.document.handlers.get("visibilitychange")();
  await tick();
  assert.equal(f.stored.get(done.id).read_reply_event_id, 10);
  assert.ok(!headings().includes("Требуют внимания"));
});

test("Chat metadata, task search, context menu, archive and confirmed trash", async () => {
  const f = chatFixture({ taskTrackerUrl: "https://tracker.example.com/", sessions: [{ id: "s_a", title: "Original", status: "working" }, { id: "s_b", status: "error" }] });
  await tick();
  async function edit(button, value, event) {
    f.click(button);
    const input = f.get("meta-editor").children[0];
    input.value = value;
    if (event === "blur") await input.handlers.get("blur")();
    else await input.handlers.get("keydown")({ ...clickEvent(), key: event });
  }
  await edit("btn-rename", "Cancelled", "Escape");
  assert.equal(f.calls.filter((c) => c.method === "PATCH").length, 0);
  await edit("btn-rename", "Renamed", "Enter");
  await edit("btn-edit-task", "PROJ-118", "blur");
  assert.equal(f.get("meta-title").textContent, "Renamed");
  assert.equal(f.get("meta-task").href, "https://tracker.example.com/#t=PROJ-118");
  assert.match(f.row("s_a").children[0].innerHTML, /task-badge">PROJ-118/);
  const search = f.get("history-search");
  search.value = "proj-118";
  search.handlers.get("input")();
  assert.deepEqual(f.rows().map((r) => r.dataset.sessionId), ["s_a"]);
  search.value = "";
  search.handlers.get("input")();
  await f.click("list-active");
  assert.deepEqual(f.rows().map((r) => r.dataset.sessionId), ["s_a"]);
  await f.click("list-all");
  f.click("list-no-errors");
  assert.equal(f.saved.noErrors, true);
  assert.equal(f.row("s_b"), undefined);
  const action = (label) => f.action(f.row("s_a"), label);
  for (const selector of [".session-del", ".session-archive", ".session-split-btn"]) assert.equal(f.row("s_a").querySelector(selector), null);
  assert.equal(f.row("s_a").querySelector(".session-menu-btn").attrs["aria-haspopup"], "menu");
  await action("В архив");
  assert.equal(f.row("s_a"), undefined);
  assert.equal(f.get("list-archive").textContent, "Архив (1)");
  await f.click("list-archive");
  await f.action(f.row("s_a"), "Из архива", true);
  assert.equal(f.rows().length, 0);
  await f.click("list-all");
  await action("Удалить…");
  assert.equal(f.row("s_a").querySelector(".session-confirm").children[0].textContent, "В «Удалённые» (хранятся 30 дн.)?");
  await f.confirm(f.row("s_a"), "no");
  assert.equal(f.row("s_a").querySelector(".session-confirm"), null);
  await action("Удалить…");
  f.elements.document.handlers.get("keydown")({ key: "Escape" });
  assert.equal(f.row("s_a").querySelector(".session-confirm"), null);
  await action("Удалить…");
  await f.row("s_a").handlers.get("click")();
  assert.equal(f.row("s_a").querySelector(".session-confirm"), null);
  assert.equal(f.calls.filter((c) => c.route.endsWith("/trash")).length, 0);
  await action("Удалить…");
  assert.equal(f.calls.filter((c) => c.method === "DELETE").length, 0);
  await f.confirm(f.row("s_a"), "yes");
  assert.equal(f.calls.filter((c) => c.method === "POST" && c.route.endsWith("/trash")).length, 1);
  assert.equal(f.get("meta-chat").hidden, true);
});

test("Deleted folder, read-only pane, restore and confirmed permanent deletion", async () => {
  const session = { id: "s_removed", cwd: "C:/work", title: "Удалённый чат", archived: 1,
    deleted_at: new Date(Date.now() - 3 * 86400000).toISOString() };
  const f = chatFixture({ sessions: [session], workspaceCwd: session.cwd });
  await tick();
  assert.equal(f.row(session.id), undefined);
  assert.equal(f.get("list-deleted").textContent, "Удалённые (1)");
  await f.click("list-deleted");
  assert.ok(f.calls.some((c) => c.route.includes("only_deleted=1") && c.route.includes("cwd=C%3A%2Fwork")));
  const row = f.row(session.id);
  assert.match(row.children[0].children[0].textContent, /удалён \d\d\.\d\d · осталось 27 дн\./);
  await row.handlers.get("click")();
  assert.equal(f.get("input-text").disabled, true);
  const bar = f.get("deleted-bar");
  const hit = (host, label) => host.children.find((b) => b.textContent === label).handlers.get("click")(clickEvent());
  assert.equal(bar.children[0].textContent, "Чат в «Удалённых» (осталось 27 дн.)");
  await hit(bar, "Удалить навсегда");
  assert.equal(bar.querySelector(".session-confirm").children[0].textContent, "Удалить навсегда?");
  await f.confirm(bar, "no");
  await hit(bar, "Удалить навсегда");
  await f.confirm(bar, "no");
  await hit(bar, "Восстановить");
  assert.equal(f.calls.filter((c) => c.method === "POST" && c.route.endsWith("/restore")).length, 1);
  assert.equal(f.get("input-text").disabled, false);
  await f.click("list-all");
  await f.action(f.row(session.id), "Удалить…");
  await f.confirm(f.row(session.id), "yes");
  await f.click("list-deleted");
  await f.action(f.row(session.id), "Удалить навсегда…");
  assert.ok(f.stored.has(session.id));
  await f.confirm(f.row(session.id), "yes");
  assert.equal(f.stored.has(session.id), false);
  assert.equal(f.calls.filter((c) => c.method === "DELETE").length, 1);
});

test("Dismiss attention from menu, banner and section, and renew it on a later event", async () => {
  const a = { id: "s_error", status: "error", cwd: "C:/work", last_event_id: 7 };
  const b = { ...a, id: "s_second" };
  const f = chatFixture({ sessions: [a, b], workspaceCwd: a.cwd });
  await tick();
  await f.action(f.row(a.id), "Снять из «Требуют внимания»");
  assert.ok(f.calls.some((c) => c.method === "PATCH" && c.body.attention_dismissed));
  const dismissed = { ...f.stored.get(a.id) };
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [dismissed, b] } });
  const active = { ...dismissed, last_event_id: 8 };
  f.global({ type: "session_updated", event_id: 2, payload: { session: { ...active } } });
  Object.assign(f.stored.get(a.id), active);
  const button = f.get("banner").querySelector(".dismiss-attention");
  assert.equal(button.textContent, "Не требует внимания");
  await button.handlers.get("click")(clickEvent());
  assert.equal(f.get("banner").querySelector(".dismiss-attention"), null);
  const bulk = f.get("session-list").querySelector(".section-action-btn");
  await bulk.handlers.get("click")(clickEvent());
  assert.ok(f.calls.some((c) => c.method === "POST" && c.route.endsWith("/dismiss-errors") && c.body.cwd === a.cwd));
  assert.equal(f.get("session-list").querySelector(".section-action-btn"), null);
  const child = { id: "s_child", status: "error", error_for_user: true, link_kind: "peer", parent_session_id: a.id,
    updated_at: "2020-01-01T00:00:00Z" };
  const tree = (parent) => render.buildSessionTree({ sessions: [parent, child] });
  assert.equal(tree(dismissed).attention.length, 0);
  assert.equal(tree(dismissed).recent[0].status, "error");
  assert.equal(tree(active).attention[0].item.id, a.id);
  const parent = { ...dismissed, attention_dismissed_at: "2026-12-07T10:00:00.000001+00:00" };
  child.updated_at = parent.attention_dismissed_at;
  assert.equal(tree(parent).attention.length, 0);
  child.updated_at = "2026-12-07T10:00:00.000002+00:00";
  assert.equal(tree(parent).attention[0].item.id, a.id);
});

test("Global updates move scoped trash counts, close open streams and suppress dismissed notifications", async () => {
  const cwd = "C:/work";
  const a = { id: "s_wait", cwd, status: "awaiting_permission", last_event_id: 5,
    attention_dismissed_at: "2026-12-07", attention_dismissed_event_id: 5 };
  const f = chatFixture({ sessions: [a], workspaceCwd: cwd });
  await tick();
  f.elements.document.visibilityState = "hidden";
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [a], deleted_count: 1, deleted_by_cwd: { "D:/other": 1 },
    pending_permissions: [{ session_id: a.id, request_id: "old" }] } });
  assert.match(f.statuses.at(-1), /ждут: 0/);
  assert.equal(f.notices.length, 0);
  const removed = { ...a, status: "stopped", deleted_at: "2026-12-07" };
  f.global({ type: "session_updated", event_id: 2, payload: { session: removed, deleted_delta: 1 } });
  assert.equal(f.get("list-deleted").textContent, "Удалённые (1)");
  assert.equal(f.row(a.id), undefined);
  assert.ok(f.streams.every((s) => s.closed));
  f.global({ type: "session_updated", event_id: 3, payload: { session: { ...a, last_event_id: 6 }, deleted_delta: -1 } });
  f.global({ type: "permission_request", event_id: 4, payload: { session_id: a.id, request_id: "new" } });
  assert.equal(f.notices[0].requestId, "new");
  assert.equal(f.get("list-deleted").hidden, true);
  assert.ok(f.row(a.id));
});

test("A metadata reply only displays the title returned by the gateway redactor", async () => {
  const session = { id: "s_one", title: "Original", provider: "codex", status: "working" };
  const f = chatFixture({ sessions: [session], request(method) {
    if (method === "PATCH") return { session: { ...session, title: "[REDACTED]" } };
  } });
  await tick();
  f.global({ type: "snapshot", event_id: 1, payload: { sessions: [session], archived_count: 0 } });
  f.click("btn-rename");
  const input = f.get("meta-editor").children[0];
  input.value = "test-private-value";
  await input.handlers.get("keydown")({ ...clickEvent(), key: "Enter" });
  assert.equal(f.get("meta-title").textContent, "[REDACTED]");
  assert.doesNotMatch(f.row("s_one").children[0].innerHTML, /test-private-value/);
});

test("Internal peer activity stays in the tree without moving the lead chat into attention", () => {
  const head = { id: "head", status: "working" };
  const peer = { id: "peer", link_kind: "peer", parent_session_id: head.id, unread_reply_event_id: 11 };
  const failed = { id: "failed", link_kind: "peer", parent_gateway_id: head.id, status: "error" };
  const continuation = { id: "follow-up", link_kind: "handoff", parent_session_id: peer.id,
    provider: "codex", native_session_id: "follow-up", unread_reply_event_id: 12 };
  const nested = { id: "nested", link_kind: "transfer", parent_native_key: "codex:follow-up", unread_reply_event_id: 13 };
  const children = [peer, failed, continuation, nested];
  const tree = (session, descendants = children) => render.buildSessionTree({ sessions: [session, ...descendants] });

  const busy = tree(head);
  assert.deepEqual(busy.attention, []);
  const root = busy.recent[0];
  assert.equal(root.item.id, head.id);
  assert.equal(root.expanded, true);
  assert.equal(root.aggregateStatus, "error");
  assert.equal(root.children.find((node) => node.item.id === failed.id).status, "error");

  const answered = tree({ ...head, status: "idle" }, [peer, continuation, nested]).recent[0];
  assert.equal(answered.expanded, true);
  const [branch] = answered.children;
  assert.equal(branch.unreadReply, true);
  assert.equal(branch.expanded, true);
  assert.equal(branch.children[0].children[0].unreadReply, true);

  const directReply = { ...head, last_reply_event_id: 14, read_reply_event_id: 10 };
  assert.equal(tree(directReply).attention[0].item.id, head.id);
  assert.equal(tree({ ...head, status: "error" }).attention[0].item.id, head.id);
  const pending = tree(head, [...children.slice(0, -1), { ...nested, status: "awaiting_permission" }]);
  assert.equal(pending.attention[0].item.id, head.id);
  assert.equal(pending.attention[0].aggregateStatus, "awaiting_permission");
});

test("Peer reply audience follows stored links even when the parent row is hidden", () => {
  const peer = { id: "peer", link_kind: "peer", parent_session_id: "missing", archived: true };
  const continuation = { id: "follow-up", link_kind: "handoff", parent_session_id: peer.id, unread_reply_event_id: 21 };
  const legacyPeer = { id: "legacy-peer", unread_reply_event_id: 22 };
  const history = { provider: "codex", native_id: "legacy-journal", gateway_session_id: legacyPeer.id, is_peer: true };
  const userChat = { id: "user-chat", link_kind: "transfer", parent_session_id: "some-user-chat",
    unread_reply_event_id: 23, reply_for_user: false };
  const pending = { id: "pending", link_kind: "peer", parent_session_id: "missing", status: "awaiting_permission" };
  const directReply = { id: "direct-reply", link_kind: "peer", parent_session_id: "missing",
    status: "error", reply_for_user: true, error_for_user: false };
  const directError = { id: "direct-error", link_kind: "peer", parent_session_id: "missing",
    status: "error", error_for_user: true };
  const unmarkedPeer = { id: "unmarked-peer", link_kind: "peer", unread_reply_event_id: 25, status: "error",
    reply_for_user: false, error_for_user: false };

  const sessions = [peer, continuation, legacyPeer, userChat, pending, directReply, directError, unmarkedPeer];
  const rows = render.buildSessionTree({ sessions, historyItems: [history] });
  assert.deepEqual(rows.attention.map((node) => node.item.id).sort(), ["direct-error", "direct-reply", "pending", "user-chat"]);
  assert.deepEqual(rows.recent.map((node) => node.item.id).sort(), ["follow-up", "legacy-peer", "unmarked-peer"]);
  assert.ok(rows.recent.every((node) => node.unreadReply));
  assert.equal(rows.attention.find((node) => node.item.id === directReply.id).unreadReply, true);
});

test("Peer tree unifies gateway aliases, aggregates descendants and limits visual depth", () => {
  const sessions = [
    { id: "later", provider: "codex", updated_at: "2026-12-01T10:00:00Z" },
    { id: "root", provider: "glm-zai", native_session_id: "journal", updated_at: "2026-12-01T09:00:00Z" },
  ];
  const historyItems = [
    { provider: "droid", native_id: "journal", gateway_session_id: "root" },
    { provider: "claude", native_id: "a", parent_native_key: "factory:journal", link_kind: "peer" },
    { provider: "codex", native_id: "b", parent_native_key: "claude:a", link_kind: "peer", live_status: "error",
      updated_at: "2026-12-01T12:10:00+02:00" },
    { provider: "kimi", native_id: "c", title: "Needle", parent_native_key: "codex:b", link_kind: "peer",
      live_status: "awaiting_permission", link_confidence: "inferred" },
    { provider: "kimi", native_id: "n", title: "CLI root" },
    { provider: "kimi", native_id: "child", link_kind: "peer", parent_native_key: "kimi:n" },
  ];
  const args = { sessions, historyItems };
  const { attention, recent, history } = render.buildSessionTree(args);
  assert.deepEqual(attention, []);
  assert.deepEqual(recent.map((n) => n.key), ["gw:root", "gw:later", "native:kimi:n"]);
  assert.deepEqual(history, []);
  const root = recent[0], middle = root.children[0].children[0], deep = middle.children[0];
  assert.equal(root.subtreeUpdatedAt, historyItems[2].updated_at);
  assert.deepEqual([root.descendantCount, root.aggregateStatus, root.hasActiveChild, root.expanded], [3, "awaiting_permission", true, true]);
  assert.deepEqual([middle.depth, deep.depth, deep.depthBadge, deep.item.link_confidence], [2, 2, "ур. 3", "inferred"]);
  const cliRoot = recent.find((n) => n.key === "native:kimi:n");
  assert.equal(cliRoot.children[0].key, "native:kimi:child");
  assert.equal(cliRoot.expanded, false);
  const newerCli = render.buildSessionTree({
    sessions: [{ id: "old_gw", provider: "codex", updated_at: "2026-12-03T16:00:00Z" }],
    historyItems: [{ provider: "antigravity", native_id: "fresh_cli", title: "Свежий внешний", updated_at: "2026-12-07T12:57:00Z" }],
  });
  assert.deepEqual(newerCli.recent.map((n) => n.key), ["native:antigravity:fresh_cli", "gw:old_gw"]);
  assert.deepEqual(newerCli.history, []);
  const found = render.buildSessionTree({ ...args, filters: { q: "needle" } });
  assert.deepEqual(found.recent.map((n) => n.key), ["gw:root"]);
  assert.equal(found.recent[0].hasMatchedChild, true);
  assert.equal(found.history.length, 0);
  const children = ["error", "working", "awaiting_permission", "starting"].map((live_status, i) => ({
    provider: "kimi", native_id: "sort" + i, updated_at: "2026-12-0" + (i + 1), link_kind: "peer",
    parent_gateway_id: "root", live_status,
  }));
  const sorted = render.buildSessionTree({ sessions, historyItems: children }).recent.find((n) => n.key === "gw:root");
  assert.deepEqual(sorted.children.map((n) => n.status), ["awaiting_permission", "starting", "working", "error"]);
});

test("Peer tree breaks cycles, keeps orphan and handoff roots and groups only inactive gateway chats", () => {
  const sessions = [
    { id: "a", title: " Same  Header ", updated_at: "02", link_kind: "handoff", parent_gateway_id: "src", parent_title: "Источник" },
    { id: "b", title: "same header", updated_at: "01" },
    { id: "d", title: "diff", task_key: "PROJ-118", updated_at: "04" },
    { id: "e", title: "other", task_key: "PROJ-118", updated_at: "03" },
    { id: "busy", title: "same header", status: "working" },
    { id: "src", title: "Источник" },
    { id: "self", link_kind: "peer", parent_gateway_id: "self" },
    { id: "x", link_kind: "peer", parent_gateway_id: "y" },
    { id: "y", link_kind: "peer", parent_gateway_id: "x" },
    { id: "orphan", link_kind: "peer", parent_gateway_id: "gone", peer_caller: "claude" },
  ];
  const { recent, attention } = render.buildSessionTree({ sessions, filters: { activeSessionId: "b" } });
  assert.deepEqual(attention.map((n) => n.key), []);
  assert.equal(recent.find((n) => n.key === "gw:busy").status, "working");
  const main = recent.find((n) => n.key === "gw:a");
  assert.deepEqual(main.handoffFrom, { gatewayId: "src", nativeKey: "", label: "Источник" });
  assert.deepEqual(main.handoffHistory.map((n) => n.key), ["gw:src"]);
  assert.equal(recent.find((n) => n.key === "gw:src"), undefined);
  assert.deepEqual(main.duplicates.map((n) => n.key), ["gw:b"]);
  assert.equal(main.groupExpanded, true);
  assert.equal(recent.find((n) => n.key === "gw:d").duplicates.length, 1);
  assert.equal(recent.find((n) => n.key === "gw:orphan").orphanParentLabel, "Claude");
  const all = recent.flatMap((n) => [n, ...n.children, ...n.duplicates, ...n.handoffHistory]);
  assert.deepEqual(all.map((n) => n.item.id).sort(), sessions.map((s) => s.id).sort());
  assert.ok(recent.find((n) => n.key === "gw:self"));
  assert.equal(render.buildSessionTree({ sessions, filters: { groupDuplicates: false } }).recent.length, recent.length + 2);
});

test("GFM tables align inline cells and preserve escaped pipes, file links and safe text", () => {
  const table = "| **A** | B | C |\n| :--- | :---: | ---: |\n| <img onerror=x> | a\\|b | `gateway/store.py:42` |\n| 2 |\n\nafter";
  const html = render.renderMarkdown(table);
  assert.match(html, /class="md-table-wrap"><table class="md-table"><thead><tr><th class="align-left"><strong>A/);
  assert.match(html, /<th class="align-center">B<\/th><th class="align-right">C/);
  assert.match(html, /<td class="align-left">&lt;img onerror=x&gt;/);
  assert.match(html, /<td class="align-center">a\|b/);
  assert.match(html, /data-file-path="gateway\/store.py" data-file-line="42"/);
  assert.match(html, /<td class="align-center"><\/td><td class="align-right"><\/td><\/tr><\/tbody><\/table><\/div><p>after/);
  assert.doesNotMatch(html, /<img/);
  assert.doesNotMatch(render.renderMarkdown("```txt\n" + table + "\n```"), /<table/);
});

test("Sidebar opens and remembers branches, merges live calls from both lists and follows handoff links", async () => {
  const parent = { id: "s_main", provider: "codex", title: "Родитель", native_session_id: "p", status: "working" };
  const from = { id: "s_next", title: "Переданный", link_kind: "handoff", parent_gateway_id: parent.id, parent_title: parent.title };
  const call = (run_id) => ({ source: "peer_run", run_id, provider: "kimi", live_status: "working", title: run_id,
    parent_gateway_id: parent.id, link_kind: "peer", peer_mode: "task" });
  const item = { source: "native", provider: "kimi", native_id: "j", title: "Проверить", peer_mode: "review",
    link_kind: "peer", link_confidence: "inferred", parent_native_key: "codex:p" };
  const orphan = { source: "native", provider: "claude", native_id: "o", parent_title: "Вне списка", link_kind: "peer" };
  const transfer = { provider: "codex", native_id: "t", link_kind: "transfer", parent_native_key: "claude:o", parent_title: "Журнал" };
  const after = { id: "s_linked", title: "Из шлюза", link_kind: "peer", parent_gateway_id: parent.id, link_confidence: "inferred" };
  const sessions = [parent, from, after];
  let recorded = false;
  const f = chatFixture({ sessions, request(_method, route) {
    if (route.startsWith("/api/sessions?")) return { sessions, active_peer_runs: [call("both"), call("session")] };
    if (route.startsWith("/api/history?")) return { items: [item, orphan, transfer, ...(recorded ? [
      { ...item, native_id: "new", peer_run_id: "history" }] : [])],
      active_peer_runs: recorded ? [] : [call("history"), call("both")] };
  } });
  await tick();
  const rows = () => f.get("session-list").children;
  const row = (key) => rows().find((r) => r.dataset.nodeKey === key);
  const hit = (btn) => btn.handlers.get("click")(clickEvent());
  assert.deepEqual(rows().filter((r) => r.dataset.nodeKey?.startsWith("run:")).map((r) => r.dataset.nodeKey).sort(),
    ["run:both", "run:history", "run:session"]);
  const toggle = () => row("gw:s_main").querySelector(".tree-toggle");
  assert.equal(toggle().textContent, "▾ 5 вызовов");
  assert.match(row("native:kimi:j").children[0].innerHTML, /проверка/);
  assert.equal(row("native:kimi:j").querySelector(".tree-note").title, "Связь определена по времени, папке и провайдеру");
  assert.equal(row("native:claude:o").querySelector(".tree-note").textContent, "↳ от Вне списка");
  await hit(toggle());
  f.global({ type: "snapshot", payload: { sessions: [parent, from, { ...after, link_kind: "", parent_gateway_id: undefined }] } });
  assert.equal(toggle().textContent, "▸ 5 вызовов");
  assert.equal(row("run:both"), undefined);
  await hit(toggle());
  assert.equal(row("gw:s_linked").dataset.depth, "1");
  recorded = true;
  await hit(row("run:history"));
  assert.equal(f.get("banner").textContent, "Вызов выполняется, запись разговора ещё создаётся…");
  assert.ok(row("native:kimi:new"));
  assert.equal(row("run:history"), undefined);
  await hit(row("native:kimi:j"));
  assert.match(f.calls.at(-1).route, /history\/kimi\/j\?/);
  await hit(row("native:codex:t").querySelector(".handoff-link"));
  assert.match(f.calls.at(-1).route, /history\/claude\/o\?/);
  const handoff = row("gw:s_next").querySelector(".handoff-link");
  assert.equal(handoff.textContent, "⇄ из Родитель");
  await hit(handoff);
  assert.equal(f.streams.at(-1).id, parent.id);
});

test("Copy acknowledgements expire and preserve a replacement banner", async () => {
  for (const sidebar of [false, true]) {
    const timers = new Map();
    const nativeId = "copy-fixture";
    const f = chatFixture({
      config: sidebar ? { view: "sidebar", tabsMode: true } : {},
      models: [{ provider: "codex", supported: true, available: true, models: [{ id: "fixture-model" }] }],
      items: [{ source: "native", provider: "codex", native_id: nativeId, title: "Fixture chat", resumable: true }],
      runtime: {
        navigator: { clipboard: { writeText: async (text) => assert.equal(text, nativeId) } },
        setTimeout(callback, delay) {
          const id = Symbol();
          if (delay === 2000) timers.set(id, callback);
          return id;
        },
        clearTimeout(id) { timers.delete(id); },
      },
      request(method, route) {
        if (method === "POST" && route.endsWith("/open")) throw new Error("Fixture error");
      },
    });
    await tick();
    const row = f.get("session-list").children.find((entry) => entry.dataset.nodeKey === "native:codex:" + nativeId);
    const banner = f.get(sidebar ? "navigator-notice" : "banner");
    await f.action(row, "Скопировать ID сессии", true);
    assert.match(banner.textContent, /ID сессии скопирован/);
    assert.equal(banner.hidden, false);
    assert.equal(timers.size, 1);
    const [first] = timers.keys();

    await f.action(row, "Скопировать ID сессии", true);
    assert.equal(timers.has(first), false);
    assert.equal(timers.size, 1);
    const [[id, expire]] = timers;
    timers.delete(id);
    expire();
    assert.equal(banner.hidden, true);
    assert.equal(banner.textContent, "");

    await f.action(row, "Скопировать ID сессии", true);
    assert.equal(timers.size, 1);
    await f.action(row, "Продолжить (Codex)", true);
    assert.equal(timers.size, 0);
    assert.equal(banner.hidden, false);
    assert.match(banner.textContent, /Fixture error/);
  }
});

test("External CLI and live peer_run chats have full context menus on narrow and wide panels", async () => {
  const models = [
    { provider: "codex", label: "Codex", supported: true, available: true, default_model: "gpt-6.2-sol", default_effort: "medium",
      models: [{ id: "gpt-6.2-sol", efforts: ["medium", "high"] }] },
    { provider: "claude", label: "Claude", supported: true, available: true, default_model: "claude-sonnet-5-5", default_effort: "high",
      models: [{ id: "claude-sonnet-5-5", efforts: ["high"] }] },
    { provider: "antigravity", label: "Antigravity", supported: true, available: true, default_model: "gemini-4-neon", default_effort: "high",
      models: [{ id: "gemini-4-neon", efforts: ["high"] }] },
  ];
  const extClaude = { source: "native", provider: "claude", profile: "claude", native_id: "cl-ext-12345678", short_id: "cl-ext-1",
    title: "Разбор PROJ-118", task_key: "PROJ-118", model: "claude-sonnet-5-5", effort: "high", resumable: true, updated_at: "2026-12-07T12:50:00Z" };
  const extChild = { source: "native", provider: "codex", profile: "codex", native_id: "cx-sub-1", title: "Подзадача",
    link_kind: "peer", parent_native_key: "claude:cl-ext-12345678", updated_at: "2026-12-07T12:51:00Z" };
  const extAgy = { source: "native", provider: "antigravity", profile: "antigravity", native_id: "agy-ide-9999", short_id: "agy-ide-",
    title: "IDE чат", requires_context_transfer: true, resumable: true, updated_at: "2026-12-07T12:40:00Z" };
  const liveRun = { source: "peer_run", run_id: "pr_20261207_live", provider: "codex", profile: "codex", live_status: "working",
    title: "Живой вызов", link_kind: "peer", parent_native_key: "claude:cl-ext-12345678", updated_at: "2026-12-07T12:52:00Z" };
  const opened = [];
  const copied = [];
  const f = chatFixture({
    models,
    sessions: [],
    taskTrackerUrl: "https://tracker.example.com",
    runtime: {
      width: 480,
      navigator: { clipboard: { writeText: async (text) => { copied.push(text); } } },
    },
    request(method, route, body) {
      if (route.startsWith("/api/history?")) return { items: [extClaude, extChild, extAgy], active_peer_runs: [liveRun] };
      if (method === "POST" && route.endsWith("/open")) {
        opened.push({ route, body });
        return { session: { id: "s_opened_" + opened.length, provider: body.target_provider || "claude", title: "Opened", status: "idle", updated_at: "2026-12-07T13:00:00Z" } };
      }
      if (route.startsWith("/api/sessions/s_opened_")) return { session: { id: route.split("/").pop(), provider: "codex", title: "Opened", status: "idle" }, messages: [] };
    },
  });
  await tick();
  const row = (key) => f.get("session-list").children.find((r) => r.dataset.nodeKey === key);
  const menuLabels = (targetRow) => f.menu(targetRow, true).children.filter((c) => c.attrs.role === "menuitem").map((b) => b.textContent);

  // On narrow panel (< 980px), external chat still exposes ⋯ and right-click context menu.
  const claudeRow = row("native:claude:cl-ext-12345678");
  assert.ok(claudeRow.querySelector(".session-menu-btn"));
  assert.deepEqual(menuLabels(claudeRow), [
    "Продолжить (Claude)", "Передать в Codex", "Свернуть вызовы", "Открыть задачу PROJ-118", "Скопировать ID сессии",
  ]);
  await f.action(claudeRow, "Скопировать ID сессии", true);
  assert.equal(copied.at(-1), "cl-ext-12345678");
  assert.match(f.get("banner").textContent, /ID сессии скопирован/);

  await f.action(claudeRow, "Открыть задачу PROJ-118", true);
  assert.equal(f.externals.at(-1), "https://tracker.example.com/#t=PROJ-118");

  await f.action(claudeRow, "Продолжить (Claude)", true);
  assert.equal(opened.at(-1).route, "/api/history/claude/cl-ext-12345678/open");
  assert.equal(opened.at(-1).body.target_provider, "claude");

  // Antigravity IDE external chat offers direct context transfer to selected model.
  const agyRow = row("native:antigravity:agy-ide-9999");
  assert.deepEqual(menuLabels(agyRow), ["Перенести контекст в Codex", "Скопировать ID сессии"]);
  await f.action(agyRow, "Перенести контекст в Codex", true);
  assert.equal(opened.at(-1).route, "/api/history/antigravity/agy-ide-9999/open");
  assert.equal(opened.at(-1).body.target_provider, "codex");

  // Live peer_run exposes status refresh and run_id copy.
  const runRow = row("run:pr_20261207_live");
  assert.deepEqual(menuLabels(runRow), ["Обновить статус", "Скопировать ID запуска"]);
  await f.action(runRow, "Скопировать ID запуска", true);
  assert.equal(copied.at(-1), "pr_20261207_live");
});

test("Sidebar duplicate badge expands, active chat is visible, and Groups preference persists", async () => {
  const f = chatFixture({ sessions: [{ id: "s_other" }, ...["a","b","c"].map((id) => ({ id, title: "Похожий чат", updated_at: id }))] });
  await tick();
  const badge = () => f.row("c").querySelector(".group-toggle");
  assert.equal(badge().textContent, "×3");
  assert.ok(!f.row("a"));
  await badge().handlers.get("click")(clickEvent());
  assert.ok(f.row("a"));
  await badge().handlers.get("click")(clickEvent());
  assert.ok(!f.row("a"));
  f.push("open_session", { sessionId: "b" });
  await tick();
  assert.ok(f.row("b").className.includes("active"));
  assert.equal(badge().attrs["aria-expanded"], "true");
  await f.click("list-groups");
  assert.equal(f.saved.groupDuplicates, false);
  assert.equal(badge(), null);
});

test("Completed replies copy original Markdown, collapse long bodies and retry the last user message without changing the draft", async () => {
  const original = "**Markdown**\n" + "x".repeat(2801);
  const attachments = [{ type: "file", path: "C:/work/note.md" }];
  const messages = [{ id: 1, role: "user", text: "Раньше" }, { id: 2, role: "assistant", text: original },
    { id: 3, role: "user", text: "Ещё раз", attachments }, { id: 4, role: "system", text: "Ошибка" }];
  const session = { id: "s_err", provider: "codex", status: "error" };
  let copied, revert, seq = 0;
  const f = chatFixture({ sessions: [session], runtime: {
    navigator: { clipboard: { writeText: async (s) => { copied = s; } } }, crypto: { randomUUID: () => "uuid-" + ++seq },
    setTimeout(fn, ms) { if (ms === 1200) revert = fn; },
  }, request(method, route) {
    if (route === "/api/sessions/s_err") return { session, messages, last_error: "Ошибка" };
    if (method === "POST" && route.endsWith("/messages")) return { message_id: 100 + seq };
  } });
  await tick();
  const body = f.get("timeline").children[1];
  const copy = body.querySelector(".copy-msg-btn");
  await copy.handlers.get("click")();
  assert.equal(copied, original);
  assert.equal(copy.textContent, "Скопировано");
  revert();
  assert.equal(copy.textContent, "Копировать");
  const collapse = body.querySelector(".collapse-msg-btn");
  collapse.handlers.get("click")();
  assert.match(body.className, /msg-collapsed/);
  assert.equal(collapse.textContent, "Развернуть");
  collapse.handlers.get("click")();
  assert.doesNotMatch(body.className, /msg-collapsed/);
  const editor = f.get("input-text");
  editor.value = "Мой черновик";
  const retry = f.get("timeline").children.at(-1).querySelector(".retry-btn");
  assert.equal(f.get("banner").querySelector(".retry-btn").textContent, "Повторить");
  await retry.handlers.get("click")(clickEvent());
  await f.row("s_err").handlers.get("click")();
  await f.get("banner").querySelector(".retry-btn").handlers.get("click")(clickEvent());
  const posts = f.calls.filter((c) => c.route.endsWith("/messages"));
  assert.deepEqual(posts.map((p) => [p.body.text, p.body.attachments[0].path]), [["Ещё раз", attachments[0].path], ["Ещё раз", attachments[0].path]]);
  assert.notEqual(posts[0].body.idempotency_key, posts[1].body.idempotency_key);
  assert.equal(editor.value, "Мой черновик");
});

test("VS Code sidebar routes chat selection to editor tabs and can switch back", async () => {
  const item = { provider: "codex", native_id: "outside-root", title: "External" };
  const f = chatFixture({ sessions: [{ id: "s_main", title: "Main", status: "working" }], items: [item],
    config: { view: "sidebar", tabsMode: true } });
  await tick();
  assert.ok(f.get("shell").classList.contains("tab-navigator"));
  assert.equal(f.get("btn-tabs-mode").attrs["aria-pressed"], "true");
  assert.equal(f.streams.length, 0);
  await f.row("s_main").handlers.get("click")();
  await f.get("session-list").children.find((row) => row.dataset.historyId).handlers.get("click")();
  await f.click("btn-new-chat");
  assert.deepEqual(f.tabs, [
    { sessionId: "s_main", historyKey: "", title: "Main", status: "working" },
    { sessionId: "", historyKey: "native:codex:outside-root", title: "External", status: "idle" },
    { sessionId: "", historyKey: "", title: "", status: "" },
  ]);
  f.push("tab_selected", { sessionId: "s_main" });
  assert.ok(f.row("s_main").classList.contains("active"));
  assert.equal(f.streams.length, 0);
  await f.click("btn-tabs-mode");
  assert.ok(!f.get("shell").classList.contains("tab-navigator"));
  await f.row("s_main").handlers.get("click")();
  assert.equal(f.streams.at(-1).id, "s_main");
});

test("An inactive editor tab acknowledges only the reply it shows when revealed", async () => {
  const f = chatFixture({ sessions: [{ id: "s_main", title: "Main", last_event_id: 17, unread_reply_event_id: 17 }],
    config: { view: "session", tabsMode: true, initialSessionId: "s_main", visible: false } });
  await tick();
  assert.equal(f.reportedTab.sessionId, "s_main");
  assert.equal(f.saved.sessionTab.title, "Main");
  assert.equal(f.stored.get("s_main").unread_reply_event_id, 17);
  f.global({ type: "snapshot", payload: { sessions: [{ ...f.stored.get("s_main"), last_event_id: 25, unread_reply_event_id: 25 }] } });
  assert.ok(!f.calls.some((c) => c.body.read_reply_event_id));
  f.push("visibility", { visible: true });
  await tick();
  assert.equal(f.stored.get("s_main").unread_reply_event_id, 0);
  assert.ok(f.calls.some((c) => c.body.read_reply_event_id === 17));
  assert.ok(!f.calls.some((c) => c.body.read_reply_event_id === 25));
  assert.equal(f.streams[0].closed, true);
  assert.deepEqual(f.streams.map((s) => [s.id, s.after]), [["s_main", 17], ["s_main", 17]]);
});

test("A new editor stays a draft through a populated snapshot and restart, and reports drafts with text or attachments", async () => {
  const first = { id: "s_first", unread_reply_event_id: 11 };
  const f = chatFixture({ kind: "vscode", config: { view: "session", tabsMode: true }, sessions: [first] });
  await tick();
  f.global({ type: "snapshot", payload: { sessions: [first] } });
  f.push("gateway_restarted");
  await tick();
  assert.equal(f.saved.sessionTab.sessionId, "");
  assert.equal(f.streams.length, 0);
  assert.ok(!f.calls.some((c) => /^\/api\/(sessions|history)(\?|\/)|^\/api\/chat-layout$/.test(c.route)));
  assert.ok(f.calls.some((c) => c.route === "/api/projects"));
  assert.ok(f.calls.some((c) => c.route.startsWith("/api/projects/git?")));
  assert.equal(f.get("btn-tabs-mode").hidden, true);
  await f.click("btn-new-chat");
  const input = f.get("input-text");
  input.value = "Unsent draft";
  input.handlers.get("input")();
  await f.click("btn-new-chat");
  assert.equal(f.saved.sessionTab.hasDraft, true);
  assert.equal(input.value, "Unsent draft");
  input.value = "";
  input.handlers.get("input")();
  assert.ok(!f.saved.sessionTab.hasDraft);
  f.push("attach_item", { type: "file", path: "example.txt" });
  assert.equal(f.saved.sessionTab.hasDraft, true);
  assert.deepEqual(f.tabs, Array(2).fill({ sessionId: "", historyKey: "", title: "", status: "" }));
});

test("New chat, opening another session and a delayed handoff leave the source editor and its stream intact", async () => {
  let finish;
  const response = new Promise((resolve) => { finish = resolve; });
  const models = ["codex", "claude"].map((provider) => ({ provider, available: true, supported: true, models: [] }));
  const f = chatFixture({ kind: "vscode", sessions: [{ id: "s_source" }, { id: "s_target" }], models,
    config: { view: "session", tabsMode: false, sessionTab: { sessionId: "s_source" } },
    request(method, route) { if (method === "POST" && route.endsWith("/handoff")) return response; } });
  await tick();
  await f.click("btn-new-chat");
  f.push("open_session", { sessionId: "s_target" });
  f.get("sel-handoff-provider").value = "claude";
  const pending = f.click("btn-handoff-go");
  assert.equal(f.streams[0].closed, false);
  assert.equal(f.tabs.length, 2);
  finish({ session: { id: "s_handoff", title: "Continuation" } });
  await pending;
  assert.deepEqual(f.tabs.map((t) => t.sessionId), ["", "s_target", "s_handoff"]);
  assert.equal(f.streams[0].closed, false);
  assert.equal(f.saved.sessionTab.sessionId, "s_source");
});

test("The tab navigator preserves unread replies and selected rows, and updates header and extra filters", async () => {
  const session = { id: "s_main", title: "Waiting", unread_reply_event_id: 17 };
  const host = { host_id: "desktop", local: true, online: true, label: "Локальный", attention_count: 1 };
  const f = chatFixture({ kind: "vscode", sessions: [session], hosts: [host],
    config: { view: "sidebar", tabsMode: true, selectedTab: { sessionId: session.id }, initialSessionId: session.id },
    request(_method, route) {
      if (route === "/api/health") return { design_mode: true };
      if (route === "/api/projects") return { projects: [{ cwd: "C:/work", name: "Project" }] };
    } });
  await tick();
  f.global({ type: "snapshot", payload: { sessions: [session] } });
  f.push("visibility", { visible: true });
  assert.equal(f.streams.length, 0);
  assert.ok(!f.calls.some((c) => c.body.read_reply_event_id));
  assert.ok(f.row(session.id).classList.contains("active"));
  assert.equal(f.get("draft-worktree").hidden, true);
  assert.equal(f.get("btn-design").hidden, true);
  assert.equal(f.get("design-panel").hidden, true);
  assert.equal(f.get("web-host-controls").hidden, true);
  assert.equal(f.get("web-host").title, "Локальный · В сети · Требуют внимания: 1");
  const filters = f.get("btn-sidebar-filters"), extra = f.get("sidebar-extra-filters");
  assert.equal(extra.hidden, true);
  await f.click("btn-sidebar-filters");
  assert.equal(extra.hidden, false);
  assert.equal(filters.attrs["aria-expanded"], "true");
  assert.equal(filters.textContent, "Фильтры");
  const provider = f.get("history-provider"), project = f.get("project-filter"), sleeping = f.get("hide-sleeping");
  provider.value = "codex"; provider.handlers.get("change")();
  project.value = "C:/work"; project.handlers.get("change")();
  sleeping.checked = true; sleeping.handlers.get("change")();
  assert.equal(filters.textContent, "Фильтры (3)");
  assert.equal(filters.dataset.active, "true");
  provider.value = ""; provider.handlers.get("change")();
  await f.click("filter-cwd");
  sleeping.checked = false; sleeping.handlers.get("change")();
  assert.equal(filters.dataset.active, "false");
  await f.click("btn-sidebar-filters");
  assert.equal(filters.attrs["aria-expanded"], "false");
  await f.click("btn-tabs-mode");
  assert.equal(f.get("draft-worktree").hidden, false);
  assert.equal(f.get("btn-design").hidden, false);
  await f.click("btn-design");
  await f.click("btn-tabs-mode");
  assert.equal(f.get("design-panel").hidden, true);
});

test("Navigator connection errors use the visible notice and clear on reconnection", async () => {
  let fail = true;
  const f = chatFixture({ config: { view: "sidebar", tabsMode: true },
    request(_method, route) { if (fail && route === "/api/health") throw Error("disconnected"); } });
  await tick();
  assert.equal(f.get("navigator-notice").hidden, false);
  assert.match(f.get("navigator-notice").textContent, /disconnected/);
  assert.ok(f.get("navigator-notice").classList.contains("error"));
  fail = false;
  f.push("gateway_restarted");
  await tick();
  assert.equal(f.get("navigator-notice").hidden, true);
  assert.equal(f.get("navigator-notice").textContent, "");
});

test("A native history tab persists the remote host and uses the fresh history item through a restore", async () => {
  const target = { sessionId: "", historyKey: "native:codex:outside-chat", hostId: "build" };
  const item = { provider: "codex", native_id: "outside-chat", cwd: "D:/fresh", title: "Fresh journal", live_status: "waiting" };
  const hosts = [{ host_id: "desktop", local: true, online: true }, { host_id: "build", local: false, online: true }];
  let saved = { sidebarFilters: { hideSleeping: true } };
  for (const config of [{ sessionTab: { ...target, status: "error" } }, null]) {
    let receive;
    const mod = { exports: {} };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../vscode-ext/ui/bridge.js"), "utf8"), {
      module: mod, window: { addEventListener(_name, fn) { receive = fn; } }, setTimeout() {}, clearTimeout() {},
    });
    const sent = [];
    const api = {
      getState: () => saved,
      setState(value) {
        assert.equal(Object.hasOwn(value.sessionTab || {}, "status"), false);
        saved = value;
      },
      postMessage(raw) {
        const msg = ext.validateWebviewMessage(raw);
        sent.push(msg);
        if (!msg.reqId) return;
        let result = {};
        if (msg.type === "get_config") result = { view: "session", tabsMode: true, ...(config || { sessionTab: saved.sessionTab }) };
        if (msg.payload.path === "/api/hosts") result = { hosts };
        if (msg.payload.path?.startsWith("/api/hosts/build/api/history/codex/outside-chat?")) result = { item, messages: [] };
        queueMicrotask(() => receive({ data: { type: "rpc_response", reqId: msg.reqId, ok: true, result } }));
      },
    };
    const elements = mountChat(mod.exports.createVsCodeBridge(api), { acquireVsCodeApi: () => api });
    await tick();
    assert.equal(elements.get("meta-cwd").textContent, item.cwd);
    assert.deepEqual({ ...saved.sessionTab }, { ...target, title: item.title });
    assert.equal(saved.sidebarFilters.hideSleeping, true);
    assert.ok(sent.some((msg) => msg.type === "tab_session" && msg.payload.hostId === "build" &&
      msg.payload.title === item.title && msg.payload.status === "waiting"));
    assert.ok(!sent.some((msg) => /\/api\/(history\?|sessions(?:\?|\/)|projects|chat-layout)/.test(msg.payload?.path || "")));
  }
});

test("A history menu continuation opens a separate tab only after the gateway responds", async () => {
  let finish;
  const pending = new Promise((resolve) => { finish = resolve; });
  const item = { provider: "codex", native_id: "outside-chat", title: "Outside", can_resume: true };
  const models = [{ provider: "codex", supported: true, available: true, models: [] }];
  const f = chatFixture({ items: [item], models, sessions: [{ id: "s_source" }], config: { view: "board" },
    request(method, route) { if (method === "POST" && route.endsWith("/open")) return pending; } });
  await tick();
  f.push("tabs_mode", { enabled: true });
  const row = f.get("session-list").children.find((r) => r.dataset.historyId);
  const button = f.menu(row).children.find((b) => b.textContent?.startsWith("Продолжить"));
  assert.ok(button);
  const action = button.handlers.get("click")(clickEvent());
  assert.equal(f.streams[0].closed, false);
  assert.deepEqual(f.tabs, []);
  finish({ session: { id: "s_continued", title: "Continued" } });
  await action;
  await tick();
  assert.equal(f.streams[0].closed, false);
  assert.deepEqual(f.tabs.map((t) => t.sessionId), ["s_continued"]);
});

test("A single offline VS Code host and a single online web host both expose the host controls", async () => {
  const host = { host_id: "desktop", label: "Desktop", local: true, online: false };
  const offline = chatFixture({ kind: "vscode", hosts: [host] });
  const online = chatFixture({ kind: "web", config: { basePath: "/chat", hosts: [{ ...host, online: true }], hostId: host.host_id } });
  await tick();
  assert.equal(offline.get("web-host-controls").hidden, false);
  assert.match(offline.get("web-host").title, /Нет связи/);
  assert.equal(online.get("web-host-controls").hidden, false);
  assert.match(online.get("web-host").title, /В сети/);
});

test("External session updates synchronize the open model, effort and permission selectors without writing them back", async () => {
  const session = { id: "s_one", provider: "codex", model: "m1", effort: "low", mode: "default" };
  const models = [{ provider: "codex", available: true, supported: true, default_model: "m1",
    models: ["m1", "m2"].map((id) => ({ id, efforts: ["low", "high"] })) }];
  const f = chatFixture({ sessions: [session], models });
  await tick();
  assert.equal(f.get("btn-tabs-mode").hidden, false);
  f.global({ type: "snapshot", payload: { sessions: [session] } });
  f.global({ type: "session_updated", event_id: 10, payload: { session: {
    ...session, model: "m2", effort: "high", mode: "plan", last_event_id: 9 } } });
  assert.deepEqual(["sel-model", "sel-effort", "sel-mode"].map((id) => f.get(id).value), ["m2", "high", "plan"]);
  assert.ok(!f.calls.some((c) => c.method === "PATCH"));
});

test("A completed Codex turn offers a manual Gemini review and opens the linked chat once", async () => {
  const proof = 3;
  let resolveReview;
  const pending = new Promise((resolve) => { resolveReview = resolve; });
  const models = ["codex", "antigravity"].map((provider) => ({ provider, available: true, supported: true, models: [] }));
  const f = chatFixture({ sessions: [{ id: "source", status: "working" }], models, request(method, route) {
    if (method === "POST" && route === "/api/sessions/source/review") return pending;
  } });
  await tick();
  const banner = f.get("banner");
  const action = () => banner.querySelector(".review-codex");
  assert.equal(action(), null);
  const stream = f.streams[0];
  stream.emit({ type: "text_delta", payload: { delta: "Готовое решение" } });
  stream.emit({ type: "turn_done", payload: { stop_reason: "end_turn", message_id: proof, review_message_id: proof } });
  assert.equal(banner.hidden, false);
  assert.equal(action().textContent, "Проверить решение в Antigravity Gemini");
  assert.equal(f.calls.filter((c) => c.route.endsWith("/review")).length, 0);
  const launch = action().handlers.get("click")(clickEvent());
  assert.equal(action().disabled, true);
  await action().handlers.get("click")(clickEvent());
  assert.deepEqual(f.calls.filter((c) => c.route.endsWith("/review")), [
    { method: "POST", route: "/api/sessions/source/review", body: { message_id: proof } },
  ]);
  const session = { id: "review", status: "working", provider: "antigravity", mode: "plan" };
  f.stored.set(session.id, session);
  resolveReview({ session });
  await launch;
  assert.equal(f.streams.at(-1).id, session.id);
  assert.equal(f.get("sel-provider").value, "antigravity");
  assert.equal(banner.hidden, true);
});

test("Folder filter keeps subdirectory peer sessions and live CLI peer_runs attached to a parent in the folder", async () => {
  const parent = { id: "s_parent", provider: "antigravity", cwd: "C:\\repo", title: "Сравнение скилов", status: "working",
    updated_at: "2026-12-10T08:20:00Z" };
  const subPeer = { id: "s_sub", provider: "codex", cwd: "C:\\repo\\orchestra-chat", title: "Этап B", status: "idle",
    link_kind: "peer", parent_session_id: parent.id, updated_at: "2026-12-10T08:16:00Z" };
  const liveRun = { source: "peer_run", run_id: "pr_stage_c", provider: "codex", cwd: "C:\\repo\\pult",
    title: "Этап C", live_status: "working", link_kind: "peer", parent_gateway_id: parent.id, pid: 26900 };
  const unrelated = { id: "s_other", provider: "codex", cwd: "C:\\other", title: "Чужой чат", status: "idle",
    updated_at: "2026-12-10T08:15:00Z" };

  const f = chatFixture({
    workspaceCwd: "C:\\repo",
    sessions: [parent, subPeer],
    request(_method, route) {
      if (route.startsWith("/api/sessions?")) return { sessions: [parent, subPeer], active_peer_runs: [liveRun] };
      if (route.startsWith("/api/history?")) return { items: [], active_peer_runs: [liveRun] };
    },
  });
  await tick();
  f.global({ type: "snapshot", payload: { sessions: [parent, subPeer, unrelated] } });
  await tick();
  assert.ok(f.row(parent.id), "Parent in workspace must be visible");
  assert.ok(f.row(subPeer.id), "Peer child in subdirectory must survive syncGlobalList folder filter");
  assert.equal(f.row(subPeer.id).dataset.depth, "1");
  const liveRow = f.get("session-list").children.find((r) => r.dataset.nodeKey === "run:pr_stage_c");
  assert.ok(liveRow, "Live CLI peer_run in subdirectory must be visible under parent");
  assert.equal(liveRow.dataset.depth, "1");
  assert.equal(f.row(unrelated.id), undefined, "Unrelated chat from another folder must stay hidden");
});

function vscodeTabsFixture({ request } = {}) {
  const panels = [];
  const prefs = new Map();
  const streams = new Map();
  let sidebar, serializer;
  const disposable = () => ({ dispose() {} });
  const makeWebview = () => ({
    asWebviewUri: (url) => url,
    cspSource: "vscode-resource:",
    messages: [],
    async postMessage(message) { this.messages.push(message); return true; },
    onDidReceiveMessage(fn) { this.receive = fn; return disposable(); },
  });
  function makePanel(type, title) {
    const listeners = [];
    const panel = {
      type, title, active: true, visible: true, reveals: 0, webview: makeWebview(),
      reveal() { this.reveals++; },
      onDidChangeViewState: disposable,
      onDidDispose(fn) { listeners.push(fn); },
      dispose() { this.disposed = true; for (const fn of listeners) fn(); },
    };
    panels.push(panel);
    return panel;
  }
  const mock = {
    Uri: { file: (file) => file },
    ViewColumn: { Active: -1 },
    StatusBarAlignment: { Right: 1 },
    workspace: { getConfiguration: () => ({ get: (_key, fallback) => fallback }), registerTextDocumentContentProvider: disposable },
    commands: { registerCommand: disposable },
    window: {
      createStatusBarItem: () => ({ show() {} }),
      createWebviewPanel: makePanel,
      registerWebviewViewProvider(id, provider) { sidebar = provider; },
      registerWebviewPanelSerializer(id, value) {
        assert.equal(id, "pultOrch.sessionTab");
        serializer = value;
      },
    },
  };
  const mod = { exports: {} };
  const file = path.join(__dirname, "../vscode-ext/extension.js");
  const extensionRequire = require("node:module").createRequire(file);
  vm.runInNewContext(fs.readFileSync(file, "utf8"), { module: mod, process, Buffer, URL, URLSearchParams,
    require: (name) => name === "vscode" ? mock : extensionRequire(name) });
  mod.exports.GatewayClient.prototype.ensureRunning = async () => true;
  mod.exports.GatewayClient.prototype.openSseStream = (id, _after, emit, _status, { hostId }) => {
    const key = `${hostId}:${id}`;
    streams.set(key, emit);
    return () => streams.delete(key);
  };
  if (request) mod.exports.GatewayClient.prototype.request = request;
  mod.exports.activate({ extensionPath: path.dirname(file), subscriptions: [], workspaceState: {
    get: (key, fallback) => prefs.get(key) ?? fallback,
    async update(key, value) { prefs.set(key, value); },
  } });
  const webview = makeWebview();
  sidebar.resolveWebviewView({ visible: true, webview, onDidDispose() {}, onDidChangeVisibility: disposable });
  const open = (payload) => webview.receive({ type: "open_in_tab", payload });
  const restore = async (sessionTab) => {
    const panel = makePanel("pultOrch.sessionTab", "Restored");
    await serializer.deserializeWebviewPanel(panel, { sessionTab });
    return panel;
  };
  return { panels, prefs, webview, open, restore, streams };
}

function assertTabTone(panel, tone) {
  const icons = path.join(__dirname, "../vscode-ext/icons");
  assert.equal(panel.iconPath?.light, path.join(icons, `tab-${tone}-light.svg`));
  assert.equal(panel.iconPath?.dark, path.join(icons, `tab-${tone}-dark.svg`));
}

test("The extension opens one editor per chat, restores it and can reopen it after closing", async () => {
  const { panels, prefs, webview, open, restore } = vscodeTabsFixture();
  await webview.receive({ type: "tabs_mode", payload: { enabled: true } });
  assert.equal(prefs.get("tabsMode"), true);
  await open({ sessionId: "s_first", title: "First session", status: "running" });
  const initialIcon = panels[0].iconPath;
  assertTabTone(panels[0], "working");
  await open({ sessionId: "s_first" });
  assert.equal(panels[0].iconPath, initialIcon);
  assert.deepEqual(panels.map((p) => [p.type, p.title, p.reveals]), [["pultOrch.sessionTab", "First session", 1]]);
  await open({ historyKey: "native:codex:outside-chat", title: "External" });
  assertTabTone(panels[1], "ready");
  await open({ historyKey: "native:codex:outside-chat" });
  assert.equal(panels[1].reveals, 1);
  await panels[1].webview.receive({ type: "tab_session", payload: {
    sessionId: "s_external", historyKey: "native:codex:outside-chat", title: "Continued"
  } });
  await open({ sessionId: "s_external" });
  assert.equal(panels.length, 2);
  assert.equal(panels[1].title, "Continued");
  panels[0].dispose();
  await open({ sessionId: "s_first" });
  assert.equal(panels.length, 3);
  const restored = await restore({ sessionId: "s_restored", status: "error" });
  assertTabTone(restored, "error");
  await open({ sessionId: "s_restored" });
  assert.equal(panels.length, 4);
  assert.equal(restored.reveals, 1);
  await open({});
  const firstDraft = panels.at(-1);
  assertTabTone(firstDraft, "stopped");
  await open({});
  assert.equal(firstDraft.reveals, 1, "an empty draft is reusable");
  await firstDraft.webview.receive({ type: "tab_session", payload: { hasDraft: true } });
  await open({});
  const secondDraft = panels.at(-1);
  assert.notEqual(secondDraft, firstDraft, "a draft with unsent content is preserved");
  await secondDraft.webview.receive({ type: "tab_session", payload: { sessionId: "s_new", status: "starting" } });
  assertTabTone(secondDraft, "working");
  const workingIcon = secondDraft.iconPath;
  await secondDraft.webview.receive({ type: "tab_session", payload: { sessionId: "s_new", status: "working" } });
  assert.equal(secondDraft.iconPath, workingIcon);
  await secondDraft.webview.receive({ type: "tab_session", payload: { sessionId: "s_new", status: "idle" } });
  assertTabTone(secondDraft, "ready");
  await open({});
  assert.notEqual(panels.at(-1), secondDraft, "a session is never recycled as a draft");
  const history = { historyKey: "native:codex:restored", hostId: "remote" };
  const remote = await restore(history);
  assertTabTone(remote, "ready");
  await open(history);
  assert.equal(remote.reveals, 1);
  await remote.webview.receive({ type: "get_config", reqId: "restored-config" });
  const restoredConfig = remote.webview.messages.find((m) => m.reqId === "restored-config").result;
  assert.equal(restoredConfig.sessionTab.historyKey, history.historyKey);
  assert.equal(restoredConfig.sessionTab.hostId, history.hostId);
  await webview.receive({ type: "get_config", reqId: "sidebar-config" });
  const sidebarConfig = webview.messages.find((m) => m.reqId === "sidebar-config").result;
  assert.equal(sidebarConfig.selectedTab.hostId, history.hostId);
  assert.equal(sidebarConfig.selectedTab.historyKey, history.historyKey);
  await open({ ...history, hostId: "" });
  assert.notEqual(panels.at(-1), remote);
  assert.throws(() => ext.validateWebviewMessage({ type: "open_in_tab", payload: { historyKey: "native:codex:../bad" } }));
});

test("Chat tab SVGs use explicit theme colors and the same 16px dot", () => {
  const colors = {
    ready: { dark: "#3fb950", light: "#16713c" },
    working: { dark: "#6fb3ff", light: "#075abb" },
    waiting: { dark: "#d29922", light: "#8a5414" },
    error: { dark: "#f85149", light: "#ad2a20" },
    stopped: { dark: "#9aa3b2", light: "#6b7280" },
  };
  for (const [tone, themes] of Object.entries(colors)) {
    for (const [theme, color] of Object.entries(themes)) {
      const svg = fs.readFileSync(path.join(__dirname, `../vscode-ext/icons/tab-${tone}-${theme}.svg`), "utf8");
      assert.match(svg, /viewBox="0 0 16 16"/);
      assert.ok(svg.includes(`<circle cx="8" cy="8" r="5" fill="${color}"/>`));
      assert.doesNotMatch(svg, /currentColor/i);
    }
  }
});

test("Chat tab message statuses are optional and limited to known values", () => {
  for (const type of ["open_in_tab", "tab_session"]) {
    assert.equal(ext.validateWebviewMessage({ type }).payload.status, "");
    for (const status of ["", "idle", "starting", "working", "running", "awaiting_permission",
      "waiting", "permission", "approval", "error", "stopped"]) {
      assert.equal(ext.validateWebviewMessage({ type, payload: { status } }).payload.status, status);
    }
    for (const status of ["ready", "bogus", "../error", "working\n", {}, null, 1]) {
      assert.throws(() => ext.validateWebviewMessage({ type, payload: { status } }));
    }
  }
});

test("Global SSE updates hidden chat tabs by stream host and seeds new or restored tabs", async () => {
  const { panels, webview, streams, open, restore } = vscodeTabsFixture();
  const id = "s_" + "1".repeat(32);
  const unopenedId = "s_" + "2".repeat(32);
  const restoreId = "s_" + "3".repeat(32);
  const reportHost = (hostId) => webview.receive({
    type: "sse_open", streamId: "st_" + hostId, payload: { sessionId: "global", hostId },
  });
  await open({ sessionId: id, hostId: "build", status: "idle" });
  await open({ sessionId: id, status: "working" });
  const [remote, local] = panels;
  remote.visible = false;
  remote.active = false;
  await reportHost("build");
  await reportHost(""); // The sidebar now selects a different host.
  const emit = streams.get("build:global");
  emit({ type: "snapshot", event_id: 1, epoch: "build_1", payload: {
    through_event_id: 5,
    sessions: [{ id, status: "working", last_event_id: 10 },
      { id: unopenedId, status: "error" }, { id: restoreId, status: "idle" }],
    pending_permissions: [{ session_id: id, request_id: "p_first" }],
  } });
  assertTabTone(remote, "waiting");
  assertTabTone(local, "working");
  await open({ sessionId: unopenedId, hostId: "build", status: "idle" });
  assertTabTone(panels.at(-1), "error");
  assertTabTone(await restore({ sessionId: restoreId, hostId: "build" }), "ready");
  const update = (seq, status, last_event_id) => emit({
    type: "session_updated", event_id: seq, epoch: "build_1", payload: { session: { id, status, last_event_id } },
  });
  update(4, "error", 9);
  assertTabTone(remote, "waiting");
  update(6, "idle", 11);
  assertTabTone(remote, "ready");
  emit({ type: "permission_request", event_id: 7, epoch: "build_1",
    payload: { session_id: id, request_id: "p_second" } });
  assertTabTone(remote, "waiting");
  await remote.webview.receive({ type: "sse_open", streamId: "st_remote_session",
    payload: { sessionId: id, hostId: "build", afterId: 11 } });
  streams.get(`build:${id}`)({ type: "session_status", event_id: 15, epoch: "build_1", payload: { status: "idle" } });
  emit({ type: "permission_request", event_id: 8, epoch: "build_1",
    payload: { session_id: id, request_id: "p_delayed" } });
  assertTabTone(remote, "ready", "older global requests must not roll back a newer session status");
  emit({ type: "session_deleted", event_id: 9, epoch: "build_1", payload: { session_id: id } });
  assertTabTone(remote, "stopped");
  assertTabTone(local, "working");
  remote.dispose();
  await open({ sessionId: id, hostId: "build" });
  assertTabTone(panels.at(-1), "stopped");
});

test("Session SSE updates a hidden tab without global SSE and skips historical statuses", async () => {
  const id = "s_" + "4".repeat(32);
  const hostId = "build";
  const { panels, open, streams } = vscodeTabsFixture({
    async request(_method, route) {
      assert.equal(route, `/api/hosts/${hostId}/api/sessions/${id}`);
      return { epoch: "build_1", session: { id, status: "working", last_event_id: 12 }, stream_after_event_id: 0 };
    },
  });
  await open({ sessionId: id, hostId });
  const panel = panels[0];
  await panel.webview.receive({
    type: "api_request", payload: { method: "GET", path: `/api/hosts/${hostId}/api/sessions/${id}` },
  });
  assertTabTone(panel, "working");
  panel.visible = false;
  panel.active = false;
  panel.webview.postMessage = async () => false;
  const subscribe = (afterId) => panel.webview.receive({
    type: "sse_open", streamId: "st_session", payload: { sessionId: id, hostId, afterId },
  });
  await subscribe(0);
  const emit = (type, event_id, payload) => streams.get(`${hostId}:${id}`)({
    type, epoch: "build_1", event_id, payload,
  });
  emit("session_status", 7, { status: "error" });
  emit("permission_request", 9, { request_id: "p_old" });
  assertTabTone(panel, "working");
  emit("status", 13, { status: "idle" });
  assertTabTone(panel, "ready");
  emit("permission_request", 14, { request_id: "p_current" });
  assertTabTone(panel, "waiting");
  await panel.webview.receive({ type: "tab_session", payload: {
    sessionId: id, hostId, status: "idle", statusEventId: 13, statusEpoch: "build_1",
  } });
  assertTabTone(panel, "waiting");
  await subscribe(14);
  emit("session_status", 14, { status: "error" });
  assertTabTone(panel, "waiting");
  emit("session_status", 15, { status: "error" });
  assertTabTone(panel, "error");
  streams.get(`${hostId}:${id}`)({ type: "snapshot", epoch: "build_2", event_id: 0,
    payload: { session: { id, status: "working", last_event_id: 4 }, stream_after_event_id: 0 } });
  assertTabTone(panel, "working");
  streams.get(`${hostId}:${id}`)({ type: "session_status", epoch: "build_2", event_id: 3, payload: { status: "idle" } });
  assertTabTone(panel, "working");
  streams.get(`${hostId}:${id}`)({ type: "session_status", epoch: "build_2", event_id: 5, payload: { status: "idle" } });
  assertTabTone(panel, "ready");
});

test("The chat webview reports a status-only change without persisting it", async () => {
  const f = chatFixture({ sessions: [{ id: "s_active", title: "Chat", status: "idle" }],
    config: { view: "session", initialSessionId: "s_active" } });
  await tick();
  const savedTarget = f.saved.sessionTab;
  assert.equal(f.reportedTab.status, "idle");
  f.streams[0].emit({ type: "session_status", event_id: 1, payload: { status: "working" } });
  assert.equal(f.reportedTab.status, "working");
  assert.deepEqual(f.saved.sessionTab, savedTarget);
  assert.equal(Object.hasOwn(f.saved.sessionTab, "status"), false);
});

test("A safety refusal rerouted by the gateway offers to open the linked Kimi chat", async () => {
  const models = ["codex", "kimi"].map((provider) => ({ provider, available: true, supported: true, models: [] }));
  const f = chatFixture({ sessions: [{ id: "source", status: "working" }], models });
  await tick();
  const banner = f.get("banner");
  const stream = f.streams[0];
  const message = "Codex остановил ход фильтром кибербезопасности (cyberPolicy). Запрос автоматически повторён в Kimi.";
  stream.emit({ type: "error", payload: { message: "Request blocked (cyberPolicy)" } });
  stream.emit({ type: "turn_done", payload: { stop_reason: "error", message_id: 2, system_message: "" } });
  assert.match(banner.className, /error/);
  stream.emit({ type: "notice", payload: { message } });
  stream.emit({ type: "refusal_fallback", payload: { message, category: "cyberPolicy", session_id: "kimi-chat",
    provider: "kimi", model: "kimi-code/k3.1-pro", effort: "max" } });
  assert.equal(banner.hidden, false);
  assert.doesNotMatch(banner.className, /error/);
  assert.match(banner.textContent, /повторён в Kimi/);
  const open = banner.querySelector(".refusal-fallback");
  assert.equal(open.textContent, "Открыть чат Kimi");
  const target = { id: "kimi-chat", status: "working", provider: "kimi", mode: "default" };
  f.stored.set(target.id, target);
  await open.handlers.get("click")(clickEvent());
  await tick();
  assert.equal(f.streams.at(-1).id, target.id);
  assert.equal(f.get("sel-provider").value, "kimi");

  const failed = chatFixture({ sessions: [{ id: "other", status: "working" }], models });
  await tick();
  failed.streams[0].emit({ type: "refusal_fallback", payload: {
    message: "Автоповтор в Kimi не выполнен: Активна нативная сессия Kimi.", category: "cyberPolicy" } });
  assert.match(failed.get("banner").className, /error/);
  assert.equal(failed.get("banner").querySelector(".refusal-fallback"), null);
});

test("Reopening or reconnecting a rerouted chat keeps the link to the Kimi chat", async () => {
  const models = ["codex", "kimi"].map((provider) => ({ provider, available: true, supported: true, models: [] }));
  const fallback = { message: "Codex остановил ход фильтром кибербезопасности (cyberPolicy). Запрос автоматически повторён в Kimi.",
    category: "cyberPolicy", session_id: "kimi-chat", provider: "kimi", model: "kimi-code/k3.1-pro", effort: "max" };
  const f = chatFixture({ sessions: [{ id: "source", status: "error" }], models, request(method, route) {
    if (method !== "GET" || route.split("?")[0] !== "/api/sessions/source") return undefined;
    return { session: { id: "source", provider: "codex", status: "error", mode: "default" },
      messages: [{ id: 1, role: "user", text: "q" }], last_error: "Request blocked (cyberPolicy)", refusal_fallback: fallback };
  } });
  await tick();
  const banner = f.get("banner");
  const stream = f.streams.at(-1);
  assert.equal(stream.id, "source");
  assert.doesNotMatch(banner.className, /error/);
  assert.match(banner.textContent, /повторён в Kimi/);
  assert.equal(banner.querySelector(".refusal-fallback").textContent, "Открыть чат Kimi");
  stream.status("connected");
  assert.equal(banner.querySelector(".refusal-fallback").textContent, "Открыть чат Kimi");
  assert.doesNotMatch(banner.textContent, /Request blocked/);

  // A later turn that fails for another reason shows its own error, also after reconnecting.
  // (The fake element keeps children when textContent is set, so count added buttons.)
  const links = () => banner.children.filter((child) => /refusal-fallback/.test(child.className)).length;
  const before = links();
  stream.emit({ type: "turn_done", payload: { stop_reason: "error", message_id: 3, system_message: "Другая ошибка" } });
  stream.status("connected");
  assert.match(banner.className, /error/);
  assert.match(banner.textContent, /Другая ошибка/);
  assert.equal(links(), before);
});

test("A rerouted chat offers no retry in Codex, also when the Kimi chat was deleted", async () => {
  const models = ["codex", "kimi"].map((provider) => ({ provider, available: true, supported: true, models: [] }));
  const messages = [{ id: 1, role: "user", text: "q" }, { id: 2, role: "system", text: "Request blocked (cyberPolicy)" },
    { id: 3, role: "system", text: "Запрос автоматически повторён в Kimi." }];
  for (const fallback of [{ session_id: "kimi-chat", provider: "kimi" }, { target_removed: true }]) {
    const f = chatFixture({ sessions: [{ id: "source", status: "error" }], models, request(method, route) {
      if (method !== "GET" || route.split("?")[0] !== "/api/sessions/source") return undefined;
      return { session: { id: "source", provider: "codex", status: "error", mode: "default" }, messages,
        last_error: "Request blocked (cyberPolicy)",
        refusal_fallback: { message: "Запрос автоматически повторён в Kimi.", category: "cyberPolicy", ...fallback } };
    } });
    await tick();
    const banner = f.get("banner");
    assert.doesNotMatch(banner.className, /error/);
    assert.equal(banner.querySelector(".retry-btn"), null);
    assert.equal(f.get("timeline").querySelector(".retry-btn").hidden, true);
    assert.equal(Boolean(banner.querySelector(".refusal-fallback")), Boolean(fallback.session_id));
  }
});

test("Completed turns keep unknown tool outcomes without showing ongoing work", async () => {
  const session = { id: "tool-outcomes", provider: "kimi", status: "idle" };
  const tools = [
    { call_id: "bg", name: "Background", status: "in_progress" },
    { call_id: "pending", name: "Waiting", status: "pending" },
    { call_id: "done", name: "Finished", status: "completed" },
    { call_id: "failed", name: "Failed", status: "failed" },
  ];
  const frames = [];
  const f = chatFixture({ sessions: [session], runtime: { requestAnimationFrame: (fn) => frames.push(fn) },
    request(_method, route) {
      if (route !== "/api/sessions/tool-outcomes") return;
      return { session, messages: [{ id: 1, role: "assistant", text: "Сохранённый ответ",
        tools: [...tools, { call_id: "legacy", name: "Legacy" },
          { call_id: "closed", name: "Closed", status: "incomplete" }] }] };
    }
  });
  await tick();
  const timeline = f.get("timeline");
  const saved = timeline.children.at(-1).innerHTML;

  const emit = (type, payload) => f.streams[0].emit({ type, payload });
  for (const tool of tools) emit("tool_call", tool);
  emit("text_delta", { delta: "Новый ответ" });
  frames.shift()();
  const article = timeline.children.at(-1);
  assert.match(article.innerHTML, /Инструменты: 4 · выполняется…/);
  emit("turn_done", { stop_reason: "end_turn", message_id: 2 });

  for (const markup of [saved, article.innerHTML]) {
    assert.doesNotMatch(markup, /выполняется…|· in_progress|· pending/);
    assert.match(markup, /Background · завершение не подтверждено/);
    assert.match(markup, /Waiting · завершение не подтверждено/);
    assert.match(markup, /Finished · completed/);
    assert.match(markup, /Failed · failed/);
  }
  assert.match(saved, /Legacy · завершение не подтверждено/);
  assert.match(saved, /Closed · завершение не подтверждено/);
});

test("Streaming tool group keeps open nested folds and opens the selected file diff", async () => {
  const frames = [];
  const f = chatFixture({ sessions: [{ id: "tools" }], runtime: { requestAnimationFrame: (fn) => frames.push(fn) } });
  await tick();
  const emit = (type, payload) => f.streams[0].emit({ type, payload });
  emit("tool_call", { call_id: "a", name: "Edit", file_path: "C:/work/a.py", before_text: "", after_text: "1", status: "done" });
  emit("tool_call", { call_id: "b", name: "Read", status: "in_progress" });
  frames.shift()();
  const article = f.get("timeline").children.at(-1);
  assert.match(article.innerHTML, /Инструменты: 2 · изменено файлов: 1 · выполняется…/);
  const diff = article.querySelector(".tool-diff-btn");
  assert.equal(diff.textContent, "Открыть diff (a.py)");
  await diff.handlers.get("click")(clickEvent());
  assert.deepEqual(f.diff, ["", "1", "Diff: Edit"]);
  article.folds.forEach((f) => { f.open = f.dataset.foldKey !== "tool:b"; });
  emit("tool_call", { call_id: "b", status: "done" });
  emit("text_delta", { delta: "Ответ" });
  frames.shift()();
  assert.equal(article.querySelector(".copy-msg-btn"), null);
  assert.doesNotMatch(article.innerHTML, /выполняется…/);
  emit("turn_done", { message_id: 3 });
  assert.ok(article.querySelector(".copy-msg-btn"));
  assert.deepEqual(article.folds.map((f) => [f.dataset.foldKey, f.open]), [["tools-group", true], ["tool:a", true], ["tool:b", false]]);
});

test("Composer clamps height on typing, transfer from queue and clearing after send", async () => {
  const session = { id: "queue", provider: "codex", status: "idle" };
  const queued = { id: "q", text: "Редактировать", attachments: [] };
  const f = chatFixture({ sessions: [session], request(method, route) {
    if (route === "/api/sessions/queue") return { session, queued_messages: [queued] };
    if (method === "DELETE") return { queue: [] };
    if (method === "POST") return { message_id: 2 };
  } });
  await tick();
  const input = f.get("input-text");
  input.scrollHeight = 300;
  input.handlers.get("input")();
  assert.equal(input.style.height, "220px");
  input.scrollHeight = 156;
  const edit = f.get("queue-tray").children[1].children.find((b) => b.textContent === "В редактор");
  await edit.handlers.get("click")();
  assert.equal(input.style.height, "156px");
  assert.equal(input.value, queued.text);
  input.scrollHeight = 22;
  await f.click("btn-send");
  assert.equal(input.value, "");
  assert.equal(input.style.height, "54px");
});

test("Context indicator selects the highest free quota using aliases and exact boundary values", () => {
  const quotas = [["google", 19], ["zai", 88], ["factory", 90], ["claude", 99], ["qwen", 100]].map(([provider, pct]) =>
    ({ provider, windows: [{ remaining_pct: pct }, { remaining_pct: 95 }] }));
  const models = ["antigravity", "glm-zai", "factory", "claude", "qwen"].map((provider) =>
    ({ provider, available: provider !== "qwen", supported: true, busy: provider === "claude" }));
  const indicator = (stats, p = "antigravity", m = models) => render.formatContextIndicator(stats, p, quotas, m);
  assert.equal(indicator({ tokens_est: 450 }).text, "ctx ~450");
  assert.equal(indicator({ tokens_exact: 42000, tokens_est: 120000 }).text, "ctx 42k");
  assert.equal(indicator({ tokens_est: 99999 }).tone, "ok");
  assert.equal(indicator({ tokens_exact: 100000 }).tone, "warn");
  assert.equal(indicator({ tokens_est: 119999 }).tone, "warn");
  assert.equal(indicator({ tokens_est: 119999 }).hint, "Квота Antigravity 19% — передать в Factory Droid");
  assert.equal(indicator({ tokens_exact: 120000 }, "factory").hint, "Контекст 120k — передать в GLM (z.ai)");
  assert.equal(indicator({ tokens_est: 120000 }, "glm-zai", []).hint, "Контекст ~120k — лучше новый чат");
});

test("Context badge follows the selected chat and turn, preselecting a free provider and default model", async () => {
  const session = { id: "ctx", provider: "codex", status: "idle" };
  const models = ["codex", "kimi"].map((provider) => ({ provider, available: true, supported: true,
    default_model: provider + "-2", models: [{ id: provider + "-1" }, { id: provider + "-2" }] }));
  const f = chatFixture({ sessions: [session], models, quotas: [{ provider: "kimi", windows: [{ remaining_pct: 75 }] }],
    request(_m, route) {
      if (route === "/api/sessions/ctx") return { session, messages: [{ role: "user", text: "Hi" }],
        context_stats: { tokens_est: 110000, chars: 385000, messages: 9, turns: 3 } };
    } });
  await tick();
  const badge = f.get("meta-context"), hint = f.get("btn-context-hint");
  assert.match(badge.className, /warn/);
  assert.equal(badge.textContent, "ctx ~110k");
  assert.match(badge.title, /385000 · сообщений: 9 · ходов: 3/);
  assert.equal(hint.hidden, true);
  Object.assign(f.stored.get("ctx"), { context_tokens: 130000, context_chars: 405000, message_count: 10, turn_count: 4 });
  f.streams[0].emit({ type: "turn_done", payload: {} });
  await tick();
  assert.match(badge.className, /danger/);
  assert.equal(hint.textContent, "Контекст 130k — передать в Kimi");
  f.click("btn-context-hint");
  assert.equal(f.get("handoff-bar").hidden, false);
  assert.equal(f.get("sel-handoff-provider").value, "kimi");
  assert.equal(f.get("sel-handoff-model").value, "kimi-2");
  f.click("btn-new-chat");
  assert.equal(badge.hidden, true);
  assert.equal(hint.hidden, true);
});

test("A narrow panel keeps the selected provider and the lowest other quota", async () => {
  const media = { matches: true, addEventListener(_event, fn) { this.change = fn; } };
  const quotas = [["claude", 60], ["codex", 30], ["qwen", 5]].map(([provider, remaining_pct]) =>
    ({ provider, windows: [{ id: "weekly", remaining_pct }] }));
  const f = chatFixture({ models: quotas.map(({ provider }) => ({ provider, supported: true, available: true })),
    quotas, runtime: { window: { matchMedia: () => media } } });
  await tick();
  const visible = () => f.get("quota-pills").children.filter((p) => !p.hidden).map((p) => p.textContent.split(" ")[0]);
  assert.deepEqual(visible(), ["Claude", "Qwen"]);
  const toggle = f.get("btn-all-quotas");
  assert.equal(toggle.textContent, "Все квоты ▾");
  f.click("btn-all-quotas");
  assert.equal(toggle.textContent, "Свернуть ▴");
  assert.deepEqual(visible(), ["Claude", "Codex", "Qwen"]);
  f.click("btn-all-quotas");
  f.get("sel-provider").value = "qwen";
  f.get("sel-provider").handlers.get("change")();
  assert.deepEqual(visible(), ["Codex", "Qwen"]);
  media.matches = false;
  media.change();
  assert.equal(toggle.hidden, true);
  assert.deepEqual(visible(), ["Claude", "Codex", "Qwen"]);
});

test("Both transports reconnect to global SSE using the last delivered event ID", async () => {
  const requests = [];
  const server = http.createServer((req, res) => {
    const previous = req.headers["last-event-id"];
    requests.push([req.url, req.headers.authorization, previous]);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const event = previous ? { type: "session_deleted", event_id: 10, payload: { session_id: "s_one" } }
      : { type: "snapshot", event_id: 9, payload: { sessions: [], archived_count: 0, pending_permissions: [] } };
    res.end(`id: ${event.event_id}\nevent: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  const client = new ext.GatewayClient({ port });
  client.readToken = () => "test-host";
  const basePath = "/api/chat/v1/hosts/pc";
  const web = bridge.createWebBridge({ basePath, fetchImpl: (path, opts) => fetch(`http://127.0.0.1:${port}${path}`, opts) });
  async function receive(subscribe) {
    const seen = [];
    let stop;
    let timer;
    try {
      await new Promise((resolve, reject) => {
        timer = setTimeout(() => reject(new Error("Global stream did not reconnect")), 5000);
        stop = subscribe((event) => {
          seen.push(event.type);
          if (event.type === "session_deleted") { stop(); resolve(); }
        });
      });
    } finally {
      clearTimeout(timer);
      stop?.();
    }
    assert.deepEqual(seen, ["snapshot", "session_deleted"]);
  }
  try {
    await Promise.all([
      receive((onEvent) => client.openSseStream("global", 0, onEvent)),
      receive((onEvent) => web.subscribeGlobalEvents(onEvent)),
    ]);
    assert.deepEqual(requests.filter((r) => r[1] === "Bearer test-host"),
      [["/api/events", "Bearer test-host", undefined], ["/api/events", "Bearer test-host", "9"]]);
    assert.deepEqual(requests.filter((r) => !r[1]),
      [[`${basePath}/api/events`, undefined, undefined], [`${basePath}/api/events`, undefined, "9"]]);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test("Task links require the configured HTTPS or loopback tracker and an exact task key", () => {
  const base = "https://tracker.example.com/team";
  assert.equal(ext.normalizeTaskTrackerUrl(base + "///"), base);
  for (const local of ["http://localhost:8181", "http://127.0.0.1"]) {
    assert.equal(ext.normalizeTaskTrackerUrl(local), local);
    assert.equal(ext.isAllowedTaskUrl(local + "/#t=TASK-42", local), true);
  }
  for (const raw of ["", "http://tracker.example.com", "http://127.1", "http://localhost.evil.example",
      "https://a@tracker.example.com", "https://@tracker.example.com", base + "/a b", base + "?x", base + "#x",
      "javascript:alert(1)", "//tracker.example.com"]) assert.equal(ext.normalizeTaskTrackerUrl(raw), "");
  const link = base + "/#t=TASK-42";
  assert.ok(ext.isAllowedTaskUrl(link, base));
  for (const url of [link + "&x", link + "\n", link.replace("TASK-42", "task-42"),
      link.replace("/team/", "/other/"), link.replace("example.com", "example.com.evil")]) {
    assert.equal(ext.isAllowedTaskUrl(url, base), false);
  }
  assert.equal(ext.isAllowedTaskUrl(link, ""), false);
});

test("Empty tracker copies the task key from the visible badge and native chat menu", async () => {
  const copied = [];
  const key = "TASK-42";
  const item = { source: "native", provider: "claude", native_id: "external-task", task_key: key, title: "External" };
  const f = chatFixture({ sessions: [{ id: "s_local", title: "Local", task_key: key }], items: [item],
    runtime: { navigator: { clipboard: { writeText: async (value) => copied.push(value) } } } });
  await tick();
  await f.row("s_local").handlers.get("click")(clickEvent());
  await tick();
  const badge = f.get("meta-task");
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, key);
  assert.equal(badge.href, undefined);
  await f.click("meta-task");
  assert.equal(f.get("banner").textContent, "Ключ задачи скопирован: " + key);
  const native = f.get("session-list").children.find((row) => row.dataset.nodeKey === "native:claude:external-task");
  await f.action(native, "Скопировать ключ задачи " + key, true);
  assert.deepEqual(copied, [key, key]);
  assert.deepEqual(f.externals, []);
});

test("VS Code validates attention and task links, deduplicates toasts and focuses the requested chat", async () => {
  const notices = [];
  const pushes = [];
  const urls = [];
  let sidebar;
  let receive;
  let revealed = 0;
  const mock = {
    Uri: { file: (file) => file, parse: (url) => url },
    StatusBarAlignment: { Right: 1 },
    workspace: { getConfiguration: () => ({ get: (key, fallback) => key === "taskTrackerUrl" ? "https://tracker.example.com" : fallback }), registerTextDocumentContentProvider() {} },
    commands: { registerCommand() {} },
    env: { async openExternal(url) { urls.push(url); return true; } },
    window: {
      createStatusBarItem: () => ({ show() {} }),
      registerWebviewViewProvider(_name, provider) { sidebar = provider; },
      async showInformationMessage(title, action) { notices.push(title); return action; },
    },
  };
  const mod = { exports: {} };
  const source = fs.readFileSync(path.join(__dirname, "../vscode-ext/extension.js"), "utf8");
  const extensionRequire = require("node:module").createRequire(path.join(__dirname, "../vscode-ext/extension.js"));
  vm.runInNewContext(source, { module: mod, process, Buffer, URL, URLSearchParams, setTimeout, clearTimeout,
    require: (name) => name === "vscode" ? mock : extensionRequire(name) });
  mod.exports.activate({ extensionPath: path.join(__dirname, "../vscode-ext"), subscriptions: [] });
  sidebar.resolveWebviewView({ visible: false, show() { revealed++; }, onDidDispose() {},
    onDidChangeVisibility: () => ({ dispose() {} }), webview: {
      asWebviewUri: (url) => url, cspSource: "vscode-resource:", async postMessage(msg) { pushes.push(msg); return true; },
      onDidReceiveMessage(fn) { receive = fn; return { dispose() {} }; },
    } });
  const payload = { sessionId: "s_one", requestId: "p_one", title: "Чат", detail: "Read" };
  const notice = { type: "notifyAttention", payload };
  for (const invalid of [{ sessionId: 1 }, { requestId: "../path" }, { title: "a".repeat(161) }, { detail: "\n" }]) {
    assert.throws(() => ext.validateWebviewMessage({ ...notice, payload: { ...payload, ...invalid } }));
  }
  assert.equal(ext.validateWebviewMessage({ ...notice, payload: { ...payload, title: "token=fixture" } }).payload.title, "[REDACTED]");
  await Promise.all([receive(notice), receive(notice)]);
  assert.deepEqual(notices, ["Оркестр: чат «Чат» ждёт разрешения"]);
  assert.equal(revealed, 1);
  assert.equal(pushes[0].event, "open_session");
  assert.equal(pushes[0].payload.sessionId, "s_one");
  let globalEvent;
  mod.exports.GatewayClient.prototype.openSseStream = (_scope, _after, fn) => { globalEvent = fn; return () => {}; };
  await receive({ type: "sse_open", streamId: "st_hidden", payload: { sessionId: "global" } });
  globalEvent({ type: "snapshot", event_id: 5, payload: { sessions: [{ id: "s_hidden", title: "Скрытая панель" }],
    through_event_id: 7, pending_permissions: [] } });
  const event = { type: "permission_request", event_id: 6, payload: { request_id: "p_hidden", session_id: "s_hidden" } };
  globalEvent(event);
  assert.equal(notices.length, 1);
  globalEvent({ ...event, event_id: 8 });
  await tick();
  assert.equal(notices[1], "Оркестр: чат «Скрытая панель» ждёт разрешения");
  await receive({ type: "notifyAttention", payload: { ...payload, sessionId: "s_hidden", requestId: "p_hidden" } });
  assert.equal(notices.length, 2);
  const dismissed = { id: "s_hidden", attention_dismissed_at: "2026-12-07", last_event_id: 5,
    attention_dismissed_event_id: 5 };
  globalEvent({ type: "session_updated", event_id: 9, payload: { session: dismissed } });
  globalEvent({ ...event, event_id: 10, payload: { ...event.payload, request_id: "p_dismissed" } });
  await receive({ type: "notifyAttention", payload: { ...payload, sessionId: "s_hidden", requestId: "p_dismissed" } });
  assert.equal(notices.length, 2);
  const link = "https://tracker.example.com/#t=PROJ-118";
  await receive({ type: "openExternal", reqId: "r_1", payload: { url: link } });
  assert.deepEqual(urls, [link]);
  for (const url of ["http://tracker.example.com/#t=PROJ-118", link + "&extra", "https://example.org/#t=PROJ-118"]) {
    assert.throws(() => ext.validateWebviewMessage({ type: "openExternal", payload: { url } }, "https://tracker.example.com"));
  }
  assert.equal(ext.validateApiPath("/api/events"), "/api/events");
  assert.throws(() => ext.validateApiPath("/api/sessions?include_archived=all"));
  for (const query of ["only_deleted=all", "only_deleted=1&only_deleted=0"]) {
    assert.throws(() => ext.validateApiPath("/api/sessions?" + query));
  }
  for (const route of ["s_id/trash", "s_id/restore", "dismiss-errors"]) {
    assert.equal(ext.validateApiPath("/api/sessions/" + route), "/api/sessions/" + route);
  }
  const messages = [];
  const host = bridge.createVsCodeBridge({ postMessage: (m) => messages.push(m) });
  const close = host.subscribeGlobalEvents(() => {});
  host.notifyAttention(payload);
  close();
  assert.deepEqual(messages.map((m) => m.type), ["sse_open", "notifyAttention", "sse_close"]);
  assert.equal(messages[0].streamId, messages[2].streamId);
  assert.equal(ext.validateWebviewMessage(messages[0]).payload.sessionId, "global");
});

test("DiffContentProvider caps stored virtual diff buffers at 32 entries", () => {
  const dp = new ext.DiffContentProvider();
  for (let i = 0; i < 40; i += 1) {
    dp.put(`/doc-${i}.txt`, `body-${i}`);
  }
  assert.equal(dp.provideTextDocumentContent({ path: "/doc-0.txt" }), "");
  assert.equal(dp.provideTextDocumentContent({ path: "/doc-7.txt" }), "");
  assert.equal(dp.provideTextDocumentContent({ path: "/doc-8.txt" }), "body-8");
  assert.equal(dp.provideTextDocumentContent({ path: "/doc-39.txt" }), "body-39");
});

test("End-to-end integration: GatewayClient & WebBridge against real Python 3.9 gateway serve", async () => {
  const { spawn } = require("node:child_process");
  const net = require("node:net");
  const pultDir = path.resolve(__dirname, "..");
  const py39 = path.join(os.homedir(), "AppData", "Local", "Programs", "Python", "Python39", "python.exe");
  const pyBin = fs.existsSync(py39) ? py39 : "python";
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "orch-e2e-"));
  const dataDir = path.join(tmp, "data");
  const locksDir = path.join(tmp, "locks");
  fs.mkdirSync(dataDir, { recursive: true });
  fs.mkdirSync(locksDir, { recursive: true });

  const port = await new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const p = srv.address().port;
      srv.close(() => resolve(p));
    });
    srv.on("error", reject);
  });

  fs.mkdirSync(path.join(tmp, "orchestra"));
  fs.writeFileSync(path.join(tmp, "orchestra/global-usage.json"), JSON.stringify({ envelope: { snapshot: {
    providers: [{ provider: "zai", status: "unknown", windows: [] }],
  } } }));
  const isolatedGateway = [
    "import sys",
    "from pathlib import Path",
    "from gateway import __main__ as cli",
    "from gateway.server import GatewayServer",
    "cli.GatewayServer = lambda *args: GatewayServer(*args, local=Path(sys.argv[1]), home=Path(sys.argv[1]), command=lambda _: [sys.executable])",
    "raise SystemExit(cli.main(sys.argv[2:]))",
  ].join("\n");
  const child = spawn(
    pyBin,
    ["-X", "utf8", "-c", isolatedGateway, tmp, "serve", "--port", String(port), "--data-dir", dataDir, "--locks-dir", locksDir],
    { cwd: pultDir, env: { ...process.env, HOME: tmp, USERPROFILE: tmp, ORCH_PULT_DIR: "", ORCH_PEER_PATH: "",
      ORCH_HOST_ID: "e2e-windows", ORCH_AUTOSLEEP_SEC: "0" },
      stdio: ["ignore", "pipe", "pipe"], windowsHide: true }
  );

  let stderrBuf = "";
  child.stderr.on("data", (d) => { stderrBuf += d.toString("utf8"); });

  const tokenPath = path.join(dataDir, "orch-gateway.token");
  const client = new ext.GatewayClient({ port, pultDir, tokenPath, autoStart: false });

  try {
    const deadline = Date.now() + 8000;
    let ready = false;
    while (Date.now() < deadline) {
      try {
        if (await client.checkHealth()) {
          ready = true;
          break;
        }
      } catch (_e) {
        // waiting
      }
      await new Promise((r) => setTimeout(r, 150));
    }
    assert.equal(ready, true, `Gateway did not become ready on port ${port}: ${stderrBuf}`);

    const modelsRes = await client.request("GET", "/api/models");
    assert.ok(Array.isArray(modelsRes.models));
    for (const expectedProv of ["antigravity", "codex", "claude", "kimi", "qwen", "factory", "glm-zai"]) {
      const found = modelsRes.models.find((m) => m.provider === expectedProv);
      assert.equal(found && found.supported, true, `Expected provider ${expectedProv} to be supported`);
    }
    const cdx = modelsRes.models.find((m) => m.provider === "codex");
    assert.deepEqual(cdx.permission_modes.map((mode) => mode.id), ["default", "manual", "workspace", "plan"]);

    const histRes = await client.request("GET", "/api/history?limit=10");
    assert.ok(Array.isArray(histRes.items));

    const quotasRes = await client.request("GET", "/api/quotas");
    assert.ok(Array.isArray(quotasRes.providers));
    const pills = quotasRes.providers.map(render.summarizeQuotaPill);
    assert.ok(pills.some((p) => p.provider === "zai" && p.label === "z.ai (GLM)"));

    const token = fs.readFileSync(tokenPath, "utf8").trim();
    const basePath = "/api/chat/v1/hosts/pc";
    const wb = bridge.createWebBridge({
      basePath,
      // Pult's browser boundary is tested in test_chat_c2.py. This adapter tests the real gateway contract.
      fetchImpl(path, options) {
        assert.equal(options.credentials, "same-origin");
        assert.equal(options.headers.Authorization, undefined);
        return fetch(`http://127.0.0.1:${port}${path.slice(basePath.length)}`, {
          ...options, headers: { ...options.headers, Authorization: `Bearer ${token}` },
        });
      },
      workspaceCwd: pultDir,
      taskKey: "PROJ-118",
    });
    assert.equal((await wb.getConfig()).taskKey, "PROJ-118");
    const health = await wb.request("GET", "/api/health");
    assert.equal(health.host_id, "e2e-windows");
    assert.ok(health.epoch);
    const created = await wb.request("POST", "/api/sessions", {
      provider: "codex",
      model: cdx.default_model || "gpt-6.2-sol",
      effort: "high",
      mode: "manual",
      cwd: pultDir,
      title: "E2E smoke",
      task_key: "PROJ-118",
    });
    const sid = created.session.id;
    assert.ok(sid.startsWith("s_"));

    const detail = await client.request("GET", `/api/sessions/${sid}`);
    assert.equal(detail.session.id, sid);
    assert.equal(detail.session.mode, "manual");
    assert.equal(detail.session.task_key, "PROJ-118");
    assert.deepEqual(detail.queued_messages, []);
    assert.equal(typeof detail.stream_after_event_id, "number");

    const { projects } = await client.request("GET", "/api/projects");
    assert.equal(projects.length, 1);
    assert.equal(projects[0].session_count, 1);
    const query = `/api/sessions?project_id=${projects[0].project_id}`;
    assert.equal((await client.request("GET", query)).sessions[0].id, sid);
    const match = await client.request("GET", "/api/search?q=smoke");
    assert.equal(match.items[0].session_id, sid);
    assert.equal(match.items[0].snippet, "E2E smoke");
    await assert.rejects(() => wb.request("POST", `/api/sessions/${sid}/sleep`, {}), (err) => err.status === 409);

    const patched = await client.request("PATCH", `/api/sessions/${sid}`, { title: "E2E updated", mode: "workspace" });
    assert.equal(patched.session.title, "E2E updated");
    assert.equal(patched.session.mode, "workspace");

    const handed = await client.request("POST", `/api/sessions/${sid}/handoff`, {
      provider: "antigravity",
      mode: "plan",
    });
    assert.ok(handed.session && handed.session.id.startsWith("s_") && handed.session.provider === "antigravity");
    const asleep = await wb.request("POST", `/api/sessions/${handed.session.id}/sleep`, {});
    assert.equal(asleep.session.sleeping, 1);
    assert.ok(asleep.session.slept_at);
    await client.request("DELETE", `/api/sessions/${handed.session.id}`);

    const ticket = await client.request("POST", `/api/sessions/${sid}/stream-ticket`, {});
    assert.ok(typeof ticket.ticket === "string" && ticket.ticket.length > 10);

    const del = await client.request("DELETE", `/api/sessions/${sid}`);
    assert.equal(del.ok, true);
  } finally {
    const exited = new Promise((resolve) => child.once("close", resolve));
    if (process.platform === "win32" && child.pid) {
      const { spawnSync } = require("node:child_process");
      spawnSync("taskkill", ["/F", "/T", "/PID", String(child.pid)], { stdio: "ignore", windowsHide: true });
      if (child.exitCode === null) child.kill();
    } else {
      child.kill("SIGTERM");
    }
    await Promise.race([exited, new Promise((r) => setTimeout(r, 3000))]);
    child.stdout.destroy();
    child.stderr.destroy();
    for (let attempt = 0; attempt < 5; attempt += 1) {
      try {
        fs.rmSync(tmp, { recursive: true, force: true });
        break;
      } catch (_err) {
        await new Promise((r) => setTimeout(r, 250));
      }
    }
  }
});

test("Auto routing mode selects provider/model/effort via /api/route and shows control banner", async () => {
  const models = [
    {
      provider: "codex",
      label: "Codex",
      supported: true,
      available: true,
      default_model: "gpt-6.2-sol",
      default_effort: "high",
      models: [{ id: "gpt-6.2-sol", efforts: ["medium", "high", "max"] }],
      permission_modes: [{ id: "default", label: "Автопроверка" }, { id: "plan", label: "План" }],
    },
    {
      provider: "antigravity",
      label: "Antigravity",
      supported: true,
      available: true,
      default_model: "gemini-4-neon",
      default_effort: "high",
      models: [{ id: "gemini-4-neon", efforts: ["low", "medium", "high"] }],
      permission_modes: [{ id: "default", label: "Запрос в чате" }, { id: "plan", label: "План" }],
    },
  ];
  const calls = [];
  const fakeBridge = {
    getConfig: async () => ({ workspaceCwd: "C:/workspace" }),
    getState: () => ({}),
    onHostPush() {},
    notifyStatus() {},
    subscribeStream: () => () => {},
    async request(method, route, body) {
      calls.push({ method, route, body });
      if (route === "/api/models") return { models, auto_routing: true };
      if (route === "/api/route" && method === "POST") {
        return {
          provider: "codex",
          model: "gpt-6.2-sol",
          effort: "max",
          mode: "default",
          task_class: "code_hard",
          reason: "сложная разработка: Codex sol max",
          reviewer: { provider: "antigravity", model: "gemini-4-neon", effort: "high" },
        };
      }
      if (route === "/api/sessions" && method === "POST") {
        return {
          session: {
            id: "s_auto1",
            provider: body.provider,
            model: body.model,
            effort: body.effort,
            mode: body.mode,
            status: "idle",
            cwd: body.cwd,
            title: body.title,
            last_event_id: 0,
          },
        };
      }
      if (route === "/api/sessions/s_auto1/messages" && method === "POST") {
        return { ok: true, message_id: "m_1", queued: false };
      }
      if (route.startsWith("/api/sessions")) return { sessions: [] };
      if (route.startsWith("/api/history")) return { items: [] };
      return {};
    },
  };
  const elements = mountChat(fakeBridge);
  const settle = () => new Promise(setImmediate);
  await settle();
  const provider = elements.get("sel-provider");
  const model = elements.get("sel-model");
  const effort = elements.get("sel-effort");
  assert.equal(provider.value, "auto");
  assert.equal(model.disabled, true);
  assert.equal(effort.disabled, true);

  elements.get("input-text").value = "PROJ-101 зависает при закрытии, проверь архитектуру";
  await elements.get("btn-send").handlers.get("click")();
  await settle();

  const routeCall = calls.find((c) => c.route === "/api/route");
  assert.ok(routeCall, "expected POST /api/route call");
  const createCall = calls.find((c) => c.route === "/api/sessions" && c.method === "POST");
  assert.equal(createCall.body.provider, "codex");
  assert.equal(createCall.body.model, "gpt-6.2-sol");
  assert.equal(createCall.body.effort, "max");
  assert.equal(provider.value, "codex");
  assert.match(elements.get("banner").textContent, /Автовыбор: Codex · gpt-6\.2-sol \(max\)/);
  assert.match(elements.get("banner").textContent, /Контроль подхода: Antigravity/);
});

test("openFileInEditor opens PNG/media via vscode.open and text files via openTextDocument", async () => {
  assert.equal(ext.isNonTextFilePath("C:\\tmp\\shot.PNG"), true);
  assert.equal(ext.isNonTextFilePath("C:\\tmp\\doc.pdf"), true);
  assert.equal(ext.isNonTextFilePath("C:\\tmp\\app.js"), false);

  const calls = [];
  const fakeVscode = {
    Uri: { file: (p) => ({ fsPath: p }) },
    Position: class { constructor(l, c) { this.line = l; this.character = c; } },
    Range: class { constructor(a, b) { this.start = a; this.end = b; } },
    commands: {
      executeCommand: async (cmd, uri, opts) => { calls.push({ kind: "cmd", cmd, path: uri.fsPath, opts }); },
    },
    workspace: {
      openTextDocument: async (uri) => {
        calls.push({ kind: "openText", path: uri.fsPath });
        if (uri.fsPath.endsWith(".bin")) {
          throw new Error("Похоже, что файл является двоичным и не может быть открыт как текст");
        }
        return { uri };
      },
    },
    window: {
      showTextDocument: async (doc, opts) => { calls.push({ kind: "showText", path: doc.uri.fsPath, opts }); },
    },
  };

  await ext.openFileInEditor(fakeVscode, "C:\\_ui_proto\\v1-home-desktop.png");
  assert.deepEqual(calls, [{ kind: "cmd", cmd: "vscode.open", path: "C:\\_ui_proto\\v1-home-desktop.png", opts: { preview: false } }]);

  calls.length = 0;
  await ext.openFileInEditor(fakeVscode, "C:\\app\\main.js", 12);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].kind, "openText");
  assert.equal(calls[1].kind, "showText");
  assert.equal(calls[1].opts.selection.start.line, 11);

  calls.length = 0;
  await ext.openFileInEditor(fakeVscode, "C:\\data\\blob.bin");
  assert.equal(calls.length, 2);
  assert.equal(calls[0].kind, "openText");
  assert.equal(calls[1].kind, "cmd");
  assert.equal(calls[1].cmd, "vscode.open");
});

test("renderMarkdown decodes percent-encoded file URIs (%20, %3A) and linkifies relative PNG paths", () => {
  const html1 = render.renderMarkdown("[shot](file:///C:/Sample%20Project/shot.PNG#L10)");
  assert.match(html1, /data-file-path="C:\/Sample Project\/shot\.PNG"/);
  assert.match(html1, /data-file-line="10"/);

  const html2 = render.renderMarkdown("[win](file:///c%3A/claude_sandbox/_ui_proto/v1.png)");
  assert.match(html2, /data-file-path="c:\/claude_sandbox\/_ui_proto\/v1\.png"/);

  const html3 = render.renderMarkdown("Смотри превью `pics/shot.png` и previews/home.PNG");
  assert.match(html3, /data-file-path="pics\/shot\.png"/);
  assert.match(html3, /data-file-path="previews\/home\.PNG"/);

  const html4 = render.renderMarkdown("[bad](javascript:alert(1))");
  assert.ok(!html4.includes("data-file-path"));
  assert.ok(!html4.includes("javascript:"));
});

test("draftTitle cleans UUIDs, paths, and whitespace while preserving task keys", () => {
  const title = render.draftTitle("PROJ-42  проверь C:\\work\\src\\app.js (сессия 784af8f3-55fc-4fd0-9450-95b2af8e12fd)");
  assert.equal(title, "PROJ-42 проверь app.js");
});

test("Gateway spawn preserves explicit Pult configuration, discovers a data owner or sibling, and runs standalone", async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "orch-spawn-env-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const gatewayDir = path.join(tmp, "orchestra-chat");
  const plain = path.join(tmp, "independent", ".local", "orch-gateway");
  const owner = path.join(tmp, "data-owner"), sibling = path.join(tmp, "pult");
  const data = path.join(owner, ".local", "orch-gateway");
  const env = { ...process.env };
  delete env.ORCH_PULT_DIR;
  fs.mkdirSync(gatewayDir);
  const file = path.join(__dirname, "../vscode-ext/extension.js");
  const extensionRequire = require("node:module").createRequire(file);
  let spawned;
  const mod = { exports: {} };
  vm.runInNewContext(fs.readFileSync(file, "utf8"), {
    module: mod, process: { env }, setTimeout(fn) { fn(); },
    require: (name) => name === "child_process" ? { spawn(_exe, args, opts) {
      spawned = { args, ...opts }; return { pid: 1, unref() {} };
    } } : extensionRequire(name),
  });
  async function spawnedPult(dataDir) {
    const client = new mod.exports.GatewayClient({ pultDir: gatewayDir, dataDir, autoStart: true });
    let running = false;
    client.checkHealth = async () => { const previous = running; running = true; return previous; };
    assert.equal(await client.ensureRunning(), true);
    assert.equal(spawned.cwd, gatewayDir);
    assert.equal(spawned.env.ORCH_DATA_DIR, dataDir);
    assert.equal(spawned.args.at(-1), dataDir);
    return spawned.env.ORCH_PULT_DIR;
  }
  assert.equal(await spawnedPult(plain), undefined);
  fs.mkdirSync(sibling);
  fs.writeFileSync(path.join(sibling, "pult_usage.py"), "");
  assert.equal(await spawnedPult(plain), sibling);
  const cache = path.join(owner, ".local", "orchestra", "global-usage.json");
  fs.mkdirSync(path.dirname(cache), { recursive: true });
  fs.writeFileSync(cache, "{}");
  assert.equal(await spawnedPult(data), owner);
  fs.unlinkSync(cache);
  fs.writeFileSync(path.join(owner, "pult_usage.py"), "");
  assert.equal(await spawnedPult(data), owner);
  env.ORCH_PULT_DIR = path.join(tmp, "explicit");
  assert.equal(await spawnedPult(data), env.ORCH_PULT_DIR);
});

test("GatewayClient.restart respects active_sessions confirmation and checkGatewayCompatibility detects mismatches", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "orch-compat-test-"));
  const dataDir = path.join(tmp, "orch-gateway");
  fs.mkdirSync(dataDir, { recursive: true });
  const tokenPath = path.join(dataDir, "orch-gateway.token");

  const client = new ext.GatewayClient({ port: 47452, pultDir: tmp, dataDir, tokenPath, autoStart: false });
  assert.equal(client.checkGatewayCompatibility({ ok: true, design_mode: true, data_dir: dataDir }).compatible, false);

  fs.writeFileSync(tokenPath, "tok_test_1234", "utf8");
  assert.equal(client.checkGatewayCompatibility({ ok: true, service: "orch-gateway" }).compatible, false);
  assert.equal(client.checkGatewayCompatibility({ ok: true, design_mode: true, data_dir: path.join(tmp, "other") }).compatible, false);
  assert.equal(client.checkGatewayCompatibility({ ok: true, design_mode: true, data_dir: dataDir }).compatible, true);
  const alias = path.join(tmp, "via-link");
  fs.symlinkSync(dataDir, alias, process.platform === "win32" ? "junction" : "dir");
  assert.equal(client.checkGatewayCompatibility({ ok: true, design_mode: true, data_dir: alias }).compatible, true);

  let confirmCalls = 0;
  client.checkHealthDetail = async () => ({ ok: true, service: "orch-gateway", pid: 999999, active_sessions: 3 });
  const restarted = await client.restart({
    confirmActive: async (count) => {
      confirmCalls += 1;
      assert.equal(count, 3);
      return false;
    },
  });
  assert.equal(confirmCalls, 1);
  assert.equal(restarted, false);
  fs.rmSync(tmp, { recursive: true, force: true });
});

test("validateWebviewMessage accepts tab_session, tabs_mode and extended remote routes", () => {
  const tabMsg = ext.validateWebviewMessage({
    type: "tab_session",
    reqId: "r1",
    payload: { sessionId: "s_1234567890abcdef1234567890abcdef", historyKey: "", title: "Тест", hostId: "vds" },
  });
  assert.equal(tabMsg.payload.title, "Тест");
  assert.equal(tabMsg.payload.hostId, "vds");
  assert.equal(ext.validateWebviewMessage({ type: "tabs_mode", reqId: "r2", payload: { enabled: true } }).payload.enabled, true);
  assert.equal(ext.validateApiPath("/api/hosts/vds/api/settings", "PATCH"), "/api/hosts/vds/api/settings");
  assert.equal(ext.validateApiPath("/api/hosts/vds/api/chat-layout", "GET"), "/api/hosts/vds/api/chat-layout");
  const remoteReview = "/api/hosts/vds/api/sessions/s_" + "a".repeat(32) + "/review";
  assert.equal(ext.validateApiPath(remoteReview, "POST"), remoteReview);
  assert.throws(() => ext.validateApiPath(remoteReview, "GET"));
});

test("Auto-compact threshold selector loads, saves preset and custom values, and syncs via global SSE", async () => {
  let saved = { auto_compact_tokens: 350000 };
  const f = chatFixture({
    sessions: [{ id: "s_agy", provider: "antigravity", title: "Chat", status: "idle", context_tokens: 200000, context_chars: 700000 }],
    request(method, route, body) {
      if (route !== "/api/settings") return;
      if (method === "PATCH") saved = { auto_compact_tokens: body.auto_compact_tokens };
      return saved;
    },
  });
  await tick();
  const sel = f.get("sel-auto-compact");
  assert.equal(sel.value, "350000");
  assert.match(f.get("meta-context").title, /автосжатие: 350k/);

  sel.value = "200000";
  sel.handlers.get("change")();
  await tick();
  assert.equal(saved.auto_compact_tokens, 200000);
  assert.equal(sel.value, "200000");

  sel.value = "custom";
  sel.handlers.get("change")();
  assert.equal(f.get("compact-custom").hidden, false);
  f.get("input-auto-compact").value = "275";
  f.get("btn-auto-compact-save").handlers.get("click")();
  await tick();
  assert.equal(saved.auto_compact_tokens, 275000);
  assert.equal(sel.value, "275000");
  assert.equal(f.get("compact-custom").hidden, true);

  f.global({ type: "snapshot", event_id: 1, payload: { through_event_id: 1, sessions: [], settings: { auto_compact_tokens: 300000 } } });
  assert.equal(sel.value, "300000");
  f.global({ type: "settings_updated", event_id: 2, payload: { auto_compact_tokens: 0 } });
  assert.equal(sel.value, "0");
});

test("Switching to a cached-offline remote host marks it online immediately after /api/health succeeds", async () => {
  const hosts = [
    { host_id: "local", label: "Локальный", local: true, online: true, attention_count: 1 },
    { host_id: "vds-sg", label: "SG VDS", local: false, online: false, attention_count: null },
  ];
  const f = chatFixture({
    kind: "vscode",
    hosts,
    request(method, route) {
      if (method === "GET" && route === "/api/health") {
        return { ok: true, service: "orch-gateway", epoch: "g_remote", attention_count: 2 };
      }
    },
  });
  await tick();
  const sel = f.get("web-host");
  assert.equal(sel.value, "local");
  assert.match(sel.children[1].textContent, /Нет связи/);

  sel.value = "vds-sg";
  sel.handlers.get("change")({ currentTarget: sel });
  await tick();
  assert.equal(sel.dataset.online, "true");
  assert.match(sel.title, /SG VDS · В сети · Требуют внимания: 2/);
});
