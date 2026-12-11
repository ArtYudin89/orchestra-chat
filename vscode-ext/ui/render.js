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
    workmate: "1С:Напарник",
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

  const nativeProvider = (provider) => ["factory", "glm-zai", "workmate"].includes(provider) ? "droid" : provider;
  const nativeKey = (provider, id) => id && provider ? `native:${nativeProvider(provider)}:${id}` : "";
  function parentKey(value) {
    const key = (value || "").replace(/^native:/, "");
    const split = key.indexOf(":");
    return split > 0 ? nativeKey(key.slice(0, split), key.slice(split + 1)) : "";
  }

  const activeOrder = new Map([["awaiting_permission", 0], ["working", 1], ["starting", 1]]);
  const attentionOrder = new Map([["awaiting_permission", 0], ["error", 2]]);
  const severity = new Map([["awaiting_permission", 3], ["error", 2], ["working", 1], ["starting", 1]]);
  const isActive = (status) => status === "working" || status === "starting" || status === "awaiting_permission";

  function attentionDismissed(session) {
    return Boolean(session?.attention_dismissed_at) &&
      (Number(session.last_event_id) || 0) <= (Number(session.attention_dismissed_event_id) || 0);
  }

  function buildSessionTree({ sessions = [], historyItems = [], activePeerRuns = [], filters = {}, chatLayout = {} }) {
    const nodes = new Map();
    const aliases = new Map();
    const recordedRuns = new Set();
    const archive = filters.listMode === "archive";
    const deleted = filters.listMode === "deleted";
    const organize = !archive && !deleted;
    const groups = new Map(Object.entries(chatLayout.groups || {}).sort((a, b) => a[1].localeCompare(b[1]))
      .map(([id, title]) => [id, { id, title, rows: [] }]));
    const q = (filters.q || "").trim().toLowerCase();
    const suppressedPeerErrors = new Set();
    function add(key, source, item) {
      const status = item.status || item.live_status || (source === "peer_run" ? "working" : "idle");
      const layoutKey = item.gateway_session_id ? "gw:" + item.gateway_session_id : key;
      const placement = organize && (chatLayout.placements?.[layoutKey] || chatLayout.placements?.[key]);
      const group = groups.get(placement?.group_id);
      const node = { key, source, item, status, groupId: group?.id, groupTitle: group?.title,
        peerErrorsDismissedAt: placement?.peer_errors_dismissed_at || "",
        pinnedAt: placement?.pinned_at || "", children: [], duplicates: [],
        handoffHistory: [], handoffExpanded: false, isHandoffAncestor: false, supersededBy: null,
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
    // The audience follows the recorded call stack even if its rows are hidden or detached.
    const peerNodes = new Set();
    const continuations = new Map();
    for (const node of nodes.values()) {
      const { item } = node;
      if (item.link_kind === "peer" || item.is_peer === true) {
        peerNodes.add(node);
      } else if (item.link_kind === "handoff" || item.link_kind === "transfer") {
        const parent = lookup("gw:" + (item.parent_gateway_id || item.parent_session_id || ""))
          || lookup(parentKey(item.parent_native_key));
        if (!parent) continue;
        if (!continuations.has(parent)) continuations.set(parent, []);
        continuations.get(parent).push(node);
      }
    }
    const pending = [...peerNodes];
    while (pending.length) {
      for (const node of continuations.get(pending.pop()) || []) {
        if (peerNodes.has(node)) continue;
        peerNodes.add(node);
        pending.push(node);
      }
    }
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
        if (parent && parent !== node && !node.pinnedAt && (!node.groupId || node.groupId === parent.groupId)) parents.set(node, parent);
        node.orphanParentLabel = label;
      } else if (["handoff", "transfer"].includes(item.link_kind)) {
        const parentProvider = parent?.item.profile || parent?.item.provider
          || (native ? native.split(":")[0] : "");
        node.handoffFrom = { gatewayId, nativeKey: native, label: label || gatewayId || item.parent_native_key,
          ...(parentProvider ? { provider: parentProvider } : {}) };
      }
    }
    // Attach handoff/transfer continuations of a subsession (e.g. refusal fallback of a peer)
    // as children of that subsession so the full call stack stays visible in the tree.
    if (!deleted) {
      let linked = true;
      while (linked) {
        linked = false;
        for (const node of nodes.values()) {
          if (parents.has(node) || !node.handoffFrom || node.pinnedAt) continue;
          const parent = lookup("gw:" + node.handoffFrom.gatewayId) || lookup(node.handoffFrom.nativeKey);
          if (!parent || parent === node || !nodes.has(parent.key)) continue;
          if (node.groupId && node.groupId !== parent.groupId) continue;
          if (parents.has(parent)) {
            parents.set(node, parent);
            linked = true;
          }
        }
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
    const childPriority = (node) => activeOrder.get(node.status) ?? (node.status === "error" ? 2 : 3);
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
      node.containsSelection = Boolean(activeId && (item.id === activeId || item.gateway_session_id === activeId)
        || filters.activeNativeKey && filters.activeNativeKey === nativeKey(item.provider, item.native_id || item.native_session_id));
      const updated = item.updated_at || item.started_at || "";
      const peerCutoff = latest(dismissedThrough, node.peerErrorsDismissedAt) > 0
        ? node.peerErrorsDismissedAt : dismissedThrough;
      const olderPeer = status === "error" && peerCutoff && (!updated || latest(peerCutoff, updated) <= 0);
      if (olderPeer && node.source === "gateway") suppressedPeerErrors.add(item.id);
      const dismissed = attentionDismissed(item);
      const suppressed = archive || deleted || dismissed || olderPeer ||
        (node.source === "native" && !(depth && status === "error"));
      const unread = item.reply_for_user === true || (Number(item.last_reply_event_id) || 0) > (Number(item.read_reply_event_id) || 0)
        || Boolean(item.unread_reply_event_id);
      node.unreadReply = !archive && !deleted && unread;
      node.hasAlert = !suppressed && attentionOrder.has(status);
      node.hasErrorAlert = node.hasAlert && status === "error";
      const replyPending = node.unreadReply && !dismissed;
      const personalByDefault = !peerNodes.has(node);
      const personalAlert = node.hasAlert && (status !== "error" || (item.error_for_user === true || personalByDefault));
      const personalReply = replyPending && (item.reply_for_user === true || personalByDefault);
      node.attentionRank = personalAlert ? attentionOrder.get(status) : (personalReply ? 1 : 3);
      node.hasPendingEvent = node.hasAlert || replyPending;
      const cutoff = latest(peerCutoff, item.attention_dismissed_at) > 0
        ? item.attention_dismissed_at : peerCutoff;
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
        node.hasAlert ||= child.hasAlert;
        node.hasErrorAlert ||= child.hasErrorAlert;
        node.hasPendingEvent ||= child.hasPendingEvent;
        node.attentionRank = Math.min(node.attentionRank, child.attentionRank);
      }
      node.hasActiveChild = severity.has(node.aggregateStatus);
      node.expanded = filters.treeExpandedOverrides?.get(node.key)
        ?? (node.hasActiveChild || node.children.some((child) => child.hasPendingEvent || child.handoffFrom)
          || node.hasMatchedChild || Boolean(q && item.matched_via_child));
      return node.children.length || ((!activeFilter || activeOrder.has(status))
        && (matches || parentMatched || (q && item.matched_via_child)));
    }
    const visitedRoots = [...nodes.values()].filter((node) => !parents.has(node) && visit(node, 0, false))
      .sort((a, b) => deleted ? latest(a.item.deleted_at, b.item.deleted_at) || b.item.id.localeCompare(a.item.id)
        : latest(a.subtreeUpdatedAt, b.subtreeUpdatedAt));
    // Collapse superseded handoff/transfer ancestors under their newest continuation.
    const rootSet = new Set(visitedRoots);
    const handoffNext = new Map();
    const handoffPrev = new Map();
    if (!archive && !deleted) {
      for (const node of visitedRoots) {
        if (node.source !== "gateway" || !node.handoffFrom) continue;
        const src = lookup("gw:" + node.handoffFrom.gatewayId) || lookup(node.handoffFrom.nativeKey);
        if (!src || src === node || !rootSet.has(src)) continue;
        if (!src.supersededBy) src.supersededBy = node;
        if (src.pinnedAt || (src.groupId && src.groupId !== node.groupId)) continue;
        if (activeOrder.has(src.status) || src.hasActiveChild) continue;
        if (handoffNext.has(src) || handoffPrev.has(node)) continue;
        // Avoid cycles: walk forward from node to make sure we do not reach src.
        let cursor = node;
        let cycle = false;
        while (cursor) {
          if (cursor === src) { cycle = true; break; }
          cursor = handoffNext.get(cursor);
        }
        if (cycle) continue;
        handoffNext.set(src, node);
        handoffPrev.set(node, src);
      }
      for (const head of visitedRoots) {
        if (handoffNext.has(head)) continue;
        let prev = handoffPrev.get(head);
        while (prev) {
          prev.isHandoffAncestor = true;
          prev.supersededBy = head;
          head.handoffHistory.push(prev);
          prev = handoffPrev.get(prev);
        }
        if (head.handoffHistory.length) {
          head.handoffExpanded = filters.handoffExpandedOverrides?.get(head.key)
            ?? head.handoffHistory.some((h) => h.containsSelection || (q && !head.matched && h.matched));
        }
      }
    }
    const roots = visitedRoots.filter((node) => !node.isHandoffAncestor);
    const pinned = [], attention = [], recent = [], history = [];
    const duplicates = new Map();
    for (const node of roots) {
      if (node.pinnedAt) { pinned.push(node); continue; }
      if (node.attentionRank < 3) { attention.push(node); continue; }
      if (node.groupId) { groups.get(node.groupId).rows.push(node); continue; }
      if (node.source === "gateway" && filters.groupDuplicates !== false && !archive && !deleted && !node.hasPendingEvent
          && !isActive(node.status) && !(node.hasActiveChild && node.expanded)) {
        const title = (node.item.title || "").trim().toLowerCase().replace(/\s+/g, " ");
        const key = node.item.task_key ? "task:" + node.item.task_key : title.length >= 6 ? "title:" + title : "";
        if (key) {
          node.groupKey = key;
          const main = duplicates.get(key);
          if (main) { main.duplicates.push(node); continue; }
          duplicates.set(key, node);
        }
      }
      recent.push(node);
    }
    for (const node of duplicates.values()) {
      const selected = node.containsSelection || node.duplicates.some((other) => other.containsSelection);
      const override = filters.groupExpanded?.get(node.groupKey);
      node.groupExpanded = override && (!selected || override.selection === activeId) ? override.open : selected;
    }
    attention.sort((a, b) => a.attentionRank - b.attentionRank || latest(a.subtreeUpdatedAt, b.subtreeUpdatedAt));
    pinned.sort((a, b) => latest(a.pinnedAt, b.pinnedAt));
    const namedGroups = organize ? [...groups.values()].filter((g) => g.rows.length ||
      (filters.listMode !== "active" && !q && !filters.provider)) : [];
    return { pinned, attention, namedGroups, recent, history, suppressedPeerErrors };
  }

  // Matches absolute Windows paths (C:/foo/bar.py:12), POSIX paths (/foo/bar.js:5),
  // or relative workspace file paths (gateway/server.py:42, pics/shot.png) with known extensions.
  const FILE_REF_RE = /(?<![A-Za-z0-9_/@.-])((?:[A-Za-z]:[\\/][^\s"'`<>()[\]{}:]+|(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:py|js|cjs|mjs|ts|tsx|jsx|json|md|html|css|toml|yaml|yml|sh|ps1|sql|bsl|xbsl|txt|c|cpp|h|hpp|go|rs|png|jpg|jpeg|gif|webp|bmp|ico|avif|svg|pdf))(?::(\d{1,6}))?)(?![A-Za-z0-9_])/gi;

  function decodeFileTarget(rawTarget, isFileUri) {
    let target = rawTarget;
    if (isFileUri || /%[0-9A-Fa-f]{2}/.test(target)) {
      try {
        target = decodeURIComponent(target);
      } catch (_err) {
        // Leave malformed percent-encoding unchanged.
      }
    }
    return target;
  }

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
      const isFileUri = /^file:\/\/\/?/i.test(href);
      let stripped = href;
      if (isFileUri) {
        stripped = href.replace(/^file:\/\/\/(?=[A-Za-z](?::|%3A)[\\/])/i, "").replace(/^file:\/\//i, "");
      }
      const fileMatch = stripped.match(/^(.+?)(?:#L(\d+)(?:-L?\d+)?|:(\d+))?$/);
      if (fileMatch) {
        const target = decodeFileTarget(fileMatch[1], isFileUri);
        if (!/^[a-z][a-z0-9+.-]*:/i.test(target.replace(/^[A-Za-z]:[\\/]/, ""))) {
          const line = fileMatch[2] || fileMatch[3] || "";
          const lineAttr = line ? ` data-file-line="${escapeAttr(line)}"` : "";
          linkSpans.push(`<button type="button" class="file-link" data-file-path="${escapeAttr(target)}"${lineAttr}>${label}</button>`);
          return `\u0000LINK${idx}\u0000`;
        }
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

  const DRAFT_UUID_WRAP_RE = /(?:\(\s*)?(?:(?:id|ид)\s+сесси[ия]\s+|сесси[яи]\s+)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:\s*\))?/gi;
  const DRAFT_TASK_KEY_RE = /\b[A-Z]{2,10}-[0-9]{1,6}\b/;
  const DRAFT_PATH_RE = /(?:[A-Za-z]:[\\/]|[A-Za-z0-9_.-]+[\\/])(?:[A-Za-z0-9_.\\/-]+[\\/])?([A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8})\b/g;

  function draftTitle(text, maxLen = 64) {
    const raw = String(text || "").replace(/\s+/g, " ").trim();
    if (!raw) return "Новая сессия";
    const taskMatch = raw.match(DRAFT_TASK_KEY_RE);
    const taskKey = taskMatch ? taskMatch[0] : "";
    let cleaned = raw
      .replace(DRAFT_UUID_WRAP_RE, " ")
      .replace(DRAFT_PATH_RE, "$1")
      .replace(/^[#>*\-\s]+/, "")
      .replace(/\(\s*\)/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    if (!cleaned) {
      const uuidMatch = raw.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i);
      cleaned = uuidMatch ? `Сессия ${uuidMatch[0].slice(0, 8)}` : raw;
    }
    if (taskKey && !cleaned.includes(taskKey)) cleaned = `${taskKey}: ${cleaned}`;
    if (cleaned.length <= maxLen) return cleaned;
    const budget = Math.max(12, maxLen - 1);
    const slice = cleaned.slice(0, budget);
    const space = slice.lastIndexOf(" ");
    const cut = (space >= Math.floor(budget * 0.55) ? slice.slice(0, space) : slice).replace(/[,:;.\-–—(\s]+$/, "");
    return (cut || slice.trim()) + "…";
  }

  return {
    PROVIDER_LABELS,
    STATUS_LABELS,
    chatStatus,
    draftTitle,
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
