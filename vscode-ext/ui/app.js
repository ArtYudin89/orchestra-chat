/* Unified chat UI controller (shared by C1 VS Code Webview and C2 Web). */
(function () {
  "use strict";

  const R = window.OrchRender;
  const B = window.OrchBridge;
  const LEGACY_PERMISSION_MODES = [
    { id: "default", label: "Обычный" },
    { id: "plan", label: "План (только чтение)" },
  ];

  const webQuery = new URLSearchParams(window.location?.search || "");
  const bridge = typeof acquireVsCodeApi === "function"
    ? B.createVsCodeBridge(acquireVsCodeApi())
    : B.createWebBridge({
      hostId: webQuery.get("host"),
      taskKey: webQuery.get("task") || "",
      initialSessionId: webQuery.get("session") || "",
      ...window.__ORCH_WEB_CONFIG__,
      onUnavailable: (message) => showHostStatus(message),
    });

  const el = {
    btnSidebar: document.getElementById("btn-sidebar"),
    sidebar: document.getElementById("sidebar"),
    filterCwd: document.getElementById("filter-cwd"),
    filterAll: document.getElementById("filter-all"),
    listAll: document.getElementById("list-all"),
    listActive: document.getElementById("list-active"),
    listNoErrors: document.getElementById("list-no-errors"),
    listArchive: document.getElementById("list-archive"),
    listDeleted: document.getElementById("list-deleted"),
    deletedBar: document.getElementById("deleted-bar"),
    sessionMenu: document.getElementById("session-context-menu"),
    listGroups: document.getElementById("list-groups"),
    historySearch: document.getElementById("history-search"),
    historyProvider: document.getElementById("history-provider"),
    projectFilter: document.getElementById("project-filter"),
    hideSleeping: document.getElementById("hide-sleeping"),
    sessionList: document.getElementById("session-list"),
    selProvider: document.getElementById("sel-provider"),
    selModel: document.getElementById("sel-model"),
    selEffort: document.getElementById("sel-effort"),
    selMode: document.getElementById("sel-mode"),
    selAutoCompact: document.getElementById("sel-auto-compact"),
    compactCustom: document.getElementById("compact-custom"),
    inputAutoCompact: document.getElementById("input-auto-compact"),
    btnAutoCompactSave: document.getElementById("btn-auto-compact-save"),
    btnAutoCompactCancel: document.getElementById("btn-auto-compact-cancel"),
    btnHandoff: document.getElementById("btn-handoff"),
    handoffBar: document.getElementById("handoff-bar"),
    selHandoffProvider: document.getElementById("sel-handoff-provider"),
    selHandoffModel: document.getElementById("sel-handoff-model"),
    selHandoffEffort: document.getElementById("sel-handoff-effort"),
    selHandoffMode: document.getElementById("sel-handoff-mode"),
    btnHandoffGo: document.getElementById("btn-handoff-go"),
    btnHandoffCancel: document.getElementById("btn-handoff-cancel"),
    btnNewChat: document.getElementById("btn-new-chat"),
    btnOpenTab: document.getElementById("btn-open-tab"),
    quotaPills: document.getElementById("quota-pills"),
    btnAllQuotas: document.getElementById("btn-all-quotas"),
    btnRefreshQuotas: document.getElementById("btn-refresh-quotas"),
    connDot: document.getElementById("conn-dot"),
    banner: document.getElementById("banner"),
    historyBar: document.getElementById("history-bar"),
    historyBarLabel: document.getElementById("history-bar-label"),
    btnHistoryResume: document.getElementById("btn-history-resume"),
    btnHistoryHandoff: document.getElementById("btn-history-handoff"),
    metaCwd: document.getElementById("meta-cwd"),
    metaChat: document.getElementById("meta-chat"),
    metaTitle: document.getElementById("meta-title"),
    btnRename: document.getElementById("btn-rename"),
    metaTask: document.getElementById("meta-task"),
    btnEditTask: document.getElementById("btn-edit-task"),
    metaEditor: document.getElementById("meta-editor"),
    metaStatus: document.getElementById("meta-status"),
    metaContext: document.getElementById("meta-context"),
    contextHint: document.getElementById("btn-context-hint"),
    timeline: document.getElementById("timeline"),
    btnScrollBottom: document.getElementById("btn-scroll-bottom"),
    welcome: document.getElementById("welcome"),
    permissionsTray: document.getElementById("permissions-tray"),
    queueTray: document.getElementById("queue-tray"),
    btnNow: document.getElementById("btn-now"),
    attachments: document.getElementById("attachments"),
    inputText: document.getElementById("input-text"),
    btnAttachFile: document.getElementById("btn-attach-file"),
    btnAttachSel: document.getElementById("btn-attach-sel"),
    btnPickFiles: document.getElementById("btn-pick-files"),
    btnStop: document.getElementById("btn-stop"),
    btnSend: document.getElementById("btn-send"),
  };

  const state = {
    view: el,
    secondaryOpen: false,
    openToken: 0,
    bootstrapToken: 0,
    openingId: "",
    workspaceCwd: "",
    taskTrackerUrl: "",
    taskDraft: null,
    filterByCwd: true,
    projectCwd: "",
    projectRequest: 0,
    hideSleeping: false,
    searchRequest: 0,
    searchResults: [],
    searchPending: false,
    searchError: "",
    historyQuery: "",
    historyProviderFilter: "",
    models: [],
    autoRouting: false,
    quotas: null,
    quotaLoading: false,
    quotaVisible: true,
    quotaTimer: null,
    quotaNextAt: 0,
    quotasExpanded: false,
    quotaInfo: [],
    sessions: [],
    globalSessions: null,
    unsubscribeGlobal: null,
    globalAfter: 0,
    globalEpoch: "",
    hosts: [],
    host: null,
    hostTimer: null,
    archiveRows: new Map(),
    folderRead: null,
    archiveCounts: new Map(),
    archivedCount: 0,
    deletedRows: new Map(),
    deletedCounts: new Map(),
    deletedCount: 0,
    listRequest: 0,
    historyRequest: 0,
    listMode: "all",
    noErrors: false,
    editing: null,
    deleteId: "",
    confirmBar: null,
    historyItems: [],
    activePeerRuns: [],
    peerRunSources: { sessions: [], history: [] },
    sessionLinks: new Map(),
    treeExpandedOverrides: new Map(),
    handoffExpandedOverrides: new Map(),
    chatLayout: null,
    collapsedChatGroups: new Set(),
    autoCompactTokens: 0,
    groupExpanded: new Map(),
    groupSelectionIds: new Set(),
    renderedSelection: "",
    groupDuplicates: true,
    contextStats: null,
    retrying: false,
    retryButton: null,
    sessionError: "",
    reviewMessageId: null,
    reviewPending: false,
    refusalFallback: null,
    historySupported: true,
    historyIndexing: false,
    historyFollowups: 0,
    historyTimer: null,
    activeSession: null,
    savingSettings: new Set(),
    previewHistory: null,
    messages: [],
    queuedMessages: [],
    streamingMsg: null,
    streamingEl: null,
    streamFrame: null,
    turnError: "",
    pendingPermissions: new Map(),
    attachments: [],
    pendingDraftKey: "",
    unsubscribeStream: null,
    lastEventId: 0,
    searchTimer: null,
  };
  const byId = (id) => document.getElementById(id);
  const shell = byId("shell");
  const webMode = bridge.kind === "web";
  const remoteInVsCode = () => bridge.kind === "vscode" && state.host?.local === false;
  const designEnabled = () => bridge.kind === "vscode" && !remoteInVsCode();
  const design = { available: false, running: false, busy: false, capture: null, next: null, seen: "" };
  const webDrafts = new Map();
  const splitToggle = byId("btn-split-view");
  const tabsModeButton = byId("btn-tabs-mode");
  const navigatorNotice = byId("navigator-notice");
  const btnSidebarFilters = byId("btn-sidebar-filters");
  const sidebarExtraFilters = byId("sidebar-extra-filters");
  const tabs = { view: "board", enabled: false, selected: {}, reported: "" };
  const secondaryPane = byId("secondary-pane");
  const splitResizer = byId("split-resizer");
  const worktreeChoice = byId("new-worktree");
  const raceButton = byId("btn-race");
  const raceDialog = byId("race-dialog");
  const diffDialog = byId("diff-dialog");
  const removeDialog = byId("worktree-remove-dialog");
  const reviews = new Map();
  let draftGit = null;
  let raceDraft = null;
  let activeReview = null;
  let removal = null;
  const secondary = { view: {
    timeline: byId("secondary-timeline"), welcome: byId("secondary-welcome"),
    btnScrollBottom: byId("btn-secondary-scroll-bottom"), banner: byId("secondary-banner"),
    deletedBar: byId("secondary-deleted-bar"),
    permissionsTray: byId("secondary-permissions-tray"), queueTray: byId("secondary-queue-tray"),
    inputText: byId("secondary-input"), btnSend: byId("btn-secondary-send"), attachments: byId("secondary-attachments"),
    settingsBar: byId("secondary-settings"), selModel: byId("sel-secondary-model"),
    selEffort: byId("sel-secondary-effort"), selMode: byId("sel-secondary-mode"),
  } };
  // Both panes use the same conversation operations. Keep the secondary fields on
  // the UI state and give those operations the same field names for either pane.
  const secondaryFields = {
    activeSession: "secondarySession", previewHistory: "secondaryPreviewHistory",
    messages: "secondaryMessages", streamingMsg: "secondaryStreamingMsg", streamingEl: "secondaryStreamingEl",
    pendingPermissions: "secondaryPendingPermissions", lastEventId: "secondaryLastEventId",
    openToken: "secondaryOpenToken", unsubscribeStream: "secondaryUnsubscribeStream",
  };
  for (const key of ["openingId", "streamFrame", "queuedMessages", "turnError", "sessionError",
    "pendingDraftKey", "contextStats", "retryButton", "retrying", "attachments", "refusalFallback",
    "reviewMessageId", "reviewPending"]) {
    secondaryFields[key] = "secondary" + key[0].toUpperCase() + key.slice(1);
  }
  for (const [key, field] of Object.entries(secondaryFields)) {
    const initial = state[key];
    state[field] = initial instanceof Map ? new Map() : Array.isArray(initial) ? [] : initial;
    Object.defineProperty(secondary, key, {
      get: () => state[field], set: (value) => { state[field] = value; },
    });
  }

  const narrowPanel = window.matchMedia?.("(max-width: 599px)");
  const peerModes = { review: "проверка", task: "подзадача", consult: "согласование" };
  const taskKeyPattern = /^(?:[A-Z]{2,10}|[A-Z0-9]{1,6})-[0-9]{1,6}$/;

  function genUuid() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return `id_${Date.now()}_${Math.random().toString(16).slice(2, 10)}`;
  }

  function formatLocalTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return String(iso).slice(11, 19);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function formatShortDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return "";
    return d.toLocaleString([], { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  }

  const bannerTimers = new WeakMap();

  function showBanner(text, isError, chat = state, hideAfterMs = 0) {
    const inNavigator = navigatorOnly() && chat === state && navigatorNotice;
    const banner = inNavigator ? navigatorNotice : chat.view.banner;
    if (bannerTimers.has(banner)) {
      clearTimeout(bannerTimers.get(banner));
      bannerTimers.delete(banner);
    }
    if (text && hideAfterMs) {
      bannerTimers.set(banner, setTimeout(() => {
        bannerTimers.delete(banner);
        banner.hidden = true;
        banner.textContent = "";
      }, hideAfterMs));
    }
    if (inNavigator) {
      banner.textContent = text || "";
      banner.hidden = !text;
      banner.classList.toggle("error", Boolean(text && isError));
      return;
    }
    if (!text) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.hidden = false;
    banner.className = isError ? "banner error" : "banner";
    banner.textContent = text;
    if (isError && canRetry(chat)) banner.appendChild(retryButton(chat));
    if (canReviewCodex(chat)) {
      const label = "Проверить решение в Antigravity Gemini";
      const button = rowButton("btn small review-codex", label, "Отправить последний ответ Codex в отдельный чат Gemini",
        () => reviewCodex(chat, button));
      button.disabled = chat.reviewPending;
      if (chat.reviewPending) button.textContent = "Запускается проверка…";
      banner.appendChild(button);
    }
    updateDismissButton(chat);
  }

  function showHostStatus(message = "", reconnect = false) {
    if (!webMode && !state.hosts.length) return;
    const status = byId("web-host-status");
    status.textContent = message;
    status.hidden = !message;
    byId("btn-host-retry").hidden = !reconnect;
  }

  function mobileChats() {
    return webMode && window.matchMedia?.("(max-width: 760px)").matches;
  }

  function showMobileChat(open) {
    if (webMode) shell.classList.toggle("web-show-chat", open);
  }

  function hostKey(id, host = state.host) {
    return `${host?.host_id || ""}:${id}`;
  }

  function webDraftId(chat) {
    return hostKey(selectedId(chat) || (chat.previewHistory ?
      `history:${chat.previewHistory.provider}:${chat.previewHistory.native_id}` : "new"));
  }

  function saveWebDraft(chat) {
    if (!webMode && !state.host) return;
    const value = draft(chat);
    if (value.text || value.attachments.length) webDrafts.set(webDraftId(chat), value);
    else webDrafts.delete(webDraftId(chat));
  }

  function restoreWebDraft(chat) {
    if (!webMode && !state.host) return;
    const id = webDraftId(chat);
    restoreDraft(chat, webDrafts.get(id) || { text: "", attachments: [], key: "" });
    webDrafts.delete(id);
  }

  // Banner of an opened or reconnected chat. A reroute notice replaces the filter error it explains.
  function showSessionBanner(chat) {
    const failed = chat.activeSession?.status === "error";
    if (failed && chat.refusalFallback) return showRefusalFallback(chat.refusalFallback, chat);
    const error = failed && chat.sessionError;
    showBanner(error || (canReviewCodex(chat) ? "Ход Codex завершён." : ""), Boolean(error), chat);
  }

  function canReviewCodex(chat) {
    const session = chat.activeSession;
    return chat.reviewMessageId && session?.provider === "codex" && session.status === "idle" && !session.deleted_at;
  }

  async function reviewCodex(chat, button) {
    if (!canReviewCodex(chat) || chat.reviewPending) return;
    const token = chat.openToken;
    chat.reviewPending = button.disabled = true;
    button.textContent = "Запускается проверка…";
    try {
      const { session } = await bridge.request("POST", sessionPath(chat.activeSession.id) + "/review",
        { message_id: chat.reviewMessageId });
      if (token !== chat.openToken) return;
      chat.reviewPending = false;
      if (tabs.enabled || tabs.view === "session") {
        showSessionBanner(chat);
        return openInTab(session, session.id);
      }
      await openSession(session.id, chat);
    } catch (err) {
      if (token === chat.openToken) {
        chat.reviewPending = false;
        showBanner(`Не удалось запустить проверку: ${err.message}`, true, chat);
      }
    }
  }

  function showRefusalFallback(payload, chat) {
    const targetId = typeof payload.session_id === "string" ? payload.session_id : "";
    showBanner(payload.message || "Ход остановлен фильтром безопасности.", !targetId && !payload.target_removed, chat);
    if (targetId) {
      const label = `Открыть чат ${R.PROVIDER_LABELS[payload.provider] || payload.provider || ""}`.trim();
      chat.view.banner.appendChild(rowButton("btn small refusal-fallback", label,
        "Перейти в связанный чат, где запрос повторён автоматически", () => openSession(targetId, chat)));
    }
  }

  function updateDismissButton(chat) {
    const session = chat.activeSession;
    const banner = chat.view.banner;
    const button = banner.querySelector?.(".dismiss-attention");
    if (banner.hidden || banner.className !== "banner error" || session?.status !== "error"
        || session.archived || session.deleted_at || R.attentionDismissed(session)
        || state.sessionTree?.suppressedPeerErrors.has(session.id)) {
      button?.remove();
    } else if (!button) {
      banner.appendChild(rowButton("btn small ghost dismiss-attention", "Не требует внимания", "Не требует внимания",
        () => patchMetadata(session.id, { attention_dismissed: true })));
    }
  }

  function canRetry(chat = state) {
    // After a reroute the request lives on in the linked chat; a retry would only hit the filter again.
    return chat.activeSession?.status === "error" && !chat.activeSession.deleted_at && !worktreeRemoved(chat.activeSession) &&
      !chat.retrying && chat.messages.some((m) => m.role === "user") &&
      !(chat.refusalFallback && (chat.refusalFallback.session_id || chat.refusalFallback.target_removed));
  }

  function retryButton(chat = state) {
    return rowButton("btn small retry-btn", "Повторить", "Повторить", () => {
      if (canRetry(chat)) return sendMessage(false, chat.messages.findLast((m) => m.role === "user"), chat);
    });
  }

  function setConnDot(tone, title) {
    el.connDot.className = `conn-dot ${tone}`;
    el.connDot.title = title;
  }

  function isSessionBusy(chat = state) {
    const st = chat.activeSession && chat.activeSession.status;
    return st === "working" || st === "awaiting_permission" || st === "starting";
  }

  function updateControls() {
    const busy = isSessionBusy();
    const deleted = Boolean(state.activeSession?.deleted_at);
    const copyRemoved = worktreeRemoved(state.activeSession);
    updateWorktreeControls();
    renderWorktreeHeader(state);
    renderDeletedBar(state);
    updateDismissButton(state);
    if (state.retryButton) state.retryButton.hidden = !canRetry() || state.messages.at(-1)?.role !== "system";
    const bannerRetry = el.banner.querySelector?.(".retry-btn");
    if (bannerRetry) bannerRetry.hidden = !canRetry();
    const saving = state.activeSession && state.savingSettings.has(hostKey(state.activeSession.id));
    const inPreview = Boolean(state.previewHistory && !state.activeSession);
    el.btnStop.hidden = !busy;
    el.btnSend.disabled = deleted || copyRemoved || inPreview || Boolean(saving) || Boolean(state.openingId);
    el.btnSend.textContent = busy ? "В очередь" : "Отправить";
    el.btnNow.hidden = !busy;
    el.inputText.disabled = deleted || copyRemoved || inPreview || Boolean(state.openingId);
    byId("btn-attach-menu").disabled = deleted || copyRemoved;
    el.selProvider.disabled = Boolean(state.activeSession);
    el.selModel.disabled = busy || Boolean(saving) || el.selProvider.value === "auto";
    el.selEffort.disabled = busy || Boolean(saving) || el.selProvider.value === "auto" || (el.selEffort.children.length === 1 && !el.selEffort.value);
    el.selMode.disabled = busy || Boolean(saving) || !el.selMode.children.length;

    el.btnHandoff.hidden = !state.activeSession || deleted || copyRemoved || busy || state.messages.length === 0;
    if (el.btnHandoff.hidden) {
      el.handoffBar.hidden = true;
    }

    if (inPreview) {
      const item = state.previewHistory;
      const source = item.profile || item.provider;
      const pLabel = R.PROVIDER_LABELS[source] || source;
      const target = el.selProvider.value;
      const curLabel = targetModelLabel();
      el.historyBar.hidden = false;
      el.historyBarLabel.textContent = `Прошлый чат (${pLabel}): ${item.title || item.short_id} · ${R.historySettingsLabel(item)}`;
      el.btnHistoryResume.hidden = Boolean(item.requires_context_transfer);
      el.btnHistoryResume.textContent = `Продолжить (${pLabel})`;
      el.btnHistoryHandoff.hidden = !item.requires_context_transfer && target === source;
      el.btnHistoryHandoff.textContent = item.requires_context_transfer
        ? `Перенести контекст в ${curLabel}` : `Передать в ${curLabel}`;
      el.metaStatus.textContent = "просмотр истории";
      el.metaCwd.textContent = state.previewHistory.cwd || state.workspaceCwd || "—";
    } else {
      el.historyBar.hidden = true;
      const status = (state.activeSession && state.activeSession.status) || "idle";
      el.metaStatus.textContent = R.STATUS_LABELS[status] || status;
      el.metaCwd.textContent = (state.activeSession && state.activeSession.cwd) || state.workspaceCwd || "—";
    }

    const prov = el.selProvider.value || "";
    const provLabel = prov === "auto" ? "Авто" : (R.PROVIDER_LABELS[prov] || prov || "—");
    const minQuota = computeMinQuotaLabel();
    const counts = { waiting: 0, working: 0 };
    for (const s of state.globalSessions?.values() || state.sessions) {
      if (s.archived || s.deleted_at || R.attentionDismissed(s)) continue;
      if (s.status === "awaiting_permission") counts.waiting++;
      if (s.status === "working" || s.status === "starting") counts.working++;
    }
    bridge.notifyStatus(`Оркестр: ${provLabel} · ждут: ${counts.waiting} · работают: ${counts.working}${minQuota ? " · " + minQuota : ""}`);
    updateMeta();
    updateQuotaVisibility();
    if (state.secondaryOpen) refreshChatControls(secondary);
    updateSessionTab();
  }

  function navigatorOnly() {
    return tabs.view === "sidebar" && tabs.enabled;
  }

  function setTabsMode(enabled) {
    tabs.enabled = Boolean(enabled);
    if (tabsModeButton) tabsModeButton.setAttribute("aria-pressed", String(tabs.enabled));
    shell.classList.toggle("tab-navigator", navigatorOnly());
    if (navigatorNotice) navigatorNotice.hidden = true;
    updateHeaderChrome();
    if (tabs.view === "sidebar") renderSessionList();
  }

  function tabSelection() {
    if (navigatorOnly()) return (tabs.selected.hostId || "") === (remoteInVsCode() ? state.host.host_id : "") ? tabs.selected : {};
    return { sessionId: state.openingId || state.activeSession?.id,
      historyKey: state.previewHistory && R.nativeKey(state.previewHistory.provider, state.previewHistory.native_id) };
  }

  function tabStatus(status) {
    return status && R.chatStatus(status).tone === "stopped" ? "stopped" : status;
  }

  function openInTab(item, sessionId) {
    const historyKey = item && R.nativeKey(item.provider, item.native_id || item.native_session_id);
    const status = item?.status || item?.live_status || (item && !sessionId ? "idle" : "");
    return bridge.openInNewTab(sessionId || "", historyKey || "", item?.title || "", tabStatus(status))
      .catch((err) => showBanner(`Не удалось открыть вкладку: ${err.message}`, true));
  }

  function opensSeparateTab(sessionId, historyKey) {
    if (navigatorOnly()) return true;
    const currentId = selectedId(state);
    if (tabs.view !== "session") return tabs.enabled && (!currentId || currentId !== sessionId);
    if (currentId) return currentId !== sessionId;
    const preview = state.previewHistory;
    if (preview) return !(sessionId && preview.gateway_session_id === sessionId) &&
      R.nativeKey(preview.provider, preview.native_id) !== historyKey;
    return Boolean(bridge.getState().sessionTab?.hasDraft);
  }

  function updateSessionTab() {
    if (tabs.view !== "session" || typeof bridge.reportTabSession !== "function") return;
    const session = state.activeSession;
    const item = session || state.previewHistory;
    const previous = bridge.getState().sessionTab;
    if (!previous || (!item && (state.openingId || previous.sessionId || previous.historyKey))) return;
    const status = session?.status || (state.previewHistory
      ? state.previewHistory.status || state.previewHistory.live_status || "idle" : "");
    const target = { sessionId: session?.id || "", status: tabStatus(status),
      historyKey: item ? R.nativeKey(item.provider, item.native_id || item.native_session_id) : "",
      title: item?.title || "", hostId: state.host ? (state.host.local ? "" : state.host.host_id) : previous.hostId || "" };
    if (!item && (el.inputText.value || state.attachments.length)) target.hasDraft = true;
    const serialized = JSON.stringify(target);
    if (serialized === tabs.reported) return;
    tabs.reported = serialized;
    bridge.reportTabSession(target, session?.last_event_id, state.streamEpoch || undefined);
  }

  function newChat() {
    return tabs.enabled || tabs.view === "session" ? openInTab() : createNewSessionDraft();
  }

  function targetModelLabel() {
    const option = Array.from(el.selModel.children).find((m) => m.value === el.selModel.value);
    return option?.textContent || R.PROVIDER_LABELS[el.selProvider.value] || "выбранную модель";
  }

  function updateContextStats(session, chat = state) {
    if (session.context_chars == null && session.context_tokens == null) return;
    chat.contextStats = { chars: session.context_chars || 0, tokens_exact: session.context_tokens || 0,
      tokens_est: session.context_tokens_est ?? Math.round((session.context_chars || 0) / 3.5),
      messages: session.message_count || 0, turns: session.turn_count || 0 };
  }

  function updateMeta() {
    const s = state.activeSession;
    const stats = state.contextStats;
    const indicator = R.formatContextIndicator(stats, s?.provider, state.quotas, state.models);
    el.metaContext.hidden = !indicator.text;
    el.metaContext.className = "pill context-badge " + indicator.tone;
    el.metaContext.textContent = indicator.text;
    const compactNote = state.autoCompactTokens > 0 ? ` · автосжатие: ${Math.round(state.autoCompactTokens / 1000)}k` : "";
    el.metaContext.title = stats ? `Символов: ${stats.chars} · сообщений: ${stats.messages} · ходов: ${stats.turns}${compactNote}` : "";
    el.contextHint.hidden = !s || Boolean(s.deleted_at) || !indicator.hint;
    el.contextHint.disabled = isSessionBusy();
    el.contextHint.textContent = indicator.hint;
    el.metaChat.hidden = !s;
    if (!s) return;
    el.metaTitle.textContent = s.title || "Без названия";
    el.metaTitle.title = el.metaTitle.textContent;
    el.metaTask.textContent = s.task_key || "";
    el.metaTask.hidden = !taskKeyPattern.test(s.task_key || "");
    if (!el.metaTask.hidden && state.taskTrackerUrl) {
      el.metaTask.href = taskUrl(s.task_key);
      el.metaTask.setAttribute("role", "link");
    } else {
      el.metaTask.removeAttribute("href");
      el.metaTask.setAttribute("role", "button");
    }
    el.metaTask.tabIndex = el.metaTask.hidden ? -1 : 0;
    el.btnEditTask.textContent = s.task_key ? "✎" : "+ задача";
  }

  function computeMinQuotaLabel() {
    if (!state.quotas || !Array.isArray(state.quotas.providers)) return "";
    const pills = state.quotas.providers.flatMap(R.summarizeQuotaPills).filter((p) => p.minRemaining !== null);
    if (!pills.length) return "";
    const low = pills.reduce((a, b) => (b.minRemaining < a.minRemaining ? b : a), pills[0]);
    return `${low.label} ${R.formatPct(low.minRemaining)}`;
  }

  function renderModels() {
    const prevProv = el.selProvider.value;
    el.selProvider.innerHTML = "";
    el.selHandoffProvider.innerHTML = "";
    const hasAnyAvailable = state.models.some((m) => m.supported && m.available);
    if (state.autoRouting && hasAnyAvailable) {
      const autoOpt = document.createElement("option");
      autoOpt.value = "auto";
      autoOpt.textContent = "Авто (умный выбор)";
      el.selProvider.appendChild(autoOpt);
    }
    for (const item of state.models) {
      const suffix = !item.supported ? " (не подключён)" : (item.busy ? " · занят" : (!item.available ? " · нет CLI" : ""));
      const text = `${item.label || R.PROVIDER_LABELS[item.provider] || item.provider}${suffix}`;

      const opt = document.createElement("option");
      opt.value = item.provider;
      opt.textContent = text;
      opt.disabled = !item.supported || !item.available;
      el.selProvider.appendChild(opt);

      if (item.supported && item.available) {
        const hOpt = document.createElement("option");
        hOpt.value = item.provider;
        hOpt.textContent = item.label || R.PROVIDER_LABELS[item.provider] || item.provider;
        el.selHandoffProvider.appendChild(hOpt);
      }
    }
    const targetProv = (state.activeSession && state.activeSession.provider)
      || (prevProv === "auto" && state.autoRouting && hasAnyAvailable ? "auto" : "")
      || (state.models.some((m) => m.provider === prevProv && m.supported && m.available) ? prevProv : "")
      || (state.previewHistory && historyTarget(state.previewHistory))
      || (state.autoRouting && hasAnyAvailable ? "auto" : "")
      || (state.models.find((m) => m.supported && m.available) || {}).provider
      || "";
    if (targetProv) {
      el.selProvider.value = targetProv;
    }
    renderModelAndEffortOptions();
    renderPermissionModes(state.activeSession?.mode || (targetProv === prevProv ? el.selMode.value : modeForOtherChat()));
    renderHandoffModelOptions();
    if (secondary.activeSession) renderSecondarySettings();
  }

  function updateSelectTitle(selectEl, fallback) {
    const selected = Array.from(selectEl.children).find((option) => option.value === selectEl.value);
    selectEl.title = selected?.title || fallback;
  }

  function defaultPermissionMode(provider) {
    const entry = state.models.find((item) => item.provider === provider);
    const modes = entry?.permission_modes?.length ? entry.permission_modes : LEGACY_PERMISSION_MODES;
    if (modes.some((item) => item.id === entry?.default_mode)) return entry.default_mode;
    return modes.some((item) => item.id === "default") ? "default" : (modes[0]?.id || "");
  }

  function fillPermissionModes(selectEl, provider, mode, fallbackTitle = "Режим разрешений") {
    if (!selectEl) return;
    const entry = state.models.find((item) => item.provider === provider);
    const modes = entry?.permission_modes?.length ? entry.permission_modes : LEGACY_PERMISSION_MODES;
    selectEl.replaceChildren();
    for (const item of modes) {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = item.label;
      option.title = item.description || "";
      selectEl.appendChild(option);
    }
    selectEl.value = mode && modes.some((item) => item.id === mode) ? mode : defaultPermissionMode(provider);
    updateSelectTitle(selectEl, fallbackTitle);
  }

  function renderPermissionModes(mode) {
    fillPermissionModes(el.selMode, el.selProvider.value, mode, "Режим разрешений");
  }

  function updatePermissionModeTitle() {
    updateSelectTitle(el.selMode, "Режим разрешений");
  }

  function modeForOtherChat(provider = el.selProvider.value) {
    return el.selMode.value === "plan" ? "plan" : defaultPermissionMode(provider);
  }

  function fillModelList(selectEl, provider, savedModel) {
    const entry = state.models.find((m) => m.provider === provider);
    const list = (entry && Array.isArray(entry.models) && entry.models.length)
      ? entry.models
      : (entry && entry.default_model ? [{ id: entry.default_model, efforts: [entry.default_effort || "high"] }] : []);
    selectEl.innerHTML = "";
    for (const m of list) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label || m.id;
      selectEl.appendChild(opt);
    }
    if (savedModel && !list.some((m) => m.id === savedModel)) {
      const opt = document.createElement("option");
      opt.value = savedModel;
      opt.textContent = savedModel;
      selectEl.appendChild(opt);
    }
    const desiredModel = savedModel || (entry && entry.default_model);
    if (desiredModel && (savedModel || list.some((m) => m.id === desiredModel))) {
      selectEl.value = desiredModel;
    }
    return { entry, list };
  }

  function fillEffortList(selectEl, prov, modelId, preferred, saved) {
    const entry = state.models.find((m) => m.provider === prov);
    const models = entry && Array.isArray(entry.models) ? entry.models : [];
    const savedModel = saved && saved.model === modelId;
    const modelObj = models.find((m) => m.id === modelId)
      || (savedModel && prov === "claude" && models.find((m) => m.id === entry?.default_model));
    const efforts = [...(modelObj?.efforts || [])];
    if (savedModel && saved.effort && !efforts.includes(saved.effort)) efforts.push(saved.effort);
    if (!efforts.length || (savedModel && !saved.effort)) efforts.unshift("");

    selectEl.innerHTML = "";
    for (const ef of efforts) {
      const opt = document.createElement("option");
      opt.value = ef;
      opt.textContent = ef || (modelObj?.label ? "—" : "по умолч. CLI");
      selectEl.appendChild(opt);
    }
    selectEl.value = [preferred, entry && entry.default_effort, "high"].find((level) => efforts.includes(level))
      || efforts[0];
  }

  function renderModelAndEffortOptions() {
    const prov = el.selProvider.value;
    if (prov === "auto") {
      el.selModel.innerHTML = "";
      const mOpt = document.createElement("option");
      mOpt.value = "";
      mOpt.textContent = "Авто по задаче";
      el.selModel.appendChild(mOpt);
      el.selEffort.innerHTML = "";
      const eOpt = document.createElement("option");
      eOpt.value = "";
      eOpt.textContent = "Авто";
      el.selEffort.appendChild(eOpt);
      return;
    }
    const saved = selectedSettings(prov);
    fillModelList(el.selModel, prov, saved?.model || "");
    renderEffortOptions(saved?.model ? saved.effort ?? "" : undefined);
  }

  function selectedSettings(provider) {
    if (state.activeSession?.provider === provider) return state.activeSession;
    const item = state.previewHistory;
    return item && (item.profile || item.provider) === provider ? item : null;
  }

  function historyTarget(item) {
    const candidates = item.requires_context_transfer ? ["codex", "claude"] : [item.profile || item.provider];
    return candidates.find((provider) => state.models.some((m) => m.provider === provider && m.available));
  }

  function renderHandoffModelOptions(preferredMode) {
    const prov = el.selHandoffProvider.value;
    fillModelList(el.selHandoffModel, prov, "");
    renderHandoffEffortOptions();
    renderHandoffModeOptions(preferredMode);
  }

  function renderHandoffEffortOptions(preferred) {
    if (!el.selHandoffEffort) return;
    const prov = el.selHandoffProvider.value;
    const modelId = el.selHandoffModel.value;
    fillEffortList(el.selHandoffEffort, prov, modelId, preferred, null);
    el.selHandoffEffort.disabled = el.selHandoffEffort.children.length === 1 && !el.selHandoffEffort.value;
  }

  function renderHandoffModeOptions(preferred) {
    if (!el.selHandoffMode) return;
    fillPermissionModes(el.selHandoffMode, el.selHandoffProvider.value, preferred ?? modeForOtherChat(el.selHandoffProvider.value), "Режим разрешений целевого чата");
    el.selHandoffMode.disabled = !el.selHandoffMode.children.length;
  }

  function renderEffortOptions(preferred) {
    const prov = el.selProvider.value;
    fillEffortList(el.selEffort, prov, el.selModel.value, preferred, selectedSettings(prov));
  }

  function renderSecondarySettings() {
    if (!secondary.view.settingsBar) return;
    const session = secondary.activeSession;
    secondary.view.settingsBar.hidden = !session;
    if (!session) return;
    fillModelList(secondary.view.selModel, session.provider, session.model || "");
    fillEffortList(secondary.view.selEffort, session.provider, secondary.view.selModel.value, session.model ? session.effort ?? "" : undefined, session);
    fillPermissionModes(secondary.view.selMode, session.provider, session.mode || defaultPermissionMode(session.provider), "Режим разрешений второго чата");
    updateSecondarySettingsState();
  }

  function updateSecondarySettingsState() {
    if (!secondary.view.settingsBar) return;
    const session = secondary.activeSession;
    secondary.view.settingsBar.hidden = !session;
    if (!session) return;
    const busy = isSessionBusy(secondary);
    const deleted = Boolean(session.deleted_at);
    const saving = state.savingSettings.has(hostKey(session.id));
    const disabled = deleted || busy || saving;
    secondary.view.selModel.disabled = disabled;
    secondary.view.selEffort.disabled = disabled || (secondary.view.selEffort.children.length === 1 && !secondary.view.selEffort.value);
    secondary.view.selMode.disabled = disabled || !secondary.view.selMode.children.length;
    const busyHint = "Остановите или дождитесь завершения хода, чтобы изменить параметр";
    secondary.view.selModel.title = busy ? busyHint : "Модель второго чата";
    secondary.view.selEffort.title = busy ? busyHint : "Усилие второго чата";
    if (busy) secondary.view.selMode.title = busyHint;
    else updateSelectTitle(secondary.view.selMode, "Режим разрешений второго чата");
  }

  function renderQuotas() {
    el.quotaPills.innerHTML = "";
    const collecting = Boolean(state.quotas && state.quotas.collecting);
    if (el.btnRefreshQuotas) {
      el.btnRefreshQuotas.disabled = collecting || state.quotaLoading;
      if (el.btnRefreshQuotas.classList) {
        el.btnRefreshQuotas.classList.toggle("spinning", collecting);
      }
      el.btnRefreshQuotas.title = collecting
        ? "Идёт обновление квот…"
        : "Обновить квоты (не чаще 60 с)";
    }
    const providers = (state.quotas && Array.isArray(state.quotas.providers)) ? state.quotas.providers : [];
    state.quotaInfo = providers.flatMap(R.summarizeQuotaPills);
    el.btnAllQuotas.hidden = true;
    if (!providers.length) {
      const sp = document.createElement("span");
      sp.className = "pill muted";
      sp.textContent = collecting ? "Квоты: обновляю…" : "Квоты: нет данных";
      el.quotaPills.appendChild(sp);
      updateMeta();
      return;
    }
    for (const info of state.quotaInfo) {
      const sp = document.createElement("span");
      sp.className = `pill ${info.tone}`;
      sp.textContent = info.text;
      sp.title = info.tooltip;
      el.quotaPills.appendChild(sp);
    }
    if (collecting) {
      const sp = document.createElement("span");
      sp.className = "pill muted";
      sp.textContent = "Обновляю…";
      el.quotaPills.appendChild(sp);
    }
    updateControls();
  }

  function updateQuotaVisibility() {
    const pills = state.quotaInfo;
    const compact = R.compactQuotaPills(pills, el.selProvider.value, el.selModel.value);
    const collapsible = Boolean(narrowPanel?.matches && pills.length > compact.size);
    el.btnAllQuotas.hidden = !collapsible;
    el.btnAllQuotas.textContent = state.quotasExpanded ? "Свернуть ▴" : "Все квоты ▾";
    el.btnAllQuotas.setAttribute("aria-expanded", String(state.quotasExpanded));
    pills.forEach((info, i) => {
      el.quotaPills.children[i].hidden = collapsible && !state.quotasExpanded && !compact.has(info);
    });
  }

  function byUpdated(a, b) {
    return (b.updated_at || "").localeCompare(a.updated_at || "");
  }

  function rowButton(className, text, title, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = className;
    button.textContent = text;
    button.title = title;
    button.setAttribute("aria-label", title);
    button.addEventListener("click", (ev) => {
      ev.stopPropagation();
      return action(ev);
    });
    return button;
  }

  function resetDelete() {
    if (!state.deleteId) return;
    if (state.confirmBar) state.confirmBar.view.deletedBar.dataset.contents = "";
    state.deleteId = "";
    state.confirmBar = null;
    for (const host of [el.sessionList, el.deletedBar, secondary.view.deletedBar]) host.querySelector(".session-confirm")?.remove();
  }

  function daysRemaining(session) {
    return Math.max(0, Math.ceil((Date.parse(session.deleted_at) - Date.now()) / 86400000 + 30));
  }

  function confirmation(session) {
    const permanent = Boolean(session.deleted_at);
    const block = document.createElement("div");
    block.className = "session-confirm";
    block.addEventListener("click", (ev) => ev.stopPropagation());
    const question = document.createElement("span");
    question.textContent = session.deleted_at ? "Удалить навсегда?" : "В «Удалённые» (хранятся 30 дн.)?";
    block.appendChild(question);
    const yes = rowButton("btn small danger", "Да", "Да", () => {
      resetDelete();
      return deleteSession(session.id, permanent);
    });
    const no = rowButton("btn small ghost", "Нет", "Нет", resetDelete);
    yes.dataset.confirm = "yes";
    no.dataset.confirm = "no";
    block.appendChild(yes);
    block.appendChild(no);
    return block;
  }

  function askDelete(session, chat = null) {
    resetDelete();
    state.deleteId = session.id;
    state.confirmBar = chat;
    if (chat) renderDeletedBar(chat);
    else renderSessionList();
    const host = chat ? chat.view.deletedBar : el.sessionList;
    host.querySelector(".session-confirm .ghost")?.focus();
  }

  function renderDeletedBar(chat) {
    const session = chat.activeSession;
    const bar = chat.view.deletedBar;
    bar.hidden = !session?.deleted_at;
    if (bar.hidden) { bar.dataset.contents = ""; return; }
    const remaining = daysRemaining(session);
    const confirming = state.deleteId === session.id && state.confirmBar === chat;
    const contents = session.id + "|" + remaining + "|" + confirming;
    if (bar.dataset.contents === contents) return;
    bar.dataset.contents = contents;
    const label = document.createElement("span");
    label.textContent = `Чат в «Удалённых» (осталось ${remaining} дн.)`;
    bar.replaceChildren(label, rowButton("btn small", "Восстановить", "Восстановить", () => restoreSession(session.id)),
      rowButton("btn small ghost", "Удалить навсегда", "Удалить навсегда", () => askDelete(session, chat)));
    if (confirming) bar.appendChild(confirmation(session));
  }

  function applyGatewaySettings(settings) {
    if (!settings || typeof settings !== "object") return;
    const raw = Number(settings.auto_compact_tokens);
    state.autoCompactTokens = Number.isInteger(raw) && raw >= 0 ? raw : 0;
    renderAutoCompactSetting();
    updateMeta();
  }

  const AUTO_COMPACT_PRESETS = [0, 120000, 200000, 300000, 350000, 500000];

  function renderAutoCompactSetting() {
    if (!el.selAutoCompact) return;
    const current = state.autoCompactTokens || 0;
    const values = AUTO_COMPACT_PRESETS.includes(current)
      ? AUTO_COMPACT_PRESETS
      : [...AUTO_COMPACT_PRESETS, current].sort((a, b) => a - b);
    el.selAutoCompact.innerHTML = "";
    for (const tokens of values) {
      const opt = document.createElement("option");
      opt.value = String(tokens);
      opt.textContent = tokens === 0 ? "Выкл" : `${Math.round(tokens / 1000)}k`;
      el.selAutoCompact.appendChild(opt);
    }
    const customOpt = document.createElement("option");
    customOpt.value = "custom";
    customOpt.textContent = "Своё…";
    el.selAutoCompact.appendChild(customOpt);
    el.selAutoCompact.value = String(current);
    if (el.compactCustom) el.compactCustom.hidden = true;
  }

  async function loadSettings() {
    try {
      applyGatewaySettings(await bridge.request("GET", "/api/settings"));
    } catch (error) {
      if (error.status !== 404) throw error;
    }
  }

  async function saveAutoCompactTokens(tokens) {
    try {
      applyGatewaySettings(await bridge.request("PATCH", "/api/settings", { auto_compact_tokens: tokens }));
    } catch (error) {
      showBanner(error.message || "Не удалось сохранить порог автосжатия.", true);
      renderAutoCompactSetting();
    }
  }

  function acceptChatLayout(layout) {
    if (Number.isInteger(layout?.revision) && layout.revision > (state.chatLayout?.revision ?? -1)) {
      state.chatLayout = layout;
      return true;
    }
    return false;
  }

  async function loadChatLayout() {
    try {
      if (acceptChatLayout(await bridge.request("GET", "/api/chat-layout"))) renderSessionList();
    } catch (error) {
      if (error.status !== 404) throw error;
    }
  }

  async function changeChatLayout(method, path, data, errorLabel) {
    try {
      if (acceptChatLayout(await bridge.request(method, path, data))) renderSessionList();
      return true;
    } catch (error) {
      if (errorLabel && typeof errorLabel === "object") errorLabel.textContent = error.message;
      else showBanner(error.message || errorLabel || "Не удалось обновить список чатов.", true);
      return false;
    }
  }

  function addSessionMenuAction(label, run, dangerous = false) {
    const button = rowButton(dangerous ? "danger" : "", label, label, () => {
      closeSessionMenu(true);
      return run();
    });
    button.setAttribute("role", "menuitem");
    el.sessionMenu.appendChild(button);
  }

  function openChatGroupPicker(node, trigger) {
    const menu = el.sessionMenu;
    menu.replaceChildren();
    const place = (groupId) => changeChatLayout("PATCH", "/api/chat-layout", { chat_key: node.key, group_id: groupId });
    if (node.groupId) addSessionMenuAction("Убрать из группы", () => place(""));
    for (const [id, name] of Object.entries(state.chatLayout.groups || {}).sort((a, b) => a[1].localeCompare(b[1]))) {
      if (id !== node.groupId) addSessionMenuAction(name, () => place(id));
    }
    addSessionMenuAction("Новая группа…", () => editChatGroupName(trigger, null, node.key));
    showSessionMenu(trigger);
  }

  function editChatGroupName(trigger, group, chatKey) {
    const menu = el.sessionMenu;
    const form = document.createElement("form");
    form.className = "chat-group-form";
    form.setAttribute("role", "group");
    form.setAttribute("aria-label", "Название группы");
    const input = document.createElement("input");
    input.className = "session-editor";
    input.value = group?.title || "";
    input.placeholder = "Название группы";
    input.setAttribute("aria-label", "Название группы");
    input.maxLength = 120;
    input.required = true;
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Сохранить";
    const cancel = rowButton("", "Отмена", "Отмена", () => closeSessionMenu(true));
    const error = document.createElement("span");
    error.setAttribute("role", "alert");
    form.append(input, save, cancel, error);
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (save.disabled) return;
      save.disabled = true;
      const data = { title: input.value.trim() };
      if (chatKey) data.chat_key = chatKey;
      const method = group ? "PATCH" : "POST";
      const path = group ? "/api/chat-groups/" + group.id : "/api/chat-groups";
      const ok = await changeChatLayout(method, path, data, error);
      save.disabled = false;
      if (ok && menu.contains(form)) closeSessionMenu(true);
    });
    menu.replaceChildren(form);
    showSessionMenu(trigger, undefined, input);
    input.select();
  }

  function renderChatGroup(group) {
    const head = document.createElement("div");
    head.className = "list-group-label named-chat-group";
    const open = !state.collapsedChatGroups.has(group.id);
    const button = rowButton("chat-group-toggle", (open ? "▾ " : "▸ ") + group.title, group.title, () => {
      if (open) state.collapsedChatGroups.add(group.id);
      else state.collapsedChatGroups.delete(group.id);
      renderSessionList();
      el.sessionList.querySelector('[data-chat-group="' + group.id + '"]')?.focus();
    });
    button.dataset.chatGroup = group.id;
    button.setAttribute("aria-expanded", String(open));
    head.appendChild(button);
    const menu = el.sessionMenu;
    const trigger = rowButton("session-menu-btn", "⋯", "Действия с группой «" + group.title + "»", () => {
      if (menuTrigger === trigger) return closeSessionMenu(true);
      closeSessionMenu();
      menu.replaceChildren();
      addSessionMenuAction("Переименовать группу", () => editChatGroupName(trigger, group));
      addSessionMenuAction("Удалить группу…", () => {
        menu.replaceChildren();
        const hint = document.createElement("span");
        hint.className = "chat-group-delete-hint";
        hint.textContent = "Чаты из группы останутся в списке.";
        menu.appendChild(hint);
        addSessionMenuAction("Отмена", () => {});
        addSessionMenuAction("Удалить группу", () => changeChatLayout("DELETE", "/api/chat-groups/" + group.id), true);
        showSessionMenu(trigger, undefined, menu.children[1]);
      }, true);
      showSessionMenu(trigger);
    });
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    head.appendChild(trigger);
    el.sessionList.appendChild(head);
    if (open) group.rows.forEach((node) => renderTreeNode(node, false, false, group.id));
  }

  let menuTrigger = null;
  function closeSessionMenu(focus = false) {
    el.sessionMenu.hidden = true;
    menuTrigger?.setAttribute("aria-expanded", "false");
    if (focus) menuTrigger?.focus();
    menuTrigger = null;
  }

  function showSessionMenu(trigger, point, focus) {
    const menu = el.sessionMenu;
    menuTrigger = trigger;
    trigger.setAttribute("aria-expanded", "true");
    menu.hidden = false;
    const rect = trigger.getBoundingClientRect();
    const bounds = menu.getBoundingClientRect();
    const x = point?.clientX ?? rect.right - bounds.width;
    const y = point?.clientY ?? rect.bottom;
    menu.style.left = Math.max(4, Math.min(x, window.innerWidth - bounds.width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(y, window.innerHeight - bounds.height - 4)) + "px";
    (focus || menu.children[0])?.focus();
  }

  function openSessionMenu(node, trigger, attention, point) {
    closeSessionMenu();
    if (state.deleteId && state.deleteId !== node.item.id) resetDelete();
    const menu = el.sessionMenu;
    const s = node.item;
    menu.replaceChildren();
    const action = addSessionMenuAction;
    if (state.chatLayout && !s.deleted_at && !s.archived && node.source !== "peer_run") {
      action(node.pinnedAt ? "Открепить чат" : "Закрепить чат", () => changeChatLayout("PATCH", "/api/chat-layout",
        { chat_key: node.key, pinned: !node.pinnedAt }));
      action("Переместить в группу…", () => openChatGroupPicker(node, trigger));
    }
    if (s.deleted_at) {
      action("Восстановить", () => restoreSession(s.id));
      action("Удалить навсегда…", () => askDelete(s), true);
    } else if (node.source === "gateway") {
      if (attention && (node.hasAlert || !node.unreadReply)) {
        action("Снять из «Требуют внимания»", () => patchMetadata(s.id, { attention_dismissed: true }));
      }
      if (node.unreadReply) {
        const replyId = s.last_reply_event_id || s.unread_reply_event_id || s.last_event_id || 0;
        if (replyId) action("Отметить ответ прочитанным", () => patchMetadata(s.id, { read_reply_event_id: replyId }));
      }
      if (wideEnough()) action("Открыть во второй колонке", () => openSecondaryNode(node));
      action("Переименовать", () => {
        const row = Array.from(el.sessionList.children).find((child) => child.dataset.nodeKey === node.key);
        const title = row?.querySelector(".session-item-title");
        if (title) editField(s, "title", title);
      });
      action(s.archived ? "Из архива" : "В архив", () => patchMetadata(s.id, { archived: !s.archived }));
      if (s.provider === "antigravity" && !s.sleeping && !["working", "starting", "awaiting_permission"].includes(s.status) &&
          ![state, secondary].some((chat) => chat.activeSession?.id === s.id && chat.queuedMessages.length)) {
        action("Усыпить", () => patchMetadata(s.id, {}, { sleep: true }));
      }
      const copyId = s.native_session_id || s.id;
      if (copyId) {
        action("Скопировать ID сессии", () => copyTextToClipboard(copyId, `ID сессии скопирован: ${copyId.slice(0, 8)}`));
      }
      const separator = document.createElement("div");
      separator.setAttribute("role", "separator");
      menu.appendChild(separator);
      action("Удалить…", () => askDelete(s), true);
    } else if (node.source === "native") {
      if (attention && node.hasErrorAlert && state.chatLayout) {
        action("Снять из «Требуют внимания»", () => changeChatLayout("PATCH", "/api/chat-layout",
          { chat_key: node.key, dismiss_peer_errors: true }, "Не удалось снять отметку"));
      }
      if (wideEnough()) action("Открыть во второй колонке", () => openSecondaryNode(node));
      const source = s.profile || s.provider;
      const sourceLabel = R.PROVIDER_LABELS[source] || source;
      const selectedProv = el.selProvider.value;
      const selectedLabel = R.PROVIDER_LABELS[selectedProv] || selectedProv;
      const canUseProvider = (prov) => Boolean(prov && state.models.some((m) => m.provider === prov && m.supported && m.available));
      if (s.requires_context_transfer) {
        const target = selectedProv && selectedProv !== "antigravity" && canUseProvider(selectedProv)
          ? selectedProv : historyTarget(s);
        if (target) {
          const targetLabel = R.PROVIDER_LABELS[target] || target;
          action(`Перенести контекст в ${targetLabel}`, () => openHistoryForContinue({ transfer: true, item: s, explicitTarget: target }));
        }
      } else {
        if (s.resumable !== false && canUseProvider(source)) {
          action(`Продолжить (${sourceLabel})`, () => openHistoryForContinue({ transfer: false, item: s }));
        }
        if (selectedProv && selectedProv !== source && canUseProvider(selectedProv)) {
          action(`Передать в ${selectedLabel}`, () => openHistoryForContinue({ transfer: true, item: s, explicitTarget: selectedProv }));
        }
      }
      if (node.handoffFrom) {
        action("Перейти к исходному чату", () => openHandoffSource(node.handoffFrom));
      }
      if (node.descendantCount) {
        action(node.expanded ? "Свернуть вызовы" : "Развернуть вызовы", () => {
          state.treeExpandedOverrides.set(node.key, !node.expanded);
          renderSessionList();
        });
      }
      if (taskKeyPattern.test(s.task_key || "")) {
        if (state.taskTrackerUrl) {
          action(`Открыть задачу ${s.task_key}`, () => openTask(s.task_key));
        } else {
          action(`Скопировать ключ задачи ${s.task_key}`, () => copyTaskKey(s.task_key));
        }
      }
      if (s.native_id) {
        if (menu.children.length) {
          const separator = document.createElement("div");
          separator.setAttribute("role", "separator");
          menu.appendChild(separator);
        }
        action("Скопировать ID сессии", () => copyTextToClipboard(s.native_id, `ID сессии скопирован: ${s.short_id || s.native_id.slice(0, 8)}`));
      }
    } else if (node.source === "peer_run") {
      if (wideEnough()) action("Открыть во второй колонке", () => openSecondaryNode(node));
      action("Обновить статус", () => Promise.all([loadHistory(), loadSessions()]));
      if (s.run_id) {
        const separator = document.createElement("div");
        separator.setAttribute("role", "separator");
        menu.appendChild(separator);
        action("Скопировать ID запуска", () => copyTextToClipboard(s.run_id, `ID запуска скопирован: ${s.run_id.slice(0, 16)}`));
      }
    }
    if (menu.children.length) showSessionMenu(trigger, point);
  }

  function renderGatewayRow(s, compact) {
    const row = document.createElement("div");
    row.className = `session-item${tabSelection().sessionId === s.id ? " active" : ""}`;
    row.dataset.sessionId = s.id;
    const main = document.createElement("div");
    main.className = "session-item-main";
    const status = s.sleeping ? { tone: "muted", label: "Спит" } : R.chatStatus(s.status);
    const badge = s.task_key ? `<span class="task-badge">${R.escapeHtml(s.task_key)}</span>` : "";
    main.innerHTML = compact || `<div class="session-item-title">${R.escapeHtml(s.title || "Без названия")}</div>`
      + `<div class="session-item-sub"><span class="chat-status ${status.tone}">${R.escapeHtml(status.label)}</span><span class="prov-tag">${R.escapeHtml(R.PROVIDER_LABELS[s.provider] || s.provider)}</span>${badge}<span>${R.escapeHtml(formatShortDate(s.updated_at))}</span></div>`;
    if (s.deleted_at) {
      const sub = document.createElement("div");
      sub.className = "session-item-sub";
      const date = new Date(s.deleted_at).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
      sub.textContent = `удалён ${date} · осталось ${daysRemaining(s)} дн.`;
      main.appendChild(sub);
    }
    row.appendChild(main);
    if (state.deleteId === s.id && !state.confirmBar) main.appendChild(confirmation(s));
    return row;
  }

  async function patchMetadata(id, fields, { sleep = false, quiet = false } = {}) {
    const host = state.host;
    try {
      const { session } = await bridge.request(sleep ? "POST" : "PATCH",
        `/api/sessions/${encodeURIComponent(id)}${sleep ? "/sleep" : ""}`, fields);
      if (!session || host !== state.host) return;
      // Only display values returned by the gateway's redactor.
      for (const row of [state.activeSession, secondary.activeSession, state.sessions.find((s) => s.id === id),
        state.globalSessions?.get(id), state.archiveRows.get(id)]) {
        if (row?.id === id && !(row.updated_at > session.updated_at)) {
          Object.assign(row, session);
        }
      }
      if (!state.globalSessions) await loadSessions();
      renderSessionList();
      updateControls();
    } catch (err) {
      if (!quiet && host === state.host) showBanner(`${sleep ? "Не удалось усыпить чат" : "Не удалось изменить чат"}: ${err.message}`, true);
    }
  }

  function editField(session, key, host) {
    if (!session || state.editing?.host === host) return;
    state.editing?.cancel();
    const input = document.createElement("input");
    input.className = "session-editor";
    input.value = session[key] || "";
    input.maxLength = key === "title" ? 400 : 17;
    input.setAttribute("aria-label", key === "title" ? "Название чата" : "Ключ задачи");
    let finished = false;
    function finish(save) {
      if (finished) return;
      finished = true;
      const value = input.value.trim();
      state.editing = null;
      host.replaceChildren();
      renderSessionList();
      updateMeta();
      if (!save || value === (session[key] || "")) return;
      if (key === "task_key" && value && !taskKeyPattern.test(value)) {
        showBanner("Введите ключ задачи, например PROJ-101.", true);
        return;
      }
      if (key === "title" && !value) return;
      return patchMetadata(session.id, { [key]: value });
    }
    state.editing = { host, cancel: () => finish(false) };
    host.replaceChildren(input);
    input.addEventListener("click", (ev) => ev.stopPropagation());
    input.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      return finish(ev.key === "Enter");
    });
    input.addEventListener("blur", () => finish(true));
    input.focus();
    input.select();
  }

  function openTreeItem(node) {
    const item = node.item;
    const id = item.gateway_session_id || (node.source === "gateway" ? item.id : "");
    if (tabs.enabled && (id || node.source === "native")) return openInTab(item, id);
    if (id) return openSession(id);
    if (node.source === "native") return previewHistoryItem(item);
    showBanner("Вызов выполняется, запись разговора ещё создаётся…", false);
    return Promise.all([loadHistory(), loadSessions()]);
  }

  function openHandoffSource(from) {
    const separate = tabs.enabled || tabs.view === "session";
    if (separate && from.gatewayId) return openInTab(null, from.gatewayId);
    if (from.gatewayId) return openSession(from.gatewayId);
    const session = state.sessions.find((s) => R.nativeKey(s.provider, s.native_session_id) === from.nativeKey);
    if (session) return separate ? openInTab(session, session.id) : openSession(session.id);
    const item = state.historyItems.find((h) => R.nativeKey(h.provider, h.native_id) === from.nativeKey);
    if (separate && item) return openInTab(item, item.gateway_session_id);
    if (item) return item.gateway_session_id ? openSession(item.gateway_session_id) : previewHistoryItem(item);
    if (separate && from.nativeKey) {
      const [, provider, native_id] = from.nativeKey.split(":");
      if (native_id) return openInTab({ provider, native_id });
    }
    showBanner("Исходный чат отсутствует в списке.", false);
  }

  const callPlural = new Intl.PluralRules("ru");
  function renderTreeNode(node, duplicate = false, attention = false, groupId = "") {
    const { item } = node;
    const profile = item.profile || item.provider;
    const provider = R.escapeHtml(R.PROVIDER_LABELS[profile] || profile);
    const title = R.escapeHtml(item.title || item.short_id || item.native_id || "Без названия");
    const status = R.chatStatus(node.status);
    const compact = item.link_kind === "peer" || node.source === "peer_run" || (node.depth > 0 && Boolean(node.handoffFrom));
    const mode = peerModes[item.peer_mode];
    const peerPrefix = node.depth > 0 && node.handoffFrom ? "↳ ⇄" : `↳ ${mode ? R.escapeHtml(mode) : ""}`;
    const peerMarkup = compact && `<div class="peer-line">${peerPrefix} <span class="prov-tag">${provider}</span><span class="chat-status ${status.tone}" title="${R.escapeAttr(status.label)}" aria-label="${R.escapeAttr(status.label)}"></span><span class="session-item-title">${title}</span></div>`;
    let row;
    if (node.source === "gateway") {
      row = renderGatewayRow(item, peerMarkup);
    } else {
      row = document.createElement("div");
      row.className = "session-item";
      const main = document.createElement("div");
      main.className = "session-item-main";
      const settings = R.historySettingsLabel(item);
      const externalTag = node.source === "native" ? '<span class="native-tag" title="Запущен вне Оркестр-чата">внешн.</span>' : "";
      main.innerHTML = peerMarkup || `<div class="session-item-title">${title}</div><div class="session-item-sub"><span class="prov-tag">${provider}</span>${externalTag}<span>${R.escapeHtml(formatShortDate(item.updated_at))}</span></div><div class="session-item-sub history-settings" title="${R.escapeAttr(settings)}">${R.escapeHtml(settings)}</div>`;
      row.appendChild(main);
      if (node.source === "native") {
        row.dataset.historyId = item.provider + ":" + item.native_id;
        if (item.gateway_session_id) row.dataset.sessionId = item.gateway_session_id;
        const selected = tabSelection();
        const isSel = (item.gateway_session_id && item.gateway_session_id === selected.sessionId)
          || (selected.historyKey && selected.historyKey === R.nativeKey(item.provider, item.native_id));
        const preview = state.previewHistory;
        if (isSel || (preview && row.dataset.historyId === preview.provider + ":" + preview.native_id)) row.classList.add("active");
      }
    }
    row.addEventListener("click", () => {
      closeSessionMenu();
      resetDelete();
      return openTreeItem(node);
    });
    const marker = document.createElement("span");
    marker.className = "secondary-badge";
    marker.textContent = "2";
    marker.title = "Во второй колонке";
    row.appendChild(marker);
    const trigger = rowButton("session-menu-btn", "⋯", "Действия с чатом", () => {
      if (menuTrigger === trigger) closeSessionMenu(true);
      else openSessionMenu(node, trigger, attention);
    });
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    row.appendChild(trigger);
    row.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      openSessionMenu(node, trigger, attention, ev);
    });
    markSecondaryRow(row, node.key);
    row.dataset.nodeKey = node.key;
    row.dataset.depth = String(node.depth);
    if (duplicate) row.classList.add("duplicate-row");
    if (node.isHandoffAncestor) row.classList.add("handoff-ancestor-row");
    row.tabIndex = 0;
    row.addEventListener("keydown", (event) => {
      if (event.target === row && (event.key === "Enter" || event.key === " ")) {
        event.preventDefault();
        closeSessionMenu();
        resetDelete();
        return openTreeItem(node);
      }
    });
    const main = row.children[0];
    const extras = document.createElement("div");
    extras.className = "tree-extras";
    function tag(text, tooltip) {
      const label = document.createElement("span");
      label.className = "tree-note";
      label.textContent = text;
      if (tooltip) label.title = tooltip;
      extras.appendChild(label);
    }
    if (node.unreadReply) tag("Новый ответ");
    if (node.groupTitle && node.groupId !== groupId) tag(node.groupTitle, "Группа: " + node.groupTitle);
    if (item.link_confidence === "inferred") tag("предположительно", "Связь определена по времени, папке и провайдеру");
    if (node.depthBadge) tag(node.depthBadge);
    if (compact && item.sleeping) tag("Спит");
    if (node.orphanParentLabel) tag("↳ от " + node.orphanParentLabel);
    if (node.isHandoffAncestor) tag("передан", "Старый чат из цепочки передачи");
    else if (node.supersededBy) {
      const next = node.supersededBy;
      const nextProv = R.PROVIDER_LABELS[next.item.profile || next.item.provider] || next.item.provider || "";
      const caption = nextProv ? `передан → ${nextProv}` : "передан →";
      extras.appendChild(rowButton("tree-btn handoff-superseded-btn", caption, "Перейти к актуальному продолжению",
        () => openTreeItem(next)));
    }
    if (node.handoffHistory?.length) {
      const n = node.handoffHistory.length;
      const firstPrev = node.handoffHistory[0];
      const prevProv = R.PROVIDER_LABELS[firstPrev.item.profile || firstPrev.item.provider] || firstPrev.item.provider || "";
      const arrow = node.handoffExpanded ? "▾" : "▸";
      const label = n === 1
        ? `${arrow} ⇄ из ${prevProv || "предыдущего чата"}`
        : `${arrow} ⇄ история (${n})`;
      const chain = node.handoffHistory.map((h) => R.PROVIDER_LABELS[h.item.profile || h.item.provider] || h.item.provider).reverse().join(" → ");
      const button = rowButton("tree-btn handoff-toggle", label, `Цепочка передачи: ${chain}`, () => {
        state.handoffExpandedOverrides.set(node.key, !node.handoffExpanded);
        renderSessionList();
      });
      button.setAttribute("aria-expanded", String(node.handoffExpanded));
      extras.appendChild(button);
    } else if (node.handoffFrom) {
      const from = node.handoffFrom;
      const curTitle = String(item.title || "").replace(/\s+/g, " ").trim();
      const srcTitle = String(from.label || "").replace(/\s+/g, " ").trim();
      const sameTitle = Boolean(curTitle && srcTitle && curTitle === srcTitle);
      const srcProv = from.provider ? (R.PROVIDER_LABELS[from.provider] || from.provider) : "";
      const label = sameTitle
        ? "⇄ из " + (srcProv || "исходного чата")
        : "⇄ из " + (from.label || srcProv || "чата");
      const tooltip = "⇄ из " + (srcProv ? `${srcProv}: ` : "") + (from.label || "чата");
      extras.appendChild(rowButton("tree-btn handoff-link", label, tooltip, () => openHandoffSource(from)));
    }
    if (node.descendantCount) {
      const n = node.descendantCount;
      const noun = { one: "вызов", few: "вызова", many: "вызовов" }[callPlural.select(n)] || "вызовов";
      const caption = `${node.expanded ? "▾" : "▸"} ${n} ${noun}`;
      const aggregate = R.chatStatus(node.aggregateStatus);
      const button = rowButton("tree-btn tree-toggle chat-status " + aggregate.tone, caption, caption + " · " + aggregate.label, () => {
        state.treeExpandedOverrides.set(node.key, !node.expanded);
        renderSessionList();
      });
      button.setAttribute("aria-expanded", String(node.expanded));
      extras.appendChild(button);
    }
    if (node.duplicates.length) {
      const button = rowButton("tree-btn group-toggle", "×" + (1 + node.duplicates.length), "Группа чатов", () => {
        state.groupExpanded.set(node.groupKey, { open: !node.groupExpanded, selection: state.openingId || state.activeSession?.id });
        renderSessionList();
      });
      button.setAttribute("aria-expanded", String(node.groupExpanded));
      extras.appendChild(button);
    }
    if (extras.children.length) main.appendChild(extras);
    el.sessionList.appendChild(row);
    if (node.expanded) node.children.forEach((child) => renderTreeNode(child, false, attention, groupId));
    if (node.handoffExpanded) node.handoffHistory.forEach((anc) => renderTreeNode(anc, false, false, groupId));
    if (node.groupExpanded) node.duplicates.forEach((child) => renderTreeNode(child, true));
  }

  function renderSessionList() {
    if (tabs.view === "session") return;
    el.listDeleted.hidden = !state.deletedCount && state.listMode !== "deleted";
    el.listDeleted.textContent = `Удалённые (${state.deletedCount})`;
    el.listArchive.hidden = !state.archivedCount && state.listMode !== "archive";
    el.listArchive.textContent = `Архив (${state.archivedCount})`;
    for (const [button, pressed] of [[el.listAll, state.listMode === "all"], [el.listActive, state.listMode === "active"],
      [el.listArchive, state.listMode === "archive"], [el.listDeleted, state.listMode === "deleted"],
      [el.listNoErrors, state.noErrors], [el.listGroups, state.groupDuplicates]]) {
      button.setAttribute("aria-pressed", String(pressed));
    }
    if (state.editing && state.editing.host !== el.metaEditor) return;
    el.sessionList.innerHTML = "";
    const scope = folderKey(listCwd());
    const selected = tabSelection();
    const sessionIds = new Set(state.sessions.map((s) => s.id));
    const scopedHistory = state.historyItems.filter((s) => !scope || folderKey(s.cwd) === scope ||
      sessionIds.has(s.gateway_session_id) || sessionIds.has(s.parent_gateway_id));
    const nativeKeys = new Set([
      ...state.sessions.filter((s) => s.native_session_id).map((s) => R.nativeKey(s.provider, s.native_session_id)),
      ...scopedHistory.filter((h) => h.native_id).map((h) => R.nativeKey(h.provider, h.native_id)),
    ]);
    const tree = R.buildSessionTree({
      sessions: state.sessions,
      historyItems: scopedHistory,
      chatLayout: state.chatLayout || {},
      activePeerRuns: state.activePeerRuns.filter((r) => !scope || folderKey(r.cwd) === scope
        || (r.parent_gateway_id && sessionIds.has(r.parent_gateway_id))
        || (r.parent_native_key && nativeKeys.has(r.parent_native_key))),
      filters: { q: state.historyQuery, provider: state.historyProviderFilter, listMode: state.listMode,
        noErrors: state.noErrors, hideSleeping: state.hideSleeping,
        groupDuplicates: state.groupDuplicates, groupExpanded: state.groupExpanded,
        treeExpandedOverrides: state.treeExpandedOverrides, handoffExpandedOverrides: state.handoffExpandedOverrides,
        activeSessionId: selected.sessionId, activeNativeKey: selected.historyKey } });
    state.sessionTree = tree;
    if (state.historyQuery.trim() && state.listMode === "all") renderSearchResults();
    const deleted = state.listMode === "deleted";
    if (deleted) {
      const hint = document.createElement("p");
      hint.className = "empty-hint";
      hint.textContent = "Чаты в «Удалённых» стираются автоматически через 30 дней.";
      el.sessionList.appendChild(hint);
    }
    const recentLabel = deleted ? "Удалённые"
      : state.listMode === "archive" ? "Архив"
      : (state.listMode === "all" && state.historyIndexing) ? "Недавние чаты · индексирую…"
      : "Недавние чаты";
    const sections = [["Закреплённые", tree.pinned || []], ["Требуют внимания", tree.attention], [recentLabel, tree.recent]];
    state.renderedSelection = selected.sessionId || "";
    state.groupSelectionIds.clear();
    for (const main of tree.recent.filter((node) => node.duplicates.length)) {
      const members = [main, ...main.duplicates];
      for (const member of members) {
        if (member.source === "gateway") state.groupSelectionIds.add(member.item.id);
        members.push(...member.children);
      }
    }
    for (const [label, rows] of sections) {
      if (rows === tree.recent && tree.namedGroups?.length) tree.namedGroups.forEach(renderChatGroup);
      if (!rows.length && !(rows === tree.recent && state.listMode === "all" && state.historyIndexing)) continue;
      const head = document.createElement("div");
      head.className = "list-group-label";
      head.textContent = label;
      if ((rows === tree.attention || rows === tree.pinned) && rows.some(containsGatewayError)) {
        head.appendChild(rowButton("section-action-btn", "Снять ошибки", "Снять ошибки", dismissErrors));
      }
      el.sessionList.appendChild(head);
      rows.forEach((node) => renderTreeNode(node, false, rows === tree.attention || rows === tree.pinned));
    }
    if (state.listMode === "all" && !state.historyQuery.trim() &&
        (!state.historySupported || (!(tree.namedGroups?.length) && !sections.some(([, rows]) => rows.length)))) {
      const hint = document.createElement("p");
      hint.className = "empty-hint";
      hint.textContent = state.historySupported ? "Чатов по фильтру не найдено."
        : "Перезапустите локальный шлюз (команда «Перезапустить шлюз»), чтобы загрузить все прошлые чаты.";
      el.sessionList.appendChild(hint);
    }
  }

  function renderSearchResults() {
    const rows = state.searchResults.filter((item) => {
      const live = state.globalSessions?.get(item.session_id) || state.archiveRows.get(item.session_id);
      const sleeping = live?.sleeping ?? item.sleeping;
      return (!state.hideSleeping || !sleeping) &&
        (!state.historyProviderFilter || R.nativeProvider(item.provider) === state.historyProviderFilter);
    });
    const heading = document.createElement("div");
    heading.className = "list-group-label";
    heading.setAttribute("role", "status");
    heading.textContent = state.searchError || (state.searchPending ? "Ищу в чатах…" :
      rows.length ? "Результаты поиска" : "Совпадений в тексте нет");
    el.sessionList.appendChild(heading);
    for (const item of rows) {
      const button = rowButton("session-item search-result", "", item.title || "Без названия", () => {
        if (item.session_id) return openSession(item.session_id);
        return previewHistoryItem(item);
      });
      const title = document.createElement("span");
      title.className = "session-item-title";
      title.textContent = item.title || "Без названия";
      const snippet = document.createElement("span");
      snippet.className = "session-item-sub";
      snippet.textContent = item.snippet || "";
      button.appendChild(title);
      if (snippet.textContent !== title.textContent) button.appendChild(snippet);
      el.sessionList.appendChild(button);
    }
  }

  function containsGatewayError(node) {
    return (node.source === "gateway" && node.status === "error" && !R.attentionDismissed(node.item)
      && !state.sessionTree.suppressedPeerErrors.has(node.item.id)) ||
      node.children.some(containsGatewayError);
  }

  function buildMessageNode(msg, wrap = document.createElement("article"), chat = state) {
    const open = new Set(Array.from(wrap.querySelectorAll("details[open][data-fold-key]"), (fold) => fold.dataset.foldKey));
    wrap.className = `msg ${msg.role || "assistant"}`;
    const activeProv = (chat.activeSession && chat.activeSession.provider) || (chat.previewHistory && chat.previewHistory.provider);
    const roleName = msg.role === "user"
      ? "Вы"
      : (msg.role === "system" ? "Система" : (R.PROVIDER_LABELS[activeProv] || "Модель"));

    const complete = msg.role === "assistant" && !msg._streaming && Boolean(msg.text?.trim());
    const long = complete && (msg.text.length > 2800 || msg.text.split("\n").length > 35);
    const copy = complete ? '<button type="button" class="message-action copy-msg-btn">Копировать</button>' : "";
    const collapse = long ? '<button type="button" class="message-action collapse-msg-btn" aria-expanded="true">Свернуть</button>' : "";
    const parts = [`<div class="msg-head"><span class="msg-role">${R.escapeHtml(roleName)}</span><span>${R.escapeHtml(formatLocalTime(msg.created_at))}</span>${copy}${collapse}</div>`];

    if (Array.isArray(msg.attachments) && msg.attachments.length) {
      const chips = msg.attachments.map((a) => {
        const lineStr = a.start_line ? `:${a.start_line}` : "";
        return `<button type="button" class="file-link" data-file-path="${R.escapeAttr(a.path || "")}" data-file-line="${R.escapeAttr(a.start_line || "")}">${R.escapeHtml(shortPath(a.path) + lineStr)}</button>`;
      }).join(" · ");
      parts.push(`<div class="msg-head">Вложения: ${chips}</div>`);
    }

    if (msg.thinking) {
      parts.push(`<details class="fold" data-fold-key="thinking"${open.has("thinking") ? " open" : ""}><summary>Рассуждения (${msg.thinking.length} зн.)</summary><pre>${R.escapeHtml(msg.thinking)}</pre></details>`);
    }

    if (Array.isArray(msg.tools) && msg.tools.length) {
      if (msg.tools.length > 1) {
        const diffs = new Map();
        msg.tools.forEach((tc, idx) => {
          if (typeof tc.before_text !== "string" || typeof tc.after_text !== "string") return;
          let input = tc.input;
          if (typeof input === "string" && input.startsWith("{")) {
            try { input = JSON.parse(input); } catch (_err) {}
          }
          const path = tc.file_path || tc.path || input?.file_path || input?.path;
          const name = typeof path === "string" && path.split(/[\\/]/).pop();
          diffs.set(path || idx, { idx, name: name || tc.name || "инструмент" });
        });
        const changes = diffs.size ? ` · изменено файлов: ${diffs.size}` : "";
        const running = msg._streaming && msg.tools.some((tc) => tc.status === "in_progress")
          ? " · выполняется…" : "";
        parts.push(`<details class="fold tools-group" data-fold-key="tools-group"${open.has("tools-group") ? " open" : ""}><summary>Инструменты: ${msg.tools.length}${changes}${running}`);
        if (diffs.size) {
          parts.push('<span class="tool-diffs">');
          for (const { idx, name } of diffs.values()) {
            parts.push(`<button type="button" class="btn small ghost tool-diff-btn" data-tool-idx="${idx}">Открыть diff (${R.escapeHtml(name)})</button>`);
          }
          parts.push("</span>");
        }
        parts.push("</summary>");
      }
      msg.tools.forEach((tc, idx) => {
        const status = tc.status || "in_progress";
        const unconfirmed = status === "incomplete" ||
          (!msg._streaming && (status === "in_progress" || status === "pending"));
        const title = `${tc.name || "инструмент"} · ${unconfirmed ? "завершение не подтверждено" : status}`;
        const body = [tc.input ? `Вход:\n${tc.input}` : "", tc.output ? `Выход:\n${tc.output}` : ""].filter(Boolean).join("\n\n");
        const hasDiff = typeof tc.before_text === "string" && typeof tc.after_text === "string";
        const diffBtn = hasDiff
          ? `<button type="button" class="btn small ghost tool-diff-btn" data-tool-idx="${idx}">Открыть diff</button>`
          : "";
        const key = `tool:${tc.call_id || idx}`;
        parts.push(`<details class="fold" data-fold-key="${R.escapeAttr(key)}"${open.has(key) ? " open" : ""}><summary>${R.escapeHtml(title)} ${diffBtn}</summary><pre>${R.escapeHtml(body || "—")}</pre></details>`);
      });
      if (msg.tools.length > 1) parts.push("</details>");
    }

    const rendered = msg.text ? R.renderMarkdown(msg.text) : (msg._streaming ? '<p class="empty-hint">Думает…</p>' : "");
    parts.push(`<div class="msg-body">${rendered}</div>`);
    wrap.innerHTML = parts.join("");
    const copyBtn = wrap.querySelector(".copy-msg-btn");
    copyBtn?.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(msg.text);
        copyBtn.textContent = "Скопировано";
        setTimeout(() => { copyBtn.textContent = "Копировать"; }, 1200);
      } catch (_err) { showBanner("Не удалось скопировать ответ.", true, chat); }
    });
    const collapseBtn = wrap.querySelector(".collapse-msg-btn");
    let expanded = true;
    collapseBtn?.addEventListener("click", () => {
      expanded = !expanded;
      wrap.classList.toggle("msg-collapsed", !expanded);
      collapseBtn.setAttribute("aria-expanded", String(expanded));
      collapseBtn.textContent = expanded ? "Свернуть" : "Развернуть";
    });
    if (chat.retryButton) chat.retryButton.hidden = true;
    if (msg.role === "system" && msg === chat.messages.at(-1)) {
      chat.retryButton = retryButton(chat);
      chat.retryButton.hidden = !canRetry(chat);
      wrap.appendChild(chat.retryButton);
    }
    wrap.querySelectorAll(".tool-diff-btn").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        const tc = msg.tools && msg.tools[Number(btn.dataset.toolIdx)];
        if (!tc) return;
        try {
          const shown = await bridge.showDiff(tc.before_text, tc.after_text, `Diff: ${tc.name || "инструмент"}`);
          if (shown === false && bridge.kind === "web") {
            byId("comparison-title").textContent = tc.file_path || tc.path || tc.name || "Изменение файла";
            byId("comparison-before").textContent = tc.before_text;
            byId("comparison-after").textContent = tc.after_text;
            byId("file-comparison").showModal();
          }
        } catch (err) {
          showBanner(`Не удалось открыть сравнение: ${err.message}`, true, chat);
        }
      });
    });
    return wrap;
  }

  function isNearBottom(chat = state) {
    return chat.view.timeline.scrollHeight - chat.view.timeline.scrollTop - chat.view.timeline.clientHeight <= 56;
  }

  function scrollToBottom(chat = state) {
    chat.view.timeline.scrollTop = chat.view.timeline.scrollHeight;
    chat.view.btnScrollBottom.hidden = true;
  }

  function appendMessage(msg, chat = state) {
    const near = isNearBottom(chat);
    chat.view.welcome.remove();
    const node = buildMessageNode(msg, undefined, chat);
    chat.view.timeline.insertBefore(node, chat.streamingEl);
    if (near) scrollToBottom(chat);
    else chat.view.btnScrollBottom.hidden = false;
  }

  function paintStreaming(msg, chat = state) {
    const near = isNearBottom(chat);
    if (chat.streamingEl) buildMessageNode(msg, chat.streamingEl, chat);
    else {
      chat.view.welcome.remove();
      chat.streamingEl = buildMessageNode(msg, undefined, chat);
      chat.view.timeline.appendChild(chat.streamingEl);
    }
    if (near) scrollToBottom(chat);
    else chat.view.btnScrollBottom.hidden = false;
  }

  function scheduleStreamFrame(chat = state) {
    const msg = chat.streamingMsg;
    if (chat.streamFrame === msg) return;
    chat.streamFrame = msg;
    const schedule = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
    schedule(() => {
      if (chat.streamFrame !== msg) return;
      chat.streamFrame = null;
      paintStreaming(msg, chat);
    });
  }

  function renderTimeline(chat = state) {
    chat.view.timeline.replaceChildren();
    chat.streamingEl = null;
    if (!chat.messages.length) {
      chat.view.timeline.appendChild(chat.view.welcome);
      chat.view.welcome.hidden = false;
    }
    for (const msg of chat.messages) {
      chat.view.timeline.appendChild(buildMessageNode(msg, undefined, chat));
    }
    scrollToBottom(chat);
  }

  function renderPermissions(chat = state) {
    chat.view.permissionsTray.innerHTML = "";
    for (const perm of chat.pendingPermissions.values()) {
      const card = document.createElement("div");
      card.className = "perm-card";
      card.innerHTML = `<div class="perm-title">Запрос разрешения: ${R.escapeHtml(perm.title || perm.tool || "инструмент")}</div>`
        + (perm.detail ? `<div class="perm-detail">${R.escapeHtml(perm.detail)}</div>` : "");
      const row = document.createElement("div");
      row.className = "perm-actions";
      const opts = Array.isArray(perm.options) && perm.options.length
        ? perm.options
        : [
            { id: "allow_once", label: "Разрешить раз", kind: "allow_once" },
            { id: "reject_once", label: "Отклонить", kind: "reject_once" },
          ];
      for (const opt of opts) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = opt.kind === "allow_once" ? "btn small primary" : "btn small danger";
        btn.textContent = opt.label || opt.id;
        btn.addEventListener("click", () => answerPermission(perm.request_id, opt.id, card, chat));
        row.appendChild(btn);
      }
      card.appendChild(row);
      chat.view.permissionsTray.appendChild(card);
    }
  }

  function renderAttachments(chat = state) {
    chat.view.attachments.innerHTML = "";
    chat.attachments.forEach((att, idx) => {
      const chip = document.createElement("span");
      chip.className = "att-chip";
      const range = att.start_line ? `:${att.start_line}${att.end_line && att.end_line !== att.start_line ? "-" + att.end_line : ""}` : "";
      chip.innerHTML = `<span>${R.escapeHtml(shortPath(att.path) + range)}</span>`;
      if (att.previewDataUrl) {
        const img = document.createElement("img");
        img.src = att.previewDataUrl;
        img.alt = "";
        chip.prepend(img);
      }
      const x = document.createElement("button");
      x.type = "button";
      x.textContent = "×";
      x.title = "Убрать";
      x.addEventListener("click", () => {
        chat.attachments.splice(idx, 1);
        chat.pendingDraftKey = "";
        renderAttachments(chat);
      });
      chip.appendChild(x);
      chat.view.attachments.appendChild(chip);
    });
    if (chat === state) updateSessionTab();
  }

  function shortPath(p) {
    const parts = String(p || "").replace(/\\/g, "/").split("/");
    return parts.slice(-2).join("/") || p || "";
  }

  function ensureStreamingMessage(chat = state) {
    if (!chat.streamingMsg) {
      chat.streamingMsg = {
        role: "assistant",
        text: "",
        thinking: "",
        tools: [],
        created_at: new Date().toISOString(),
        _streaming: true,
      };
    }
    return chat.streamingMsg;
  }

  function handleStreamEvent(ev, chat = state) {
    if (!ev || typeof ev !== "object") return;
    if (ev.type === "snapshot" && chat.activeSession && ev.payload?.session?.id === chat.activeSession.id) {
      openSession(chat.activeSession.id, chat, { ...ev.payload, epoch: ev.epoch });
      return;
    }
    chat.streamEpoch = ev.epoch || chat.streamEpoch;
    if (typeof ev.event_id === "number") {
      if (ev.event_id <= chat.lastEventId) return;
      chat.lastEventId = ev.event_id;
      if (chat.activeSession && ev.event_id > (chat.activeSession.last_event_id || 0)) {
        const dismissed = R.attentionDismissed(chat.activeSession);
        chat.activeSession.last_event_id = ev.event_id;
        if (dismissed && !R.attentionDismissed(chat.activeSession)) {
          const row = state.sessions.find((s) => s.id === chat.activeSession.id);
          if (row) row.last_event_id = ev.event_id;
          renderSessionList();
          refreshChatControls(chat);
        }
      }
    }
    const statusIsCurrent = typeof ev.event_id !== "number" ||
      ev.event_id >= (chat.activeSession?.last_event_id || 0);
    const payload = ev.payload || {};
    switch (ev.type) {
      case "queue_updated":
        chat.queuedMessages = Array.isArray(payload.queue) ? payload.queue : [];
        renderQueue(chat);
        break;
      case "user_message":
        if (!chat.messages.some((m) => m.id === payload.message_id)) {
          const msg = { id: payload.message_id, role: "user", text: payload.text || "", attachments: payload.attachments || [] };
          chat.messages.push(msg);
          appendMessage(msg, chat);
        }
        break;
      case "status":
      case "session_status":
        if (chat.activeSession && statusIsCurrent) {
          chat.activeSession.status = payload.status || chat.activeSession.status;
          if (chat.reviewMessageId && chat.activeSession.status !== "idle") {
            chat.reviewMessageId = null;
            showSessionBanner(chat);
          }
          if (!state.globalSessions) {
            const listed = state.sessions.find((s) => s.id === chat.activeSession.id);
            if (listed) listed.status = chat.activeSession.status;
            renderSessionList();
          }
          refreshChatControls(chat);
        }
        break;
      case "text_delta": {
        const msg = ensureStreamingMessage(chat);
        msg.text += String(payload.delta || "");
        scheduleStreamFrame(chat);
        break;
      }
      case "thinking_delta": {
        const msg = ensureStreamingMessage(chat);
        msg.thinking += String(payload.delta || "");
        scheduleStreamFrame(chat);
        break;
      }
      case "tool_call": {
        const msg = ensureStreamingMessage(chat);
        const existing = msg.tools.find((t) => t.call_id && t.call_id === payload.call_id);
        if (existing) {
          Object.assign(existing, payload);
        } else {
          msg.tools.push(Object.assign({}, payload));
        }
        scheduleStreamFrame(chat);
        break;
      }
      case "permission_request":
        if (payload.request_id) {
          chat.pendingPermissions.set(payload.request_id, payload);
          if (chat.activeSession && statusIsCurrent) chat.activeSession.status = "awaiting_permission";
          renderPermissions(chat);
          refreshChatControls(chat);
        }
        break;
      case "permission_resolved":
        if (payload.request_id) {
          chat.pendingPermissions.delete(payload.request_id);
          renderPermissions(chat);
          refreshChatControls(chat);
        }
        break;
      case "turn_done": {
        const id = payload.message_id || 0;
        const finalMsg = chat.streamingMsg && { ...chat.streamingMsg, _streaming: false, id };
        let finished;
        if (!id || !chat.messages.some((m) => m.id === id)) {
          if (payload.system_message) {
            finished = { ...finalMsg, role: "system", text: payload.system_message, id };
          } else if (finalMsg && (payload.stop_reason !== "error" || finalMsg.text.trim())) {
            finished = finalMsg;
          } else if (payload.stop_reason === "error" && chat.turnError) {
            finished = { role: "system", text: chat.turnError, id };
          }
        }
        chat.streamFrame = null;
        if (finished) {
          chat.messages.push(finished);
          paintStreaming(finished, chat);
        } else {
          chat.streamingEl?.remove();
        }
        chat.streamingEl = null;
        chat.streamingMsg = null;
        if (statusIsCurrent && payload.stop_reason === "error") {
          chat.sessionError = chat.turnError || payload.system_message || "Ошибка выполнения";
        }
        if (statusIsCurrent) chat.refusalFallback = null;
        chat.turnError = "";
        if (chat.activeSession && statusIsCurrent) {
          chat.activeSession.status = payload.stop_reason === "error" ? "error" : (payload.stop_reason === "cancelled" ? "stopped" : "idle");
          if (payload.native_session_id) {
            chat.activeSession.native_session_id = payload.native_session_id;
          }
        }
        if (statusIsCurrent) {
          chat.reviewMessageId = payload.review_message_id || null;
          if (payload.stop_reason === "error") showBanner(chat.sessionError, true, chat);
          else if (canReviewCodex(chat)) showSessionBanner(chat);
          chat.pendingPermissions.clear();
          renderPermissions(chat);
        }
        refreshChatControls(chat);
        const displayedReply = payload.reply ?? (payload.stop_reason === "end_turn" && finished?.text?.trim());
        if (displayedReply && Number.isSafeInteger(ev.event_id)) {
          chat.renderedReplyEventId = Math.max(chat.renderedReplyEventId || 0, ev.event_id);
          markReplyRead(chat);
        }
        loadSessions().catch(() => {});
        break;
      }
      case "error":
        chat.turnError = payload.message || "Ошибка выполнения";
        if (!statusIsCurrent) break;
        chat.sessionError = chat.turnError;
        if (chat.activeSession) {
          chat.activeSession.status = "error";
        }
        showBanner(chat.sessionError, true, chat);
        refreshChatControls(chat);
        break;
      case "notice": {
        const msg = { role: "system", text: payload.message || "" };
        chat.messages.push(msg);
        appendMessage(msg, chat);
        break;
      }
      case "refusal_fallback": {
        if (!statusIsCurrent) break;
        chat.refusalFallback = payload;
        showRefusalFallback(payload, chat);
        refreshChatControls(chat);
        loadSessions().catch(() => {});
        break;
      }
      default:
        break;
    }
  }

  function detachStream(chat = state) {
    chat.streamFrame = null;
    chat.streamingEl = null;
    if (chat.unsubscribeStream) {
      chat.unsubscribeStream();
      chat.unsubscribeStream = null;
    }
  }

  function attachStream(sessionId, afterId, chat = state) {
    const token = chat.openToken;
    chat.unsubscribeStream = bridge.subscribeStream(
      sessionId,
      afterId,
      (event) => { if (token === chat.openToken) handleStreamEvent(event, chat); },
      (status, detail) => {
        if (token !== chat.openToken) return;
        if (status === "connected") {
          setConnDot("ok", "Поток шлюза подключён");
          showSessionBanner(chat);
        } else if (status === "epoch_changed") {
          openSession(sessionId, chat);
        } else if (status === "reconnecting" || status === "unavailable") {
          setConnDot("warn", `Переподключение: ${detail}`);
          showBanner(`Связь со шлюзом прервалась, переподключаюсь… (${detail})`, false, chat);
        }
      },
      chat.streamEpoch || state.globalEpoch
    );
  }

  async function loadModels() {
    const boot = state.bootstrapToken;
    const res = await bridge.request("GET", "/api/models");
    if (boot !== state.bootstrapToken) return;
    state.models = Array.isArray(res && res.models) ? res.models : [];
    state.autoRouting = Boolean(res && res.auto_routing);
    renderModels();
  }

  function scheduleQuotas() {
    clearTimeout(state.quotaTimer);
    state.quotaTimer = null;
    if (!state.quotaVisible || document.visibilityState === "hidden" || state.quotaLoading) return;
    state.quotaTimer = setTimeout(() => loadQuotas(), Math.max(0, state.quotaNextAt - Date.now()));
  }

  async function loadQuotas(manual = false) {
    if (state.quotaLoading || !state.quotaVisible || document.visibilityState === "hidden") return;
    const boot = state.bootstrapToken;
    state.quotaLoading = true;
    scheduleQuotas();
    el.btnRefreshQuotas.disabled = true;
    let retry = false;
    try {
      const options = { timeoutMs: 20000 };
      const quotas = manual
        ? await bridge.request("POST", "/api/quotas/refresh", {}, options)
        : await bridge.request("GET", "/api/quotas", undefined, options);
      if (boot === state.bootstrapToken) state.quotas = quotas;
    } catch (err) {
      if (boot !== state.bootstrapToken) return;
      if (manual && err.status === 429) {
        const data = err.data;
        if (data && Array.isArray(data.providers)) state.quotas = data;
        const seconds = data && Number(data.retry_after);
        const fallback = data && data.collecting
          ? (seconds ? `Обновление квот уже выполняется; повторно через ${seconds} с.` : "Обновление квот уже выполняется.")
          : (seconds ? `Повторное обновление квот доступно через ${seconds} с.` : "Обновление квот доступно не чаще раза в 60 с.");
        showBanner((data && data.error) || fallback, false);
      } else {
        retry = true;
        if (manual) showBanner(err.message, false);
      }
    } finally {
      if (boot === state.bootstrapToken) {
        state.quotaLoading = false;
        const quota = state.quotas || {};
        const interval = Number(quota.auto_seconds) || 300;
        const delay = quota.collecting ? 6 : retry ? 30
          : Math.max(1, Math.min(interval, quota.auto_after ?? interval));
        state.quotaNextAt = Date.now() + delay * 1000;
        renderQuotas();
        scheduleQuotas();
      }
    }
  }

  function folderKey(cwd) {
    return String(cwd || "").replace(/\\/g, "/").replace(/\/$/, "").toLowerCase();
  }

  function listCwd() {
    return state.projectCwd || (state.filterByCwd ? state.workspaceCwd : "");
  }

  function sessionsInFolder(rows, folder) {
    if (!folder) return rows;
    const children = new Map();
    const included = new Set();
    for (const session of rows) {
      if (folderKey(session.project_cwd || session.cwd) === folder) included.add(session.id);
      const parent = session.parent_session_id || session.parent_gateway_id;
      if (parent && ["peer", "handoff", "transfer"].includes(session.link_kind)) {
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(session.id);
      }
    }
    // Set iteration also visits newly included descendants and terminates on cycles.
    for (const parent of included) {
      for (const child of children.get(parent) || []) included.add(child);
    }
    return rows.filter((session) => included.has(session.id));
  }

  function syncGlobalList() {
    const folder = folderKey(listCwd());
    const rows = state.listMode === "deleted" ? state.deletedRows :
      state.listMode === "archive" ? state.archiveRows : state.globalSessions;
    const linkedRows = [...rows.values()].map((s) => {
      const linked = state.sessionLinks.get(s.id);
      if (!linked?.link_kind || (s.link_kind && s.link_kind !== linked.link_kind)) return s;
      return { ...linked, ...s, link_kind: s.link_kind || linked.link_kind,
        parent_gateway_id: s.parent_session_id || linked.parent_gateway_id || linked.parent_session_id,
        parent_native_key: s.parent_native_key || linked.parent_native_key };
    });
    state.sessions = sessionsInFolder(linkedRows, folder).sort(byUpdated);
    state.archivedCount = folder ? state.archiveCounts.get(folder) || 0
      : [...state.archiveCounts.values()].reduce((a, b) => a + b, 0);
    state.deletedCount = folder ? state.deletedCounts.get(folder) || 0
      : [...state.deletedCounts.values()].reduce((a, b) => a + b, 0);
    renderSessionList();
    updateControls();
  }

  function notifyPermission(p) {
    if (!p.request_id || !p.session_id) return;
    if (document.visibilityState !== "hidden" && state.quotaVisible
      && (p.session_id === selectedId(state) || (state.secondaryOpen && wideEnough()
        && p.session_id === secondary.activeSession?.id && secondary.pendingPermissions.has(p.request_id)))) return;
    const s = state.globalSessions?.get(p.session_id) || state.archiveRows.get(p.session_id);
    if (R.attentionDismissed(s) || state.deletedRows.has(p.session_id)) return;
    bridge.notifyAttention?.({ requestId: p.request_id, sessionId: p.session_id,
      title: (s?.title || "Без названия").replace(/\s+/g, " ").slice(0, 160),
      detail: (p.tool || p.title || "").slice(0, 160) });
  }

  function compareSessionVersion(left, right) {
    return (left.last_event_id || 0) - (right.last_event_id || 0) ||
      (left.updated_at || "").localeCompare(right.updated_at || "");
  }

  function subscribeSessionList(recoverBootstrap = false) {
    const boot = state.bootstrapToken;
    state.unsubscribeGlobal?.();
    state.unsubscribeGlobal = bridge.subscribeGlobalEvents?.((event) => {
      if (boot !== state.bootstrapToken) return;
      handleGlobalEvent(event);
      if (recoverBootstrap && event.type === "snapshot") bootstrap();
    }, (status, detail) => {
      if (boot !== state.bootstrapToken) return;
      if (["reconnecting", "unavailable"].includes(status)) {
        setConnDot("warn", detail || "Переподключаюсь к шлюзу…");
        showHostStatus(status === "unavailable" ? "Шлюз хоста недоступен." : "Связь с хостом прервана. Переподключаюсь…");
      }
      if (status === "connected") {
        setConnDot("ok", "Поток шлюза подключён");
        showHostStatus();
      }
    }, state.globalEpoch);
  }

  function designNotice(text) {
    const status = byId("design-status");
    status.textContent = text;
    status.hidden = !text;
  }

  function showDesignPanel(open) {
    byId("design-panel").hidden = !open;
    byId("btn-design").setAttribute("aria-expanded", String(open));
  }

  function designControls() {
    byId("btn-design-start").disabled = design.busy;
    byId("btn-design-stop").disabled = design.busy || !design.running;
  }

  async function designRequest(action) {
    if (!designEnabled() || design.busy) return;
    const boot = state.bootstrapToken;
    const input = byId("design-url");
    if (action === "start" && !input.value.trim()) {
      designNotice("Введите URL страницы.");
      input.focus();
      return;
    }
    design.busy = true;
    designControls();
    try {
      const result = await bridge.request(action === "status" ? "GET" : "POST", "/api/design/" + action,
        action === "start" ? { url: input.value.trim() } : undefined);
      if (boot !== state.bootstrapToken) return;
      design.running = Boolean(result.running);
      if (result.url && (action === "start" || !input.value)) input.value = result.url;
      designNotice(design.running ? "Выберите элемент в окне Chrome." : "");
      if (action === "status" && result.last_capture) receiveDesignCapture(result.last_capture);
    } catch (err) {
      if (boot === state.bootstrapToken) designNotice(err.message);
    } finally {
      design.busy = false;
      designControls();
    }
  }

  function receiveDesignCapture(element) {
    if (!designEnabled() || element?.schema !== "element/v1") return;
    const signature = element.capture_id || element.artifact_id || JSON.stringify(element);
    if (design.seen === signature) return;
    design.seen = signature;
    if (design.capture) {
      design.next = element;
      return;
    }
    previewDesignCapture(element);
  }

  async function previewDesignCapture(element) {
    const capture = { element, key: genUuid(), base64: "", attachment: null };
    design.capture = capture;
    showDesignPanel(true);
    byId("design-preview").hidden = false;
    byId("design-selector").textContent = element.selector || "";
    byId("design-capture-url").textContent = element.url || "";
    byId("design-comment").value = "";
    const imageHost = byId("design-image");
    imageHost.hidden = true;
    imageHost.replaceChildren();
    const send = byId("btn-design-send");
    send.disabled = true;
    const id = element.artifact_id;
    try {
      if (!id) {
        designNotice("Снимок скрыт. Можно отправить описание элемента.");
        send.disabled = false;
        return;
      }
      if (!/^d_[a-f0-9]{32}$/.test(id)) throw new Error("Некорректный идентификатор снимка.");
      const preview = await bridge.request("GET", "/api/design/artifacts/" + id);
      if (capture !== design.capture) return;
      if (preview.mime !== "image/png" || typeof preview.base64 !== "string"
          || !preview.base64.startsWith("iVBORw0KGgo") || !/^[A-Za-z0-9+/]+={0,2}$/.test(preview.base64)) {
        throw new Error("Шлюз не вернул снимок PNG.");
      }
      capture.base64 = preview.base64;
      const image = document.createElement("img");
      image.alt = "Снимок выбранного элемента";
      image.src = "data:image/png;base64," + preview.base64;
      imageHost.replaceChildren(image);
      imageHost.hidden = false;
      send.disabled = false;
      designNotice("");
    } catch (err) {
      if (capture === design.capture) designNotice(err.message);
    }
  }

  function dismissDesignCapture() {
    design.capture = null;
    byId("design-preview").hidden = true;
    byId("design-image").replaceChildren();
    designNotice("");
    if (design.next) {
      const next = design.next;
      design.next = null;
      previewDesignCapture(next);
    }
  }

  async function sendDesignCapture() {
    const capture = design.capture;
    const send = byId("btn-design-send");
    if (!capture || send.disabled) return;
    const token = state.openToken;
    const comment = byId("design-comment").value.trim();
    send.disabled = byId("btn-design-dismiss").disabled = true;
    try {
      if (capture.base64 && !capture.attachment) {
        const saved = await bridge.savePastedImage({ mime: "image/png", base64: capture.base64, name: "design-element.png" });
        const { previewDataUrl, ...attachment } = saved;
        capture.attachment = { type: "image", ...attachment };
      }
      if (token !== state.openToken) {
        designNotice("Чат сменился. Проверьте, куда отправляете захват.");
        return;
      }
      const text = [comment, "Захват Design Mode (element/v1)", JSON.stringify(capture.element, null, 2)]
        .filter(Boolean).join("\n\n");
      const sent = await sendMessage(false, null, state, { text, key: capture.key,
        attachments: capture.attachment ? [capture.attachment] : [] });
      if (sent) dismissDesignCapture();
      else if (!el.banner.textContent) designNotice("Откройте доступный чат для отправки.");
    } catch (err) {
      designNotice(err.message);
    } finally {
      byId("btn-design-dismiss").disabled = false;
      if (capture === design.capture) send.disabled = false;
    }
  }

  function syncOpenSession(chat, row) {
    const current = chat.activeSession;
    if (!row || current?.id !== row.id || compareSessionVersion(row, current) < 0) return;
    const changed = ["model", "effort", "mode"].some((key) => key in row && current[key] !== row[key]);
    Object.assign(current, row);
    updateContextStats(row, chat);
    if (changed && !state.savingSettings.has(hostKey(row.id))) {
      if (chat === secondary) renderSecondarySettings();
      else {
        renderModelAndEffortOptions();
        renderPermissionModes(current.mode);
      }
    }
  }

  function handleGlobalEvent(event) {
    const p = event.payload || {};
    const epochChanged = state.globalEpoch && event.epoch && state.globalEpoch !== event.epoch;
    if (epochChanged && event.type !== "snapshot") return;
    state.globalEpoch = event.epoch || state.globalEpoch;
    if (event.type === "snapshot") {
      if (epochChanged) {
        ++state.listRequest;
        state.folderRead = null;
        state.sessionLinks.clear();
      }
      state.globalAfter = p.through_event_id ?? event.event_id ?? 0;
      state.globalSessions = new Map((p.sessions || []).filter((s) => !s.archived && !s.deleted_at).map((s) => [s.id, s]));
      for (const chat of [state, secondary]) syncOpenSession(chat, state.globalSessions.get(chat.activeSession?.id));
      const counts = Object.entries(p.archived_by_cwd || { "": p.archived_count || 0 });
      state.archiveCounts = new Map(counts.map(([cwd, n]) => [folderKey(cwd), n]));
      state.deletedCounts = new Map(Object.entries(p.deleted_by_cwd || { "": p.deleted_count || 0 })
        .map(([cwd, n]) => [folderKey(cwd), n]));
      state.archiveRows.clear();
      state.deletedRows.clear();
      if (p.settings) applyGatewaySettings(p.settings);
      if (p.chat_layout) acceptChatLayout(p.chat_layout);
      syncGlobalList();
      if (epochChanged) {
        for (const chat of [state, secondary]) {
          if (chat.activeSession && chat.streamEpoch !== event.epoch) openSession(chat.activeSession.id, chat);
        }
      }
      if (["archive", "deleted"].includes(state.listMode)) loadSessions().catch((err) => showBanner(err.message, true));
      for (const pending of p.pending_permissions || []) notifyPermission(pending);
      return;
    }
    // The snapshot already includes replayed changes up to its watermark.
    if (!state.globalSessions || (event.event_id != null && event.event_id <= state.globalAfter)) return;
    if (event.event_id != null) state.globalAfter = event.event_id;
    if (event.type === "design_captured") {
      receiveDesignCapture(p.element);
      return;
    }
    if (event.type === "permission_request") {
      notifyPermission(p);
      return;
    }
    if (event.type === "chat_layout") {
      if (acceptChatLayout(p)) renderSessionList();
      loadHistory().catch(() => {});
      return;
    }
    if (event.type === "settings_updated") {
      applyGatewaySettings(p);
      return;
    }
    if (event.type !== "session_updated" && event.type !== "session_deleted") return;
    const session = p.session;
    const id = session?.id || p.session_id;
    const known = state.globalSessions.get(id);
    if (session && known && !p.archived_delta && !p.deleted_delta && compareSessionVersion(session, known) < 0) return;
    if (event.type === "session_deleted" || p.deleted_delta || p.archived_delta) {
      if (state.deleteId === id) resetDelete();
      if (menuTrigger?.closest(".session-item")?.dataset.sessionId === id) closeSessionMenu();
    }
    state.globalSessions.delete(id);
    state.archiveRows.delete(id);
    state.deletedRows.delete(id);
    if (event.type === "session_deleted" || (session?.deleted_at && p.deleted_delta > 0)) {
      state.searchResults = state.searchResults.filter((item) => item.session_id !== id);
      closeRemovedChat(id);
    }
    if (session) {
      const rows = session.deleted_at ? state.deletedRows : session.archived ? state.archiveRows : state.globalSessions;
      rows.set(id, session);
      for (const chat of [state, secondary]) syncOpenSession(chat, session);
    }
    if (p.archived_delta) {
      const cwd = folderKey(session?.project_cwd || session?.cwd || p.cwd);
      state.archiveCounts.set(cwd, Math.max(0, (state.archiveCounts.get(cwd) || 0) + p.archived_delta));
    }
    if (p.deleted_delta) {
      const cwd = folderKey(session?.project_cwd || session?.cwd || p.cwd);
      state.deletedCounts.set(cwd, Math.max(0, (state.deletedCounts.get(cwd) || 0) + p.deleted_delta));
      if (session?.native_session_id) loadHistory().catch(() => {});
    }
    // A folder page may have been read just before this update.
    if (state.folderRead) {
      const matches = state.listMode === "deleted" ? session?.deleted_at : session?.archived && !session.deleted_at;
      state.folderRead.set(id, matches ? session : null);
    }
    syncGlobalList();
  }

  async function loadSessions() {
    const request = ++state.listRequest;
    const beforeRead = state.globalAfter;
    const archive = state.listMode === "archive";
    const deleted = state.listMode === "deleted";
    const paged = archive || deleted;
    const params = new URLSearchParams({ limit: paged ? "500" : "50" });
    if (listCwd()) params.set("cwd", listCwd());
    if (archive) params.set("include_archived", "1");
    if (deleted) params.set("only_deleted", "1");
    const changes = new Map();
    state.folderRead = paged ? changes : null;
    const rows = new Map();
    let count = 0;
    let deletedCount = 0;
    try {
      while (true) {
        const res = await bridge.request("GET", `/api/sessions?${params}`);
        if (request !== state.listRequest) return;
        updatePeerRuns("sessions", res?.active_peer_runs);
        count = res?.archived_count || 0;
        deletedCount = res?.deleted_count || 0;
        const page = res?.sessions || [];
        for (const s of page) {
          if (deleted ? s.deleted_at : !s.deleted_at && Boolean(s.archived) === archive) rows.set(s.id, s);
        }
        if (!paged || page.length < 500 || rows.size >= (deleted ? deletedCount : count)) break;
        const last = page[page.length - 1];
        params.set("before", (deleted ? last.deleted_at : last.updated_at) + "|" + last.id);
      }
    } finally {
      if (state.folderRead === changes) state.folderRead = null;
    }
    for (const [id, s] of changes) {
      if (s) rows.set(id, s);
      else rows.delete(id);
    }
    if (deleted) state.deletedRows = rows;
    else if (archive) state.archiveRows = rows;
    else {
      state.sessionLinks = rows;
      if (state.globalSessions) {
        for (const [id, row] of rows) {
          const known = state.globalSessions.get(id);
          if (!known) continue;
          const version = compareSessionVersion(row, known);
          // Equal versions can differ in attention metadata. Keep the stream's value after a concurrent update.
          if (version > 0 || (version === 0 && state.globalAfter === beforeRead)) {
            state.globalSessions.set(id, row);
          }
        }
      }
    }
    const currentRows = !paged && state.globalSessions ? state.globalSessions : rows;
    for (const chat of [state, secondary]) {
      const current = chat.activeSession;
      if (!current || !rows.has(current.id)) continue;
      const latest = currentRows.get(current.id);
      syncOpenSession(chat, latest);
    }
    if (state.globalSessions) {
      syncGlobalList();
      return;
    }
    state.sessions = sessionsInFolder([...rows.values()], folderKey(listCwd()));
    state.archivedCount = count;
    state.deletedCount = deletedCount;
    renderSessionList();
    updateControls();
  }

  function updatePeerRuns(source, snapshot) {
    state.peerRunSources[source] = Array.isArray(snapshot) ? snapshot : [];
    const unique = new Map();
    for (const run of [...state.peerRunSources.sessions, ...state.peerRunSources.history]) unique.set(run.run_id, run);
    state.activePeerRuns = [...unique.values()];
  }

  async function loadHistory(isFollowup) {
    const request = ++state.historyRequest;
    if (state.historyTimer) {
      clearTimeout(state.historyTimer);
      state.historyTimer = null;
    }
    if (!isFollowup) {
      state.historyFollowups = 0;
    }
    const params = new URLSearchParams();
    params.set("limit", "80");
    if (listCwd()) params.set("cwd", listCwd());
    if (state.historyProviderFilter) {
      params.set("provider", state.historyProviderFilter);
    }
    if (state.historyQuery.trim()) {
      params.set("q", state.historyQuery.trim());
    }
    try {
      const res = await bridge.request("GET", `/api/history?${params.toString()}`);
      if (request !== state.historyRequest) return;
      state.historySupported = true;
      updatePeerRuns("history", res?.active_peer_runs);
      state.historyIndexing = Boolean(res && res._indexing);
      state.historyItems = Array.isArray(res && res.items) ? res.items : [];
      if (state.historyIndexing && state.historyFollowups < 8) {
        state.historyFollowups += 1;
        state.historyTimer = setTimeout(() => loadHistory(true), 2500);
      }
    } catch (err) {
      if (request !== state.historyRequest) return;
      state.historyIndexing = false;
      if (err && err.status === 404) {
        state.historySupported = false;
        state.historyItems = [];
      }
    }
    renderSessionList();
  }

  async function loadProjects(attempt = 0) {
    const token = ++state.projectRequest;
    try {
      const res = await bridge.request("GET", "/api/projects");
      if (token !== state.projectRequest || !Array.isArray(res?.projects)) return;
      if (state.taskDraft?.projectId && !state.taskDraft.cwd) {
        state.taskDraft.cwd = res.projects.find((project) => project.project_id === state.taskDraft.projectId)?.cwd;
        if (state.taskDraft.cwd) refreshDraftGit();
      }
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = "Проекты";
      const options = res.projects.map((project) => {
        const option = document.createElement("option");
        option.value = project.cwd;
        option.textContent = project.name;
        option.title = project.cwd;
        return option;
      });
      if (state.projectCwd && !options.some((option) => option.value === state.projectCwd)) {
        const option = document.createElement("option");
        option.value = state.projectCwd;
        option.textContent = shortPath(state.projectCwd);
        options.push(option);
      }
      el.projectFilter.replaceChildren(placeholder, ...options);
      el.projectFilter.value = state.projectCwd;
      updateSidebarFiltersButton();
      if (res._indexing && attempt < 8) {
        setTimeout(() => { if (token === state.projectRequest) loadProjects(attempt + 1); }, 2500);
      }
    } catch (_err) {} // Older gateways still support the workspace scope buttons.
  }

  function draftCwd() {
    return state.projectCwd || state.taskDraft?.cwd || state.workspaceCwd || ".";
  }

  function updateHeaderChrome() {
    const button = byId("btn-design");
    button.hidden = navigatorOnly() || !designEnabled() || !design.available;
    if (button.hidden) showDesignPanel(false);
    updateWorktreeControls();
  }

  function updateWorktreeControls() {
    byId("draft-worktree").hidden = navigatorOnly() || Boolean(state.activeSession || state.previewHistory || state.openingId);
    const loaded = draftGit?.cwd === draftCwd() ? draftGit : null;
    const git = loaded?.is_git === true;
    const available = state.models.filter((item) => item.supported && item.available);
    worktreeChoice.disabled = !git;
    raceButton.disabled = !git || !available.length || !wideEnough();
    byId("worktree-hint").textContent = !loaded || loaded.pending ? "Проверяю папку…" :
      loaded.error || (!git ? (loaded.reason?.includes("HEAD") ? loaded.reason : "Папка без git: файлы общие") :
        !wideEnough() ? "Для гонки расширьте панель до двух колонок." : "");
  }

  async function refreshDraftGit(recheck = false) {
    const cwd = draftCwd();
    if (draftGit?.cwd === cwd && (!recheck || draftGit.pending)) return;
    worktreeChoice.checked = false;
    const check = { cwd, pending: true };
    draftGit = check;
    updateWorktreeControls();
    try {
      const result = await bridge.request("GET", "/api/projects/git?" + new URLSearchParams({ cwd }));
      Object.assign(check, result);
    } catch (_err) {
      check.error = "Не удалось проверить папку для отдельной копии.";
    } finally {
      check.pending = false;
      if (draftGit === check) updateWorktreeControls();
    }
  }

  function worktreeRemoved(session) {
    return Boolean(session?.worktree_base_sha && !session.worktree_path);
  }

  function renderWorktreeHeader(chat) {
    const session = chat.activeSession;
    const prefix = chat === secondary ? "secondary-" : "";
    const branch = byId(prefix + "worktree-branch");
    branch.hidden = !session?.worktree_branch;
    branch.textContent = worktreeRemoved(session) ? "Копия удалена" : session?.worktree_branch || "";
    branch.title = session?.worktree_branch || "";
    byId("btn-" + prefix + "remove-worktree").hidden = !session?.worktree_path;
    byId("btn-" + prefix + "diff").hidden = !session || worktreeRemoved(session);
  }

  function option(value, label) {
    const element = document.createElement("option");
    element.value = value;
    element.textContent = label;
    return element;
  }

  function raceSelect(side, field) {
    return byId("sel-race-" + side + "-" + field);
  }

  function fillRaceModels(side) {
    const provider = raceSelect(side, "provider").value;
    const entry = state.models.find((item) => item.provider === provider);
    const select = raceSelect(side, "model");
    const models = entry?.models || [];
    select.replaceChildren(...(models.length ? models.map((model) => option(model.id, model.label || model.id))
      : [option(entry?.default_model || "", entry?.default_model || "Модель по умолчанию")]));
    if (models.some((model) => model.id === entry.default_model)) select.value = entry.default_model;
  }

  function openRace() {
    if (raceButton.disabled || raceDraft?.busy) return;
    const cwd = draftCwd();
    const providers = state.models.filter((item) => item.supported && item.available);
    for (const [index, side] of ["left", "right"].entries()) {
      const select = raceSelect(side, "provider");
      select.replaceChildren(...providers.map((item) => option(item.provider, item.label || item.provider)));
      select.value = (providers[index] || providers[0]).provider;
      fillRaceModels(side);
    }
    raceDraft = { cwd, taskDraft: state.taskDraft, openToken: state.openToken, composerText: el.inputText.value };
    byId("race-prompt").value = raceDraft.composerText;
    byId("race-status").textContent = cwd === "." ? "" : cwd;
    raceDialog.showModal();
  }

  async function startRace(event) {
    event.preventDefault();
    if (!raceDraft || raceDraft.busy) return;
    const prompt = byId("race-prompt").value.trim();
    const status = byId("race-status");
    if (!prompt) return;
    if (!wideEnough()) {
      status.textContent = "Расширьте панель до двух колонок.";
      return;
    }
    const run = raceDraft;
    const candidates = ["left", "right"].map((side) => {
      const provider = raceSelect(side, "provider").value;
      const model = raceSelect(side, "model").value;
      return { provider, ...(model ? { model } : {}) };
    });
    run.busy = byId("btn-race-start").disabled = true;
    status.textContent = "Создаю отдельные копии…";
    try {
      const response = await bridge.request("POST", "/api/races", {
        cwd: run.cwd, prompt, candidates, ...(run.taskDraft?.taskKey ? { task_key: run.taskDraft.taskKey } : {}),
      });
      raceDialog.close();
      if (state.openToken === run.openToken) {
        if (state.taskDraft === run.taskDraft) state.taskDraft = null;
        if (state.attachments.length || el.inputText.value !== run.composerText) {
          state.newSessionDraft = draft(state);
        }
        el.inputText.value = "";
        autoGrowInput();
        closeSecondary();
        setSplitOpen(true);
        const [left, right] = response.sessions;
        await Promise.all([openSession(left.id), openSession(right.id, secondary)]);
        for (const [session, chat] of [[left, state], [right, secondary]]) {
          const error = response.launch_errors?.[session.id];
          if (error && selectedId(chat) === session.id) showBanner("Гонка не запустилась: " + error, true, chat);
        }
      }
      await Promise.all([loadSessions(), loadProjects()]);
    } catch (err) {
      status.textContent = "Не удалось запустить гонку: " + err.message;
    } finally {
      run.busy = byId("btn-race-start").disabled = false;
    }
  }

  function sessionPath(id) {
    return "/api/sessions/" + encodeURIComponent(id);
  }

  function confirmWorktreeRemoval(chat) {
    const session = chat.activeSession;
    if (!session?.worktree_path || removal?.busy) return;
    removal = { id: session.id, force: false, confirmToken: "" };
    byId("worktree-remove-status").textContent = "Git удалит копию и ветку " + session.worktree_branch + ".";
    byId("worktree-blockers").replaceChildren();
    const button = byId("btn-worktree-confirm");
    button.textContent = "Удалить копию";
    button.disabled = false;
    removeDialog.showModal();
  }

  async function removeWorktree() {
    if (!removal || removal.busy) return;
    const run = removal;
    const host = state.host;
    const button = byId("btn-worktree-confirm");
    run.busy = button.disabled = true;
    let active = false;
    try {
      const payload = { force: run.force };
      if (run.force && run.confirmToken) payload.confirm_token = run.confirmToken;
      const { session } = await bridge.request("POST", sessionPath(run.id) + "/worktree/remove", payload);
      reviews.delete(hostKey(run.id, host));
      if (host !== state.host) return;
      for (const row of [state.activeSession, secondary.activeSession, state.globalSessions?.get(run.id),
        state.archiveRows.get(run.id), state.deletedRows.get(run.id)]) {
        if (row?.id === run.id) Object.assign(row, session);
      }
      removeDialog.close();
      updateControls();
      await loadSessions();
    } catch (err) {
      if (host !== state.host) return;
      const blockers = err.data?.blockers;
      byId("worktree-remove-status").textContent = blockers ?
        (blockers.active ? "Завершите ход, обработайте очередь и запросы разрешений, затем повторите удаление." :
          "При принудительном удалении перечисленные изменения будут потеряны.") : err.message;
      const list = byId("worktree-blockers");
      list.replaceChildren();
      if (blockers) {
        for (const [key, label] of [["dirty_files", "Изменённые файлы"], ["untracked_files", "Файлы вне индекса"],
          ["unmerged_commits", "Коммиты после общего основания"]]) {
          if (!blockers[key]?.length) continue;
          const heading = document.createElement("strong");
          heading.textContent = label;
          const entries = document.createElement("ul");
          for (const value of blockers[key]) {
            const entry = document.createElement("li");
            entry.textContent = value;
            entries.appendChild(entry);
          }
          list.appendChild(heading);
          list.appendChild(entries);
        }
        active = blockers.active;
        run.force = !active;
        run.confirmToken = !active && typeof err.data?.confirm_token === "string" ? err.data.confirm_token : "";
        button.textContent = run.force ? "Удалить с изменениями" : "Удалить копию";
      }
    } finally {
      run.busy = false;
      button.disabled = active;
    }
  }

  function updateReviewSend(review) {
    byId("btn-diff-send").disabled = review.busy || review.stale || !review.writable ||
      ![...review.notes.values()].some((note) => note.text.trim());
    byId("btn-diff-refresh").disabled = review.busy;
    for (const note of review.notes.values()) if (note.input) note.input.readOnly = review.busy;
  }

  function renderReviewNotes(review) {
    const host = byId("diff-notes");
    host.replaceChildren();
    for (const note of [...review.previous, ...review.notes.values()]) {
      const label = document.createElement("label");
      label.className = "diff-note";
      label.textContent = (note.previous ? "Черновик с прежней версии · " : "") + note.path + ":" + note.line +
        (note.side === "old" ? " · до изменения" : "");
      const text = document.createElement("textarea");
      text.rows = 2;
      text.maxLength = 8000;
      text.placeholder = "Что исправить в этой строке";
      text.value = note.text;
      text.readOnly = Boolean(note.previous);
      text.addEventListener("input", () => {
        note.text = text.value;
        review.key = "";
        updateReviewSend(review);
      });
      const discard = document.createElement("button");
      discard.type = "button";
      discard.className = "btn small ghost";
      discard.textContent = "Убрать замечание";
      discard.addEventListener("click", () => {
        if (review.busy) return;
        if (note.previous) review.previous = review.previous.filter((item) => item !== note);
        else review.notes.delete(note.context_hash);
        review.key = "";
        renderReviewNotes(review);
      });
      label.appendChild(text);
      host.appendChild(label);
      host.appendChild(discard);
      note.input = text;
    }
    updateReviewSend(review);
  }

  function addReviewNote(review, file, row) {
    if (review.busy || review.stale || !review.writable) return;
    if (!review.notes.has(row.context_hash)) {
      if (review.notes.size >= 50) {
        byId("diff-status").textContent = "Отправьте до 50 замечаний за раз.";
        return;
      }
      review.notes.set(row.context_hash, { diff_rev: review.snapshot.diff_rev, path: file.path,
        side: row.side, line: row.line, context_hash: row.context_hash, text: "" });
      renderReviewNotes(review);
    }
    review.notes.get(row.context_hash).input.focus();
  }

  function renderReview(review) {
    const host = byId("diff-files");
    const snapshot = review.snapshot;
    host.replaceChildren();
    snapshot.files.forEach((file, index) => {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = file.path + "  +" + file.additions + "  −" + file.deletions;
      details.appendChild(summary);
      details.open = index === 0;
      const lines = document.createElement("div");
      lines.className = "diff-lines";
      details.appendChild(lines);
      function renderLines() {
        if (lines.children.length) return;
        if (!file.hunks.length) {
          const info = document.createElement("p");
          info.textContent = "Изменение без текстовых строк.";
          lines.appendChild(info);
        }
        for (const hunk of file.hunks) {
          const boundary = document.createElement("div");
          boundary.className = "diff-boundary";
          boundary.textContent = "@@ -" + hunk.old_start + "," + hunk.old_count +
            " +" + hunk.new_start + "," + hunk.new_count + " @@";
          lines.appendChild(boundary);
          for (const row of hunk.lines) {
            const line = document.createElement(review.writable ? "button" : "div");
            line.type = "button";
            line.className = "diff-line " + (row.kind === "+" ? "diff-add" : row.kind === "-" ? "diff-remove" : "");
            line.title = review.writable ? "Добавить замечание к строке " + row.line : "";
            for (const text of [row.old_line ?? "", row.new_line ?? "", row.kind + " " + row.text]) {
              const cell = document.createElement("span");
              cell.textContent = text;
              line.appendChild(cell);
            }
            if (review.writable) line.addEventListener("click", () => addReviewNote(review, file, row));
            lines.appendChild(line);
          }
        }
      }
      if (details.open) renderLines();
      details.addEventListener("toggle", () => { if (details.open) renderLines(); });
      host.appendChild(details);
    });
    if (snapshot.untracked_files.length) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "Новые файлы (" + snapshot.untracked_files.length + (snapshot.untracked_truncated ? "+" : "") + ")";
      details.appendChild(summary);
      const list = document.createElement("ul");
      for (const path of snapshot.untracked_files) {
        const entry = document.createElement("li");
        entry.textContent = path;
        list.appendChild(entry);
      }
      details.appendChild(list);
      host.appendChild(details);
    }
    renderReviewNotes(review);
  }

  async function refreshReview() {
    const review = activeReview;
    if (!review || review.busy) return;
    const status = byId("diff-status");
    review.busy = true;
    status.textContent = "Читаю изменения…";
    updateReviewSend(review);
    try {
      const snapshot = await bridge.request("GET", sessionPath(review.id) + "/diff");
      if (review.snapshot && (review.stale || review.snapshot.diff_rev !== snapshot.diff_rev)) {
        for (const note of review.notes.values()) if (note.text.trim()) review.previous.push({ ...note, previous: true });
        review.notes.clear();
        review.key = "";
      }
      review.snapshot = snapshot;
      review.stale = false;
      if (activeReview !== review) return;
      const hasFiles = snapshot.files.length || snapshot.untracked_files.length;
      status.textContent = review.previous.length ? "Перепроверьте изменения и привяжите черновики к актуальным строкам." :
        hasFiles ? (review.writable ? "Выберите строку, чтобы оставить замечание." : "") : "Изменений нет.";
      renderReview(review);
    } catch (err) {
      review.stale = true;
      if (activeReview === review) status.textContent = err.message;
    } finally {
      review.busy = false;
      if (activeReview === review) updateReviewSend(review);
    }
  }

  function openReview(chat) {
    const session = chat.activeSession;
    if (!session || worktreeRemoved(session)) return;
    const key = hostKey(session.id);
    let review = reviews.get(key);
    if (!review) {
      review = { id: session.id, notes: new Map(), previous: [], stale: true };
      reviews.set(key, review);
    }
    review.writable = !session.deleted_at;
    review.chat = chat;
    activeReview = review;
    byId("diff-title").textContent = "Изменения · " + (session.title || session.id);
    byId("diff-files").replaceChildren();
    byId("diff-notes").replaceChildren();
    diffDialog.showModal();
    return refreshReview();
  }

  async function sendReview() {
    const review = activeReview;
    if (!review || byId("btn-diff-send").disabled) return;
    review.key ||= genUuid();
    review.busy = true;
    updateReviewSend(review);
    const comments = [...review.notes.values()].filter((note) => note.text.trim())
      .map(({ input, ...note }) => note);
    try {
      const response = await bridge.request("POST", sessionPath(review.id) + "/diff/comment",
        { comments, idempotency_key: review.key });
      review.notes.clear();
      review.key = "";
      if (activeReview === review) {
        diffDialog.close();
        if (selectedId(review.chat) === review.id) {
          showBanner(response.queued ? "Замечания добавлены в очередь." : "Замечания отправлены в чат.", false, review.chat);
        }
      }
    } catch (err) {
      if (err.status === 409 && err.data?.stale) review.stale = true;
      if (activeReview === review) byId("diff-status").textContent = review.stale
        ? "Diff устарел. Обновите изменения и перепроверьте строки. Текст замечаний сохранён." : err.message;
    } finally {
      review.busy = false;
      if (activeReview === review) updateReviewSend(review);
    }
  }

  function wireWorktrees() {
    raceButton.addEventListener("click", openRace);
    for (const side of ["left", "right"]) raceSelect(side, "provider").addEventListener("change", () => fillRaceModels(side));
    byId("race-form").addEventListener("submit", startRace);
    byId("btn-diff").addEventListener("click", () => openReview(state));
    byId("btn-secondary-diff").addEventListener("click", () => openReview(secondary));
    byId("btn-diff-refresh").addEventListener("click", refreshReview);
    byId("btn-diff-send").addEventListener("click", sendReview);
    byId("btn-remove-worktree").addEventListener("click", () => confirmWorktreeRemoval(state));
    byId("btn-secondary-remove-worktree").addEventListener("click", () => confirmWorktreeRemoval(secondary));
    byId("btn-worktree-confirm").addEventListener("click", removeWorktree);
  }

  function scheduleSearch() {
    if (state.searchTimer) clearTimeout(state.searchTimer);
    const token = ++state.searchRequest;
    state.searchResults = [];
    state.searchError = "";
    const query = state.historyQuery.trim();
    state.searchPending = Boolean(query);
    if (query) state.searchTimer = setTimeout(() => loadSearch(token, query), 250);
    renderSessionList();
  }

  async function loadSearch(token, query, attempt = 0, offset = 0) {
    const params = new URLSearchParams({ q: query, limit: "40" });
    if (listCwd()) params.set("cwd", listCwd());
    if (offset) params.set("offset", offset);
    try {
      const res = await bridge.request("GET", `/api/search?${params.toString().replace(/\./g, "%2E")}`);
      if (token !== state.searchRequest) return;
      const found = offset ? [...state.searchResults] : [];
      const key = (item) => item.session_id || R.nativeKey(item.provider, item.native_session_id || item.native_id);
      const seen = new Set(found.map(key));
      for (const item of res?.items || []) {
        if (!seen.has(key(item))) {
          found.push(item);
          seen.add(key(item));
        }
      }
      state.searchResults = found.slice(0, 40);
      const next = Number.isSafeInteger(res?.next_offset) && res.next_offset > offset && found.length < 40;
      const refresh = !next && res?._indexing && attempt < 8;
      state.searchPending = Boolean(next || refresh);
      if (next) state.searchTimer = setTimeout(() => loadSearch(token, query, attempt, res.next_offset), 250);
      else if (refresh) state.searchTimer = setTimeout(() => loadSearch(token, query, attempt + 1), 2500);
    } catch (err) {
      if (token !== state.searchRequest) return;
      state.searchPending = false;
      state.searchError = `Поиск по тексту недоступен · ${err.message}`;
    }
    renderSessionList();
  }

  function clearConversation(chat = state) {
    if (chat === state) state.editing?.cancel();
    chat.openingId = "";
    chat.activeSession = null;
    chat.contextStats = null;
    chat.retrying = false;
    chat.retryButton = null;
    chat.sessionError = "";
    chat.reviewMessageId = null;
    chat.reviewPending = false;
    chat.refusalFallback = null;
    chat.previewHistory = null;
    chat.messages = [];
    chat.streamingMsg = null;
    chat.queuedMessages = [];
    chat.pendingPermissions.clear();
    chat.turnError = "";
    chat.lastEventId = 0;
    chat.renderedReplyEventId = 0;
    chat.pendingDraftKey = "";
    if (chat === secondary) {
      chat.attachments = [];
      renderAttachments(chat);
      chat.view.inputText.value = "";
      autoGrowInput(chat);
    }
    showBanner("", false, chat);
    renderTimeline(chat);
    renderQueue(chat);
    renderPermissions(chat);
  }

  function markSelectedRow() {
    const id = state.openingId || state.activeSession?.id || "";
    const previous = state.renderedSelection;
    if (id !== previous && (state.groupSelectionIds.has(id) || state.groupSelectionIds.has(previous))) {
      renderSessionList();
      return;
    }
    state.renderedSelection = id;
    const item = state.previewHistory;
    for (const row of el.sessionList.children) {
      if (!row.dataset?.nodeKey) continue;
      const selected = (id && row.dataset.sessionId === id)
        || (item && row.dataset.historyId === item.provider + ":" + item.native_id);
      row.classList.toggle("active", Boolean(selected));
      markSecondaryRow(row, row.dataset.nodeKey);
    }
  }

  async function previewHistoryItem(item, chat = state) {
    if (chat === state && opensSeparateTab(item.gateway_session_id, R.nativeKey(item.provider, item.native_id))) {
      return openInTab(item, item.gateway_session_id);
    }
    if (chat === state) {
      showMobileChat(true);
      el.sidebar.classList.remove("drawer-open");
      if (sameHistory(secondary.previewHistory || secondary.activeSession, item)) closeSecondary();
    }
    const token = ++chat.openToken;
    saveWebDraft(chat);
    detachStream(chat);
    clearConversation(chat);
    chat.previewHistory = item;
    restoreWebDraft(chat);
    if (chat === state) {
      const target = historyTarget(item);
      if (target) el.selProvider.value = target;
      renderModelAndEffortOptions();
      renderPermissionModes(modeForOtherChat());
    }
    markSelectedRow();
    refreshChatControls(chat);
    try {
      const res = await bridge.request("GET",
        `/api/history/${encodeURIComponent(item.provider)}/${encodeURIComponent(item.native_id)}?max_messages=100`);
      if (token !== chat.openToken) return;
      if (res?.item) {
        chat.previewHistory = res.item;
        if (chat === state) {
          const provider = historyTarget(res.item);
          if (provider) el.selProvider.value = provider;
          renderModelAndEffortOptions();
        }
        refreshChatControls(chat);
      }
      chat.messages = Array.isArray(res?.messages) ? res.messages : [];
      showBanner(res?.truncated ? "Показаны последние 100 сообщений этого чата." : "", false, chat);
      renderTimeline(chat);
    } catch (err) {
      if (token !== chat.openToken) return;
      showBanner(`Не удалось открыть прошлый чат: ${err.message}`, true, chat);
    }
  }

  function taskUrl(key) {
    return `${state.taskTrackerUrl}/#t=${key}`;
  }

  function openTask(key) {
    const url = taskUrl(key);
    if (typeof bridge.openExternal === "function") {
      return bridge.openExternal(url).catch((err) => showBanner(err.message, true));
    }
    window.open?.(url, "_blank", "noopener,noreferrer");
  }

  function copyTaskKey(key) {
    return copyTextToClipboard(key, `Ключ задачи скопирован: ${key}`);
  }

  function copyTextToClipboard(text, notice) {
    if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) return;
    return navigator.clipboard.writeText(String(text || "")).then(() => {
      if (notice) showBanner(notice, false, state, 2000);
    }).catch(() => {});
  }

  async function openHistoryForContinue({ transfer, item, explicitTarget }, chat = state) {
    const sourceItem = item || chat.previewHistory;
    if (!sourceItem) return;
    const fromMenu = Boolean(item && !sameHistory(item, chat.previewHistory));
    const openSeparate = chat === state && (navigatorOnly() ||
      ((tabs.enabled || tabs.view === "session") && fromMenu) || (tabs.view === "session" && transfer));
    const token = chat.openToken;
    const request = Symbol();
    chat.continueRequest = request;
    const target = explicitTarget
      || (chat === secondary && sourceItem.requires_context_transfer ? historyTarget(sourceItem)
        : transfer ? el.selProvider.value : sourceItem.profile || sourceItem.provider);
    const selected = chat === state && target === el.selProvider.value;
    const body = { mode: chat === secondary ? "default" : selected ? el.selMode.value || "default" : modeForOtherChat() };
    if (target) body.target_provider = target;
    if (target && selected) {
      body.model = el.selModel.value;
      body.effort = el.selEffort.value;
    } else if (!transfer && !sourceItem.requires_context_transfer) {
      if (sourceItem.model) body.model = sourceItem.model;
      if (sourceItem.effort != null) body.effort = sourceItem.effort;
    }
    try {
      const res = await bridge.request("POST",
        `/api/history/${encodeURIComponent(sourceItem.provider)}/${encodeURIComponent(sourceItem.native_id)}/open`, body);
      if (token !== chat.openToken || request !== chat.continueRequest || !res?.session) return;
      if (openSeparate) return openInTab(res.session, res.session.id);
      if (tabs.view !== "session") await Promise.all([loadSessions(), loadHistory()]);
      if (token !== chat.openToken || request !== chat.continueRequest) return;
      await openSession(res.session.id, chat, null, R.nativeKey(sourceItem.provider, sourceItem.native_id));
      if (chat.activeSession?.id === res.session.id) chat.view.inputText.focus();
    } catch (err) {
      if (token === chat.openToken && request === chat.continueRequest) showBanner(`Не удалось продолжить чат: ${err.message}`, true, chat);
    }
  }

  async function openSession(sessionId, chat = state, snapshot = null, historyKey = "") {
    if (chat === state && opensSeparateTab(sessionId, historyKey)) {
      return openInTab(null, sessionId);
    }
    if (chat === state) {
      showMobileChat(true);
      el.sidebar.classList.remove("drawer-open");
    }
    const other = chat === state ? secondary : state;
    if (selectedId(other) === sessionId) {
      closeSecondary();
      if (chat === secondary) return;
    }
    const token = ++chat.openToken;
    saveWebDraft(chat);
    detachStream(chat);
    clearConversation(chat);
    chat.openingId = sessionId;
    restoreWebDraft(chat);
    markSelectedRow();
    refreshChatControls(chat);
    let res;
    try {
      res = snapshot || await bridge.request("GET", `/api/sessions/${encodeURIComponent(sessionId)}`);
    } catch (err) {
      if (token !== chat.openToken) return;
      saveWebDraft(chat);
      chat.openingId = "";
      restoreWebDraft(chat);
      markSelectedRow();
      refreshChatControls(chat);
      showBanner(`Не удалось открыть чат: ${err.message}`, true, chat);
      return;
    }
    if (token !== chat.openToken) return;
    if (sameHistory(other.previewHistory, res.session)) {
      closeSecondary();
      if (chat === secondary) return;
    }
    chat.openingId = "";
    chat.activeSession = res.session;
    chat.streamEpoch = res.epoch || state.globalEpoch;
    chat.renderedReplyEventId = res.session.last_reply_event_id || res.session.unread_reply_event_id || 0;
    chat.contextStats = res.context_stats || null;
    if (!chat.contextStats) updateContextStats(res.session, chat);
    const sameEpoch = !res.epoch || !state.globalEpoch || res.epoch === state.globalEpoch;
    const latest = sameEpoch ? state.globalSessions?.get(sessionId) ||
      state.archiveRows.get(sessionId) || state.deletedRows.get(sessionId) : null;
    if (latest && compareSessionVersion(latest, res.session) > 0) {
      Object.assign(chat.activeSession, latest);
      updateContextStats(latest, chat);
    } else if (latest && state.globalSessions?.has(sessionId) && !res.session.archived && !res.session.deleted_at
        && compareSessionVersion(res.session, latest) > 0) {
      state.globalSessions.set(sessionId, { ...res.session });
      syncGlobalList();
    }
    chat.messages = Array.isArray(res.messages) ? res.messages : [];
    chat.queuedMessages = Array.isArray(res.queued_messages) ? res.queued_messages : [];
    const streamAfter = typeof res.stream_after_event_id === "number"
      ? res.stream_after_event_id : Number(res.session.last_event_id) || 0;
    chat.lastEventId = streamAfter;
    for (const p of (res.pending_permissions || [])) {
      if (p && p.request_id) chat.pendingPermissions.set(p.request_id, p);
    }
    if (chat === state) {
      el.selProvider.value = chat.activeSession.provider;
      renderModelAndEffortOptions();
      renderPermissionModes(chat.activeSession.mode);
    } else if (chat === secondary) {
      renderSecondarySettings();
    }
    chat.sessionError = res.last_error || (res.session.status === "error" ? "Ошибка выполнения" : "");
    chat.reviewMessageId = res.review_message_id || null;
    chat.refusalFallback = res.refusal_fallback || null;
    showSessionBanner(chat);
    markSelectedRow();
    renderPermissions(chat);
    renderQueue(chat);
    renderTimeline(chat);
    refreshChatControls(chat);
    attachStream(sessionId, streamAfter, chat);
    markReplyRead(chat);
  }

  function markReplyRead(chat) {
    const session = chat.activeSession;
    const eventId = chat.renderedReplyEventId;
    if (navigatorOnly() || document.visibilityState === "hidden" || !state.quotaVisible || !session || session.deleted_at ||
        (chat === state && mobileChats() && !shell.classList.contains("web-show-chat")) ||
        !eventId || eventId <= (session.read_reply_event_id || 0) || eventId === chat.readReplyRequest ||
        (chat === secondary && (!state.secondaryOpen || !wideEnough()))) return;
    chat.readReplyRequest = eventId;
    patchMetadata(session.id, { read_reply_event_id: eventId }, { quiet: true }).finally(() => {
      if (chat.readReplyRequest === eventId) chat.readReplyRequest = 0;
    });
  }

  function createNewSessionDraft() {
    ++state.openToken;
    saveWebDraft(state);
    detachStream();
    clearConversation();
    showMobileChat(true);
    restoreWebDraft(state);
    if (state.newSessionDraft) {
      restoreDraft(state, state.newSessionDraft);
      state.newSessionDraft = null;
    }
    el.sidebar.classList.remove("drawer-open");
    if (state.autoRouting && state.models.some((m) => m.supported && m.available)) {
      el.selProvider.value = "auto";
      renderModelAndEffortOptions();
    }
    renderPermissionModes(modeForOtherChat());
    worktreeChoice.checked = false;
    markSelectedRow();
    updateControls();
    el.inputText.focus();
    return refreshDraftGit(true);
  }

  function closeRemovedChat(sessionId) {
    if (selectedId(secondary) === sessionId) closeSecondary();
    if (selectedId(state) === sessionId) createNewSessionDraft();
  }

  async function deleteSession(sessionId, permanent) {
    try {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}`;
      if (permanent) await bridge.request("DELETE", path);
      else await bridge.request("POST", path + "/trash", {});
      closeRemovedChat(sessionId);
      await Promise.all([loadSessions(), loadHistory()]);
    } catch (err) {
      showBanner(`Не удалось удалить сессию: ${err.message}`, true);
    }
  }

  async function restoreSession(sessionId) {
    const host = state.host;
    try {
      const { session } = await bridge.request("POST", `/api/sessions/${encodeURIComponent(sessionId)}/restore`, {});
      if (host !== state.host) return;
      resetDelete();
      for (const chat of [state, secondary]) {
        if (chat.activeSession?.id === sessionId) Object.assign(chat.activeSession, session);
      }
      await Promise.all([loadSessions(), loadHistory()]);
    } catch (err) {
      if (host === state.host) showBanner(`Не удалось восстановить чат: ${err.message}`, true);
    }
  }

  async function dismissErrors() {
    try {
      const cwd = listCwd();
      await bridge.request("POST", "/api/sessions/dismiss-errors", cwd ? { cwd } : {});
      await loadSessions();
    } catch (err) {
      showBanner(`Не удалось снять ошибки: ${err.message}`, true);
    }
  }

  async function performHandoff() {
    if (!state.activeSession) return;
    const token = state.openToken;
    const provider = el.selHandoffProvider.value;
    const model = el.selHandoffModel.value;
    if (!provider) return;
    const entry = state.models.find((m) => m.provider === provider);
    const allowedModes = entry?.permission_modes?.length ? entry.permission_modes : LEGACY_PERMISSION_MODES;
    const selectedMode = el.selHandoffMode?.value;
    const mode = allowedModes.some((item) => item.id === selectedMode) ? selectedMode : modeForOtherChat(provider);
    const body = { provider, model, mode };
    const effort = el.selHandoffEffort?.value || "";
    const hasModelCatalog = Boolean(entry && ((Array.isArray(entry.models) && entry.models.length) || entry.default_model));
    if (effort || hasModelCatalog) body.effort = effort;
    el.btnHandoffGo.disabled = true;
    try {
      const res = await bridge.request("POST", `/api/sessions/${encodeURIComponent(state.activeSession.id)}/handoff`, body);
      if (token !== state.openToken) return;
      el.handoffBar.hidden = true;
      if (res && res.session) {
        if (tabs.enabled || tabs.view === "session") return openInTab(res.session, res.session.id);
        await loadSessions();
        if (token !== state.openToken) return;
        await openSession(res.session.id);
        if (state.activeSession?.id === res.session.id) el.inputText.focus();
      }
    } catch (err) {
      if (token === state.openToken) showBanner(`Ошибка передачи чата: ${err.message}`, true);
    } finally {
      el.btnHandoffGo.disabled = false;
    }
  }

  function renderQueue(chat = state) {
    chat.view.queueTray.replaceChildren();
    chat.view.queueTray.hidden = chat.queuedMessages.length === 0;
    if (chat.view.queueTray.hidden) return;
    const heading = document.createElement("strong");
    heading.textContent = `Очередь (${chat.queuedMessages.length})`;
    chat.view.queueTray.appendChild(heading);
    chat.queuedMessages.forEach((item, index) => {
      const row = document.createElement("div");
      row.className = "queue-row";
      const label = document.createElement("span");
      label.className = "queue-text";
      label.textContent = `${index + 1}. ${item.text || ""} · вложений: ${(item.attachments || []).length}`;
      row.appendChild(label);
      for (const [caption, action] of [["Сейчас", "send-now"], ["В редактор", "edit"], ["×", "delete"]]) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "btn small"; button.textContent = caption;
        button.addEventListener("click", async () => {
          if (!chat.activeSession) return;
          const token = chat.openToken;
          if (action === "edit" && (chat.view.inputText.value || chat.attachments.length)) {
            showBanner("Очистите редактор перед переносом сообщения.", true, chat); return;
          }
          if (action === "edit") { chat.view.inputText.disabled = true; }
          const path = `/api/sessions/${encodeURIComponent(chat.activeSession.id)}/queue/${encodeURIComponent(item.id)}`;
          try {
            const result = await bridge.request(action === "send-now" ? "POST" : "DELETE", path + (action === "send-now" ? "/send-now" : ""), {});
            if (token !== chat.openToken) return;
            if (result.queue) { chat.queuedMessages = result.queue; renderQueue(chat); }
            if (action === "edit") {
              chat.view.inputText.value = item.text; autoGrowInput(chat); chat.attachments = item.attachments || [];
              chat.pendingDraftKey = ""; renderAttachments(chat); chat.view.inputText.focus();
            }
          } catch (err) { if (token === chat.openToken) showBanner(`Ошибка очереди: ${err.message}`, true, chat); }
          finally { if (action === "edit" && token === chat.openToken) refreshChatControls(chat); }
        });
        row.appendChild(button);
      }
      chat.view.queueTray.appendChild(row);
    });
  }

  function autoGrowInput(chat = state) {
    chat.view.inputText.style.height = "auto";
    chat.view.inputText.style.height = Math.max(54, Math.min(220, chat.view.inputText.scrollHeight)) + "px";
  }

  async function sendMessage(immediate = false, retry = null, chat = state, prepared = null) {
    const token = chat.openToken;
    const host = state.host;
    if (chat.openingId || chat.sendingToken === token) return;
    let session = chat.activeSession;
    if (session?.deleted_at || worktreeRemoved(session)) return;
    if (chat === secondary && !session) return;
    const busy = isSessionBusy(chat);
    const text = prepared ? prepared.text : retry ? retry.text || "" : chat.view.inputText.value.trim();
    const draftAttachments = prepared ? prepared.attachments : retry ? retry.attachments || [] : chat.attachments.slice();
    if ((!text && !draftAttachments.length) || (chat.previewHistory && !chat.activeSession)) return;
    if (chat.activeSession && state.savingSettings.has(hostKey(chat.activeSession.id))) return;
    showBanner("", false, chat);
    if (retry) chat.retrying = true;
    else if (!prepared && !chat.pendingDraftKey) chat.pendingDraftKey = genUuid();
    const idempotencyKey = prepared ? prepared.key : retry ? genUuid() : chat.pendingDraftKey;
    const attachments = draftAttachments.map(({ previewDataUrl, ...item }) => item);
    chat.sendingToken = token;
    chat.view.btnSend.disabled = true;

    try {
      let routeNotice = "";
      if (!session) {
        let provider = el.selProvider.value;
        let model = el.selModel.value;
        let effort = el.selEffort.value;
        let mode = el.selMode.value || "default";
        if (provider === "auto") {
          const decision = await bridge.request("POST", "/api/route", {
            text,
            attachments,
            cwd: draftCwd(),
            mode,
          });
          if (token !== chat.openToken) return;
          provider = decision.provider;
          model = decision.model || "";
          effort = decision.effort || "";
          mode = decision.mode || mode;
          const pLabel = R.PROVIDER_LABELS[provider] || provider;
          const mLabel = model ? ` · ${model}` : "";
          const eLabel = effort ? ` (${effort})` : "";
          const rev = decision.reviewer
            ? `. Контроль подхода: ${R.PROVIDER_LABELS[decision.reviewer.provider] || decision.reviewer.provider} (${decision.reviewer.model}${decision.reviewer.effort ? " " + decision.reviewer.effort : ""})`
            : "";
          routeNotice = `Автовыбор: ${pLabel}${mLabel}${eLabel} — ${decision.reason || ""}${rev}`;
        }
        const created = await bridge.request("POST", "/api/sessions", {
          provider,
          model,
          effort,
          mode,
          cwd: draftCwd(),
          ...(!worktreeChoice.disabled && worktreeChoice.checked ? { worktree: true } : {}),
          title: R.draftTitle(text),
          task_key: state.taskDraft?.taskKey || "",
          ...(state.taskDraft?.projectId && !state.projectCwd ? { project_id: state.taskDraft.projectId,
            cwd: state.taskDraft.cwd || undefined } : {}),
        });
        if (host !== state.host) return;
        state.taskDraft = null;
        loadProjects();
        session = created.session;
        if (token === chat.openToken) {
          chat.activeSession = session;
          chat.lastEventId = Number(session.last_event_id) || 0;
          if (chat === state) {
            el.selProvider.value = session.provider;
            renderModelAndEffortOptions();
            renderPermissionModes(session.mode || mode);
          }
          if (routeNotice) showBanner(routeNotice, false, chat);
          attachStream(session.id, chat.lastEventId, chat);
          loadSessions().catch(() => {});
        }
      }

      const posted = await bridge.request("POST", `/api/sessions/${encodeURIComponent(session.id)}/messages`, {
        text,
        idempotency_key: idempotencyKey,
        attachments,
        for_user: true,
        delivery: immediate ? "immediate" : (busy ? "queue" : "default"),
      });
      if (token !== chat.openToken) return true;

      if (!retry && !prepared) {
        if (chat.pendingDraftKey === idempotencyKey) chat.pendingDraftKey = "";
        chat.attachments = chat.attachments.filter((item) => !draftAttachments.includes(item));
        renderAttachments(chat);
        if (chat.view.inputText.value.trim() === text) {
          chat.view.inputText.value = "";
          autoGrowInput(chat);
        }
      }

      if (posted && !posted.queued && !chat.messages.some((m) => m.id === posted.message_id)) {
        const message = {
          id: posted.message_id,
          role: "user",
          text,
          attachments,
          created_at: new Date().toISOString(),
        };
        chat.messages.push(message);
        appendMessage(message, chat);
      }
      refreshChatControls(chat);
      return true;
    } catch (err) {
      if (token !== chat.openToken) return;
      refreshChatControls(chat);
      if (retry) chat.retrying = false;
      showBanner(`Ошибка отправки: ${err.message}`, true, chat);
    } finally {
      if (chat.sendingToken === token) chat.sendingToken = null;
      if (retry && token === chat.openToken) { chat.retrying = false; refreshChatControls(chat); }
    }
  }

  async function answerPermission(requestId, optionId, cardEl, chat = state) {
    if (!chat.activeSession) return;
    const token = chat.openToken;
    cardEl.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await bridge.request("POST", `/api/sessions/${encodeURIComponent(chat.activeSession.id)}/permission`, {
        request_id: requestId,
        option_id: optionId,
      });
      if (token !== chat.openToken) return;
      chat.pendingPermissions.delete(requestId);
      renderPermissions(chat);
      refreshChatControls(chat);
    } catch (err) {
      if (token !== chat.openToken) return;
      showBanner(`Не удалось передать разрешение: ${err.message}`, true, chat);
      cardEl.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    }
  }

  async function interruptTurn(chat = state) {
    if (!chat.activeSession) return;
    const token = chat.openToken;
    try {
      await bridge.request("POST", `/api/sessions/${encodeURIComponent(chat.activeSession.id)}/interrupt`, {});
    } catch (err) {
      if (token !== chat.openToken) return;
      showBanner(`Ошибка прерывания: ${err.message}`, true, chat);
    }
  }

  async function syncSessionSettings(fields, chat = state) {
    if (!chat.activeSession || isSessionBusy(chat)) return;
    const sessionId = chat.activeSession.id;
    const host = state.host;
    const key = hostKey(sessionId, host);
    if (state.savingSettings.has(key)) return;
    const payload = fields || (chat === state
      ? { model: el.selModel.value, effort: el.selEffort.value }
      : { model: secondary.view.selModel.value, effort: secondary.view.selEffort.value });
    state.savingSettings.add(key);
    refreshChatControls(chat);
    try {
      const res = await bridge.request("PATCH", `/api/sessions/${encodeURIComponent(sessionId)}`, payload);
      if (host === state.host && chat.activeSession?.id === sessionId && res && res.session) {
        const { model, effort, mode } = res.session;
        Object.assign(chat.activeSession, { model, effort, mode });
        if (chat === state) {
          renderModelAndEffortOptions();
          renderPermissionModes(mode);
        } else {
          renderSecondarySettings();
        }
      }
    } catch (err) {
      if (host === state.host && chat.activeSession?.id === sessionId) {
        if (chat === state) {
          renderModelAndEffortOptions();
          renderPermissionModes(chat.activeSession.mode);
        } else {
          renderSecondarySettings();
        }
        showBanner(`Не удалось обновить параметры: ${err.message}`, true, chat);
      }
    } finally {
      state.savingSettings.delete(key);
      if (host === state.host) refreshChatControls(chat);
    }
  }

  async function addAttachmentFromEditor(selectionOnly) {
    try {
      const ctx = await bridge.requestEditorContext();
      if (!ctx || !ctx.path) {
        showBanner("Нет открытого файла в редакторе.", false);
        return;
      }
      if (selectionOnly && !ctx.selection) {
        showBanner("В активном файле ничего не выделено.", false);
        return;
      }
      state.attachments.push({
        type: selectionOnly ? "selection" : "file",
        path: ctx.path,
        start_line: ctx.startLine || null,
        end_line: ctx.endLine || null,
        selection: selectionOnly ? ctx.selection : undefined,
      });
      state.pendingDraftKey = "";
      renderAttachments();
      showBanner("", false);
    } catch (err) {
      showBanner(`Ошибка чтения редактора: ${err.message}`, true);
    }
  }

  function selectedId(chat) {
    return chat.openingId || chat.activeSession?.id;
  }

  function sameHistory(a, b) {
    const key = a && R.nativeKey(a.provider, a.native_id || a.native_session_id);
    return Boolean(key && b && key === R.nativeKey(b.provider, b.native_id || b.native_session_id));
  }

  function wideEnough() {
    return !navigatorOnly() && tabs.view !== "session" && (shell.clientWidth ?? window.innerWidth) >= 980;
  }

  function markSecondaryRow(row, key) {
    const selected = state.secondaryOpen && (row.dataset.sessionId && row.dataset.sessionId === selectedId(secondary)
      || secondary.previewHistory && key === R.nativeKey(secondary.previewHistory.provider, secondary.previewHistory.native_id)
      || key === state.secondaryPeer?.key);
    row.classList.toggle("active-secondary", Boolean(selected));
    row.querySelector(".secondary-badge").hidden = !selected;
  }

  function refreshChatControls(chat) {
    if (chat === state) return updateControls();
    const session = chat.activeSession;
    renderWorktreeHeader(chat);
    const item = session || chat.previewHistory || state.secondaryPeer?.item;
    renderDeletedBar(chat);
    updateDismissButton(chat);
    const provider = item?.profile || item?.provider;
    byId("secondary-title").textContent = item?.title || item?.short_id || "Второй чат";
    byId("secondary-provider").textContent = R.PROVIDER_LABELS[provider] || provider || "";
    const status = R.chatStatus(item?.status || item?.live_status || "idle");
    byId("secondary-status").textContent = item ? status.label : "";
    byId("secondary-status").className = item ? "chat-status " + status.tone : "";
    const indicator = R.formatContextIndicator(chat.contextStats, provider, state.quotas, state.models);
    const badge = byId("secondary-context");
    badge.hidden = !indicator.text;
    badge.textContent = indicator.text;
    badge.className = "pill context-badge " + indicator.tone;
    byId("secondary-history-bar").hidden = !chat.previewHistory;
    byId("btn-secondary-promote").disabled = !session && !chat.previewHistory;
    byId("secondary-composer").hidden = !session;
    updateSecondarySettingsState();
    const busy = isSessionBusy(chat);
    byId("btn-secondary-stop").hidden = !busy;
    byId("btn-secondary-queue").hidden = !busy;
    chat.view.btnSend.hidden = busy;
    chat.view.btnSend.disabled = !session || Boolean(session.deleted_at) || worktreeRemoved(session);
    chat.view.inputText.disabled = chat.view.btnSend.disabled;
    if (chat.retryButton) chat.retryButton.hidden = !canRetry(chat) || chat.messages.at(-1)?.role !== "system";
    chat.view.welcome.textContent = chat.openingId ? "Загружаю чат…"
      : state.secondaryPeer ? "Вызов выполняется, запись разговора ещё создаётся…"
      : item ? "В этом чате пока нет сообщений." : "Выберите «Открыть во второй колонке» в меню чата.";
  }

  function setSplitOpen(open) {
    state.secondaryOpen = open;
    secondaryPane.hidden = splitResizer.hidden = !open;
    shell.classList.toggle("split-open", open);
    splitToggle.setAttribute("aria-pressed", String(open));
  }

  function closeSecondary() {
    ++secondary.openToken;
    detachStream(secondary);
    state.secondaryPeer = null;
    clearTimeout(state.secondaryPeerTimer);
    setSplitOpen(false);
    clearConversation(secondary);
    markSelectedRow();
  }

  function openSecondaryNode(node) {
    if (!wideEnough()) return;
    const id = node.item.gateway_session_id || (node.source === "gateway" && node.item.id);
    if ((id && id === selectedId(state)) || sameHistory(state.previewHistory || state.activeSession, node.item)) {
      setSplitOpen(true);
      refreshChatControls(secondary);
      showBanner("Этот чат уже открыт в основной колонке.", false, secondary);
      return;
    }
    setSplitOpen(true);
    state.secondaryPeer = null;
    clearTimeout(state.secondaryPeerTimer);
    if (id) return openSession(id, secondary);
    if (node.source === "native") return previewHistoryItem(node.item, secondary);
    ++secondary.openToken;
    detachStream(secondary);
    clearConversation(secondary);
    state.secondaryPeer = node;
    refreshChatControls(secondary);
    markSelectedRow();
    return refreshPeerJournal(node);
  }

  async function refreshPeerJournal(node) {
    const token = secondary.openToken;
    await Promise.all([loadSessions().catch(() => {}), loadHistory()]);
    if (token !== secondary.openToken || state.secondaryPeer !== node || !wideEnough()) return;
    const journal = state.historyItems.find((item) => item.peer_run_id === node.item.run_id || sameHistory(item, node.item));
    if (journal) return openSecondaryNode({ source: "native", item: journal });
    if (state.activePeerRuns.some((run) => run.run_id === node.item.run_id)) {
      state.secondaryPeerTimer = setTimeout(() => refreshPeerJournal(node), 5000);
    } else {
      secondary.view.welcome.textContent = "В этом чате пока нет сообщений.";
      showBanner("Вызов завершён. Запись разговора пока недоступна.", false, secondary);
    }
  }

  function toggleSplit() {
    if (state.secondaryOpen) return closeSecondary();
    if (!wideEnough()) return;
    setSplitOpen(true);
    refreshChatControls(secondary);
    const tree = state.sessionTree;
    const nodes = tree ? [...tree.attention, ...tree.recent, ...tree.history] : [];
    const id = selectedId(state);
    for (const node of nodes) {
      if ((id && (node.item.gateway_session_id === id || node.item.id === id)) || sameHistory(state.previewHistory, node.item)) {
        const latest = node.children.slice().sort((a, b) =>
          (b.item.updated_at || b.item.started_at || "").localeCompare(a.item.updated_at || a.item.started_at || ""))[0];
        if (latest) {
          state.treeExpandedOverrides.set(node.key, true);
          renderSessionList();
          return openSecondaryNode(latest);
        }
        break;
      }
      nodes.push(...node.children, ...node.duplicates);
    }
    const available = state.sessions.filter((s) => !s.archived);
    const next = available[available.findIndex((s) => s.id === id) + 1] || available[0];
    if (next && next.id !== id) return openSession(next.id, secondary);
  }

  function currentNode(chat) {
    const id = selectedId(chat);
    if (id) return { source: "gateway", item: { id } };
    if (chat.previewHistory) return { source: "native", item: chat.previewHistory };
    return null;
  }

  function draft(chat) {
    return { text: chat.view.inputText.value, attachments: chat.attachments, key: chat.pendingDraftKey };
  }

  function restoreDraft(chat, saved) {
    chat.view.inputText.value = saved.text;
    chat.attachments = saved.attachments;
    chat.pendingDraftKey = saved.key;
    autoGrowInput(chat);
    renderAttachments(chat);
  }

  function promoteSecondary() {
    const right = currentNode(secondary);
    if (!right) return;
    const left = currentNode(state);
    const leftDraft = draft(state), rightDraft = draft(secondary);
    if (!left && (leftDraft.text || leftDraft.attachments.length)) state.newSessionDraft = leftDraft;
    closeSecondary();
    const primaryOpening = openTreeItem(right);
    const secondaryOpening = left && openSecondaryNode(left);
    restoreDraft(state, rightDraft);
    if (left) restoreDraft(secondary, leftDraft);
    return Promise.all([primaryOpening, secondaryOpening]);
  }

  function wireSplitView() {
    splitToggle.addEventListener("click", toggleSplit);
    byId("btn-secondary-promote").addEventListener("click", promoteSecondary);
    byId("btn-secondary-close").addEventListener("click", closeSecondary);
    byId("btn-secondary-resume").addEventListener("click", () => openHistoryForContinue({ transfer: false }, secondary));
    byId("btn-secondary-stop").addEventListener("click", () => interruptTurn(secondary));
    secondary.view.selModel?.addEventListener("change", () => {
      if (!secondary.activeSession) return;
      fillEffortList(secondary.view.selEffort, secondary.activeSession.provider,
        secondary.view.selModel.value, secondary.view.selEffort.value, secondary.activeSession);
      updateSecondarySettingsState();
      return syncSessionSettings(undefined, secondary);
    });
    secondary.view.selEffort?.addEventListener("change", () => syncSessionSettings(undefined, secondary));
    secondary.view.selMode?.addEventListener("change", () => {
      updateSelectTitle(secondary.view.selMode, "Режим разрешений второго чата");
      return syncSessionSettings({ mode: secondary.view.selMode.value }, secondary);
    });
    const send = () => sendMessage(false, null, secondary);
    secondary.view.btnSend.addEventListener("click", send);
    byId("btn-secondary-queue").addEventListener("click", send);
    secondary.view.inputText.addEventListener("input", () => { secondary.pendingDraftKey = ""; autoGrowInput(secondary); });
    secondary.view.inputText.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") { ev.preventDefault(); return send(); }
    });
    secondary.view.btnScrollBottom.addEventListener("click", () => scrollToBottom(secondary));
    secondary.view.timeline.addEventListener("scroll", () => {
      if (isNearBottom(secondary)) secondary.view.btnScrollBottom.hidden = true;
    });

    let wide = wideEnough();
    function resize() {
      const now = wideEnough();
      if (wide === now) return;
      wide = now;
      updateWorktreeControls();
      closeSessionMenu();
      renderSessionList();
      if (!state.secondaryOpen) return;
      if (!wide) {
        clearTimeout(state.secondaryPeerTimer);
        ++secondary.openToken;
        detachStream(secondary);
      } else {
        const target = currentNode(secondary) || state.secondaryPeer;
        if (target) {
          const saved = draft(secondary);
          openSecondaryNode(target);
          restoreDraft(secondary, saved);
        }
      }
    }
    if (typeof ResizeObserver === "function") new ResizeObserver(resize).observe(shell);
    else window.addEventListener("resize", resize);

    let saved;
    try { saved = localStorage.getItem("orch-split-share"); } catch (_err) {}
    let share = Number(saved || bridge.getState()?.splitShare) || 50;
    function setShare(value, persist) {
      share = Math.max(30, Math.min(70, Math.round(value)));
      byId("primary-pane").style.flexGrow = String(share);
      secondaryPane.style.flexGrow = String(100 - share);
      splitResizer.setAttribute("aria-valuenow", String(share));
      if (!persist) return;
      try { localStorage.setItem("orch-split-share", String(share)); } catch (_err) {}
      bridge.setState({ ...bridge.getState(), splitShare: share });
    }
    setShare(share, false);
    splitResizer.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      splitResizer.setPointerCapture(e.pointerId);
      splitResizer.classList.add("dragging");
    });
    splitResizer.addEventListener("pointermove", (e) => {
      if (!splitResizer.hasPointerCapture(e.pointerId)) return;
      const primary = byId("primary-pane").getBoundingClientRect();
      const available = primary.width + secondaryPane.getBoundingClientRect().width;
      if (available) setShare(100 * (e.clientX - primary.left) / available, false);
    });
    splitResizer.addEventListener("lostpointercapture", () => {
      splitResizer.classList.remove("dragging");
      setShare(share, true);
    });
    splitResizer.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      setShare(share + (e.key === "ArrowLeft" ? -5 : 5), true);
    });
  }

  function wireEvents() {
    wireWorktrees();
    wireSplitView();
    if (webMode) {
      shell.classList.add("web-ui");
      byId("web-host-controls").hidden = false;
      byId("btn-chat-back").hidden = false;
      byId("btn-chat-back").addEventListener("click", () => {
        showMobileChat(false);
        el.sessionList.focus();
      });
    }
    byId("btn-host-retry").addEventListener("click", () => bootstrap());
    byId("web-host").addEventListener("change", (event) => {
      const target = event.currentTarget;
      if (webMode) {
        if ((draft(state).text.trim() || draft(secondary).text.trim() || webDrafts.size) &&
            !window.confirm("Переключить хост и закрыть черновики этого хоста?")) {
          target.value = target.dataset.selected;
          return;
        }
        const url = new URL(window.location.href);
        url.searchParams.set("host", target.value);
        window.location.replace(url.href);
      } else {
        const host = state.hosts.find((item) => item.host_id === target.value);
        if (host && host.host_id !== state.host?.host_id) return switchHost(host);
      }
    });
    const selectList = (mode) => {
      closeSessionMenu();
      state.listMode = mode;
      resetDelete();
      renderSessionList();
      return loadSessions().catch((err) => showBanner(err.message, true));
    };
    el.listAll.addEventListener("click", () => selectList("all"));
    el.listActive.addEventListener("click", () => selectList("active"));
    state.groupDuplicates = bridge.getState().groupDuplicates !== false;
    try {
      const stored = localStorage.getItem("orch-group-duplicates");
      if (stored !== null) state.groupDuplicates = stored !== "0";
    } catch (_err) {}
    el.listGroups.addEventListener("click", () => {
      state.groupDuplicates = !state.groupDuplicates;
      try { localStorage.setItem("orch-group-duplicates", state.groupDuplicates ? "1" : "0"); } catch (_err) {}
      bridge.setState({ ...bridge.getState(), groupDuplicates: state.groupDuplicates });
      renderSessionList();
    });
    el.listArchive.addEventListener("click", () => selectList("archive"));
    el.listDeleted.addEventListener("click", () => selectList("deleted"));
    state.noErrors = Boolean(bridge.getState().noErrors);
    try {
      const stored = localStorage.getItem("orch-no-errors");
      if (stored !== null) state.noErrors = stored === "1";
    } catch (_err) {}
    el.listNoErrors.addEventListener("click", () => {
      state.noErrors = !state.noErrors;
      try { localStorage.setItem("orch-no-errors", state.noErrors ? "1" : "0"); } catch (_err) {}
      bridge.setState({ ...bridge.getState(), noErrors: state.noErrors });
      renderSessionList();
    });
    el.btnRename.addEventListener("click", () => editField(state.activeSession, "title", el.metaEditor));
    el.btnEditTask.addEventListener("click", () => editField(state.activeSession, "task_key", el.metaEditor));
    el.metaTask.addEventListener("click", (ev) => {
      ev.preventDefault();
      const key = el.metaTask.textContent;
      if (taskKeyPattern.test(key)) return state.taskTrackerUrl ? openTask(key) : copyTaskKey(key);
    });
    el.metaTask.addEventListener("keydown", (ev) => {
      if (!state.taskTrackerUrl && (ev.key === "Enter" || ev.key === " ")) {
        ev.preventDefault();
        return copyTaskKey(el.metaTask.textContent);
      }
    });
    el.btnScrollBottom.addEventListener("click", () => scrollToBottom());
    el.timeline.addEventListener("scroll", () => { if (isNearBottom()) el.btnScrollBottom.hidden = true; });
    el.btnAllQuotas.addEventListener("click", () => {
      state.quotasExpanded = !state.quotasExpanded;
      updateQuotaVisibility();
    });
    narrowPanel?.addEventListener("change", updateQuotaVisibility);
    const menu = document.getElementById("attach-menu");
    const menuButton = document.getElementById("btn-attach-menu");
    const chat = document.querySelector(".chat-col");
    const resizer = document.getElementById("sidebar-resizer");
    document.addEventListener("pointerdown", (ev) => {
      if (menuTrigger && !el.sessionMenu.contains(ev.target) && !menuTrigger.contains(ev.target)) closeSessionMenu();
      if (state.deleteId && !ev.target?.closest?.(".session-confirm") && !el.sessionMenu.contains(ev.target)) {
        const bar = state.confirmBar?.view?.deletedBar;
        if (!bar || !bar.contains(ev.target)) resetDelete();
      }
    }, true);
    menuButton.addEventListener("click", () => { menu.hidden = !menu.hidden; });
    document.addEventListener("click", (ev) => {
      if (!el.sessionMenu.hidden && !el.sessionMenu.contains(ev.target)) closeSessionMenu();
      if (!menu.contains(ev.target) && ev.target !== menuButton) menu.hidden = true;
      if (menu.contains(ev.target) && ev.target.tagName === "BUTTON") menu.hidden = true;
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        menu.hidden = true;
        closeSessionMenu(true);
        resetDelete();
      }
    });
    el.sessionMenu.addEventListener("keydown", (ev) => {
      const items = Array.from(el.sessionMenu.querySelectorAll('[role="menuitem"]'));
      if (!items.length || !["ArrowDown", "ArrowUp", "Home", "End"].includes(ev.key)) return;
      ev.preventDefault();
      const index = items.indexOf(ev.target);
      const next = ev.key === "Home" ? 0 : ev.key === "End" ? items.length - 1 :
        (index + (ev.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      items[next].focus();
    });
    let savedWidth;
    try { savedWidth = localStorage.getItem("orch-sidebar-width"); } catch (_err) {}
    const width = Number(savedWidth || bridge.getState().sidebarWidth);
    if (width >= 180 && width <= 520) el.sidebar.style.width = `${width}px`;
    resizer.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      resizer.setPointerCapture(ev.pointerId);
      resizer.classList.add("dragging");
    });
    resizer.addEventListener("pointermove", (ev) => {
      if (!resizer.hasPointerCapture(ev.pointerId)) return;
      const w = Math.max(180, Math.min(520, ev.clientX - el.sidebar.getBoundingClientRect().left));
      el.sidebar.style.width = `${w}px`;
      try { localStorage.setItem("orch-sidebar-width", String(w)); } catch (_err) {}
      try { bridge.setState({ ...bridge.getState(), sidebarWidth: w }); } catch (_err) {}
    });
    resizer.addEventListener("pointerup", () => resizer.classList.remove("dragging"));
    resizer.addEventListener("lostpointercapture", () => resizer.classList.remove("dragging"));

    async function addImage(file) {
      if (!file || !["image/png", "image/jpeg", "image/webp", "image/gif"].includes(file.type)) {
        showBanner("Поддерживаются PNG, JPEG, WebP и GIF.", true); return;
      }
      if (file.size > 15 * 1024 * 1024) { showBanner("Изображение больше 15 МБ.", true); return; }
      try {
        const dataUrl = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(reader.error);
          reader.readAsDataURL(file);
        });
        const saved = await bridge.savePastedImage({ mime: file.type, base64: dataUrl.split(",")[1], name: file.name || "image" });
        state.attachments.push({ type: "image", ...saved });
        state.pendingDraftKey = "";
        renderAttachments();
      } catch (err) { showBanner(`Не удалось сохранить изображение: ${err.message}`, true); }
    }
    window.addEventListener("paste", (ev) => {
      const items = Array.from((ev.clipboardData && ev.clipboardData.items) || []);
      const images = items.filter((item) => item.kind === "file" && ["image/png", "image/jpeg", "image/webp", "image/gif"].includes(item.type));
      if (images.length) { ev.preventDefault(); images.forEach((item) => addImage(item.getAsFile())); }
    });
    chat.addEventListener("dragover", (ev) => { ev.preventDefault(); chat.classList.add("drop-active"); });
    chat.addEventListener("dragleave", (ev) => { if (!chat.contains(ev.relatedTarget)) chat.classList.remove("drop-active"); });
    chat.addEventListener("drop", (ev) => {
      ev.preventDefault(); chat.classList.remove("drop-active");
      const transfer = ev.dataTransfer;
      const uris = B.parseUriList(transfer.getData("text/uri-list") || transfer.getData("application/vnd.code.uri-list"));
      if (uris.length) {
        uris.forEach((path) => state.attachments.push({ type: "file", path }));
      } else {
        Array.from(transfer.files || []).forEach((file) => {
          if (file.type.startsWith("image/")) addImage(file);
          else if (file.path) state.attachments.push({ type: "file", path: file.path });
          else showBanner("Путь файла недоступен: выберите его через меню вложений.", true);
        });
      }
      state.pendingDraftKey = ""; renderAttachments();
    });
    el.btnSidebar.addEventListener("click", () => {
      const narrow = (shell.clientWidth ?? window.innerWidth) < 600;
      el.sidebar.classList.toggle(narrow ? "drawer-open" : "collapsed");
    });
    let saved = bridge.getState().sidebarFilters;
    if (bridge.kind === "web") {
      try { saved = JSON.parse(localStorage.getItem("orch-sidebar-filters")); } catch (_err) {}
    }
    if (saved) {
      state.projectCwd = typeof saved.projectCwd === "string" ? saved.projectCwd : "";
      state.filterByCwd = saved.filterByCwd !== false;
      state.hideSleeping = saved.hideSleeping === true;
    }
    function saveSidebarFilters() {
      const sidebarFilters = { projectCwd: state.projectCwd, filterByCwd: state.filterByCwd,
        hideSleeping: state.hideSleeping };
      if (bridge.kind === "web") {
        try { localStorage.setItem("orch-sidebar-filters", JSON.stringify(sidebarFilters)); } catch (_err) {}
      } else {
        bridge.setState({ ...bridge.getState(), sidebarFilters });
      }
    }
    function paintScope() {
      el.filterCwd.classList.toggle("active", !state.projectCwd && state.filterByCwd);
      el.filterAll.classList.toggle("active", !state.projectCwd && !state.filterByCwd);
      el.projectFilter.value = state.projectCwd;
      updateSidebarFiltersButton();
    }
    function changeScope(projectCwd, filterByCwd) {
      state.projectCwd = projectCwd;
      state.filterByCwd = filterByCwd;
      paintScope();
      if (state.globalSessions) syncGlobalList();
      else {
        state.sessions = sessionsInFolder(state.sessions, folderKey(listCwd()));
        renderSessionList();
      }
      saveSidebarFilters();
      refreshDraftGit();
      scheduleSearch();
      Promise.all([loadSessions(), loadHistory()]).catch(() => {});
    }
    paintScope();
    el.hideSleeping.checked = state.hideSleeping;
    if (btnSidebarFilters && sidebarExtraFilters) {
      sidebarExtraFilters.hidden = true;
      btnSidebarFilters.setAttribute("aria-expanded", "false");
      btnSidebarFilters.addEventListener("click", () => {
        sidebarExtraFilters.hidden = !sidebarExtraFilters.hidden;
        btnSidebarFilters.setAttribute("aria-expanded", String(!sidebarExtraFilters.hidden));
      });
      updateSidebarFiltersButton();
    }
    el.filterCwd.addEventListener("click", () => changeScope("", true));
    el.filterAll.addEventListener("click", () => changeScope("", false));
    el.projectFilter.addEventListener("focus", () => {
      if (el.projectFilter.children.length < 2) loadProjects();
    });
    el.projectFilter.addEventListener("change", () => changeScope(el.projectFilter.value, state.filterByCwd));
    el.hideSleeping.addEventListener("change", () => {
      state.hideSleeping = el.hideSleeping.checked;
      updateSidebarFiltersButton();
      saveSidebarFilters();
      renderSessionList();
    });
    el.historySearch.addEventListener("input", () => {
      state.historyQuery = el.historySearch.value || "";
      scheduleSearch();
      clearTimeout(state.historyQueryTimer);
      state.historyQueryTimer = setTimeout(() => loadHistory().catch(() => {}), 250);
    });
    el.historyProvider.addEventListener("change", () => {
      state.historyProviderFilter = el.historyProvider.value || "";
      updateSidebarFiltersButton();
      loadHistory().catch(() => {});
    });
    el.btnHistoryResume.addEventListener("click", () => openHistoryForContinue({ transfer: false }));
    el.btnHistoryHandoff.addEventListener("click", () => openHistoryForContinue({ transfer: true }));

    el.btnHandoff.addEventListener("click", () => {
      el.handoffBar.hidden = !el.handoffBar.hidden;
    });
    el.contextHint.addEventListener("click", () => {
      if (!state.activeSession || isSessionBusy()) return;
      const hint = R.formatContextIndicator(state.contextStats, state.activeSession.provider, state.quotas, state.models);
      if (!hint.recommendedProvider) return newChat();
      el.selHandoffProvider.value = hint.recommendedProvider;
      renderHandoffModelOptions(modeForOtherChat(el.selHandoffProvider.value));
      el.handoffBar.hidden = false;
    });
    el.selHandoffProvider.addEventListener("change", () => renderHandoffModelOptions());
    el.selHandoffModel.addEventListener("change", () => renderHandoffEffortOptions(el.selHandoffEffort?.value));
    el.selHandoffMode?.addEventListener("change", () => updateSelectTitle(el.selHandoffMode, "Режим разрешений целевого чата"));
    el.btnHandoffGo.addEventListener("click", () => performHandoff());
    el.btnHandoffCancel.addEventListener("click", () => { el.handoffBar.hidden = true; });

    el.selProvider.addEventListener("change", () => {
      renderModelAndEffortOptions();
      renderPermissionModes(modeForOtherChat());
      updateControls();
    });
    el.selModel.addEventListener("change", () => {
      renderEffortOptions(el.selEffort.value);
      updateControls();
      syncSessionSettings();
    });
    el.selAutoCompact?.addEventListener("change", () => {
      const val = el.selAutoCompact.value;
      if (val === "custom") {
        if (el.compactCustom) el.compactCustom.hidden = false;
        if (el.inputAutoCompact) {
          el.inputAutoCompact.value = state.autoCompactTokens > 0 ? String(Math.round(state.autoCompactTokens / 1000)) : "350";
          el.inputAutoCompact.focus();
          el.inputAutoCompact.select?.();
        }
        return;
      }
      saveAutoCompactTokens(Number(val) || 0);
    });
    const commitCustomAutoCompact = () => {
      const k = Number(el.inputAutoCompact?.value);
      if (!Number.isFinite(k) || k < 50 || k > 2000) {
        showBanner("Укажите порог автосжатия от 50 до 2000 тыс. токенов.", true);
        return;
      }
      saveAutoCompactTokens(Math.round(k) * 1000);
    };
    el.btnAutoCompactSave?.addEventListener("click", commitCustomAutoCompact);
    el.btnAutoCompactCancel?.addEventListener("click", () => renderAutoCompactSetting());
    el.inputAutoCompact?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") { ev.preventDefault(); commitCustomAutoCompact(); }
      if (ev.key === "Escape") { ev.preventDefault(); renderAutoCompactSetting(); }
    });
    el.selEffort.addEventListener("change", () => syncSessionSettings());
    el.selMode.addEventListener("change", () => {
      updatePermissionModeTitle();
      return syncSessionSettings({ mode: el.selMode.value });
    });
    tabsModeButton?.addEventListener("click", async () => {
      if (typeof bridge.setTabsMode !== "function") return;
      tabsModeButton.disabled = true;
      try {
        await bridge.setTabsMode(!tabs.enabled);
      } catch (err) {
        showBanner(`Не удалось переключить режим: ${err.message}`, true);
      } finally {
        tabsModeButton.disabled = false;
      }
    });
    el.btnNewChat.addEventListener("click", newChat);
    el.btnOpenTab.addEventListener("click", () => {
      return openInTab(state.activeSession || state.previewHistory, state.activeSession?.id);
    });
    el.btnRefreshQuotas.addEventListener("click", () => loadQuotas(true));
    document.addEventListener("visibilitychange", () => {
      if (bridge.kind === "web" && document.visibilityState === "visible" && state.unsubscribeGlobal) {
        subscribeSessionList();
      }
      markReplyRead(state);
      markReplyRead(secondary);
      scheduleQuotas();
    });
    el.btnAttachFile.addEventListener("click", () => addAttachmentFromEditor(false));
    el.btnAttachSel.addEventListener("click", () => addAttachmentFromEditor(true));
    el.btnPickFiles.addEventListener("click", async () => {
      if (remoteInVsCode()) {
        showBanner("Выбор локальных файлов недоступен для чата на удалённом хосте.", false);
        return;
      }
      try {
        const picked = await bridge.pickFiles();
        for (const item of (picked || [])) {
          if (item && item.path) state.attachments.push({ type: "file", path: item.path });
        }
        state.pendingDraftKey = "";
        renderAttachments();
      } catch (err) {
        showBanner(`Не удалось выбрать файлы: ${err.message}`, true);
      }
    });
    el.btnSend.addEventListener("click", () => sendMessage());
    byId("btn-design").hidden = true;
    if (bridge.kind === "vscode") {
      showDesignPanel(false);
      byId("btn-design").addEventListener("click", () => {
        const open = byId("design-panel").hidden;
        showDesignPanel(open);
        if (open) return designRequest("status");
      });
      byId("btn-design-start").addEventListener("click", () => designRequest("start"));
      byId("btn-design-stop").addEventListener("click", () => designRequest("stop"));
      byId("btn-design-dismiss").addEventListener("click", dismissDesignCapture);
      byId("btn-design-send").addEventListener("click", sendDesignCapture);
      byId("design-url").addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          designRequest("start");
        }
      });
    }
    el.btnNow.addEventListener("click", () => sendMessage(true));
    el.btnStop.addEventListener("click", () => interruptTurn());
    el.inputText.addEventListener("input", () => {
      autoGrowInput();
      state.pendingDraftKey = "";
      updateSessionTab();
    });
    el.inputText.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        ev.preventDefault();
        sendMessage(ev.shiftKey && isSessionBusy());
      }
    });

    function timelineClick(ev, chat) {
      const link = ev.target && ev.target.closest ? ev.target.closest(".file-link") : null;
      if (link) {
        const filePath = link.dataset.filePath || "";
        const line = link.dataset.fileLine ? Number(link.dataset.fileLine) : null;
        if (filePath) {
          if (remoteInVsCode()) {
            showBanner(`Файл находится на удалённом хосте (${state.host?.label || state.host?.host_id}): ${filePath}`, false, chat);
          } else {
            bridge.openFile(filePath, line).catch((err) => showBanner(err.message, true, chat));
          }
        }
        return;
      }
      const copyBtn = ev.target && ev.target.closest ? ev.target.closest(".copy-code-btn") : null;
      if (copyBtn) {
        const codeEl = copyBtn.closest(".code-block") && copyBtn.closest(".code-block").querySelector("pre code");
        if (codeEl && navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(codeEl.textContent || "").then(() => {
            copyBtn.textContent = "Скопировано";
            setTimeout(() => { copyBtn.textContent = "Копировать"; }, 1200);
          }).catch(() => {});
        }
      }
    }
    for (const chat of [state, secondary]) chat.view.timeline.addEventListener("click", (ev) => timelineClick(ev, chat));

    bridge.onHostPush((eventName, payload) => {
      if (eventName === "attach_item" && payload && payload.path) {
        state.attachments.push(payload);
        state.pendingDraftKey = "";
        renderAttachments();
      } else if (eventName === "gateway_restarted") {
        bootstrap();
      } else if (eventName === "open_session" && typeof payload?.sessionId === "string" && /^[\w-]{1,64}$/.test(payload.sessionId)
          && (payload.hostId || "") === (remoteInVsCode() ? state.host.host_id : "")) {
        openSession(payload.sessionId, state, null, payload.historyKey || "");
      } else if (eventName === "tabs_mode") {
        setTabsMode(payload.enabled);
      } else if (eventName === "tab_selected") {
        tabs.selected = payload || {};
        if (navigatorOnly()) renderSessionList();
      } else if (eventName === "visibility") {
        state.quotaVisible = payload.visible;
        if (payload.visible) {
          if (state.unsubscribeGlobal) subscribeSessionList();
          if (tabs.view === "session" && state.activeSession && !state.activeSession.deleted_at) {
            state.unsubscribeStream?.();
            attachStream(state.activeSession.id, state.lastEventId);
          }
          markReplyRead(state);
          markReplyRead(secondary);
        }
        scheduleQuotas();
      }
    });
  }

  function updateSidebarFiltersButton() {
    if (!btnSidebarFilters || !sidebarExtraFilters) return;
    const count = Number(Boolean(el.historyProvider.value)) + Number(Boolean(el.projectFilter.value)) +
      Number(Boolean(el.hideSleeping.checked));
    btnSidebarFilters.dataset.active = String(count > 0);
    btnSidebarFilters.textContent = count ? `Фильтры (${count})` : "Фильтры";
  }

  function renderHosts(hosts, selected) {
    const rows = hosts.filter((host) => host && /^[A-Za-z0-9_-]{1,64}$/.test(host.host_id));
    state.hosts = rows;
    const select = byId("web-host");
    select.replaceChildren(...rows.map((host) => {
      const count = Number.isInteger(host.attention_count) ? ` · Требуют внимания: ${host.attention_count}`
        : webMode ? "" : " · Требуют внимания: —";
      return option(host.host_id, `${host.label || host.host_id} · ${host.online ? "В сети" : "Нет связи"}${count}`);
    }));
    select.value = select.dataset.selected = selected;
    const current = rows.find((host) => host.host_id === selected);
    if (current) select.dataset.online = String(Boolean(current.online));
    select.title = Array.from(select.children).find((opt) => opt.value === select.value)?.textContent || "";
    byId("web-host-label").hidden = !rows.length;
    byId("web-host-controls").hidden = !webMode && rows.length <= 1 && (!rows[0] || Boolean(rows[0].online));
  }

  function scheduleHosts() {
    clearTimeout(state.hostTimer);
    if (!bridge.listHosts || state.hosts.length < 2) return;
    state.hostTimer = setTimeout(async () => {
      if (state.quotaVisible && document.visibilityState !== "hidden") {
        try {
          const hosts = await bridge.listHosts();
          if (state.host && hosts.some((host) => host.host_id === state.host.host_id)) {
            renderHosts(hosts, state.host.host_id);
          }
        } catch (_err) {}
      }
      scheduleHosts();
    }, 30000);
  }

  function switchHost(host) {
    saveWebDraft(state);
    if (secondary.activeSession) saveWebDraft(secondary);
    closeSecondary();
    ++state.openToken;
    detachStream();
    clearConversation();
    closeSessionMenu();
    resetDelete();
    activeReview = null;
    removal = null;
    raceDraft = null;
    for (const dialog of [diffDialog, removeDialog, raceDialog]) {
      if (dialog.open) dialog.close();
    }
    state.host = host;
    bridge.setHost(host);
    state.globalAfter = 0;
    state.globalEpoch = "";
    state.sessions = [];
    state.archiveRows.clear();
    state.deletedRows.clear();
    state.archiveCounts.clear();
    state.deletedCounts.clear();
    state.archivedCount = state.deletedCount = 0;
    state.listMode = "all";
    state.sessionLinks.clear();
    state.groupSelectionIds.clear();
    state.treeExpandedOverrides.clear();
    state.groupExpanded.clear();
    state.historyItems = [];
    state.historyIndexing = false;
    state.searchResults = [];
    state.searchPending = false;
    state.searchError = "";
    state.projectCwd = "";
    state.taskDraft = null;
    state.newSessionDraft = null;
    updatePeerRuns("sessions", []);
    updatePeerRuns("history", []);
    draftGit = null;
    clearTimeout(state.historyTimer);
    clearTimeout(state.searchTimer);
    ++state.listRequest;
    ++state.historyRequest;
    ++state.projectRequest;
    ++state.searchRequest;
    state.quotas = null;
    state.models = [];
    state.autoRouting = false;
    design.capture = design.next = null;
    design.seen = "";
    design.available = false;
    byId("btn-design").hidden = true;
    byId("design-preview").hidden = true;
    byId("design-image").replaceChildren();
    showDesignPanel(false);
    restoreWebDraft(state);
    renderModels();
    renderQuotas();
    renderSessionList();
    updateControls();
    return bootstrap(true);
  }

  async function bootstrap(switched = false) {
    const boot = ++state.bootstrapToken;
    const token = state.openToken;
    const selectedId = state.openingId || state.activeSession?.id;
    state.unsubscribeGlobal?.();
    state.unsubscribeGlobal = null;
    state.globalSessions = null;
    state.quotaLoading = false;
    clearTimeout(state.quotaTimer);
    try {
      setConnDot("warn", "Подключаюсь к локальному шлюзу…");
      const cfg = await bridge.getConfig();
      if (boot !== state.bootstrapToken) return;
      state.quotaVisible = !cfg || cfg.visible !== false;
      tabs.view = cfg?.view || "board";
      tabs.selected = cfg?.selectedTab || {};
      shell.classList.toggle("tab-session", tabs.view === "session");
      if (tabsModeButton) tabsModeButton.hidden = webMode || (tabs.view !== "sidebar" && tabs.view !== "board");
      if (!webMode && cfg && typeof cfg.tabsMode === "boolean") setTabsMode(cfg.tabsMode);
      const initialHost = cfg?.sessionTab?.hostId || cfg?.initialHostId || "";
      let initialSessionId = switched ? "" : cfg?.sessionTab?.sessionId || cfg?.initialSessionId || "";
      const initialHistoryKey = switched ? "" : cfg?.sessionTab?.historyKey || cfg?.initialHistoryKey || "";
      if (tabs.view === "session") {
        const { status: _status, ...savedTarget } = cfg?.sessionTab || {};
        const sessionTab = { ...savedTarget, sessionId: initialSessionId, historyKey: initialHistoryKey,
          hostId: switched ? (remoteInVsCode() ? state.host.host_id : "") : initialHost };
        bridge.setState({ ...bridge.getState(), sessionTab });
        tabs.reported = "";
      }
      if (webMode) {
        renderHosts(cfg?.hosts || [], cfg?.hostId || "");
        state.host = state.hosts.find((host) => host.host_id === cfg?.hostId) || null;
      } else if (bridge.listHosts && !switched) {
        const hosts = await bridge.listHosts().catch(() => state.hosts);
        if (boot !== state.bootstrapToken) return;
        state.host ??= hosts.find((host) => host.host_id === initialHost) ||
          (tabs.view === "session" && initialHost ? { host_id: initialHost, local: false, online: false } :
            hosts.find((host) => host.local)) || null;
        if (initialHost && state.host?.host_id !== initialHost) initialSessionId = "";
        bridge.setHost(state.host);
        renderHosts(hosts, state.host?.host_id || "");
      } else if (switched) {
        renderHosts(state.hosts, state.host.host_id);
      }
      scheduleHosts();
      const queryCwd = webMode ? (webQuery.get("cwd") || "") : "";
      state.workspaceCwd = remoteInVsCode() ? "" : (queryCwd || cfg?.workspaceCwd || "");
      state.taskTrackerUrl = (cfg?.taskTrackerUrl || (webMode ? window.location?.origin : "") || "").replace(/\/+$/, "");
      if (!token && taskKeyPattern.test(cfg?.taskKey || "")) {
        const draftCwdVal = queryCwd || cfg.workspaceCwd || "";
        state.taskDraft = { taskKey: cfg.taskKey, projectId: cfg.projectId || "", cwd: draftCwdVal };
        if (draftCwdVal) state.projectCwd = draftCwdVal;
      } else if (queryCwd && !state.projectCwd) {
        state.projectCwd = queryCwd;
      }
      if (!webMode && !remoteInVsCode() && cfg?.gatewayCompatibility && cfg.gatewayCompatibility.compatible === false) {
        setConnDot("warn", "Несовместимый локальный шлюз");
        showBanner(cfg.gatewayCompatibility.reason, true);
      }
      if (bridge.kind === "web") {
        el.btnOpenTab.hidden = true;
        el.btnAttachFile.hidden = true;
        el.btnAttachSel.hidden = true;
        el.btnPickFiles.hidden = true;
        byId("btn-attach-menu").hidden = true;
        el.inputText.placeholder = "Напишите сообщение…";
        if (!cfg?.basePath) throw new Error("В Пульте нет настроенных хостов чата.");
      }
      const health = await bridge.request("GET", "/api/health");
      if (boot !== state.bootstrapToken) return;
      if (state.host && !state.host.local && state.hosts.length) {
        const idx = state.hosts.findIndex((item) => item.host_id === state.host.host_id);
        if (idx >= 0) {
          const current = state.hosts[idx];
          const attention = Number.isInteger(health?.attention_count) ? health.attention_count : current.attention_count;
          if (!current.online || attention !== current.attention_count) {
            const updated = { ...current, online: true, attention_count: attention };
            state.hosts = state.hosts.map((item, i) => (i === idx ? updated : item));
            state.host = updated;
            renderHosts(state.hosts, state.host.host_id);
          }
        }
      }
      if (state.globalEpoch && health?.epoch && health.epoch !== state.globalEpoch) {
        state.globalAfter = 0;
        state.sessionLinks.clear();
        state.archiveRows.clear();
        state.deletedRows.clear();
      }
      state.globalEpoch = health?.epoch || state.globalEpoch;
      design.available = Boolean(health?.design_mode);
      updateHeaderChrome();
      setConnDot("ok", "Шлюз доступен");
      showHostStatus();
      if (!(!webMode && !remoteInVsCode() && cfg?.gatewayCompatibility && cfg.gatewayCompatibility.compatible === false)) {
        showBanner("", false);
      }
      const lists = tabs.view === "session" ? [] : [loadSessions(), loadHistory(), loadChatLayout()];
      const draft = !navigatorOnly() && !selectedId && !initialSessionId && !state.previewHistory && !initialHistoryKey;
      if (tabs.view !== "session" || draft) lists.push(loadProjects());
      if (draft) lists.push(refreshDraftGit());
      await Promise.all([loadModels(), loadSettings(), loadQuotas(), ...lists]);
      if (boot !== state.bootstrapToken) return;
      let opening;
      if (navigatorOnly() || token !== state.openToken || state.previewHistory || (token && !selectedId && !switched)) {
        updateControls();
      } else if (tabs.view === "session" && !selectedId && !initialSessionId && initialHistoryKey) {
        const [, provider, native_id] = initialHistoryKey.split(":");
        opening = previewHistoryItem({ provider, native_id });
      } else if (selectedId || initialSessionId) {
        const wanted = selectedId || initialSessionId;
        const direct = state.sessions.find((s) => s.id === wanted || (s.native_session_id && s.native_session_id === wanted));
        const hist = !direct ? state.historyItems.find((h) => h.native_id === wanted || h.gateway_session_id === wanted) : null;
        if (direct) opening = openSession(direct.id);
        else if (hist) opening = hist.gateway_session_id ? openSession(hist.gateway_session_id) : previewHistoryItem(hist);
        else if (state.taskDraft?.taskKey) {
          const byTask = state.sessions.find((s) => !s.deleted_at && s.task_key === state.taskDraft.taskKey);
          if (byTask) opening = openSession(byTask.id);
          else createNewSessionDraft();
        } else opening = openSession(wanted);
      } else if (tabs.view !== "session" && state.taskDraft) {
        const byTask = state.taskDraft.taskKey
          ? state.sessions.find((s) => !s.deleted_at && s.task_key === state.taskDraft.taskKey)
          : null;
        if (byTask) opening = openSession(byTask.id);
        else createNewSessionDraft();
      } else if (tabs.view !== "session" && !tabs.enabled && state.sessions.length && !mobileChats()) {
        opening = openSession(state.sessions[0].id);
      } else {
        updateControls();
      }
      subscribeSessionList();
      await opening;
    } catch (err) {
      if (boot !== state.bootstrapToken) return;
      setConnDot("danger", `Шлюз недоступен: ${err.message}`);
      if (webMode || remoteInVsCode()) {
        showHostStatus(err.message, true);
        if (state.host) subscribeSessionList(true);
      } else showBanner(`Локальный шлюз недоступен: ${err.message}. Проверьте python -m gateway serve или нажмите «Перезапустить шлюз».`, true);
    }
  }

  wireEvents();
  bootstrap();
})();
