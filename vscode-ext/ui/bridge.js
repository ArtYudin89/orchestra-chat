/* HostBridge abstraction shared by C1 (VS Code Webview) and C2 (Browser/Pult #chat).
 * - In VS Code Webview: all HTTP & SSE calls go via extension host postMessage,
 *   so the bearer token never enters Webview JS/DOM and CORS/PNA issues never arise.
 * - In Browser (C2): uses same-origin fetch() and SSE with the Pult session cookie.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  root.OrchBridge = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  function parseUriList(value) {
    return String(value || "").split(/\r?\n/).filter((s) => s && !s.startsWith("#")).map((s) => {
      try {
        const u = new URL(s.trim());
        if (u.protocol !== "file:" || (u.hostname && u.hostname !== "localhost")) return "";
        const p = decodeURIComponent(u.pathname);
        return /^\/[A-Za-z]:\//.test(p) ? p.slice(1).replace(/\//g, "\\") : p;
      } catch (_err) { return ""; }
    }).filter(Boolean);
  }

  /**
   * Incremental SSE parser handling arbitrary TCP chunk splits, CRLF/LF,
   * multi-line data fields, comments (: keepalive), and monotonic event id tracking.
   */
  function createSseParser(onFrame) {
    let buffer = "";
    let pendingCr = false;
    let eventName = "message";
    let eventId = "";
    let dataLines = [];

    function dispatch() {
      if (!dataLines.length && !eventId) {
        eventName = "message";
        return;
      }
      const rawData = dataLines.join("\n");
      const frame = {
        event: eventName || "message",
        id: eventId,
        data: rawData,
      };
      eventName = "message";
      eventId = "";
      dataLines = [];
      if (rawData) {
        onFrame(frame);
      }
    }

    return {
      feed(chunk) {
        let str = String(chunk || "");
        if (pendingCr) {
          pendingCr = false;
          if (str.startsWith("\n")) {
            str = str.slice(1);
          }
        }
        if (str.endsWith("\r")) {
          pendingCr = true;
          str = str.slice(0, -1) + "\n";
        }
        buffer += str.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        let nl;
        while ((nl = buffer.indexOf("\n")) !== -1) {
          const line = buffer.slice(0, nl);
          buffer = buffer.slice(nl + 1);
          if (line === "") {
            dispatch();
            continue;
          }
          if (line.startsWith(":")) {
            continue;
          }
          const colon = line.indexOf(":");
          const field = colon === -1 ? line : line.slice(0, colon);
          let val = colon === -1 ? "" : line.slice(colon + 1);
          if (val.startsWith(" ")) {
            val = val.slice(1);
          }
          if (field === "event") {
            eventName = val;
          } else if (field === "id") {
            eventId = val;
          } else if (field === "data") {
            dataLines.push(val);
          }
        }
      },
      flush() {
        if (buffer.length > 0) {
          this.feed("\n");
        }
        dispatch();
      },
    };
  }

  function createSseCursor(afterId, expectedEpoch) {
    let after = Number(afterId) || 0;
    let epoch = expectedEpoch || "";
    return {
      get after() { return after; },
      headers() {
        return { ...(after > 0 ? { "Last-Event-ID": String(after) } : {}),
          ...(epoch ? { "X-Expected-Epoch": epoch } : {}) };
      },
      read(frame, onEpochChange) {
        let event;
        try { event = JSON.parse(frame.data); } catch (_err) { return null; }
        if (!event || typeof event !== "object") return null;
        if (epoch && event.epoch && epoch !== event.epoch && event.type !== "snapshot") {
          after = 0;
          onEpochChange();
          return null;
        }
        epoch = event.epoch || epoch;
        const id = /^\d+$/.test(frame.id) ? Number(frame.id) : event.event_id;
        if (event.type === "snapshot") after = event.payload?.through_event_id ?? id ?? 0;
        else if (Number.isSafeInteger(id)) after = Math.max(after, id);
        return event;
      },
    };
  }

  function createVsCodeBridge(vscodeApi) {
    let reqSeq = 0;
    let remoteHost = "";
    const pending = new Map();
    const streams = new Map();
    const listeners = new Set();

    if (typeof window !== "undefined") {
      window.addEventListener("message", (ev) => {
        const msg = ev && ev.data;
        if (!msg || typeof msg !== "object") {
          return;
        }
        if (msg.type === "rpc_response" && pending.has(msg.reqId)) {
          const slot = pending.get(msg.reqId);
          pending.delete(msg.reqId);
          clearTimeout(slot.timer);
          if (msg.ok) {
            slot.resolve(msg.result);
          } else {
            const err = new Error(msg.error || "Ошибка шлюза");
            err.status = msg.status || 0;
            err.data = msg.result;
            slot.reject(err);
          }
          return;
        }
        if (msg.type === "sse_event" && streams.has(msg.streamId)) {
          const sub = streams.get(msg.streamId);
          sub.onEvent(msg.event);
          return;
        }
        if (msg.type === "sse_status" && streams.has(msg.streamId)) {
          const sub = streams.get(msg.streamId);
          if (sub.onStatus) {
            sub.onStatus(msg.status, msg.detail || "");
          }
          return;
        }
        if (msg.type === "host_push") {
          for (const fn of listeners) {
            fn(msg.event, msg.payload);
          }
        }
      });
    }

    function callHost(type, payload, timeoutMs) {
      return new Promise((resolve, reject) => {
        const reqId = `r_${++reqSeq}`;
        const timer = timeoutMs && setTimeout(() => {
          pending.delete(reqId);
          reject(new Error("Истекло время ожидания ответа VS Code."));
        }, timeoutMs);
        pending.set(reqId, { resolve, reject, timer });
        vscodeApi.postMessage({ type, reqId, payload: payload || {} });
      });
    }

    return {
      kind: "vscode",
      getState() { return vscodeApi.getState() || {}; },
      setState(value) { vscodeApi.setState(value); },
      savePastedImage(payload) { return callHost("save_pasted_image", payload); },
      async listHosts() {
        const data = await callHost("api_request", { method: "GET", path: "/api/hosts" }, 15000);
        return data?.hosts || [];
      },
      setHost(host) { remoteHost = host && !host.local ? host.host_id : ""; },
      isRemoteHost() { return Boolean(remoteHost); },
      getConfig() {
        return callHost("get_config");
      },
      request(method, apiPath, body, { timeoutMs } = {}) {
        const path = remoteHost ? `/api/hosts/${remoteHost}${apiPath}` : apiPath;
        return callHost("api_request", { method, path, body }, timeoutMs);
      },
      subscribeStream(sessionId, afterId, onEvent, onStatus, expectedEpoch) {
        const streamId = `st_${++reqSeq}`;
        streams.set(streamId, { onEvent, onStatus });
        vscodeApi.postMessage({
          type: "sse_open",
          streamId,
          payload: { sessionId, afterId: Number(afterId) || 0, hostId: remoteHost, expectedEpoch },
        });
        return () => {
          streams.delete(streamId);
          vscodeApi.postMessage({ type: "sse_close", streamId });
        };
      },
      subscribeGlobalEvents(onEvent, onStatus, expectedEpoch) {
        return this.subscribeStream("global", 0, onEvent, onStatus, expectedEpoch);
      },
      notifyAttention(payload) {
        vscodeApi.postMessage({ type: "notifyAttention", payload: { ...payload, hostId: remoteHost } });
      },
      openExternal(url) {
        return callHost("openExternal", { url });
      },
      openFile(filePath, line) {
        return callHost("open_file", { path: filePath, line: line ? Number(line) : null });
      },
      showDiff(beforeText, afterText, title) {
        return callHost("show_diff", { beforeText, afterText, title });
      },
      requestEditorContext() {
        return callHost("get_editor_context");
      },
      pickFiles() {
        return callHost("pick_files");
      },
      openInNewTab(sessionId, historyKey, title, status = "") {
        return callHost("open_in_tab", {
          sessionId: sessionId || "",
          historyKey: historyKey || "",
          title: title || "",
          hostId: remoteHost,
          status,
        });
      },
      reportTabSession({ status, ...target }, statusEventId, statusEpoch) {
        const sessionTab = { ...target, hostId: remoteHost };
        vscodeApi.setState({ ...vscodeApi.getState(), sessionTab });
        vscodeApi.postMessage({ type: "tab_session", payload: { ...sessionTab, status, statusEventId, statusEpoch } });
      },
      setTabsMode(enabled) {
        return callHost("tabs_mode", { enabled: Boolean(enabled) });
      },
      restartGateway() {
        return callHost("restart_gateway");
      },
      notifyStatus(text) {
        vscodeApi.postMessage({ type: "status_bar", payload: { text: String(text || "") } });
      },
      onHostPush(fn) {
        listeners.add(fn);
        return () => listeners.delete(fn);
      },
    };
  }

  function createWebBridge(opts = {}) {
    let basePath = String(opts.basePath || "").replace(/\/$/, "");
    let currentHost = opts.hostId || "";
    if (basePath && !/^\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_-]+$/.test(basePath)) {
      throw new Error("Некорректный путь к хосту.");
    }
    const fetchImpl = opts.fetchImpl || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    const registry = "/api/chat/v1/hosts";

    function fetchLocal(path, options) {
      if (!fetchImpl) throw new Error("fetch недоступен");
      return fetchImpl(path, { ...options, credentials: "same-origin", cache: "no-store", redirect: "error" });
    }

    function apiUrl(apiPath) {
      if (!basePath) throw new Error("В Пульте нет настроенного хоста чата.");
      const path = apiPath.split("?", 1)[0];
      if (!/^\/api\/[A-Za-z0-9_/.@-]+$/.test(path) || path.split("/").slice(1).some((part) => ["", ".", ".."].includes(part))) {
        throw new Error("Некорректный маршрут чата.");
      }
      return basePath + apiPath;
    }

    async function responseJson(resp) {
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        const err = new Error((data && data.error) || `HTTP ${resp.status}`);
        err.status = resp.status;
        err.data = data;
        if (err.status === 503) opts.onUnavailable?.(err.message);
        throw err;
      }
      return data;
    }

    return {
      kind: "web",
      getState() { return {}; },
      setState() {},
      async savePastedImage() { throw new Error("Вставка изображений доступна в VS Code."); },
      async getConfig() {
        let hosts = [], hostId = "";
        if (!opts.basePath) {
          const data = await responseJson(await fetchLocal(registry, { headers: { Accept: "application/json" } }));
          hosts = (data?.hosts || []).filter((item) => /^[A-Za-z0-9_-]{1,64}$/.test(item.host_id));
          const host = hosts.find((item) => item.host_id === currentHost) || hosts.find((item) => item.online) || hosts[0];
          hostId = host?.host_id || "";
          currentHost = hostId;
          basePath = hostId ? `${registry}/${hostId}` : "";
        }
        return { basePath, hosts, hostId, workspaceCwd: opts.workspaceCwd || "", initialSessionId: opts.initialSessionId || "",
          taskKey: opts.taskKey || "", projectId: opts.projectId || "", taskTrackerUrl: opts.taskTrackerUrl || "" };
      },
      async request(method, apiPath, body, { timeoutMs } = {}) {
        const headers = { Accept: "application/json" };
        if (body !== undefined) headers["Content-Type"] = "application/json";
        if (["POST", "PATCH", "DELETE"].includes(method)) headers["X-Pult"] = "1";
        const resp = await fetchLocal(apiUrl(apiPath), {
          method,
          headers,
          body: body !== undefined ? JSON.stringify(body) : undefined,
          signal: timeoutMs ? AbortSignal.timeout(timeoutMs) : undefined,
        });
        const data = await responseJson(resp);
        if (resp.headers && typeof resp.headers.get === "function" && resp.headers.get("X-History-Indexing") === "true" && data && typeof data === "object") {
          data._indexing = true;
        }
        return data;
      },
      subscribeStream(sessionId, afterId, onEvent, onStatus, expectedEpoch) {
        const controller = new AbortController();
        const hostPath = basePath;
        const cursor = createSseCursor(afterId, expectedEpoch);
        let closed = false;

        async function run() {
          let attempt = 0;
          while (!closed) {
            try {
              if (onStatus) onStatus("connecting", "");
              const headers = { Accept: "text/event-stream", ...cursor.headers() };
              const streamPath = sessionId === "global" ? "/api/events"
                : `/api/sessions/${encodeURIComponent(sessionId)}/stream?after=${cursor.after}`;
              const resp = await fetchLocal(
                hostPath ? hostPath + streamPath : apiUrl(streamPath),
                { method: "GET", headers, signal: controller.signal }
              );
              if (!resp.ok) await responseJson(resp);
              if (!resp.ok || !resp.body) {
                throw new Error(`SSE HTTP ${resp.status}`);
              }
              attempt = 0;
              if (onStatus) onStatus("connected", "");
              const reader = resp.body.getReader();
              const decoder = new TextDecoder("utf-8");
              let restart = false;
              const parser = createSseParser((frame) => {
                if (closed || restart) return;
                const event = cursor.read(frame, () => {
                  restart = true;
                  onStatus?.("epoch_changed", "");
                });
                if (event) onEvent(event);
              });
              while (!closed && !restart) {
                const { value, done } = await reader.read();
                if (done) break;
                parser.feed(decoder.decode(value, { stream: true }));
              }
              parser.flush();
              if (restart && !closed) await reader.cancel();
              if (!closed) throw new Error("Поток закрыт.");
            } catch (err) {
              if (closed) break;
              attempt += 1;
              if (onStatus) onStatus(err.status === 503 ? "unavailable" : "reconnecting", String(err?.message || err));
              if (err.status === 401 || err.status === 403) return;
              const delay = Math.min(8000, 500 * Math.pow(2, Math.min(attempt, 4)));
              await new Promise((r) => setTimeout(r, delay));
            }
          }
        }

        run();
        return () => {
          closed = true;
          controller.abort();
        };
      },
      subscribeGlobalEvents(onEvent, onStatus, expectedEpoch) {
        return this.subscribeStream("global", 0, onEvent, onStatus, expectedEpoch);
      },
      notifyAttention() {},
      async openFile(filePath, line) {
        if (typeof window !== "undefined" && filePath) {
          const norm = String(filePath).replace(/\\/g, "/");
          const suffix = line ? `:${Number(line)}` : "";
          window.open(`vscode://file/${encodeURI(norm)}${suffix}`, "_blank");
        }
      },
      async showDiff() {
        return false;
      },
      async requestEditorContext() {
        return null;
      },
      async pickFiles() {
        return [];
      },
      async openInNewTab() {
        return false;
      },
      async restartGateway() {
        return false;
      },
      notifyStatus() {},
      onHostPush() {
        return () => {};
      },
    };
  }

  return {
    parseUriList,
    createSseParser,
    createSseCursor,
    createVsCodeBridge,
    createWebBridge,
  };
});
