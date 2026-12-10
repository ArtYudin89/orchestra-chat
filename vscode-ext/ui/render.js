/* Pure rendering helpers shared by C1 (VS Code Webview) and C2 (Web).
 * Zero DOM dependency so Node unit tests verify escaping, file links, and quota badges directly.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  root.OrchRender = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const PROVIDER_LABELS = {
    antigravity: "Antigravity",
    codex: "Codex",
    claude: "Claude",
    kimi: "Kimi",
    qwen: "Qwen",
    factory: "Factory Droid",
    "glm-zai": "GLM (z.ai)",
    droid: "Droid",
    zai: "z.ai (GLM)",
    google: "Google",
  };

  const STATUS_LABELS = {
    starting: "запускается",
    idle: "готов",
    working: "работает",
    awaiting_permission: "ждёт разрешения",
    stopped: "остановлен",
    error: "ошибка",
    running: "работает",
    waiting: "ждёт ответа",
    permission: "ждёт разрешения",
    approval: "ждёт разрешения",
  };

  const STATUS_TONES = new Map([
    ["idle", "ready"], ["starting", "working"], ["working", "working"], ["running", "working"],
    ["awaiting_permission", "waiting"], ["waiting", "waiting"], ["permission", "waiting"],
    ["approval", "waiting"], ["error", "error"], ["stopped", "stopped"],
  ]);

  function chatStatus(status) {
    return { label: Object.hasOwn(STATUS_LABELS, status) ? STATUS_LABELS[status] : "состояние неизвестно",
      tone: STATUS_TONES.get(status) || "stopped" };
  }

  function escapeHtml(text) {
    return String(text == null ? "" : text).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[ch]);
  }

  function escapeAttr(text) {
    return escapeHtml(text).replace(/`/g, "&#96;");
  }

  function historySettingsLabel(item) {
    const model = item.model || "модель не записана";
    const effort = item.effort === "" ? "без выбора усилия" : item.effort || "усилие не записано";
    return `${model} · ${effort}`;
  }

  const nativeProvider = (provider) => ["factory", "glm-zai"].includes(provider) ? "droid" : provider;
  const nativeKey = (provider, id) => id && provider ? `native:${nativeProvider(provider)}:${id}` : "";
  function parentKey(value) {
    const key = (value || "").replace(/^native:/, "");
    const split = key.indexOf(":");
    return split > 0 ? nativeKey(key.slice(0, split), key.slice(split + 1)) : "";
  }

  const attentionOrder = new Map([["awaiting_permission", 0], ["error", 2]]);
  const severity = new Map([["awaiting_permission", 3], ["error", 2], ["working", 1], ["starting", 1]]);
  const isActive = (status) => status === "working" || status === "starting" || status === "awaiting_permission";

  function attentionDismissed(session) {
    return Boolean(session?.attention_dismissed_at) &&
      (Number(session.last_event_id) || 0) <= (Number(session.attention_dismissed_event_id) || 0);
  }

  function buildSessionTree({ sessions = [], historyItems = [], activePeerRuns = [], filters = {} }) {
    const nodes = new Map();
    const aliases = new Map();
    const recordedRuns = new Set();
    const archive = filters.listMode === "archive";
    const deleted = filters.listMode === "deleted";
    const q = (filters.q || "").trim().toLowerCase();
    const suppressedPeerErrors = new Set();
    function add(key, source, item) {
      const status = item.status || item.live_status || (source === "peer_run" ? "working" : "idle");
      const node = { key, source, item, status, children: [], duplicates: [],
        subtreeUpdatedAt: item.updated_at || item.started_at || "", descendantCount: 0,
        aggregateStatus: "idle", hasActiveChild: false, hasMatchedChild: false };
      nodes.set(key, node);
      return node;
    }
    for (const item of sessions) {
      if (Boolean(item.deleted_at) !== deleted) continue;
      const node = add("gw:" + item.id, "gateway", item);
      const alias = nativeKey(item.provider, item.native_session_id);
      if (alias && !aliases.has(alias)) aliases.set(alias, node);
    }
    for (const item of deleted ? [] : historyItems) {
      if (item.peer_run_id) recordedRuns.add(item.peer_run_id);
      const key = nativeKey(item.provider, item.native_id);
      const known = nodes.get("gw:" + item.gateway_session_id) || aliases.get(key);
      if (known) {
        if (key) aliases.set(key, known);
        // The global SSE list omits inferred links and the CLI peer metadata.
        const gateway = known.item;
        const link = item.link_kind && (!gateway.link_kind || item.link_confidence === "exact") ? item : gateway;
        known.item = { ...item, ...gateway, link_kind: link.link_kind, link_confidence: link.link_confidence,
          parent_gateway_id: link.parent_gateway_id || link.parent_session_id,
          parent_native_key: link.parent_native_key, parent_title: link.parent_title || item.parent_title };
      } else if (key && !nodes.has(key)) {
        const node = add(key, "native", item);
        if (item.gateway_session_id) aliases.set("gw:" + item.gateway_session_id, node);
      }
    }
    for (const item of deleted ? [] : activePeerRuns) {
      if (item.source !== "peer_run" || !item.run_id || recordedRuns.has(item.run_id)) continue;
      const journal = nativeKey(item.provider, item.native_id);
      if (!nodes.has(journal) && !aliases.has(journal)) add("run:" + item.run_id, "peer_run", item);
    }

    const parents = new Map();
    const lookup = (key) => nodes.get(key) || aliases.get(key);
    for (const [key, node] of nodes) {
      const { item } = node;
      if (!deleted && (Boolean(item.archived) !== archive || (archive && node.source !== "gateway")
          || (filters.hideSleeping && item.sleeping)
          || (filters.noErrors && node.status === "error"))) {
        nodes.delete(key);
        continue;
      }
      if (deleted) continue;
      const gatewayId = item.parent_gateway_id || item.parent_session_id || "";
      const native = parentKey(item.parent_native_key);
      const parent = lookup("gw:" + gatewayId) || lookup(native);
      const label = item.parent_title || parent?.item.title || PROVIDER_LABELS[item.peer_caller] || item.peer_caller || "";
      if (item.link_kind === "peer") {
        if (parent && parent !== node) parents.set(node, parent);
        node.orphanParentLabel = label;
      } else if (["handoff", "transfer"].includes(item.link_kind)) {
        node.handoffFrom = { gatewayId, nativeKey: native, label: label || gatewayId || item.parent_native_key };
      }
    }
    // Break one edge in each cycle before visiting descendants.
    const checked = new Set();
    for (const node of nodes.values()) {
      const path = new Set();
      let child = node;
      while (parents.has(child) && !checked.has(child)) {
        path.add(child);
        const parent = parents.get(child);
        if (path.has(parent) || !nodes.has(parent.key)) { parents.delete(child); break; }
        child = parent;
      }
      for (const step of path) checked.add(step);
    }
    for (const [child, parent] of parents) {
      parent.children.push(child);
      child.orphanParentLabel = "";
    }
    const activeId = filters.activeSessionId;
    const childPriority = (node) => attentionOrder.get(node.status) ?? (isActive(node.status) ? 1 : 3);
    const latest = (a, b) => {
      const left = Date.parse(a), right = Date.parse(b);
      if (!Number.isFinite(left) || !Number.isFinite(right)) return (b || "").localeCompare(a || "");
      if (right !== left || a === b) return right - left;
      // Date.parse drops microseconds from the gateway's UTC stamps.
      const fraction = (s) => Number((s.match(/\.(\d+)/)?.[1] || "").slice(0, 6).padEnd(6, "0"));
      return fraction(b) - fraction(a);
    };
    function visit(node, depth, parentMatched, dismissedThrough = "") {
      const { item, status } = node;
      node.depth = Math.min(depth, 2);
      node.depthBadge = depth > 2 ? `ур. ${depth}` : "";
      const matchesQuery = q && [item.title, item.task_key, item.id, item.native_id, item.run_id]
        .some((field) => String(field || "").toLowerCase().includes(q));
      const matchesProvider = !filters.provider || filters.provider === item.provider
        || filters.provider === nativeProvider(item.provider);
      const matches = matchesProvider && (!q || matchesQuery);
      const activeFilter = filters.listMode === "active";
      node.matched = Boolean(matchesQuery || item.matched_via_child);
      node.containsSelection = Boolean(activeId && (item.id === activeId || item.gateway_session_id === activeId));
      const updated = item.updated_at || item.started_at || "";
      const olderPeer = dismissedThrough && (!updated || latest(dismissedThrough, updated) <= 0);
      if (olderPeer && status === "error" && node.source === "gateway") suppressedPeerErrors.add(item.id);
      const suppressed = archive || deleted || attentionDismissed(item) || olderPeer ||
        (node.source === "native" && !(depth && status === "error"));
      const unread = (Number(item.last_reply_event_id) || 0) > (Number(item.read_reply_event_id) || 0);
      const rank = attentionOrder.get(status) ?? (unread ? 1 : 3);
      node.attentionRank = suppressed ? 3 : rank;
      const cutoff = latest(dismissedThrough, item.attention_dismissed_at) > 0
        ? item.attention_dismissed_at : dismissedThrough;
      node.children = node.children.filter((child) => visit(child, depth + 1, parentMatched || matches, cutoff));
      node.children.sort((a, b) => childPriority(a) - childPriority(b) || latest(a.item.updated_at, b.item.updated_at));
      for (const child of node.children) {
        node.descendantCount += 1 + child.descendantCount;
        if (latest(node.subtreeUpdatedAt, child.subtreeUpdatedAt) > 0) node.subtreeUpdatedAt = child.subtreeUpdatedAt;
        for (const candidate of [child.status, child.aggregateStatus]) {
          if ((severity.get(candidate) || 0) > (severity.get(node.aggregateStatus) || 0)) node.aggregateStatus = candidate;
        }
        node.hasMatchedChild ||= child.matched || child.hasMatchedChild;
        node.containsSelection ||= child.containsSelection;
        node.attentionRank = Math.min(node.attentionRank, child.attentionRank);
      }
      node.hasActiveChild = severity.has(node.aggregateStatus);
      node.expanded = filters.treeExpandedOverrides?.get(node.key)
        ?? (node.hasActiveChild || node.hasMatchedChild || Boolean(q && item.matched_via_child));
      return node.children.length || ((!activeFilter || childPriority(node) <= 1)
        && (matches || parentMatched || (q && item.matched_via_child)));
    }
    const roots = [...nodes.values()].filter((node) => !parents.has(node) && visit(node, 0, false))
      .sort((a, b) => deleted ? latest(a.item.deleted_at, b.item.deleted_at) || b.item.id.localeCompare(a.item.id)
        : latest(a.subtreeUpdatedAt, b.subtreeUpdatedAt));
    const attention = [], recent = [], history = [];
    const groups = new Map();
    for (const node of roots) {
      if (node.attentionRank < 3) { attention.push(node); continue; }
      if (node.source === "gateway" && filters.groupDuplicates !== false && !archive && !deleted
          && !isActive(node.status) && !(node.hasActiveChild && node.expanded)) {
        const title = (node.item.title || "").trim().toLowerCase().replace(/\s+/g, " ");
        const key = node.item.task_key ? "task:" + node.item.task_key : title.length >= 6 ? "title:" + title : "";
        if (key) {
          node.groupKey = key;
          const main = groups.get(key);
          if (main) { main.duplicates.push(node); continue; }
          groups.set(key, node);
        }
      }
      recent.push(node);
    }
    for (const node of groups.values()) {
      const selected = node.containsSelection || node.duplicates.some((other) => other.containsSelection);
      const override = filters.groupExpanded?.get(node.groupKey);
      node.groupExpanded = override && (!selected || override.selection === activeId) ? override.open : selected;
    }
    attention.sort((a, b) => a.attentionRank - b.attentionRank || latest(a.subtreeUpdatedAt, b.subtreeUpdatedAt));
    return { attention, recent, history, suppressedPeerErrors };
  }

  // Matches absolute Windows paths (C:/foo/bar.py:12), POSIX paths (/foo/bar.js:5),
  // or relative workspace file paths (gateway/server.py:42) with known source extensions.
  const FILE_REF_RE = /(?<![A-Za-z0-9_/@.-])((?:[A-Za-z]:[\\/][^\s"'`<>()[\]{}:]+|(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:py|js|cjs|mjs|ts|tsx|jsx|json|md|html|css|toml|yaml|yml|sh|ps1|sql|bsl|xbsl|txt|c|cpp|h|hpp|go|rs))(?::(\d{1,6}))?)(?![A-Za-z0-9_])/g;

  function linkifyFiles(escapedText) {
    return escapedText.replace(FILE_REF_RE, (full, _matched, lineStr) => {
      const hasLine = Boolean(lineStr);
      const rawPath = hasLine ? full.slice(0, -(lineStr.length + 1)) : full;
      // Avoid accidental URLs like https://...
      if (/^(?:https?|ftp|file):/i.test(rawPath)) {
        return full;
      }
      const lineAttr = hasLine ? ` data-file-line="${escapeAttr(lineStr)}"` : "";
      return `<button type="button" class="file-link" data-file-path="${escapeAttr(rawPath)}"${lineAttr} title="Открыть в редакторе">${full}</button>`;
    });
  }

  function renderInline(raw) {
    const codeSpans = [];
    const linkSpans = [];
    let text = String(raw == null ? "" : raw).replace(/\u0000/g, "").replace(/`([^`\n]+)`/g, (_m, code) => {
      const idx = codeSpans.length;
      const escapedCode = escapeHtml(code);
      // Allow clicking file references inside backticks too (`gateway/server.py:42`).
      const linked = linkifyFiles(escapedCode);
      codeSpans.push(`<code class="inline-code">${linked}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });

    text = escapeHtml(text);

    // Markdown links: [label](path_or_url) — tokenize before linkifyFiles() so attributes
    // never get rewritten with nested <button> markup.
    text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label, href) => {
      if (href.includes("\u0000")) return label;
      const idx = linkSpans.length;
      if (/^https?:\/\//i.test(href)) {
        linkSpans.push(`<a class="ext-link" href="${escapeAttr(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`);
        return `\u0000LINK${idx}\u0000`;
      }
      const fileMatch = href.match(/^(?:file:\/\/\/?)?(.+?)(?:#L(\d+)|:(\d+))?$/);
      if (fileMatch && !/^[a-z][a-z0-9+.-]*:/i.test(href.replace(/^file:\/\/\/?/i, "").replace(/^[A-Za-z]:[\\/]/, ""))) {
        const target = fileMatch[1];
        const line = fileMatch[2] || fileMatch[3] || "";
        const lineAttr = line ? ` data-file-line="${escapeAttr(line)}"` : "";
        linkSpans.push(`<button type="button" class="file-link" data-file-path="${escapeAttr(target)}"${lineAttr}>${label}</button>`);
        return `\u0000LINK${idx}\u0000`;
      }
      return label;
    });

    text = linkifyFiles(text);
    text = text.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, "<em>$1</em>");

    text = text.replace(/\u0000LINK(\d+)\u0000/g, (_m, idx) => linkSpans[Number(idx)] || "");
    text = text.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => codeSpans[Number(idx)] || "");
    return text;
  }

  function renderMarkdown(raw) {
    const src = String(raw == null ? "" : raw).replace(/\r\n/g, "\n");
    if (!src.trim()) {
      return "";
    }
    const blocks = [];
    const fenceRe = /```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g;
    let last = 0;
    let m;
    while ((m = fenceRe.exec(src)) !== null) {
      if (m.index > last) {
        blocks.push({ type: "text", content: src.slice(last, m.index) });
      }
      blocks.push({ type: "code", lang: m[1] || "", content: m[2] });
      last = fenceRe.lastIndex;
    }
    if (last < src.length) {
      blocks.push({ type: "text", content: src.slice(last) });
    }

    return blocks.map((blk) => {
      if (blk.type === "code") {
        const lang = escapeHtml(blk.lang || "text");
        const code = escapeHtml(blk.content.replace(/\n$/, ""));
        return `<div class="code-block"><div class="code-head"><span>${lang}</span><button type="button" class="copy-code-btn">Копировать</button></div><pre><code>${code}</code></pre></div>`;
      }
      const lines = blk.content.split("\n");
      const out = [];
      const lists = [];
      const closeList = () => {
        const list = lists.pop();
        out.push(`</li></${list.type}>`);
      };
      const closeLists = () => {
        while (lists.length) closeList();
      };
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const trimmed = line.trim();
        if (!trimmed) {
          // Loose lists keep their parent item open across blank lines.
          continue;
        }
        if (line.includes("|") && /^\s*\|?\s*:?-+:?\s*(?:\||$)/.test(lines[i + 1] || "") && lines[i + 2]?.includes("|")) {
          const cells = (row) => row.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
          const header = cells(line), separators = cells(lines[i + 1]);
          if (header.length === separators.length && separators.every((s) => /^:?-+:?$/.test(s))) {
            closeLists();
            const alignments = separators.map((s) => s.endsWith(":") ? (s.startsWith(":") ? "center" : "right") : "left");
            const rowHtml = (values, tag) => "<tr>" + alignments.map((align, col) =>
              `<${tag} class="align-${align}">${renderInline(values[col] || "")}</${tag}>`).join("") + "</tr>";
            out.push('<div class="md-table-wrap"><table class="md-table"><thead>', rowHtml(header, "th"), "</thead><tbody>");
            i++;
            while (lines[i + 1]?.includes("|")) out.push(rowHtml(cells(lines[++i]), "td"));
            out.push("</tbody></table></div>");
            continue;
          }
        }
        const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
        if (hMatch) {
          closeLists();
          const lvl = Math.min(4, hMatch[1].length + 1);
          out.push(`<h${lvl} class="md-h">${renderInline(hMatch[2])}</h${lvl}>`);
          continue;
        }
        const ulMatch = line.match(/^([ \t]*)[-*]\s+(.+)$/);
        const olMatch = line.match(/^([ \t]*)(\d+)\.\s+(.+)$/);
        if (ulMatch || olMatch) {
          const match = olMatch || ulMatch;
          const type = olMatch ? "ol" : "ul";
          const sourceIndent = match[1].replace(/\t/g, "    ").length;
          let indent = sourceIndent;
          // Chat replies often omit indentation on bullets below an ordered item.
          // Treat these as children; the next ordered item returns to its parent.
          if (type === "ul") {
            const parent = [...lists].reverse().find((list) =>
              list.type === "ol" && list.indent === sourceIndent);
            if (parent) indent += 0.5;
          }
          while (lists.length && lists[lists.length - 1].indent > indent) closeList();
          let current = lists[lists.length - 1];
          if (current && current.indent === indent && current.type !== type) {
            closeList();
            current = lists[lists.length - 1];
          }
          // Bound numeric attributes to integers representable by HTML list counters.
          const parsed = olMatch ? Number(olMatch[2]) : 1;
          const number = Number.isSafeInteger(parsed) && parsed <= 2147483647 ? parsed : 1;
          let value = "";
          if (!current || current.indent < indent) {
            out.push(type === "ol" && number !== 1 ? `<ol start="${number}">` : `<${type}>`);
            current = { type, indent, next: number };
            lists.push(current);
          } else {
            out.push("</li>");
          }
          if (type === "ol" && number !== current.next) value = ` value="${number}"`;
          out.push(`<li${value}>${renderInline(olMatch ? olMatch[3] : ulMatch[2])}`);
          current.next = number + 1;
          continue;
        }
        closeLists();
        out.push(`<p>${renderInline(line)}</p>`);
      }
      closeLists();
      return out.join("");
    }).join("");
  }

  function formatPct(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return "—";
    }
    if (value > 0 && value < 0.01) {
      return "<0.01%";
    }
    if (value > 99.99 && value < 100) {
      return ">99.99%";
    }
    const rounded = Math.round(value * 10) / 10;
    return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)}%`;
  }

  function quotaWindowShort(window) {
    if (window.short) return window.short;
    const text = `${window.id || ""} ${window.label || ""}`.toLowerCase();
    if (window.window_minutes === 300 || /5h|five[ _-]?hour|5\s*ч/.test(text)) return "5ч";
    if (window.window_minutes === 1440 || /daily|1d|день/.test(text)) return "день";
    if (window.window_minutes === 10080 || /week|7d|seven|нед/.test(text)) return "нед";
    if (window.window_minutes === 43200 || /month|мес/.test(text)) return "мес";
    return window.label || window.id || "лимит";
  }

  function quotaPill(providerItem, group = "") {
    const id = providerItem && providerItem.provider ? String(providerItem.provider) : "unknown";
    const label = (PROVIDER_LABELS[id] || id) + (group ? ` ${group}` : "");
    const status = providerItem && providerItem.status ? String(providerItem.status) : "unavailable";
    const windows = Array.isArray(providerItem && providerItem.windows) ? providerItem.windows : [];
    const present = windows.filter((w) => typeof w.remaining_pct === "number" && Number.isFinite(w.remaining_pct));

    if (!present.length) {
      return {
        provider: id,
        label,
        text: `${label}: —`,
        tone: status === "error" ? "warn" : "muted",
        tooltip: `${label}: ${providerItem && providerItem.error ? providerItem.error : status}`,
        minRemaining: null,
      };
    }

    const minRemaining = Math.min(...present.map((w) => w.remaining_pct));
    const stale = Boolean(providerItem && providerItem.stale);
    let tone = "ok";
    if ((!group && status === "exhausted") || minRemaining <= 0) {
      tone = "danger";
    } else if (minRemaining <= 20 || stale || status === "error") {
      tone = "warn";
    }
    const shortWindows = present.map((w) => ({ window: w, short: quotaWindowShort(w) }));
    const rank = ["5ч", "день", "нед", "мес"];
    const order = (short) => rank.includes(short) ? rank.indexOf(short) : rank.length;
    shortWindows.sort((a, b) => order(a.short) - order(b.short));
    const text = shortWindows.map(({ window: w, short }) => {
      const qualifier = !group && w.group ? ` ${w.group}` : "";
      return `${short}${qualifier} ${formatPct(w.remaining_pct)}`;
    }).join(" · ");
    const detailParts = shortWindows.map(({ window: w }) => {
      const reset = w.reset_text ? ` (${w.reset_text})` : (w.reset_at ? ` (сброс ${w.reset_at})` : "");
      return `${w.label || w.id}: ост. ${formatPct(w.remaining_pct)}${reset}`;
    });
    if (providerItem.error) detailParts.push(providerItem.error);
    return {
      provider: id,
      label,
      text: `${label} ${text}${stale ? " · стар." : ""}`,
      tone,
      tooltip: `${label}${stale ? " (устарело)" : ""}\n${detailParts.join("\n")}`,
      minRemaining,
    };
  }

  function summarizeQuotaPill(providerItem) {
    return quotaPill(providerItem);
  }

  function summarizeQuotaPills(providerItem) {
    if (providerItem?.provider !== "google" || !providerItem.windows?.length) {
      return [summarizeQuotaPill(providerItem)];
    }
    const groups = new Map();
    for (const window of providerItem.windows) {
      const prefix = String(window.id || "").split("-", 1)[0];
      const group = window.group || ({ gemini: "Gemini", "3p": "Claude+GPT" })[prefix] || "Другие";
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push(window);
    }
    return [...groups].map(([group, windows]) => quotaPill({ ...providerItem, windows }, group));
  }

  function compactQuotaPills(pills, provider, model) {
    const quotaProvider = ({ antigravity: "google", "glm-zai": "zai" })[provider] || provider;
    const own = pills.filter((pill) => pill.provider === quotaProvider);
    const current = own.find((pill) => quotaProvider === "google" &&
      pill.label.includes(/claude|gpt/i.test(model || "") ? "Claude+GPT" : "Gemini")) || own[0];
    const other = pills.filter((pill) => pill.provider !== quotaProvider && pill.minRemaining !== null)
      .sort((a, b) => a.minRemaining - b.minRemaining)[0];
    return new Set([current, other].filter(Boolean));
  }

  function formatContextIndicator(stats, provider, quotas, models = []) {
    const exact = stats?.tokens_exact > 0;
    const tokens = Number(exact ? stats.tokens_exact : stats?.tokens_est) || 0;
    const label = (exact ? "" : "~") + (tokens >= 1000 ? Math.round(tokens / 1000) + "k" : tokens);
    const quotaKey = (p) => ({ antigravity: "google", "glm-zai": "zai" })[p] || p;
    const remaining = new Map();
    for (const quota of (Array.isArray(quotas) ? quotas : quotas?.providers || [])) {
      const pct = summarizeQuotaPill(quota).minRemaining;
      if (pct !== null) remaining.set(quotaKey(quota.provider), pct);
    }
    const current = remaining.get(quotaKey(provider));
    let hint = "", recommendedProvider = "";
    if (tokens >= 120000 || (current != null && current <= 20)) {
      const eligible = models.filter((m) => m.available && m.supported !== false && !m.busy
        && quotaKey(m.provider) !== quotaKey(provider) && remaining.get(quotaKey(m.provider)) > 20);
      const best = eligible.sort((a, b) => remaining.get(quotaKey(b.provider)) - remaining.get(quotaKey(a.provider)))[0];
      recommendedProvider = best?.provider || "";
      const target = best && (best.label || PROVIDER_LABELS[best.provider] || best.provider);
      if (tokens >= 120000) hint = `Контекст ${label} — ${best ? "передать в " + target : "лучше новый чат"}`;
      else if (best) hint = `Квота ${PROVIDER_LABELS[provider] || provider} ${formatPct(current)} — передать в ${target}`;
    }
    return { text: tokens > 0 ? "ctx " + label : "", tone: tokens >= 120000 ? "danger" : tokens >= 100000 ? "warn" : "ok",
      hint, recommendedProvider };
  }

  return {
    PROVIDER_LABELS,
    STATUS_LABELS,
    chatStatus,
    escapeHtml,
    escapeAttr,
    linkifyFiles,
    renderInline,
    renderMarkdown,
    formatPct,
    summarizeQuotaPill,
    summarizeQuotaPills,
    compactQuotaPills,
    historySettingsLabel,
    buildSessionTree,
    attentionDismissed,
    nativeKey,
    nativeProvider,
    formatContextIndicator,
  };
});
