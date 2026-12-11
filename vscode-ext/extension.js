"use strict";

const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const path = require("path");
const os = require("os");
const { spawn, spawnSync } = require("child_process");
const { createSseParser, createSseCursor } = require("./ui/bridge.js");
const { attentionDismissed, chatStatus } = require("./ui/render.js");

let vscode = null;
try {
  // Loaded when running inside VS Code Extension Host; omitted in pure Node tests.
  vscode = require("vscode");
} catch (_err) {
  vscode = null;
}

const ALLOWED_METHODS = new Set(["GET", "POST", "PATCH", "DELETE"]);
const ALLOWED_MSG_TYPES = new Set([
  "get_config",
  "api_request",
  "sse_open",
  "sse_close",
  "open_file",
  "show_diff",
  "get_editor_context",
  "pick_files",
  "open_in_tab",
  "tab_session",
  "tabs_mode",
  "restart_gateway",
  "status_bar",
  "notifyAttention",
  "openExternal",
  "save_pasted_image",
]);
const SAFE_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
const HISTORY_TAB_RE = /^native:(?:codex|claude|antigravity|kimi|qwen|droid):[A-Za-z0-9._-]{4,128}$/;
const SESSION_TAB_TYPE = "pultOrch.sessionTab";
const TAB_STATUSES = new Set(["", "idle", "starting", "working", "running", "awaiting_permission",
  "waiting", "permission", "approval", "error", "stopped"]);
const SESSION_DETAIL_PATH = /^(?:\/api\/hosts\/([A-Za-z0-9_-]+))?\/api\/sessions\/([A-Za-z0-9_-]+)(?:\?|$)/;
const TASK_KEY = /^(?:[A-Z]{2,10}|[A-Z0-9]{1,6})-[0-9]{1,6}$/;
const NOTICE_SECRET = /\b(?:bearer\s+[a-z0-9._~-]{8,}|(?:sk-|gh[pousr]_)[a-z0-9_-]{8,}|[a-f0-9]{64})\b|(?:password|api[_-]?key|token)\s*[:=]\s*\S+/gi;
const MAX_DIFF_CHARS = 2 * 1024 * 1024;
const MAX_BODY_CHARS = 2 * 1024 * 1024;
const REMOTE_ROUTES = {
  GET: /^(?:health|models|settings|chat-layout|projects(?:\/git)?|search|quotas|history|sessions|events)$/,
  POST: /^(?:sessions(?:\/dismiss-errors)?|route|races|quotas\/refresh|chat-groups)$/,
  PATCH: /^(?:settings|chat-layout|chat-groups\/g_[a-f0-9]{32})$/,
  DELETE: /^chat-groups\/g_[a-f0-9]{32}$/,
};
const REMOTE_HISTORY = /^history\/[a-z][a-z0-9-]{0,31}\/[A-Za-z0-9_.@-]{1,240}(\/open)?$/;
const REMOTE_SESSION = /^sessions\/s_[a-f0-9]{32}(?:\/(.*))?$/;

function validatePort(port) {
  const num = Number(port);
  if (!Number.isInteger(num) || num < 1024 || num > 65535) {
    throw new Error("Некорректный loopback-порт шлюза (допустимо 1024–65535).");
  }
  return num;
}

function remoteRouteAllowed(method, route) {
  if (REMOTE_ROUTES[method]?.test(route)) return true;
  const history = REMOTE_HISTORY.exec(route);
  if (history) return method === (history[1] ? "POST" : "GET");
  const session = REMOTE_SESSION.exec(route);
  if (!session) return false;
  const action = session[1];
  if (action === undefined) return ["GET", "PATCH", "DELETE"].includes(method);
  if (method === "GET") return ["stream", "diff"].includes(action);
  if (method === "DELETE") return /^queue\/q_(?:reroute_t_)?[a-f0-9]{16,32}$/.test(action);
  return method === "POST" && /^(?:trash|restore|sleep|messages|handoff|review|permission|interrupt|diff\/comment|worktree\/remove|queue\/q_(?:reroute_t_)?[a-f0-9]{16,32}\/send-now)$/.test(action);
}

function validateApiPath(apiPath, method) {
  if (typeof apiPath !== "string" || !apiPath.startsWith("/api/")) {
    throw new Error("Разрешены только локальные пути /api/…");
  }
  if (apiPath.length > 1024 || /[\r\n\0]/.test(apiPath) || apiPath.includes("://") || apiPath.includes("..")) {
    throw new Error("Недопустимый путь API.");
  }
  const pathPart = apiPath.split("?", 1)[0];
  if (pathPart === "/api/hosts" || pathPart === "/api/hosts/quotas") {
    if (method && method !== "GET") throw new Error("Маршрут хостов доступен для чтения.");
  } else if (pathPart.startsWith("/api/hosts/")) {
    const remote = /^\/api\/hosts\/([A-Za-z0-9_-]{1,64})\/api\/(.+)$/.exec(pathPart);
    const methods = method ? [method] : ALLOWED_METHODS;
    if (!remote || remote[1] === "local" || ![...methods].some((verb) => remoteRouteAllowed(verb, remote[2]))) {
      throw new Error("Недопустимый маршрут удалённого шлюза.");
    }
  }
  const params = new URLSearchParams(apiPath.split("?")[1]);
  for (const name of ["include_archived", "only_deleted"]) {
    const flags = params.getAll(name);
    if (flags.length > 1 || flags.some((flag) => !/^[01]$/.test(flag))) {
      throw new Error(`Некорректный параметр ${name}.`);
    }
  }
  return apiPath;
}

function validateRemoteHost(hostId = "") {
  if (typeof hostId !== "string" || (hostId && (!SAFE_ID_RE.test(hostId) || hostId === "local"))) {
    throw new Error("Некорректный идентификатор удалённого хоста.");
  }
  return hostId;
}

function normalizeTaskTrackerUrl(raw) {
  if (typeof raw !== "string" || /[\s\x00-\x1f\x7f\\?#]/.test(raw)) return "";
  const authority = /^https?:\/\/([^/]+)/i.exec(raw);
  if (!authority || authority[1].includes("@")) return "";
  try {
    const url = new URL(raw);
    if (url.protocol === "http:" && !/^(?:127\.0\.0\.1|localhost)(?::\d+)?$/i.test(authority[1])) return "";
    return url.href.replace(/\/+$/, "");
  } catch {
    return "";
  }
}

function isAllowedTaskUrl(url, baseUrl) {
  const base = normalizeTaskTrackerUrl(baseUrl);
  if (!base || typeof url !== "string" || /\s/.test(url)) return false;
  const prefix = base + "/#t=";
  return url.startsWith(prefix) && TASK_KEY.test(url.slice(prefix.length));
}

function tabTarget({ sessionId = "", historyKey = "", title = "", hostId = "", hasDraft = false, status = "" } = {}) {
  if (typeof sessionId !== "string" || (sessionId && !SAFE_ID_RE.test(sessionId)) ||
      typeof historyKey !== "string" || (historyKey && !HISTORY_TAB_RE.test(historyKey)) ||
      typeof title !== "string") {
    throw new Error("Некорректный идентификатор вкладки чата.");
  }
  if (!TAB_STATUSES.has(status)) throw new Error("Некорректное состояние вкладки чата.");
  const cleanTitle = title.slice(0, 600).replace(/[\x00-\x1f\x7f]/g, " ")
    .replace(NOTICE_SECRET, "[REDACTED]").trim().slice(0, 100);
  return { sessionId, historyKey, title: cleanTitle, hostId: validateRemoteHost(hostId), status,
    ...(!sessionId && !historyKey && hasDraft === true ? { hasDraft: true } : {}) };
}

function validateWebviewMessage(msg, taskTrackerUrl = "") {
  if (!msg || typeof msg !== "object" || typeof msg.type !== "string") {
    throw new Error("Некорректный формат сообщения Webview.");
  }
  if (!ALLOWED_MSG_TYPES.has(msg.type)) {
    throw new Error(`Запрещённый тип сообщения: ${msg.type}`);
  }
  const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : {};

  if (msg.type === "openExternal") {
    if (!isAllowedTaskUrl(payload.url, taskTrackerUrl)) {
      throw new Error("Разрешены только ссылки на задачи настроенного трекера.");
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { url: payload.url } };
  }

  if (msg.type === "notifyAttention") {
    const { requestId, sessionId, title, detail } = payload;
    if (![requestId, sessionId].every((id) => typeof id === "string" && SAFE_ID_RE.test(id)) ||
        typeof title !== "string" || title.length > 160 || typeof detail !== "string" || detail.length > 160 ||
        /[\x00-\x1f\x7f]/.test(title + detail)) {
      throw new Error("Некорректное уведомление о разрешении.");
    }
    return { type: msg.type, payload: { requestId, sessionId,
      hostId: validateRemoteHost(payload.hostId),
      title: title.replace(NOTICE_SECRET, "[REDACTED]"), detail: detail.replace(NOTICE_SECRET, "[REDACTED]") } };
  }

  if (msg.type === "save_pasted_image") {
    const { mime, base64, name } = payload;
    if (!Object.hasOwnProperty.call(IMAGE_EXTENSIONS, mime) || typeof base64 !== "string" ||
        !base64.length || base64.length > 20 * 1024 * 1024 ||
        !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(base64) ||
        typeof name !== "string" || name.length > 255 || /[\x00-\x1f]/.test(name)) {
      throw new Error("Некорректное изображение.");
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { mime, base64, name } };
  }

  if (msg.type === "api_request") {
    const method = String(payload.method || "").toUpperCase();
    if (!ALLOWED_METHODS.has(method)) {
      throw new Error(`Запрещённый HTTP-метод: ${method}`);
    }
    const apiPath = validateApiPath(payload.path, method);
    if (payload.body !== undefined) {
      const serialized = JSON.stringify(payload.body);
      if (serialized.length > MAX_BODY_CHARS) {
        throw new Error("Слишком большое тело запроса.");
      }
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { method, path: apiPath, body: payload.body } };
  }

  if (msg.type === "sse_open") {
    const streamId = String(msg.streamId || "");
    const sessionId = String(payload.sessionId || "");
    if (!SAFE_ID_RE.test(streamId) || !SAFE_ID_RE.test(sessionId)) {
      throw new Error("Некорректный идентификатор потока или сессии.");
    }
    const afterId = Number.isInteger(Number(payload.afterId)) && Number(payload.afterId) >= 0 ? Number(payload.afterId) : 0;
    const hostId = validateRemoteHost(payload.hostId);
    const expectedEpoch = payload.expectedEpoch || "";
    if (expectedEpoch && (typeof expectedEpoch !== "string" || !SAFE_ID_RE.test(expectedEpoch))) {
      throw new Error("Некорректный epoch потока.");
    }
    if (hostId && sessionId !== "global" && !/^s_[a-f0-9]{32}$/.test(sessionId)) {
      throw new Error("Некорректный идентификатор удалённой сессии.");
    }
    return { type: msg.type, streamId, payload: { sessionId, afterId, hostId, expectedEpoch } };
  }

  if (msg.type === "sse_close") {
    const streamId = String(msg.streamId || "");
    if (!SAFE_ID_RE.test(streamId)) {
      throw new Error("Некорректный идентификатор потока.");
    }
    return { type: msg.type, streamId, payload: {} };
  }

  if (msg.type === "open_file") {
    const rawPath = String(payload.path || "");
    if (!rawPath || rawPath.length > 1024 || rawPath.includes("\0")) {
      throw new Error("Некорректный путь к файлу.");
    }
    const line = payload.line == null || payload.line === "" ? null : Number(payload.line);
    if (line !== null && (!Number.isInteger(line) || line < 1 || line > 1_000_000)) {
      throw new Error("Некорректный номер строки.");
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { path: rawPath, line } };
  }

  if (msg.type === "show_diff") {
    const beforeText = String(payload.beforeText || "");
    const afterText = String(payload.afterText || "");
    const title = String(payload.title || "Сравнение").slice(0, 120);
    if (beforeText.length > MAX_DIFF_CHARS || afterText.length > MAX_DIFF_CHARS) {
      throw new Error("Слишком большой diff для просмотра.");
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { beforeText, afterText, title } };
  }

  if (msg.type === "open_in_tab" || msg.type === "tab_session") {
    const target = tabTarget(payload);
    if (msg.type === "tab_session") {
      const { statusEventId, statusEpoch } = payload;
      if (statusEventId !== undefined && (!Number.isSafeInteger(statusEventId) || statusEventId < 0)) {
        throw new Error("Некорректный идентификатор события вкладки чата.");
      }
      if (statusEpoch !== undefined && (typeof statusEpoch !== "string" || !SAFE_ID_RE.test(statusEpoch))) {
        throw new Error("Некорректный epoch вкладки чата.");
      }
      Object.assign(target, { statusEventId, statusEpoch });
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: target };
  }

  if (msg.type === "tabs_mode") {
    if (typeof payload.enabled !== "boolean") {
      throw new Error("Некорректный режим вкладок.");
    }
    return { type: msg.type, reqId: String(msg.reqId || ""), payload: { enabled: payload.enabled } };
  }

  if (msg.type === "status_bar") {
    return { type: msg.type, payload: { text: String(payload.text || "").slice(0, 120) } };
  }

  return { type: msg.type, reqId: String(msg.reqId || ""), payload };
}

const IMAGE_EXTENSIONS = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };
async function savePastedImage(baseDir, payload) {
  const { mime, base64, name } = validateWebviewMessage({ type: "save_pasted_image", payload }).payload;
  const data = Buffer.from(base64, "base64");
  if (data.length > 15 * 1024 * 1024) throw new Error("Изображение больше 15 МБ.");
  const isDataDir = path.basename(String(baseDir || "")).toLowerCase() === "orch-gateway"
    || fs.existsSync(path.join(baseDir, "orch-gateway.token"))
    || fs.existsSync(path.join(baseDir, "state.db"));
  const dir = isDataDir ? path.join(baseDir, "uploads") : path.join(baseDir, ".local", "orch-gateway", "uploads");
  await fs.promises.mkdir(dir, { recursive: true });
  const file = path.join(dir, `${Date.now()}-${crypto.randomBytes(8).toString("hex")}.${IMAGE_EXTENSIONS[mime]}`);
  await fs.promises.writeFile(file, data, { flag: "wx" });
  return { path: file, name, previewDataUrl: `data:${mime};base64,${base64}` };
}

function resolveSafeFilePath(rawPath, workspaceCwd) {
  if (typeof rawPath !== "string" || !rawPath.trim() || rawPath.includes("\0")) {
    throw new Error("Пустой или недопустимый путь к файлу.");
  }
  const cleaned = rawPath.trim().replace(/^file:\/\/\/?/i, "");
  if (path.isAbsolute(cleaned) || /^[A-Za-z]:[\\/]/.test(cleaned)) {
    return path.normalize(cleaned);
  }
  if (!workspaceCwd) {
    throw new Error("Относительный путь без открытой рабочей папки.");
  }
  const base = path.resolve(workspaceCwd);
  const resolved = path.resolve(base, cleaned);
  const rel = path.relative(base, resolved);
  if (rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new Error("Выход относительного пути за пределы рабочей папки запрещён.");
  }
  return resolved;
}

const NON_TEXT_FILE_EXTENSIONS = new Set([
  ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".tiff", ".tif",
  ".pdf", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".ogg",
]);

function isNonTextFilePath(filePath) {
  return NON_TEXT_FILE_EXTENSIONS.has(path.extname(String(filePath || "")).toLowerCase());
}

async function openFileInEditor(vscodeApi, absPath, line) {
  const uri = vscodeApi.Uri.file(absPath);
  if (isNonTextFilePath(absPath)) {
    await vscodeApi.commands.executeCommand("vscode.open", uri, { preview: false });
    return;
  }
  try {
    const doc = await vscodeApi.workspace.openTextDocument(uri);
    const opts = { preview: false };
    if (line) {
      const pos = new vscodeApi.Position(Math.max(0, line - 1), 0);
      opts.selection = new vscodeApi.Range(pos, pos);
    }
    await vscodeApi.window.showTextDocument(doc, opts);
  } catch (err) {
    if (!line && /binary|двоичн/i.test(String((err && err.message) || err))) {
      await vscodeApi.commands.executeCommand("vscode.open", uri, { preview: false });
      return;
    }
    throw err;
  }
}

function buildWebviewHtml(templateHtml, uris, cspSource, nonce) {
  const csp = [
    "default-src 'none'",
    `img-src ${cspSource} data:`,
    `style-src ${cspSource}`,
    `script-src 'nonce-${nonce}'`,
  ].join("; ");
  return templateHtml
    .replace("<!--CSP_META-->", `<meta http-equiv="Content-Security-Policy" content="${csp}">`)
    .replace("<!--CSS_URI-->", uris.css)
    .replace("<!--RENDER_URI-->", uris.render)
    .replace("<!--BRIDGE_URI-->", uris.bridge)
    .replace("<!--APP_URI-->", uris.app)
    .replace(/<!--NONCE-->/g, nonce);
}

function detectPythonExecutable(configured) {
  if (configured && fs.existsSync(configured)) {
    return configured;
  }
  const home = process.env.USERPROFILE || process.env.HOME || "";
  const candidates = [
    path.join(home, "AppData", "Local", "Programs", "Python", "Python39", "python.exe"),
    path.join(home, "AppData", "Local", "Programs", "Python", "Python312", "python.exe"),
    path.join(home, "AppData", "Local", "Programs", "Python", "Python311", "python.exe"),
  ];
  for (const cand of candidates) {
    if (cand && fs.existsSync(cand)) {
      return cand;
    }
  }
  return "python";
}

function detectPultDir(extensionPath, configured) {
  if (configured && fs.existsSync(configured)) {
    return configured;
  }
  const parent = path.resolve(extensionPath, "..");
  if (fs.existsSync(path.join(parent, "gateway"))) {
    return parent;
  }
  // With the documented junction install, extensionPath can name the link in VS Code's extensions directory.
  return fs.existsSync(extensionPath) ? path.resolve(fs.realpathSync(extensionPath), "..") : parent;
}

function canonicalPath(directory) {
  try { return fs.realpathSync(directory); }
  catch { return path.resolve(directory); }
}

function pultIntegrationDir(dataDir, gatewayDir) {
  if (dataDir) {
    for (const directory of new Set([path.resolve(dataDir), canonicalPath(dataDir)])) {
      const local = path.dirname(directory);
      if (path.basename(directory) !== "orch-gateway" || path.basename(local) !== ".local") continue;
      const root = path.dirname(local);
      if (fs.existsSync(path.join(root, "pult_usage.py")) ||
          fs.existsSync(path.join(local, "orchestra", "global-usage.json"))) return root;
    }
  }
  if (gatewayDir) {
    const sibling = path.resolve(canonicalPath(gatewayDir), "..", "pult");
    if (fs.existsSync(path.join(sibling, "pult_usage.py"))) return sibling;
  }
  return "";
}

class GatewayClient {
  constructor(opts) {
    this.port = validatePort((opts && opts.port) || 47452);
    this.pultDir = (opts && opts.pultDir) || "";
    const configuredDataDir = (opts && opts.dataDir) || process.env.ORCH_DATA_DIR || "";
    this.dataDir = configuredDataDir || (this.pultDir ? path.join(this.pultDir, ".local", "orch-gateway") : "");
    this.tokenPath = (opts && opts.tokenPath) || (this.dataDir ? path.join(this.dataDir, "orch-gateway.token") : path.join(this.pultDir, ".local", "orch-gateway", "orch-gateway.token"));
    this.pythonPath = (opts && opts.pythonPath) || "python";
    this.autoStart = Boolean(opts && opts.autoStart);
    this._spawnedPid = null;
    this.lastHealth = null;
  }

  readToken() {
    try {
      const raw = fs.readFileSync(this.tokenPath, "utf8").trim();
      return raw || "";
    } catch (_err) {
      return "";
    }
  }

  request(method, apiPath, body, timeoutMs = 15000) {
    validateApiPath(apiPath, method);
    return new Promise((resolve, reject) => {
      const token = apiPath === "/api/health" ? "" : this.readToken();
      const bodyStr = body !== undefined ? JSON.stringify(body) : null;
      const headers = {
        Host: `127.0.0.1:${this.port}`,
        Accept: "application/json",
      };
      if (token) {
        headers.Authorization = `Bearer ${token}`;
      }
      if (bodyStr !== null) {
        headers["Content-Type"] = "application/json; charset=utf-8";
        headers["Content-Length"] = Buffer.byteLength(bodyStr, "utf8");
      }

      const req = http.request(
        {
          hostname: "127.0.0.1",
          port: this.port,
          path: apiPath,
          method,
          headers,
          timeout: timeoutMs,
        },
        (res) => {
          const chunks = [];
          res.on("data", (c) => chunks.push(c));
          res.on("end", () => {
            const raw = Buffer.concat(chunks).toString("utf8");
            let parsed = null;
            try {
              parsed = raw ? JSON.parse(raw) : {};
            } catch (_e) {
              parsed = { raw };
            }
            if (res.statusCode >= 200 && res.statusCode < 300) {
              if (res.headers && res.headers["x-history-indexing"] === "true" && parsed && typeof parsed === "object") {
                parsed._indexing = true;
              }
              resolve(parsed);
            } else {
              const err = new Error((parsed && parsed.error) || `Шлюз ответил HTTP ${res.statusCode}`);
              err.status = res.statusCode || 0;
              err.data = parsed;
              reject(err);
            }
          });
        }
      );

      req.on("timeout", () => {
        req.destroy(new Error("Таймаут обращения к локальному шлюзу."));
      });
      req.on("error", (err) => reject(err));
      if (bodyStr !== null) {
        req.write(bodyStr);
      }
      req.end();
    });
  }

  async checkHealthDetail() {
    const res = await this.request("GET", "/api/health", undefined, 1500);
    this.lastHealth = res && typeof res === "object" ? res : null;
    return this.lastHealth;
  }

  async checkHealth() {
    const res = await this.checkHealthDetail();
    return Boolean(res && res.ok);
  }

  checkGatewayCompatibility(health) {
    if (!health || !health.ok) return { compatible: false, reason: "Шлюз не отвечает." };
    const tokenPresent = Boolean(this.readToken());
    if (!tokenPresent) {
      return {
        compatible: false,
        reason: `Токен шлюза не найден в ${this.tokenPath}. Проверьте настройку pultOrch.dataDir или перезапустите шлюз.`,
      };
    }
    if (health.data_dir && this.dataDir) {
      const a = canonicalPath(health.data_dir);
      const b = canonicalPath(this.dataDir);
      if (path.relative(a, b) !== "") {
        return {
          compatible: false,
          reason: `На порту ${this.port} работает шлюз с другим каталогом данных (${health.data_dir} вместо ${this.dataDir}).`,
        };
      }
    }
    if (health.design_mode === undefined && !health.capabilities) {
      return {
        compatible: false,
        reason: `На порту ${this.port} отвечает старая версия шлюза без возможностей orchestra-chat (Design Mode / A–E).`,
      };
    }
    return { compatible: true, reason: "" };
  }

  async restart({ force = false, confirmActive } = {}) {
    try {
      const info = await this.checkHealthDetail();
      if (info && info.service === "orch-gateway" && Number.isInteger(info.pid) && info.pid > 0) {
        const activeCount = Number(info.active_sessions) || 0;
        if (!force && activeCount > 0 && typeof confirmActive === "function") {
          const allowed = await confirmActive(activeCount, info);
          if (!allowed) {
            return false;
          }
        }
        if (process.platform === "win32") {
          spawnSync("taskkill", ["/F", "/T", "/PID", String(info.pid)], { stdio: "ignore", windowsHide: true });
        } else {
          try { process.kill(info.pid, "SIGTERM"); } catch (_e) {}
        }
        const stopBy = Date.now() + 2500;
        while (Date.now() < stopBy) {
          await new Promise((r) => setTimeout(r, 150));
          try {
            if (!(await this.checkHealth())) break;
          } catch (_e) {
            break;
          }
        }
      }
    } catch (_err) {
      // Gateway was not running
    }
    return this.ensureRunning();
  }

  async ensureRunning() {
    try {
      if (await this.checkHealth()) {
        return true;
      }
    } catch (_err) {
      // Not running yet
    }
    if (!this.autoStart) {
      return false;
    }
    const logDir = path.dirname(this.tokenPath);
    fs.mkdirSync(logDir, { recursive: true });
    const logPath = path.join(logDir, "vscode-spawn.log");
    const logFd = fs.openSync(logPath, "a");
    const args = ["-X", "utf8", "-m", "gateway", "serve", "--port", String(this.port)];
    const env = { ...process.env };
    if (!env.ORCH_PULT_DIR) {
      const integrationDir = pultIntegrationDir(this.dataDir, this.pultDir);
      if (integrationDir) env.ORCH_PULT_DIR = integrationDir;
    }
    if (this.dataDir) {
      args.push("--data-dir", this.dataDir);
      env.ORCH_DATA_DIR = this.dataDir;
    }
    try {
      const child = spawn(
        this.pythonPath,
        args,
        {
          cwd: this.pultDir,
          env,
          detached: true,
          windowsHide: true,
          stdio: ["ignore", logFd, logFd],
        }
      );
      this._spawnedPid = child.pid || null;
      child.unref();
    } finally {
      fs.closeSync(logFd);
    }

    const deadline = Date.now() + 8000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 250));
      try {
        if (await this.checkHealth()) {
          return true;
        }
      } catch (_err) {
        // Still starting
      }
    }
    return false;
  }

  openSseStream(sessionId, afterId, onEvent, onStatus, { hostId = "", expectedEpoch } = {}) {
    if (!SAFE_ID_RE.test(sessionId)) {
      throw new Error("Некорректный идентификатор сессии для SSE.");
    }
    let closed = false;
    let activeReq = null;
    let retryTimer = null;
    const cursor = createSseCursor(afterId, expectedEpoch);
    const prefix = hostId ? `/api/hosts/${validateRemoteHost(hostId)}` : "";
    const streamPath = sessionId === "global" ? "/api/events" : `/api/sessions/${encodeURIComponent(sessionId)}/stream`;
    validateApiPath(prefix + streamPath, "GET");
    let attempt = 0;

    const connect = () => {
      if (closed) return;
      retryTimer = null;
      if (onStatus) onStatus("connecting", "");
      const token = this.readToken();
      const headers = {
        Host: `127.0.0.1:${this.port}`,
        Accept: "text/event-stream",
        ...cursor.headers(),
      };
      if (token) headers.Authorization = `Bearer ${token}`;

      const req = http.request(
        {
          hostname: "127.0.0.1",
          port: this.port,
          path: prefix + streamPath + (sessionId === "global" ? "" : `?after=${cursor.after}`),
          method: "GET",
          headers,
        },
        (res) => {
          if (res.statusCode !== 200) {
            res.resume();
            scheduleReconnect(`HTTP ${res.statusCode}`, res.statusCode === 503 ? "unavailable" : "reconnecting");
            return;
          }
          attempt = 0;
          if (onStatus) onStatus("connected", "");
          let restart = false;
          const parser = createSseParser((frame) => {
            if (closed || restart) return;
            const event = cursor.read(frame, () => {
              restart = true;
              onStatus?.("epoch_changed", "");
              req.destroy();
              scheduleReconnect("Шлюз перезапустился.");
            });
            if (event) onEvent(event);
          });
          res.setEncoding("utf8");
          res.on("data", (chunk) => parser.feed(chunk));
          res.on("end", () => {
            parser.flush();
            scheduleReconnect("поток закрыт");
          });
          res.on("error", (err) => scheduleReconnect(err.message));
        }
      );

      activeReq = req;
      req.on("error", (err) => scheduleReconnect(err.message));
      req.end();
    };

    const scheduleReconnect = (detail, status = "reconnecting") => {
      if (closed || retryTimer) return;
      attempt += 1;
      if (onStatus) onStatus(status, detail || "");
      const delay = Math.min(8000, 500 * Math.pow(2, Math.min(attempt, 4)));
      retryTimer = setTimeout(connect, delay);
    };

    connect();

    return () => {
      closed = true;
      if (retryTimer) clearTimeout(retryTimer);
      if (activeReq) {
        try { activeReq.destroy(); } catch (_e) {}
      }
    };
  }
}

class DiffContentProvider {
  constructor() {
    this.buffers = new Map();
    this.order = [];
  }

  put(key, text) {
    if (!this.buffers.has(key)) {
      this.order.push(key);
      while (this.order.length > 32) {
        const oldest = this.order.shift();
        this.buffers.delete(oldest);
      }
    }
    this.buffers.set(key, String(text || ""));
  }

  provideTextDocumentContent(uri) {
    return this.buffers.get(uri.path) || "";
  }
}

function activate(context) {
  const cfg = () => vscode.workspace.getConfiguration("pultOrch");
  const taskTrackerUrl = () => normalizeTaskTrackerUrl(cfg().get("taskTrackerUrl") || process.env.ORCH_TASK_TRACKER_URL);
  const makeClient = () => {
    const c = cfg();
    const pultDir = detectPultDir(context.extensionPath, c.get("pultDir"));
    const dataDir = String(c.get("dataDir") || "").trim() || process.env.ORCH_DATA_DIR || "";
    return new GatewayClient({
      port: c.get("gatewayPort", 47452),
      pultDir,
      dataDir,
      pythonPath: detectPythonExecutable(c.get("pythonPath")),
      autoStart: c.get("autoStartGateway", true),
    });
  };

  let gateway = makeClient();
  const diffProvider = new DiffContentProvider();
  const activeWebviews = new Set();
  const sessionTabs = new Set();
  const sessionStatuses = new Map();
  const globalStatusCursors = new Map();
  let sidebarWebview;
  let focusedTab;
  let lastSessionTab;
  let tabsMode = Boolean(context.workspaceState?.get("tabsMode", false));
  const notifiedRequests = new Set();
  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.command = "pultOrch.openTab";
  statusBar.text = "$(comment-discussion) Оркестр";
  statusBar.tooltip = "Открыть единый чат Оркестра во вкладке";
  statusBar.show();

  context.subscriptions.push(
    statusBar,
    vscode.workspace.registerTextDocumentContentProvider("pult-orch-diff", diffProvider)
  );

  const hostKey = (hostId, sessionId) => `${hostId}:${sessionId}`;

  function tabIconPath(tone) {
    return {
      light: vscode.Uri.file(path.join(context.extensionPath, "icons", `tab-${tone}-light.svg`)),
      dark: vscode.Uri.file(path.join(context.extensionPath, "icons", `tab-${tone}-dark.svg`)),
    };
  }

  function applyTabIcon(tab, explicitStatus = tab.target.status) {
    const { hostId, sessionId, historyKey } = tab.target;
    const cached = sessionId && sessionStatuses.get(hostKey(hostId, sessionId));
    const current = !tab.sessionDeleted && (sessionId || historyKey)
      ? cached?.status || explicitStatus || (historyKey ? "idle" : "stopped")
      : "stopped";
    const { tone } = chatStatus(current);
    if (tab.iconTone === tone) return;
    tab.panel.iconPath = tabIconPath(tone);
    tab.iconTone = tone;
  }

  function syncTabIcons(hostId, sessionId) {
    for (const tab of sessionTabs) {
      if (tab.target.hostId === hostId && tab.target.sessionId &&
          (!sessionId || tab.target.sessionId === sessionId)) applyTabIcon(tab);
    }
  }

  function rememberSessionStatus(hostId, sessionId, status, eventId, epoch) {
    if (!sessionId || typeof status !== "string" || !status) return;
    const key = hostKey(hostId, sessionId);
    const previous = sessionStatuses.get(key);
    const sameEpoch = !epoch || !previous?.epoch || epoch === previous.epoch;
    const lastEventId = sameEpoch ? previous?.eventId : undefined;
    if (eventId !== undefined && lastEventId !== undefined && eventId < lastEventId) return;
    sessionStatuses.set(key, { status, eventId: eventId ?? lastEventId, epoch: epoch || previous?.epoch });
  }

  function rememberSessionDetail(hostId, { session, pending_permissions: pending, epoch }) {
    const status = pending?.length ? "awaiting_permission" : session.status;
    rememberSessionStatus(hostId, session.id, status, session.last_event_id, epoch);
    syncTabIcons(hostId, session.id);
  }

  function updateGlobalTabStatuses(hostId, event) {
    const { type, payload: p, epoch, event_id: eventId } = event;
    const cursor = globalStatusCursors.get(hostId);
    const epochChanged = epoch && cursor?.epoch && epoch !== cursor.epoch;
    const through = type === "snapshot" ? p.through_event_id ?? eventId : eventId;
    if (cursor && !epochChanged && through <= cursor.through) return;
    if (epochChanged && type !== "snapshot") return;
    // A global permission notification has no session event ID. Compare against
    // the latest session metadata seen on this host's global stream.
    const sessionEventIds = (!epochChanged && cursor?.sessionEventIds) || new Map();
    globalStatusCursors.set(hostId, { through, epoch: epoch || cursor?.epoch, sessionEventIds });

    if (type === "snapshot") {
      const pending = new Set((p.pending_permissions || []).map((req) => req.session_id));
      for (const session of p.sessions) {
        const status = pending.delete(session.id) ? "awaiting_permission" : session.status;
        sessionEventIds.set(session.id, session.last_event_id);
        rememberSessionStatus(hostId, session.id, status, session.last_event_id, epoch);
      }
      for (const id of pending) rememberSessionStatus(hostId, id, "awaiting_permission", sessionEventIds.get(id), epoch);
      syncTabIcons(hostId);
    } else if (type === "session_updated") {
      const { id, status, last_event_id } = p.session;
      sessionEventIds.set(id, last_event_id);
      rememberSessionStatus(hostId, id, status, last_event_id, epoch);
      syncTabIcons(hostId, id);
    } else if (type === "permission_request") {
      rememberSessionStatus(hostId, p.session_id, "awaiting_permission", sessionEventIds.get(p.session_id), epoch);
      syncTabIcons(hostId, p.session_id);
    } else if (type === "session_deleted") {
      sessionEventIds.delete(p.session_id);
      sessionStatuses.delete(hostKey(hostId, p.session_id));
      for (const tab of sessionTabs) {
        if (tab.target.hostId === hostId && tab.target.sessionId === p.session_id) {
          tab.sessionDeleted = true;
          applyTabIcon(tab);
        }
      }
    }
  }

  function pushTabSelection() {
    if (!sidebarWebview) return;
    sidebarWebview.postMessage({
      type: "host_push",
      event: "tab_selected",
      payload: focusedTab ? focusedTab.target : null,
    });
  }

  async function restartGatewaySafely() {
    gateway = makeClient();
    let cancelled = false;
    const ok = await gateway.restart({
      confirmActive: async (activeCount) => {
        const answer = await vscode.window.showWarningMessage(
          `Сейчас в локальном шлюзе выполняется активных ходов: ${activeCount}. Перезапуск прервёт их.`,
          { modal: true },
          "Перезапустить и прервать"
        );
        if (answer !== "Перезапустить и прервать") {
          cancelled = true;
          return false;
        }
        return true;
      },
    });
    return { ok, cancelled };
  }

  function currentWorkspaceCwd() {
    const folders = vscode.workspace.workspaceFolders;
    if (folders && folders.length) {
      return folders[0].uri.fsPath;
    }
    return os.homedir();
  }

  function renderHtmlForWebview(webview) {
    const uiDir = path.join(context.extensionPath, "ui");
    const template = fs.readFileSync(path.join(uiDir, "index.html"), "utf8");
    const nonce = crypto.randomBytes(16).toString("base64");
    const asUri = (name) => webview.asWebviewUri(vscode.Uri.file(path.join(uiDir, name))).toString();
    return buildWebviewHtml(
      template,
      {
        css: asUri("app.css"),
        render: asUri("render.js"),
        bridge: asUri("bridge.js"),
        app: asUri("app.js"),
      },
      webview.cspSource,
      nonce
    );
  }

  function bindWebview(webview, view, isVisible, onVisibilityChange, reveal, tab, initialHostId = "") {
    const streams = new Map();
    const sessions = new Map();
    let selectedHost = (tab && tab.target && tab.target.hostId) || initialHostId;
    activeWebviews.add(webview);
    const visibility = onVisibilityChange(() => {
      webview.postMessage({ type: "host_push", event: "visibility", payload: { visible: isVisible() } });
    });

    const cleanup = () => {
      activeWebviews.delete(webview);
      for (const closeFn of streams.values()) {
        try { closeFn(); } catch (_e) {}
      }
      streams.clear();
      visibility.dispose();
    };

    const reply = (reqId, ok, result, error, status) => {
      if (!reqId) return;
      webview.postMessage({ type: "rpc_response", reqId, ok, result, error, status });
    };

    async function showAttention({ requestId, sessionId, title, hostId = "" }) {
      if (hostId !== selectedHost) return;
      const session = sessions.get(sessionId);
      const key = `${hostId}:${requestId}`;
      if (session?.deleted_at || attentionDismissed(session) || notifiedRequests.has(key)) return;
      notifiedRequests.add(key);
      if (notifiedRequests.size > 128) notifiedRequests.delete(notifiedRequests.values().next().value);
      const shortTitle = (title || "").replace(/\s+/g, " ").trim().slice(0, 80) || "Без названия";
      const action = await vscode.window.showInformationMessage(
        `Оркестр: чат «${shortTitle}» ждёт разрешения`, "Открыть чат");
      if (action !== "Открыть чат") return;
      if (tabsMode) {
        openSessionTab(tabTarget({ sessionId, title: shortTitle, hostId }));
        return;
      }
      if (activeWebviews.has(webview) && selectedHost === hostId) {
        reveal();
        if (await webview.postMessage({ type: "host_push", event: "open_session", payload: { sessionId, hostId } })) return;
      }
      openSessionTab(tabTarget({ sessionId, title: shortTitle, hostId }));
    }

    function relayGlobal(streamId, hostId) {
      let through = 0;
      return (event) => {
        const p = event.payload;
        updateGlobalTabStatuses(hostId, event);
        webview.postMessage({ type: "sse_event", streamId, event });
        if (hostId !== selectedHost) return;
        let pending = [];
        if (event.type === "snapshot") {
          through = p.through_event_id ?? event.event_id;
          sessions.clear();
          for (const s of p.sessions) sessions.set(s.id, s);
          pending = p.pending_permissions || [];
        } else if (event.event_id > through) {
          through = event.event_id;
          if (event.type === "session_updated") sessions.set(p.session.id, p.session);
          if (event.type === "session_deleted") sessions.delete(p.session_id);
          if (event.type === "permission_request") pending = [p];
        }
        // A hidden webview may be suspended even while the host receives SSE.
        if (!isVisible()) {
          for (const req of pending) {
            const session = sessions.get(req.session_id);
            showAttention({ requestId: req.request_id, sessionId: req.session_id, title: session?.title, hostId })
              .catch(() => {});
          }
        }
      };
    }

    function relaySession(streamId, hostId, sessionId, afterId) {
      let through = afterId;
      return (event) => {
        const { type, payload, epoch, event_id: eventId } = event;
        if (type === "snapshot" && payload?.session?.id === sessionId) {
          through = payload.stream_after_event_id ?? eventId;
          rememberSessionDetail(hostId, { ...payload, epoch });
        } else if (eventId === undefined || eventId > through) {
          if (eventId !== undefined) through = eventId;
          const status = type === "permission_request" ? "awaiting_permission"
            : type === "session_status" || type === "status" ? payload?.status : undefined;
          if (status) {
            rememberSessionStatus(hostId, sessionId, status, eventId, epoch);
            syncTabIcons(hostId, sessionId);
          }
        }
        webview.postMessage({ type: "sse_event", streamId, event });
      };
    }

    const sub = webview.onDidReceiveMessage(async (rawMsg) => {
      let msg;
      try {
        msg = validateWebviewMessage(rawMsg, rawMsg?.type === "openExternal" ? taskTrackerUrl() : "");
      } catch (err) {
        reply(rawMsg && rawMsg.reqId, false, null, err.message, 400);
        return;
      }

      try {
        switch (msg.type) {
          case "save_pasted_image":
            reply(msg.reqId, true, await savePastedImage(gateway.dataDir || gateway.pultDir, msg.payload));
            break;
          case "get_config": {
            await gateway.ensureRunning();
            const compat = gateway.checkGatewayCompatibility(gateway.lastHealth);
            reply(msg.reqId, true, {
              gatewayUrl: `http://127.0.0.1:${gateway.port}`,
              workspaceCwd: currentWorkspaceCwd(),
              taskTrackerUrl: taskTrackerUrl(),
              view,
              tabsMode,
              selectedTab: focusedTab?.target || null,
              sessionTab: tab ? tab.target : null,
              initialSessionId: (tab && tab.target && tab.target.sessionId) || "",
              initialHostId: selectedHost,
              visible: isVisible(),
              gatewayCompatibility: compat,
            });
            break;
          }

          case "api_request": {
            if (msg.payload.path.endsWith("/api/quotas") && !isVisible()) {
              reply(msg.reqId, false, null, "Панель квот скрыта.", 409);
              break;
            }
            if (msg.payload.path === "/api/health") {
              await gateway.ensureRunning();
            }
            const data = await gateway.request(msg.payload.method, msg.payload.path, msg.payload.body);
            const detailPath = msg.payload.method === "GET" && SESSION_DETAIL_PATH.exec(msg.payload.path);
            if (detailPath && data?.session?.id === detailPath[2]) {
              // An active turn may replay from before the status in this response, even from event 0.
              rememberSessionDetail(detailPath[1] || "", data);
            }
            reply(msg.reqId, true, data);
            break;
          }

          case "sse_open": {
            if (streams.has(msg.streamId)) {
              streams.get(msg.streamId)();
            }
            const { sessionId, afterId, hostId, expectedEpoch } = msg.payload;
            if (sessionId === "global" && selectedHost !== hostId) {
              selectedHost = hostId;
              sessions.clear();
            }
            const closeFn = gateway.openSseStream(
              sessionId,
              afterId,
              sessionId === "global" ? relayGlobal(msg.streamId, hostId)
                : relaySession(msg.streamId, hostId, sessionId, afterId),
              (status, detail) => webview.postMessage({ type: "sse_status", streamId: msg.streamId, status, detail }),
              { hostId, expectedEpoch }
            );
            streams.set(msg.streamId, closeFn);
            break;
          }

          case "sse_close":
            if (streams.has(msg.streamId)) {
              streams.get(msg.streamId)();
              streams.delete(msg.streamId);
            }
            break;

          case "open_file": {
            const abs = resolveSafeFilePath(msg.payload.path, currentWorkspaceCwd());
            await openFileInEditor(vscode, abs, msg.payload.line);
            reply(msg.reqId, true, { opened: abs });
            break;
          }

          case "show_diff": {
            const id = crypto.randomBytes(6).toString("hex");
            const leftKey = `/before-${id}.txt`;
            const rightKey = `/after-${id}.txt`;
            diffProvider.put(leftKey, msg.payload.beforeText);
            diffProvider.put(rightKey, msg.payload.afterText);
            await vscode.commands.executeCommand(
              "vscode.diff",
              vscode.Uri.parse(`pult-orch-diff:${leftKey}`),
              vscode.Uri.parse(`pult-orch-diff:${rightKey}`),
              msg.payload.title
            );
            reply(msg.reqId, true, { ok: true });
            break;
          }

          case "get_editor_context": {
            const editor = vscode.window.activeTextEditor;
            if (!editor || editor.document.uri.scheme !== "file") {
              reply(msg.reqId, true, null);
              break;
            }
            const sel = editor.selection;
            const hasSel = sel && !sel.isEmpty;
            reply(msg.reqId, true, {
              path: editor.document.uri.fsPath,
              selection: hasSel ? editor.document.getText(sel) : "",
              startLine: hasSel ? sel.start.line + 1 : editor.selection.active.line + 1,
              endLine: hasSel ? sel.end.line + 1 : editor.selection.active.line + 1,
            });
            break;
          }

          case "pick_files": {
            const uris = await vscode.window.showOpenDialog({
              canSelectMany: true,
              canSelectFiles: true,
              canSelectFolders: false,
              defaultUri: vscode.Uri.file(currentWorkspaceCwd()),
              openLabel: "Прикрепить к чату",
            });
            const items = (uris || []).map((u) => ({ path: u.fsPath }));
            reply(msg.reqId, true, items);
            break;
          }

          case "open_in_tab":
            openSessionTab(msg.payload);
            reply(msg.reqId, true, { ok: true });
            break;

          case "tab_session":
            if (tab) {
              const prev = tab.target;
              const { statusEventId, statusEpoch, ...target } = msg.payload;
              if (prev.sessionId !== target.sessionId || prev.hostId !== target.hostId) tab.sessionDeleted = false;
              tab.target = target;
              selectedHost = msg.payload.hostId;
              if (target.sessionId && !tab.sessionDeleted && target.status) {
                const cached = sessionStatuses.get(hostKey(target.hostId, target.sessionId));
                if (!statusEpoch || !cached?.epoch || cached.epoch === statusEpoch) {
                  rememberSessionStatus(target.hostId, target.sessionId, target.status, statusEventId, statusEpoch);
                }
                syncTabIcons(target.hostId, target.sessionId);
              } else {
                applyTabIcon(tab);
              }
              if (msg.payload.title) {
                tab.panel.title = msg.payload.title;
              }
              if (focusedTab === tab && (prev.sessionId !== msg.payload.sessionId || prev.historyKey !== msg.payload.historyKey ||
                  prev.hostId !== msg.payload.hostId)) {
                pushTabSelection();
              }
            }
            break;

          case "tabs_mode":
            if (tab) break;
            await context.workspaceState?.update("tabsMode", msg.payload.enabled);
            tabsMode = msg.payload.enabled;
            for (const wv of activeWebviews) {
              wv.postMessage({ type: "host_push", event: "tabs_mode", payload: { enabled: tabsMode } });
            }
            if (tabsMode && view === "board") await vscode.commands.executeCommand("pultOrch.chatView.focus");
            reply(msg.reqId, true, { ok: true });
            break;

          case "notifyAttention":
            await showAttention(msg.payload);
            break;

          case "openExternal":
            reply(msg.reqId, true, await vscode.env.openExternal(vscode.Uri.parse(msg.payload.url)));
            break;

          case "restart_gateway": {
            const res = await restartGatewaySafely();
            if (res.cancelled) {
              reply(msg.reqId, false, { cancelled: true }, "Перезапуск шлюза отменён: выполняются активные ходы.", 409);
            } else {
              reply(msg.reqId, true, { ok: res.ok });
            }
            break;
          }

          case "status_bar":
            if (!tab) statusBar.text = `$(comment-discussion) ${msg.payload.text || "Оркестр"}`;
            break;

          default:
            reply(msg.reqId, false, null, "Неизвестная команда.", 400);
        }
      } catch (err) {
        reply(msg.reqId, false, err.data || null, err.message || "Ошибка", err.status || 0);
      }
    });

    return () => {
      sub.dispose();
      cleanup();
    };
  }

  function tabOptions() {
    return {
      enableScripts: true,
      retainContextWhenHidden: true,
      localResourceRoots: [vscode.Uri.file(path.join(context.extensionPath, "ui"))],
    };
  }

  function openBoard(initialHostId = "") {
    const panel = vscode.window.createWebviewPanel(
      "pultOrch.chatTab", "Оркестр Чат", vscode.ViewColumn.Beside, tabOptions()
    );
    const disposeBinding = bindWebview(panel.webview, "board",
      () => panel.visible, (listener) => panel.onDidChangeViewState(listener), () => panel.reveal(), undefined, initialHostId);
    panel.webview.html = renderHtmlForWebview(panel.webview);
    panel.onDidDispose(disposeBinding);
  }

  function findSessionTab(target) {
    const tabs = [...sessionTabs];
    const hostMatch = (t) => (t.target.hostId || "") === (target.hostId || "");
    if (target.sessionId) {
      const exact = tabs.find((t) => hostMatch(t) && t.target.sessionId === target.sessionId);
      if (exact) return exact;
    }
    if (target.historyKey) {
      return tabs.find((t) => hostMatch(t) && t.target.historyKey === target.historyKey &&
        (!target.sessionId || !t.target.sessionId));
    }
    if (!target.sessionId && !target.hasDraft) {
      return tabs.find((t) => hostMatch(t) && !t.target.sessionId && !t.target.historyKey && !t.target.hasDraft);
    }
  }

  function bindSessionTab(panel, target) {
    const tab = { panel, target };
    sessionTabs.add(tab);
    applyTabIcon(tab);
    panel.webview.options = tabOptions();
    const disposeBinding = bindWebview(panel.webview, "session",
      () => panel.visible, (listener) => panel.onDidChangeViewState(listener), () => panel.reveal(), tab, target.hostId || "");
    function updateSelection() {
      if (panel.active) focusedTab = lastSessionTab = tab;
      else if (focusedTab === tab) focusedTab = undefined;
      else return;
      pushTabSelection();
    }
    const selection = panel.onDidChangeViewState(updateSelection);
    panel.onDidDispose(() => {
      disposeBinding();
      selection.dispose();
      sessionTabs.delete(tab);
      if (lastSessionTab === tab) lastSessionTab = undefined;
      if (focusedTab === tab) {
        focusedTab = undefined;
        pushTabSelection();
      }
    });
    updateSelection();
    panel.webview.html = renderHtmlForWebview(panel.webview);
  }

  function openSessionTab(target) {
    const existing = findSessionTab(target);
    if (existing) {
      if (target.sessionId && !existing.target.sessionId) {
        existing.target = target;
        existing.panel.webview.postMessage({
          type: "host_push", event: "open_session", payload: { sessionId: target.sessionId,
            historyKey: target.historyKey, hostId: target.hostId || "" }
        });
      }
      applyTabIcon(existing, target.status || existing.target.status);
      if (target.status) existing.target.status = target.status;
      existing.panel.reveal();
      return;
    }
    const title = target.title || (target.sessionId || target.historyKey ? "Оркестр Чат" : "Новый чат");
    const panel = vscode.window.createWebviewPanel(SESSION_TAB_TYPE, title, vscode.ViewColumn.Active, tabOptions());
    bindSessionTab(panel, target);
  }

  const sidebarProvider = {
    resolveWebviewView(webviewView) {
      sidebarWebview = webviewView.webview;
      webviewView.webview.options = tabOptions();
      const disposeBinding = bindWebview(webviewView.webview, "sidebar",
        () => webviewView.visible, (listener) => webviewView.onDidChangeVisibility(listener), () => webviewView.show(false));
      webviewView.webview.html = renderHtmlForWebview(webviewView.webview);
      webviewView.onDidDispose(() => {
        disposeBinding();
        if (sidebarWebview === webviewView.webview) sidebarWebview = undefined;
      });
    },
  };

  function pushActiveEditor(selectionOnly) {
    const editor = vscode.window.activeTextEditor;
    if (!editor || editor.document.uri.scheme !== "file") {
      vscode.window.showInformationMessage("Нет активного файла в редакторе.");
      return;
    }
    const sel = editor.selection;
    if (selectionOnly && (!sel || sel.isEmpty)) {
      vscode.window.showInformationMessage("В файле ничего не выделено.");
      return;
    }
    const payload = {
      type: selectionOnly ? "selection" : "file",
      path: editor.document.uri.fsPath,
      start_line: sel ? sel.start.line + 1 : 1,
      end_line: sel ? sel.end.line + 1 : 1,
      selection: selectionOnly ? editor.document.getText(sel) : undefined,
    };
    if (tabsMode || focusedTab) {
      if (lastSessionTab) {
        lastSessionTab.panel.reveal();
        lastSessionTab.panel.webview.postMessage({ type: "host_push", event: "attach_item", payload });
      } else {
        vscode.window.showInformationMessage("Откройте вкладку чата Оркестра для вложения.");
      }
      return;
    }
    const tabWebviews = new Set([...sessionTabs].map((tab) => tab.panel.webview));
    for (const wv of activeWebviews) {
      if (tabWebviews.has(wv)) continue;
      wv.postMessage({ type: "host_push", event: "attach_item", payload });
    }
  }

  context.subscriptions.push(
    vscode.window.registerWebviewViewProvider("pultOrch.chatView", sidebarProvider, {
      webviewOptions: { retainContextWhenHidden: true },
    }),
    vscode.window.registerWebviewPanelSerializer ? vscode.window.registerWebviewPanelSerializer(SESSION_TAB_TYPE, {
      async deserializeWebviewPanel(panel, state) {
        const target = tabTarget(state?.sessionTab);
        if (findSessionTab(target)) panel.dispose();
        else bindSessionTab(panel, target);
      },
    }) : { dispose() {} },
    vscode.commands.registerCommand("pultOrch.openTab", () => {
      if (!tabsMode) return openBoard();
      openSessionTab(tabTarget());
    }),
    vscode.commands.registerCommand("pultOrch.attachActiveFile", () => pushActiveEditor(false)),
    vscode.commands.registerCommand("pultOrch.attachSelection", () => pushActiveEditor(true)),
    vscode.commands.registerCommand("pultOrch.restartGateway", async () => {
      const { ok, cancelled } = await restartGatewaySafely();
      if (cancelled) {
        vscode.window.showInformationMessage("Перезапуск локального шлюза отменён.");
        return;
      }
      if (ok) {
        for (const wv of activeWebviews) {
          wv.postMessage({ type: "host_push", event: "gateway_restarted", payload: {} });
        }
        vscode.window.showInformationMessage(`Локальный шлюз доступен на 127.0.0.1:${gateway.port}`);
      } else {
        vscode.window.showErrorMessage(`Шлюз на 127.0.0.1:${gateway.port} не ответил.`);
      }
    })
  );
}

function deactivate() {}

module.exports = {
  activate,
  deactivate,
  validatePort,
  validateApiPath,
  normalizeTaskTrackerUrl,
  isAllowedTaskUrl,
  validateWebviewMessage,
  savePastedImage,
  resolveSafeFilePath,
  isNonTextFilePath,
  openFileInEditor,
  buildWebviewHtml,
  GatewayClient,
  DiffContentProvider,
};
