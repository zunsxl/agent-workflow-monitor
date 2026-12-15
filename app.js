(() => {
  const initialParams = new URLSearchParams(window.location.search);
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const CSRF_TOKEN = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";

  const ALL_PIPELINE_ROLES = [
    { key: "product-manager", label: "Product Manager" },
    { key: "pm-cold-review", label: "Cold Review (PM)" },
    { key: "software-architect", label: "Software Architect" },
    { key: "architect-cold-review", label: "Cold Review (Architect)" },
    { key: "orchestrator", label: "Orchestrator" },
    { key: "implementer", label: "Implementer" },
    { key: "technical-artist", label: "Technical Artist" },
    { key: "character-artist", label: "Character Artist" },
    { key: "designer", label: "Designer" },
    { key: "art-reviewer", label: "Art Reviewer" },
    { key: "code-reviewer", label: "Code Reviewer" },
    { key: "overseer", label: "Overseer" },
    { key: "overseer-remediator", label: "Overseer Remediator (Escalation)" },
  ];

  const state = {
    data: null,
    projectId: initialParams.get("project") || null,
    version: initialParams.get("version") || null,
    requestedPr: initialParams.get("pr") ? Number(initialParams.get("pr")) : null,
    selectedId: null,
    hoveredId: null,
    selectedLogFile: null,
    selectedBriefFile: null,
    inspDocMode: "log",
    logContent: "",
    briefContent: "",
    autoRefresh: true,
    timer: null,
    lastUpdatedAt: null,
    bottomCollapsed: false,
    githubPrs: [],
    githubRepo: null,
    githubCheckedUtc: null,
    selectedPrNumber: null,
    modelCatalog: null,
    usageData: null,
    pmChatOpen: false,
    pmChatData: null,
    pmChatModel: null,
    pmChatPollTimer: null,
    defaultsOpen: false,
    defaultsDraft: {},
    defaultsDirty: false,
    defaultsBusy: false,
    defaultsStatusText: "",
    defaultsStatusKind: "",
    filesOpen: false,
    filesData: null,
    filesFilter: "",
    filesStatusText: "",
    filesStatusKind: "",
    overseerOpen: false,
    overseerBusy: false,
    overseerFeedback: "",
    overseerFeedbackType: "",
    activityOpen: false,
    activityKey: null,
    activityData: null,
    activityLoading: false,
    activityError: "",
    activityFetchSeq: 0,
    pipelineViewMode: "delegation",
    activePipeline: initialParams.get("pipeline") === "world-builder" ? "world-builder" : "release",
    wbData: null,
    wbSelectedRunId: null,
    wbActiveTab: "events",
    wbLogTarget: "lead",
    wbPendingProjects: new Set(),
    wbFetchSeq: 0,
    wbFetching: false,
    wbLogFetchSeq: 0,
    wbLogFetching: false,
    wbUpdatedAt: null,
    delegRailTab: "activity",
    glassHudTab: "active",
    glassHudCollapsed: false,
    glassHudHidden: false,
    office3d: null,
    uiModelEdits: {},
    launchModelsCollapsed: false,
    prFeedback: "",
    prFeedbackType: "",
    pipelineBusy: false,
    stageBusy: new Set(),
    autoStartBusy: new Set(),
    remediationPassesBusy: new Set(),
    overrideSaveSeq: 0,
    stateFetchSeq: 0,
    stateFetchInFlight: false,
    prFetchSeq: 0,
    modelsFetchSeq: 0,
    logFetchSeq: 0,
    briefFetchSeq: 0,
    lastAutoEventKey: "",
  };

  const els = {
    appShell: document.querySelector(".app-shell"),
    projectName: document.getElementById("project-name"),
    projectSubtitle: document.getElementById("project-subtitle"),
    watchdogDot: document.getElementById("watchdog-dot"),
    projectSelect: document.getElementById("project-select"),
    btnCloneProject: document.getElementById("btn-clone-project"),
    versionSelect: document.getElementById("version-select"),
    summaryPills: document.getElementById("summary-pills"),
    updatedLabel: document.getElementById("updated-label"),
    autoRefresh: document.getElementById("auto-refresh"),
    pmChatDrawer: document.getElementById("pm-chat-drawer"),
    pmChatSub: document.getElementById("pm-chat-sub"),
    pmChatMessages: document.getElementById("pm-chat-messages"),
    pmChatInput: document.getElementById("pm-chat-input"),
    pmSelProvider: document.getElementById("pm-sel-provider"),
    pmSelModel: document.getElementById("pm-sel-model"),
    pmSelThinking: document.getElementById("pm-sel-thinking"),
    btnPmSend: document.getElementById("btn-pm-send"),
    btnPmStop: document.getElementById("btn-pm-stop"),
    btnDefaultModels: document.getElementById("btn-default-models"),
    defaultsDrawer: document.getElementById("defaults-drawer"),
    defaultsDrawerSub: document.getElementById("defaults-drawer-sub"),
    defaultsDrawerBody: document.getElementById("defaults-drawer-body"),
    defaultsStatus: document.getElementById("defaults-status"),
    btnDefaultsClose: document.getElementById("btn-defaults-close"),
    btnDefaultsReset: document.getElementById("btn-defaults-reset"),
    btnDefaultsSave: document.getElementById("btn-defaults-save"),
    btnSharedFiles: document.getElementById("btn-shared-files"),
    filesDrawer: document.getElementById("files-drawer"),
    filesDrawerSub: document.getElementById("files-drawer-sub"),
    filesDirCode: document.getElementById("files-dir-code"),
    btnFilesCopyDir: document.getElementById("btn-files-copy-dir"),
    btnFilesRefresh: document.getElementById("btn-files-refresh"),
    btnFilesClose: document.getElementById("btn-files-close"),
    filesSearchInput: document.getElementById("files-search-input"),
    filesDrawerBody: document.getElementById("files-drawer-body"),
    filesStatus: document.getElementById("files-status"),
    btnPmReset: document.getElementById("btn-pm-reset"),
    btnPmClose: document.getElementById("btn-pm-close"),
    imgLightbox: document.getElementById("img-lightbox"),
    lightboxImg: document.getElementById("lightbox-img"),
    lightboxCaption: document.getElementById("lightbox-caption"),
    btnLightboxClose: document.getElementById("btn-lightbox-close"),
    btnCheckPrs: document.getElementById("btn-check-prs"),
    btnRefresh: document.getElementById("btn-refresh"),
    btnMobileHubToggle: document.getElementById("btn-mobile-hub-toggle"),
    mobileHubSummary: document.getElementById("mobile-hub-summary"),
    hubStrip: document.getElementById("hub-strip"),
    mobileNav: document.getElementById("mobile-nav"),
    usageStrip: document.getElementById("usage-strip"),
    prLaunchBar: document.getElementById("pr-launch-bar"),
    overseerStrip: document.getElementById("overseer-strip"),
    overseerDrawer: document.getElementById("overseer-drawer"),
    overseerDrawerSub: document.getElementById("overseer-drawer-sub"),
    overseerDrawerBody: document.getElementById("overseer-drawer-body"),
    btnOverseerClose: document.getElementById("btn-overseer-close"),
    btnActivitySummary: document.getElementById("btn-activity-summary"),
    activityDrawer: document.getElementById("activity-drawer"),
    activityDrawerSub: document.getElementById("activity-drawer-sub"),
    activityDrawerBody: document.getElementById("activity-drawer-body"),
    btnActivityRefresh: document.getElementById("btn-activity-refresh"),
    btnActivityClose: document.getElementById("btn-activity-close"),
    hubWatchdog: document.getElementById("hub-watchdog"),
    hubActive: document.getElementById("hub-active"),
    hubWin: document.getElementById("hub-win"),
    hubPipeline: document.getElementById("hub-pipeline"),
    hubDisk: document.getElementById("hub-disk"),
    dagStage: document.getElementById("dag-stage"),
    dagEdges: document.getElementById("dag-edges"),
    dagColumns: document.getElementById("dag-columns"),
    dagScroll: document.getElementById("dag-scroll"),
    pipelineViewSwitch: document.getElementById("pipeline-view-switch"),
    canvasHint: document.getElementById("canvas-hint"),
    delegationView: document.getElementById("delegation-view"),
    delegRailList: document.getElementById("deleg-rail-list"),
    glassHud: document.getElementById("glass-hud"),
    glassHudTabs: document.getElementById("glass-hud-tabs"),
    glassHudModelPill: document.getElementById("glass-hud-model-pill"),
    glassHudModelLabel: document.getElementById("glass-hud-model-label"),
    glassHudActions: document.getElementById("glass-hud-actions"),
    btnGlassHudCollapse: document.getElementById("btn-glass-hud-collapse"),
    glassHudBody: document.getElementById("glass-hud-body"),
    office3dStage: document.getElementById("office3d-stage"),
    office3dCanvasHost: document.getElementById("office3d-canvas-host"),
    office3dOverlay: document.getElementById("office3d-overlay"),
    office3dTeamPill: document.getElementById("office3d-team-pill"),
    office3dSub: document.getElementById("office3d-sub"),
    btnOffice3dReset: document.getElementById("btn-office3d-reset"),
    btnOffice3dExpand: document.getElementById("btn-office3d-expand"),
    inspector: document.getElementById("inspector"),
    inspId: document.getElementById("insp-id"),
    inspTitle: document.getElementById("insp-title"),
    inspBody: document.getElementById("insp-body"),
    btnCloseInspector: document.getElementById("btn-close-inspector"),
    tabsBody: document.getElementById("tabs-body"),
    btnToggleBottom: document.getElementById("btn-toggle-bottom"),
    tabTimeline: document.getElementById("tab-timeline"),
    tabWatchdog: document.getElementById("tab-watchdog"),
    tabProcesses: document.getElementById("tab-processes"),
    pipelineModeSwitch: document.getElementById("pipeline-mode-switch"),
    btnPipelineRelease: document.getElementById("btn-pipeline-release"),
    btnPipelineWb: document.getElementById("btn-pipeline-wb"),
    wbLiveDot: document.getElementById("wb-live-dot"),
    worldBuilderView: document.getElementById("world-builder-view"),
    wbNextTag: document.getElementById("wb-next-tag"),
    wbGuardBox: document.getElementById("wb-guard-box"),
    wbOverrideWrap: document.getElementById("wb-override-wrap"),
    wbOverrideGuard: document.getElementById("wb-override-guard"),
    wbDurationSelect: document.getElementById("wb-duration-select"),
    wbMaxWorkers: document.getElementById("wb-max-workers"),
    wbFocusBrief: document.getElementById("wb-focus-brief"),
    wbIncludePerf: document.getElementById("wb-include-perf"),
    wbModelNote: document.getElementById("wb-model-note"),
    btnWbStart: document.getElementById("btn-wb-start"),
    wbActiveControls: document.getElementById("wb-active-controls"),
    btnWbWrapUp: document.getElementById("btn-wb-wrap-up"),
    btnWbStop: document.getElementById("btn-wb-stop"),
    wbActionStatus: document.getElementById("wb-action-status"),
    wbConfigSource: document.getElementById("wb-config-source"),
    wbScopeLists: document.getElementById("wb-scope-lists"),
    btnWbLatest: document.getElementById("btn-wb-latest"),
    wbHistoryCount: document.getElementById("wb-history-count"),
    wbHistoryList: document.getElementById("wb-history-list"),
    wbStatusHeader: document.getElementById("wb-status-header"),
    wbWorkersSubtitle: document.getElementById("wb-workers-subtitle"),
    wbScopeAlertBadge: document.getElementById("wb-scope-alert-badge"),
    wbWorkersGrid: document.getElementById("wb-workers-grid"),
    wbOutputTabs: document.getElementById("wb-output-tabs"),
    wbPostrunActions: document.getElementById("wb-postrun-actions"),
    btnWbDraftPr: document.getElementById("btn-wb-draft-pr"),
    btnWbCleanup: document.getElementById("btn-wb-cleanup"),
    wbPaneEvents: document.getElementById("wb-pane-events"),
    wbPaneAudits: document.getElementById("wb-pane-audits"),
    wbPanePreviews: document.getElementById("wb-pane-previews"),
    wbPaneLogs: document.getElementById("wb-pane-logs"),
    wbLogTarget: document.getElementById("wb-log-target"),
    btnWbRefreshLog: document.getElementById("btn-wb-refresh-log"),
    wbLogPre: document.getElementById("wb-log-pre"),
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtDuration(sec) {
    if (sec == null || Number.isNaN(sec)) return "--";
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return `${h}h ${m}m ${s}s`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
  }

  function fmtBytes(b) {
    if (b == null) return "--";
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  }

  function roleClass(role) {
    const r = (role || "").toLowerCase();
    if (r.includes("architect")) return "role-software-architect";
    if (r.includes("product")) return "role-product-manager";
    if (r.includes("implementer") || r.includes("engineer") || r.includes("dev")) return "role-implementer";
    if (r.includes("designer")) return "role-designer";
    if (r.includes("character")) return "role-character-artist";
    if (r.includes("technical")) return "role-technical-artist";
    if (r.includes("code") && r.includes("review")) return "role-code-reviewer";
    if (r.includes("reviewer") || r.includes("auditor") || r.includes("qa")) return "role-art-reviewer";
    if (r.includes("orchestrator")) return "role-orchestrator";
    return "";
  }

  function formatModelLabel(model, thinking, provider) {
    if (!model) return "";
    const base = provider ? `${provider}/${model}` : model;
    return thinking ? `${base} (${thinking})` : base;
  }

  function buildQuery(params) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v != null && v !== "") qs.set(k, String(v));
    }
    const str = qs.toString();
    return str ? `?${str}` : "";
  }

  function fmtResetCountdown(sec) {
    if (sec == null || Number.isNaN(sec)) return "";
    sec = Math.max(0, Math.floor(sec));
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `resets ${d}d ${h}h`;
    if (h > 0) return `resets ${h}h ${m}m`;
    return `resets ${m}m`;
  }

  function usageLevelClass(pct) {
    if (pct >= 85) return "lvl-hot";
    if (pct >= 60) return "lvl-warn";
    return "lvl-ok";
  }

  async function fetchUsage(forceRefresh = false) {
    try {
      const url = `/api/usage${buildQuery({ project: state.projectId, refresh: forceRefresh ? 1 : 0 })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) return;
      state.usageData = await res.json();
      renderUsageStrip();
    } catch {
      // ignore transient usage fetch errors
    }
  }

  function renderUsageStrip() {
    if (!els.usageStrip) return;
    const u = state.usageData;
    if (!u || (!(u.providers && u.providers.length) && !(u.system && u.system.length))) {
      els.usageStrip.style.display = "none";
      return;
    }

    const provHtml = (u.providers || [])
      .map((item) => {
        if (item.status !== "ok") {
          return `
            <div class="usage-item">
              <div class="usage-row">
                <span class="usage-label">${esc(item.label)}</span>
                <span class="usage-err">${esc(item.error || "Unavailable")}</span>
              </div>
            </div>
          `;
        }
        const pct = Math.max(0, Math.min(100, Number(item.used_pct || 0)));
        const rem = Math.max(0, Math.min(100, Number(item.remaining_pct ?? (100 - pct))));
        const resetTxt = fmtResetCountdown(item.reset_in_sec);
        const subLeft = item.detail ? `${item.detail} • ${Math.round(rem)}% left` : `${Math.round(rem)}% left`;
        return `
          <div class="usage-item" title="${esc(item.label)}: ${pct}% used (${rem}% left)${item.reset_at_utc ? ` • Resets ${item.reset_at_utc}` : ""}">
            <div class="usage-row">
              <span class="usage-label">${esc(item.label)}</span>
              <span class="usage-val">${Math.round(pct)}% used</span>
            </div>
            <div class="usage-track"><div class="usage-fill ${usageLevelClass(pct)}" style="width:${pct}%"></div></div>
            <div class="usage-sub"><span>${esc(subLeft)}</span><span>${esc(resetTxt)}</span></div>
          </div>
        `;
      })
      .join("");

    const sysHtml = (u.system || [])
      .map((item) => {
        const pct = Math.max(0, Math.min(100, Number(item.used_pct || 0)));
        return `
          <div class="usage-item sys-item" title="${esc(item.label)}: ${esc(item.detail || `${pct}%`)}">
            <div class="usage-row">
              <span class="usage-label">${esc(item.label)}</span>
              <span class="usage-val">${esc(item.detail || `${Math.round(pct)}%`)}</span>
            </div>
            <div class="usage-track"><div class="usage-fill ${usageLevelClass(pct)}" style="width:${pct}%"></div></div>
          </div>
        `;
      })
      .join("");

    els.usageStrip.style.display = "flex";
    els.usageStrip.innerHTML = `
      <div class="usage-group">
        <span class="usage-group-title">Quotas</span>
        ${provHtml || `<span class="usage-val">No provider quota tokens found</span>`}
      </div>
      <div class="usage-group">
        <span class="usage-group-title">System</span>
        ${sysHtml}
        <button id="btn-refresh-usage" class="usage-refresh-btn" title="Refresh quota & system usage bars">↻</button>
      </div>
    `;

    const refBtn = document.getElementById("btn-refresh-usage");
    if (refBtn) {
      refBtn.addEventListener("click", () => fetchUsage(true));
    }
  }

  function openLightbox(src, caption) {
    if (!els.imgLightbox || !els.lightboxImg) return;
    els.lightboxImg.src = src;
    if (els.lightboxCaption) els.lightboxCaption.textContent = caption || "";
    els.imgLightbox.style.display = "flex";
  }

  function closeLightbox() {
    if (!els.imgLightbox) return;
    els.imgLightbox.style.display = "none";
    if (els.lightboxImg) els.lightboxImg.src = "";
  }

  function renderPmMediaHtml(m) {
    const decks = m.look_lock || [];
    const imgs = m.images || [];
    const pdfs = m.pdf_versions || [];
    if (!decks.length && !imgs.length && !pdfs.length) return "";

    const parts = [];

    for (const deck of decks) {
      for (const item of deck.items || []) {
        const cards = (item.options || [])
          .map((opt) => {
            const imgUrl = `/api/project-file${buildQuery({ project: state.projectId, path: opt.image })}`;
            const fullCap = `${item.art_id} ${item.name} — Option ${opt.label}: ${opt.title}${opt.summary ? ` (${opt.summary})` : ""}`;
            return `
              <div class="pm-img-card ${opt.is_recommended ? "is-rec" : ""}" data-full-src="${esc(imgUrl)}" data-full-cap="${esc(fullCap)}">
                <img src="${esc(imgUrl)}" alt="${esc(fullCap)}" loading="lazy" />
                <div class="pm-img-cap">
                  <span><strong>${esc(opt.label)}</strong> ${esc(opt.title)}</span>
                  ${opt.is_recommended ? `<span class="pm-rec-star">★ REC</span>` : ""}
                </div>
              </div>
            `;
          })
          .join("");
        parts.push(`
          <div class="pm-looklock-group">
            <div class="pm-looklock-head">
              <span>${esc(item.art_id)} · ${esc(item.name)}</span>
              ${item.recommendation ? `<span>Rec: ${esc(item.recommendation)}</span>` : ""}
            </div>
            <div class="pm-img-grid">${cards}</div>
          </div>
        `);
      }
    }

    if (imgs.length) {
      const imgCards = imgs
        .map((im) => {
          const imgUrl = `/api/project-file${buildQuery({ project: state.projectId, path: im.path })}`;
          return `
            <div class="pm-img-card" data-full-src="${esc(imgUrl)}" data-full-cap="${esc(im.path)}">
              <img src="${esc(imgUrl)}" alt="${esc(im.label || im.path)}" loading="lazy" />
              <div class="pm-img-cap"><strong>${esc(im.label || im.path)}</strong></div>
            </div>
          `;
        })
        .join("");
      parts.push(`<div class="pm-img-grid">${imgCards}</div>`);
    }

    if (pdfs.length) {
      const pdfLinks = pdfs
        .map((ver) => {
          const pdfUrl = `/api/pm-chat/pdf${buildQuery({ project: state.projectId, version: ver })}`;
          return `<a class="pm-pdf-link" href="${esc(pdfUrl)}" target="_blank" rel="noopener noreferrer">📄 Open ${esc(ver)}-look-lock.pdf</a>`;
        })
        .join("");
      parts.push(`<div class="pm-pdf-row">${pdfLinks}</div>`);
    }

    return `<div class="pm-media-wrap">${parts.join("")}</div>`;
  }

  function renderChatMarkdown(rawText) {
    const escaped = esc(rawText || "");
    // Fenced code blocks first
    let out = escaped.replace(/```[^\n]*\n([\s\S]*?)```/g, (_, code) => `<pre>${code}</pre>`);
    // Inline code
    out = out.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    // Bold
    out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    return out;
  }

  function syncPmModelSelectors() {
    if (!els.pmSelProvider || !els.pmSelModel || !els.pmSelThinking) return;
    const def = (state.pmChatData && state.pmChatData.defaults) || { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
    const sel = state.pmChatModel || { provider: def.provider, model: def.model, thinking: def.thinking };
    const { providerNames, modelsForProv, thinkingLevels, selected } = buildSelectOptionsHtml(sel);
    state.pmChatModel = { ...selected };
    els.pmSelProvider.innerHTML = providerNames
      .map((p) => `<option value="${esc(p)}" ${p === selected.provider ? "selected" : ""}>${esc(p)}</option>`)
      .join("");
    els.pmSelModel.innerHTML = modelsForProv
      .map((m) => `<option value="${esc(m)}" ${m === selected.model ? "selected" : ""}>${esc(m)}</option>`)
      .join("");
    els.pmSelThinking.innerHTML = thinkingLevels
      .map((t) => `<option value="${esc(t)}" ${t === selected.thinking ? "selected" : ""}>${esc(t)}</option>`)
      .join("");
  }

  async function fetchPmChat() {
    try {
      const url = `/api/pm-chat${buildQuery({ project: state.projectId })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) return;
      const prevBusy = Boolean(state.pmChatData && state.pmChatData.busy);
      state.pmChatData = await res.json();
      if (!state.pmChatModel && state.pmChatData.defaults) {
        state.pmChatModel = { ...state.pmChatData.defaults };
      }
      renderPmChat();
      // If PM just finished responding, refresh GitHub PRs & state in case a new PR was pushed!
      if (prevBusy && !state.pmChatData.busy) {
        fetchGithubPrs(true);
        fetchState();
      }
    } catch {
      // ignore transient chat poll errors
    }
  }

  function renderPmChat() {
    if (!els.pmChatDrawer || !els.pmChatMessages) return;
    const d = state.pmChatData;
    const projName = (state.data && state.data.project && (state.data.project.display_name || state.data.project.name)) || state.projectId || "";
    if (els.pmChatSub) {
      els.pmChatSub.textContent = projName ? `${projName} • agents/product-manager.md` : "agents/product-manager.md";
    }
    syncPmModelSelectors();

    if (!d) return;
    const busy = Boolean(d.busy);
    if (els.btnPmSend) els.btnPmSend.disabled = busy || !d.available;
    if (els.btnPmStop) els.btnPmStop.style.display = busy ? "" : "none";
    if (els.pmChatInput) els.pmChatInput.disabled = !d.available;

    if (!d.available) {
      els.pmChatMessages.innerHTML = `<div class="empty-state">${esc(d.reason || "Clone this project locally to chat with its Product Manager.")}</div>`;
      return;
    }

    const wasNearBottom =
      els.pmChatMessages.scrollHeight - els.pmChatMessages.scrollTop - els.pmChatMessages.clientHeight < 60;

    const msgs = d.messages || [];
    let htmlParts = msgs.map((m) => {
      const isUser = m.role === "user";
      const cls = isUser ? "pm-msg pm-msg-user" : "pm-msg pm-msg-assistant";
      const metaLeft = isUser ? "You" : `Product Manager${m.model ? ` · ${m.model}` : ""}`;
      const timeOnly = m.utc ? m.utc.slice(11, 19) + "Z" : "";
      const mediaHtml = !isUser ? renderPmMediaHtml(m) : "";
      return `
        <div class="${cls}">
          <div class="pm-msg-meta"><span>${esc(metaLeft)}</span><span>${esc(timeOnly)}</span></div>
          <div class="pm-msg-body">${renderChatMarkdown(m.text)}</div>
          ${mediaHtml}
        </div>
      `;
    });

    if (busy) {
      const liveText = d.live_output || "Product Manager is reading docs & thinking...";
      htmlParts.push(`
        <div class="pm-msg pm-msg-assistant pm-msg-live">
          <div class="pm-msg-meta"><span>● Product Manager working...</span><span>${fmtDuration(d.elapsed_sec || 0)}</span></div>
          <div class="pm-msg-body">${renderChatMarkdown(liveText)}</div>
        </div>
      `);
    }

    if (!htmlParts.length) {
      els.pmChatMessages.innerHTML = `
        <div class="empty-state">
          <p>Chat directly with <code>agents/product-manager.md</code> in <strong>${esc(projName)}</strong>.</p>
          <p style="margin-top:6px;">Ask it to plan a new version spec, spawn the Designer for a look-lock PDF, or push a <code>vX.Y.Z-spec</code> PR to GitHub.</p>
        </div>
      `;
    } else {
      els.pmChatMessages.innerHTML = htmlParts.join("");
      els.pmChatMessages.querySelectorAll(".pm-img-card").forEach((card) => {
        card.addEventListener("click", () => {
          openLightbox(card.dataset.fullSrc, card.dataset.fullCap);
        });
      });
      if (wasNearBottom || busy) {
        els.pmChatMessages.scrollTop = els.pmChatMessages.scrollHeight;
      }
    }
  }

  function setPmChatOpen(open) {
    state.pmChatOpen = open;
    if (els.pmChatDrawer) els.pmChatDrawer.classList.toggle("collapsed", !open);
    if (els.btnPmChat) els.btnPmChat.classList.toggle("active", open);
    if (open) {
      if (state.defaultsOpen) setDefaultsDrawerOpen(false);
      if (state.filesOpen) setFilesDrawerOpen(false);
      fetchPmChat();
      if (!state.pmChatPollTimer) {
        state.pmChatPollTimer = setInterval(() => {
          if (state.pmChatOpen || (state.pmChatData && state.pmChatData.busy)) {
            fetchPmChat();
          }
        }, 1500);
      }
    }
  }

  async function sendPmMessage() {
    if (!els.pmChatInput) return;
    const text = els.pmChatInput.value.trim();
    if (!text) return;
    els.pmChatInput.value = "";
    const sel = state.pmChatModel || { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
    try {
      const res = await fetch("/api/pm-chat/send", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({
          project: state.projectId,
          message: text,
          provider: sel.provider,
          model: sel.model,
          thinking: sel.thinking,
        }),
      });
      const data = await res.json();
      if (res.ok) {
        state.pmChatData = data;
        renderPmChat();
      } else {
        state.prFeedback = data.error || "Failed to send message to PM";
        state.prFeedbackType = "err";
        renderPrLaunchBar();
      }
    } catch (err) {
      state.prFeedback = `PM Chat error: ${err.message}`;
      state.prFeedbackType = "err";
      renderPrLaunchBar();
    }
  }

  async function fetchModels() {
    const seq = ++state.modelsFetchSeq;
    try {
      const url = `/api/models${buildQuery({ project: state.projectId })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (seq !== state.modelsFetchSeq || !res.ok) return;
      const catalog = await res.json();
      if (seq !== state.modelsFetchSeq) return;
      state.modelCatalog = catalog;
      if (!isUserEditingSelect()) {
        renderPrLaunchBar();
        if (state.data) {
          renderDelegationView(state.data);
          renderDAG(state.data);
          renderInspector(state.data);
        }
      }
      syncPmModelSelectors();
      if (state.defaultsOpen && !state.defaultsDirty) {
        renderDefaultModelsDrawer();
      }
    } catch {
      // ignore transient model fetch errors
    }
  }

  const DEFAULT_MODEL_GROUPS = [
    {
      title: "Pre-Execution Pipeline",
      roles: ["product-manager", "pm-cold-review", "software-architect", "architect-cold-review", "orchestrator"],
    },
    {
      title: "Execution Agents",
      roles: ["implementer", "technical-artist", "character-artist", "designer"],
    },
    {
      title: "Review Gates",
      roles: ["art-reviewer", "code-reviewer"],
    },
    {
      title: "External Observer",
      roles: ["overseer", "overseer-remediator"],
    },
  ];

  function initDefaultsDraftFromCatalog() {
    const defaults = (state.modelCatalog && state.modelCatalog.defaults) || {};
    const draft = {};
    for (const r of ALL_PIPELINE_ROLES) {
      const cfg = defaults[r.key] || { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
      const { selected } = buildSelectOptionsHtml({
        provider: cfg.provider || "antigravity",
        model: cfg.model || "gemini-4-neon",
        thinking: cfg.thinking || "high",
      });
      draft[r.key] = { ...selected };
    }
    state.defaultsDraft = draft;
    state.defaultsDirty = false;
  }

  function updateDefaultsStatusLine() {
    if (!els.defaultsStatus) return;
    const pathStr = (state.modelCatalog && state.modelCatalog.defaults_path) || "~/.config/agent-workflow-monitor/default-models.json";
    els.defaultsStatus.className = `defaults-status ${state.defaultsStatusKind || ""}`.trim();
    if (state.defaultsStatusText) {
      els.defaultsStatus.textContent = state.defaultsStatusText;
    } else if (state.defaultsDirty) {
      els.defaultsStatus.textContent = "Unsaved changes — click Save Defaults to persist.";
    } else {
      els.defaultsStatus.textContent = `Stored in ${pathStr}`;
    }
    if (els.btnDefaultsSave) els.btnDefaultsSave.disabled = state.defaultsBusy;
    if (els.btnDefaultsReset) els.btnDefaultsReset.disabled = state.defaultsBusy;
  }

  function renderDefaultModelsDrawer() {
    if (!els.defaultsDrawerBody) return;
    if (!state.defaultsDirty) {
      initDefaultsDraftFromCatalog();
    }
    const savedDefaults = (state.modelCatalog && state.modelCatalog.saved_defaults) || {};
    const labelByKey = new Map(ALL_PIPELINE_ROLES.map((r) => [r.key, r.label]));

    const groupsHtml = DEFAULT_MODEL_GROUPS.map((grp) => {
      const rowsHtml = grp.roles
        .map((rk) => {
          const sel = state.defaultsDraft[rk] || { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
          const { providerNames, modelsForProv, thinkingLevels, selected } = buildSelectOptionsHtml(sel);
          state.defaultsDraft[rk] = { ...selected };
          const isSaved = Boolean(savedDefaults[rk]);
          const badgeText = isSaved ? "Saved Default" : "Repo Default";
          return `
            <div class="defaults-role-row ${isSaved ? "is-saved" : ""}" data-default-role="${esc(rk)}">
              <div class="defaults-role-head">
                <div>
                  <span class="defaults-role-name">${esc(labelByKey.get(rk) || rk)}</span>
                  <span class="defaults-role-key">${esc(rk)}</span>
                </div>
                <span class="defaults-badge ${isSaved ? "saved" : ""}">${esc(badgeText)}</span>
              </div>
              <div class="defaults-select-grid">
                <select class="pr-select def-sel-provider" data-role="${esc(rk)}" title="Default Provider">
                  ${providerNames.map((p) => `<option value="${esc(p)}" ${p === selected.provider ? "selected" : ""}>${esc(p)}</option>`).join("")}
                </select>
                <select class="pr-select def-sel-model" data-role="${esc(rk)}" title="Default Model">
                  ${modelsForProv.map((m) => `<option value="${esc(m)}" ${m === selected.model ? "selected" : ""}>${esc(m)}</option>`).join("")}
                </select>
                <select class="pr-select def-sel-thinking" data-role="${esc(rk)}" title="Default Thinking">
                  ${thinkingLevels.map((t) => `<option value="${esc(t)}" ${t === selected.thinking ? "selected" : ""}>${esc(t)}</option>`).join("")}
                </select>
              </div>
            </div>
          `;
        })
        .join("");
      return `
        <div class="defaults-group">
          <div class="defaults-group-title">${esc(grp.title)}</div>
          ${rowsHtml}
        </div>
      `;
    }).join("");

    els.defaultsDrawerBody.innerHTML = `
      <div class="defaults-banner">
        Changes saved here persist across restarts and become the baseline <strong>Default</strong> for every pipeline stage and CLI run. Model pickers on individual pipeline cards only create per-run overrides.
      </div>
      ${groupsHtml}
    `;

    els.defaultsDrawerBody.querySelectorAll(".def-sel-provider, .def-sel-model, .def-sel-thinking").forEach((selEl) => {
      selEl.addEventListener("change", () => {
        const rk = selEl.dataset.role;
        const row = selEl.closest(".defaults-role-row");
        if (!rk || !row) return;
        const provEl = row.querySelector(".def-sel-provider");
        const modEl = row.querySelector(".def-sel-model");
        const thinkEl = row.querySelector(".def-sel-thinking");
        if (!provEl || !modEl || !thinkEl) return;
        const prov = provEl.value;
        let mod = modEl.value;
        let think = thinkEl.value;
        if (selEl.classList.contains("def-sel-provider")) {
          const provModels = (state.modelCatalog && state.modelCatalog.providers && state.modelCatalog.providers[prov]) || [];
          if (provModels.length && !provModels.includes(mod)) {
            mod = provModels[0];
          }
        }
        think = clampThinkingLevel(getThinkingLevelsForModel(prov, mod), think);
        state.defaultsDraft[rk] = { provider: prov, model: mod, thinking: think };
        state.defaultsDirty = true;
        state.defaultsStatusText = "";
        state.defaultsStatusKind = "";
        if (selEl.classList.contains("def-sel-provider") || selEl.classList.contains("def-sel-model")) {
          renderDefaultModelsDrawer();
        } else {
          updateDefaultsStatusLine();
        }
      });
    });

    updateDefaultsStatusLine();
  }

  function setDefaultsDrawerOpen(open) {
    state.defaultsOpen = Boolean(open);
    if (!els.defaultsDrawer) return;
    els.defaultsDrawer.classList.toggle("collapsed", !state.defaultsOpen);
    if (state.defaultsOpen) {
      if (state.pmChatOpen) setPmChatOpen(false);
      if (state.filesOpen) setFilesDrawerOpen(false);
      if (state.overseerOpen) setOverseerDrawerOpen(false);
      if (state.activityOpen) setActivityDrawerOpen(false);
      state.defaultsDirty = false;
      state.defaultsStatusText = "";
      state.defaultsStatusKind = "";
      renderDefaultModelsDrawer();
      fetchModels();
    }
  }

  async function saveDefaultModelsFromDrawer(reset = false) {
    if (state.defaultsBusy) return;
    state.defaultsBusy = true;
    state.defaultsStatusText = reset ? "Resetting defaults..." : "Saving defaults...";
    state.defaultsStatusKind = "";
    updateDefaultsStatusLine();
    try {
      const payload = reset
        ? { project: state.projectId, reset: true }
        : { project: state.projectId, roles: state.defaultsDraft };
      const res = await fetch("/api/defaults/models", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        state.defaultsStatusText = data.error || `Failed (${res.status})`;
        state.defaultsStatusKind = "err";
        return;
      }
      if (!state.modelCatalog) state.modelCatalog = {};
      if (data.defaults) state.modelCatalog.defaults = data.defaults;
      if (data.builtin_defaults) state.modelCatalog.builtin_defaults = data.builtin_defaults;
      if (data.saved_defaults !== undefined) state.modelCatalog.saved_defaults = data.saved_defaults;
      if (data.defaults_path) state.modelCatalog.defaults_path = data.defaults_path;
      if (data.providers) state.modelCatalog.providers = data.providers;
      if (data.models) state.modelCatalog.models = data.models;
      if (data.model_thinking_levels) state.modelCatalog.model_thinking_levels = data.model_thinking_levels;
      if (data.thinking_levels) state.modelCatalog.thinking_levels = data.thinking_levels;

      state.defaultsDirty = false;
      state.defaultsStatusText = reset
        ? "Reverted to built-in repo defaults."
        : "Saved! Persisted defaults now apply to all pipelines (unless overridden per run).";
      state.defaultsStatusKind = "ok";
      renderDefaultModelsDrawer();
      renderPrLaunchBar(true);
      syncPmModelSelectors();
      if (state.data) {
        renderDelegationView(state.data);
        renderDAG(state.data);
        renderInspector(state.data);
      }
      fetchState();
    } catch (err) {
      state.defaultsStatusText = String(err || "Network error");
      state.defaultsStatusKind = "err";
    } finally {
      state.defaultsBusy = false;
      updateDefaultsStatusLine();
    }
  }

  async function copyTextToClipboard(text) {
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {
        // fallback below
      }
    }
    return false;
  }

  function sharedFileIcon(kind) {
    if (kind === "pdf") return "📄";
    if (kind === "video") return "🎬";
    if (kind === "audio") return "🎵";
    if (kind === "archive") return "📦";
    if (kind === "text") return "📝";
    return "📁";
  }

  function updateFilesStatusLine() {
    if (!els.filesStatus) return;
    els.filesStatus.className = `images-status ${state.filesStatusKind || ""}`.trim();
    if (state.filesStatusText) {
      els.filesStatus.textContent = state.filesStatusText;
      return;
    }
    const count = (state.filesData && state.filesData.count) || 0;
    els.filesStatus.textContent = count
      ? `${count} file${count === 1 ? "" : "s"} available via direct /files/ links.`
      : "No files yet — instruct any AI agent to save files into the folder above.";
  }

  function renderSharedFilesDrawer() {
    if (!els.filesDrawerBody) return;
    const data = state.filesData || { dir: "~/agent-files", count: 0, files: [] };
    if (els.filesDirCode) els.filesDirCode.textContent = data.dir || "~/agent-files";
    const q = (state.filesFilter || "").trim().toLowerCase();
    const rawList = data.files || data.images || [];
    const list = rawList.filter(
      (f) =>
        !q ||
        String(f.rel_path || "").toLowerCase().includes(q) ||
        String(f.name || "").toLowerCase().includes(q) ||
        String(f.ext || "").toLowerCase().includes(q)
    );

    if (!list.length) {
      const msg = q
        ? `No files matching <code>${esc(q)}</code>.`
        : `Drop or instruct any AI to save files (images, PDFs, docs, etc.) into <code>${esc(data.dir || "~/agent-files")}</code>.<br/>Every file saved there is immediately accessible via a direct <code>/files/&lt;name&gt;</code> URL from desktop or mobile.`;
      els.filesDrawerBody.innerHTML = `<div class="empty-state" style="padding:28px;">${msg}</div>`;
      updateFilesStatusLine();
      return;
    }

    const origin = (window.location && window.location.origin) || "";
    els.filesDrawerBody.innerHTML = `
      <div class="images-grid">
        ${list
          .map((f) => {
            const fullUrl = origin ? `${origin}${f.url}` : f.url;
            const folderTag = f.folder ? `${f.folder}/` : "";
            const timeLabel = f.mtime_utc ? f.mtime_utc.replace("T", " ").replace("Z", " UTC") : "";
            const extLabel = (f.ext || "file").toUpperCase();
            const previewHtml = f.is_image
              ? `<div class="shared-img-thumb-wrap" data-img-url="${esc(f.url)}" data-img-caption="${esc(f.rel_path)}">
                   <img class="shared-img-thumb" src="${esc(f.url)}" alt="${esc(f.name)}" loading="lazy" />
                 </div>`
              : `<a class="shared-file-tile" href="${esc(f.url)}" target="_blank" rel="noopener">
                   <span class="shared-file-icon">${sharedFileIcon(f.kind)}</span>
                   <span class="shared-file-ext">${esc(extLabel)}</span>
                 </a>`;
            return `
              <div class="shared-img-card" data-rel-path="${esc(f.rel_path)}">
                ${previewHtml}
                <div class="shared-img-meta">
                  <div class="shared-img-name" title="${esc(f.rel_path)}">${esc(folderTag)}${esc(f.name)}</div>
                  <div class="shared-img-sub">
                    <span>${fmtBytes(f.size_bytes)}</span>
                    <span>${esc(timeLabel)}</span>
                  </div>
                  <div class="shared-img-actions">
                    <button class="btn-secondary btn-xs btn-file-copy-link" type="button" data-full-url="${esc(fullUrl)}">Copy Link</button>
                    <a class="btn-secondary btn-xs" href="${esc(f.url)}" target="_blank" rel="noopener">Open</a>
                    <a class="btn-secondary btn-xs" href="${esc(f.url)}" download="${esc(f.name)}">Save</a>
                    <button class="btn-danger btn-xs btn-file-delete" type="button" data-rel-path="${esc(f.rel_path)}" style="margin-left:auto;">Delete</button>
                  </div>
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
    `;

    els.filesDrawerBody.querySelectorAll(".shared-img-thumb-wrap").forEach((wrap) => {
      wrap.addEventListener("click", () => {
        if (wrap.dataset.imgUrl) openLightbox(wrap.dataset.imgUrl, wrap.dataset.imgCaption || "");
      });
    });

    els.filesDrawerBody.querySelectorAll(".btn-file-copy-link").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const url = btn.dataset.fullUrl || "";
        const copied = await copyTextToClipboard(url);
        state.filesStatusText = copied ? `Copied link: ${url}` : `Direct link: ${url}`;
        state.filesStatusKind = "ok";
        updateFilesStatusLine();
      });
    });

    els.filesDrawerBody.querySelectorAll(".btn-file-delete").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const relPath = btn.dataset.relPath || "";
        if (!relPath) return;
        btn.disabled = true;
        try {
          const res = await fetch("/api/files/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
            body: JSON.stringify({ rel_path: relPath }),
          });
          const resp = await res.json();
          if (!res.ok) {
            state.filesStatusText = resp.error || `Delete failed (${res.status})`;
            state.filesStatusKind = "err";
          } else {
            state.filesData = resp;
            state.filesStatusText = `Deleted ${relPath}`;
            state.filesStatusKind = "ok";
          }
          renderSharedFilesDrawer();
        } catch (err) {
          state.filesStatusText = `Delete failed: ${err}`;
          state.filesStatusKind = "err";
          updateFilesStatusLine();
        }
      });
    });

    updateFilesStatusLine();
  }

  async function fetchSharedFiles() {
    try {
      const res = await fetch("/api/files", { cache: "no-store" });
      if (!res.ok) return;
      state.filesData = await res.json();
      renderSharedFilesDrawer();
    } catch {
      // ignore transient fetch errors
    }
  }

  function setFilesDrawerOpen(open) {
    state.filesOpen = Boolean(open);
    if (!els.filesDrawer) return;
    els.filesDrawer.classList.toggle("collapsed", !state.filesOpen);
    if (state.filesOpen) {
      if (state.pmChatOpen) setPmChatOpen(false);
      if (state.defaultsOpen) setDefaultsDrawerOpen(false);
      if (state.overseerOpen) setOverseerDrawerOpen(false);
      if (state.activityOpen) setActivityDrawerOpen(false);
      state.filesStatusText = "";
      state.filesStatusKind = "";
      renderSharedFilesDrawer();
      fetchSharedFiles();
    }
  }

  function setOverseerDrawerOpen(open) {
    state.overseerOpen = Boolean(open);
    if (!els.overseerDrawer) return;
    els.overseerDrawer.classList.toggle("collapsed", !state.overseerOpen);
    if (state.overseerOpen) {
      if (state.pmChatOpen) setPmChatOpen(false);
      if (state.defaultsOpen) setDefaultsDrawerOpen(false);
      if (state.filesOpen) setFilesDrawerOpen(false);
      if (state.activityOpen) setActivityDrawerOpen(false);
      if (state.data) renderOverseerDrawer(state.data);
    }
  }

  function setActivityDrawerOpen(open) {
    state.activityOpen = Boolean(open);
    if (!els.activityDrawer) return;
    els.activityDrawer.classList.toggle("collapsed", !state.activityOpen);
    if (els.btnActivitySummary) {
      els.btnActivitySummary.classList.toggle("active", state.activityOpen);
    }
    if (state.activityOpen) {
      if (state.pmChatOpen) setPmChatOpen(false);
      if (state.defaultsOpen) setDefaultsDrawerOpen(false);
      if (state.filesOpen) setFilesDrawerOpen(false);
      if (state.overseerOpen) setOverseerDrawerOpen(false);
      fetchActivitySummary();
    }
  }

  function clearMismatchedActivity() {
    const key = JSON.stringify([state.projectId, state.version]);
    if (state.activityKey === key) return;
    state.activityKey = key;
    ++state.activityFetchSeq;
    state.activityData = null;
    state.activityError = "";
    state.activityLoading = false;
    if (state.activityOpen) renderActivityDrawer();
  }

  async function fetchActivitySummary({ background = false } = {}) {
    clearMismatchedActivity();
    if (background && state.activityLoading) return;
    const seq = ++state.activityFetchSeq;
    const { projectId, version } = state;
    state.activityLoading = true;
    if (!state.activityData) renderActivityDrawer();
    try {
      const qs = new URLSearchParams();
      if (projectId) qs.set("project", projectId);
      if (version) qs.set("version", version);
      const res = await fetch(`/api/activity?${qs.toString()}`, { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (seq !== state.activityFetchSeq) return;
      if (!data?.headline || (projectId && data.project_id !== projectId) || (version && data.version !== version)) {
        throw new Error("Missing or mismatched project/version in briefing");
      }
      if (data.error) throw new Error(String(data.error));
      if (Date.parse(data.generated_utc) < Date.parse(state.activityData?.generated_utc)) {
        throw new Error("Stale briefing received");
      }
      state.activityError = "";
      state.activityData = data;
      state.activityLoading = false;
      renderActivityDrawer();
    } catch (err) {
      if (seq !== state.activityFetchSeq) return;
      state.activityLoading = false;
      state.activityError = `Failed to load live briefing: ${err.message || err}`;
      renderActivityDrawer();
    }
  }

  function renderActivityDrawer() {
    if (!els.activityDrawerBody) return;
    const d = state.activityData;
    if (state.activityError) {
      if (els.activityDrawerSub) els.activityDrawerSub.textContent = d ? "Stale briefing — refresh failed" : "Briefing unavailable";
      els.activityDrawerBody.innerHTML = `<div class="activity-blocker activity-blocker-error">${esc(state.activityError)}${d ? " Previous briefing is stale." : ""}</div>`;
      return;
    }
    if (!d) {
      if (els.activityDrawerSub) els.activityDrawerSub.textContent = "";
      els.activityDrawerBody.innerHTML = `<div class="empty-state">${state.activityLoading ? "Reading live pipeline state & subprocesses..." : "No live briefing loaded yet."}</div>`;
      return;
    }
    if (els.activityDrawerSub) {
      const updated = d.generated_utc ? d.generated_utc.replace("T", " ").replace("Z", " UTC") : "";
      els.activityDrawerSub.textContent = `${d.project_name || ""}${d.version ? ` · ${d.version}` : ""}${updated ? ` · Updated ${updated}` : ""}`;
    }

    const tone = d.tone || "idle";
    const prog = d.progress || {};
    const pct = Number.isFinite(prog.pct) ? prog.pct : 0;
    const activeWork = Array.isArray(d.active_work) ? d.active_work : [];
    const ov = d.overseer || {};
    const blockers = Array.isArray(d.blockers) ? d.blockers : [];
    const upNext = Array.isArray(d.up_next) ? d.up_next : [];
    const recent = Array.isArray(d.recent_milestones) ? d.recent_milestones : [];

    const activeHtml = activeWork.length
      ? activeWork.map((item) => {
          const steps = Array.isArray(item.current_steps) ? item.current_steps : [];
          const stepsHtml = steps.length
            ? `<ul class="activity-step-list">${steps.map((st) => `
                <li>
                  <div class="activity-step-main">${esc(st.summary || "")}${st.etime ? ` <span class="activity-meta">(${esc(st.etime)})</span>` : ""}</div>
                  ${st.raw ? `<code class="activity-raw-cmd">${esc(st.raw)}</code>` : ""}
                </li>`).join("")}</ul>`
            : "";
          return `
            <div class="activity-card">
              <div class="activity-card-head">
                <div>
                  <span class="activity-stage-id">${esc(item.id || "")}</span>
                  <span class="activity-role-pill">${esc(item.role || "")}</span>
                  ${item.branch ? `<span class="activity-meta">on <code>${esc(item.branch)}</code></span>` : ""}
                </div>
                <div class="activity-card-right">
                  ${item.elapsed ? `<span class="activity-elapsed">⏱ ${esc(item.elapsed)}</span>` : ""}
                  <button class="btn-secondary btn-xs" type="button" data-activity-select-node="${esc(item.id || "")}">Inspect</button>
                </div>
              </div>
              <div class="activity-primary-line">${esc(item.what_it_is_doing || "")}</div>
              ${stepsHtml}
            </div>`;
        }).join("")
      : `<div class="activity-muted">Nothing is actively executing right now.</div>`;

    const blockersHtml = blockers.length
      ? `<div class="activity-section">
          <div class="activity-section-title">⚠ Needs Attention</div>
          ${blockers.map((b) => `
            <div class="activity-blocker activity-blocker-${esc(b.severity || "warning")}">
              <div class="activity-blocker-title">${esc(b.title || "")}</div>
              <div class="activity-blocker-detail">${esc(b.detail || "")}</div>
            </div>`).join("")}
        </div>`
      : "";

    const ovSteps = Array.isArray(ov.current_steps) ? ov.current_steps : [];
    const ovStepsHtml = ovSteps.length
      ? `<ul class="activity-step-list">${ovSteps.map((st) => `<li><div class="activity-step-main">${esc(st.summary || "")}</div></li>`).join("")}</ul>`
      : "";

    const upNextHtml = upNext.length
      ? `<ul class="activity-bullet-list">${upNext.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>`
      : `<div class="activity-muted">No queued tasks remaining.</div>`;

    const recentHtml = recent.length
      ? `<div class="activity-pill-list">${recent.map((m) => `<span class="activity-done-pill">✓ ${esc(m)}</span>`).join("")}</div>`
      : `<div class="activity-muted">No completed milestones yet.</div>`;

    els.activityDrawerBody.innerHTML = `
      <div class="activity-hero activity-tone-${esc(tone)}">
        <div class="activity-headline">${esc(d.headline || "Pipeline Status")}</div>
        <div class="activity-summary">${esc(d.summary || "")}</div>
        <div class="activity-progress-wrap">
          <div class="activity-progress-bar"><div class="activity-progress-fill" style="width:${pct}%"></div></div>
          <div class="activity-progress-meta">
            <span>${prog.completed || 0} / ${prog.total || 0} tickets done (${pct}%)</span>
            <span>${prog.running || 0} ticket${prog.running === 1 ? "" : "s"} running · ${prog.ready || 0} ready · ${prog.blocked || 0} waiting${prog.failed ? ` · ${prog.failed} failed` : ""}</span>
          </div>
        </div>
      </div>

      ${blockersHtml}

      <div class="activity-section">
        <div class="activity-section-title">⚡ Active pipeline agents (${activeWork.length})</div>
        ${activeHtml}
      </div>

      <div class="activity-section">
        <div class="activity-section-head">
          <div class="activity-section-title">👁 Overseer</div>
          <div class="activity-card-right">
            <span class="activity-ov-badge activity-ov-${esc(ov.busy ? (ov.is_read_only_inspection ? "inspect" : ov.badge === "Intervening" ? "act" : "awake") : (ov.status || "sleeping"))}">${esc(ov.badge || "Sleeping")}</span>
            <button class="btn-secondary btn-xs" type="button" data-activity-open-overseer="1">Open Overseer</button>
          </div>
        </div>
        <div class="activity-card">
          <div class="activity-primary-line">${esc(ov.summary || "")}</div>
          ${ovStepsHtml}
          ${ov.last_findings ? `<div class="activity-findings"><strong>Latest note:</strong> ${esc(ov.last_findings)}</div>` : ""}
        </div>
      </div>

      <div class="activity-section">
        <div class="activity-section-title">⏭ Up Next</div>
        ${upNextHtml}
      </div>

      <div class="activity-section">
        <div class="activity-section-title">✓ Recently Completed</div>
        ${recentHtml}
      </div>
    `;

    els.activityDrawerBody.querySelectorAll("[data-activity-select-node]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nid = btn.dataset.activitySelectNode;
        if (nid) {
          setActivityDrawerOpen(false);
          selectNode(nid);
        }
      });
    });
    const ovBtn = els.activityDrawerBody.querySelector("[data-activity-open-overseer]");
    if (ovBtn) {
      ovBtn.addEventListener("click", () => setOverseerDrawerOpen(true));
    }
  }

  async function triggerOverseerAction(action, extra = {}) {
    if (state.overseerBusy || !state.data) return;
    const proj = state.data.project || {};
    const version = extra.version || proj.version || state.version || "";
    if (!version || version === "default") {
      state.overseerFeedback = "No active PR version selected for Overseer.";
      state.overseerFeedbackType = "err";
      renderOverseerStrip(state.data);
      if (state.overseerOpen) renderOverseerDrawer(state.data);
      return;
    }
    state.overseerBusy = true;
    state.overseerFeedback = `Running Overseer action (${action})...`;
    state.overseerFeedbackType = "";
    renderOverseerStrip(state.data);
    if (state.overseerOpen) renderOverseerDrawer(state.data);
    try {
      const res = await fetch("/api/overseer/action", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({
          project: proj.id || state.projectId,
          version,
          action,
          pr_number: extra.pr_number ?? null,
          branch: extra.branch || "",
          reason: extra.reason || "",
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        state.overseerFeedback = data.error || `Overseer ${action} failed (HTTP ${res.status})`;
        state.overseerFeedbackType = "err";
      } else {
        state.overseerFeedback =
          action === "wake"
            ? `Overseer awoken for ${version}.`
            : action === "sleep"
              ? `Overseer put to sleep for ${version}.`
              : action === "check"
                ? `Overseer inspection turn started for ${version}.`
                : action === "stop"
                  ? `Stopped active Overseer turn for ${version}.`
                  : `Overseer state reset for ${version}.`;
        state.overseerFeedbackType = "ok";
      }
      await fetchState({ background: true });
    } catch (err) {
      state.overseerFeedback = `Overseer ${action} error: ${err && err.message ? err.message : String(err)}`;
      state.overseerFeedbackType = "err";
    } finally {
      state.overseerBusy = false;
      if (state.data) {
        renderOverseerStrip(state.data);
        if (state.overseerOpen) renderOverseerDrawer(state.data);
      }
    }
  }

  function _overseerVisualState(ov) {
    const raw = String((ov && ov.status) || "sleeping").toLowerCase();
    const verdict = String((ov && ov.last_verdict) || "").toUpperCase();
    if (raw === "intervening" || (ov && ov.busy)) {
      return { cls: "intervening", label: "CHECK IN PROGRESS" };
    }
    if (raw === "awake" && ["FAILED", "UNPARSEABLE", "CANCELLED"].includes(verdict)) {
      return { cls: "escalated", label: `LAST CHECK · ${verdict}` };
    }
    if (raw === "awake" && verdict === "ESCALATED") {
      return { cls: "escalated", label: "AWAKE · ESCALATED" };
    }
    if (raw === "awake") {
      return { cls: "awake", label: "AWAKE · WATCHING" };
    }
    return { cls: "sleeping", label: "SLEEPING" };
  }

  function renderOverseerStrip(d) {
    if (!els.overseerStrip) return;
    const proj = (d && d.project) || {};
    const ov = (d && d.overseer) || null;
    if (!ov || proj.local_cloned === false) {
      els.overseerStrip.style.display = "none";
      return;
    }
    const ver = proj.version || ov.version || "";
    if (!ver || ver === "default") {
      els.overseerStrip.style.display = "none";
      return;
    }
    els.overseerStrip.style.display = "";
    const vis = _overseerVisualState(ov);
    els.overseerStrip.className = `overseer-strip state-${vis.cls}`;

    const isAwake = ov.status === "awake" || ov.status === "intervening" || ov.busy;
    const isBusy = Boolean(ov.busy || ov.status === "intervening");
    const mcfg = ov.model_cfg || { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: "high" };
    const modelLabel = formatModelLabel(mcfg.model, mcfg.thinking, mcfg.provider);
    const prTag = ov.pr_number ? `PR #${ov.pr_number} · ${ver}` : ver;
    const relDone = Boolean(ov.release_lock_completed);
    const merged = Boolean(ov.pr_merged_confirmed);
    const summaryText =
      state.overseerFeedback ||
      (isBusy
        ? `Running turn (${ov.active_trigger || "check"}, ${fmtDuration(ov.elapsed_sec || 0)})...`
        : ov.last_summary ||
          (isAwake
            ? "Watching pipeline outside the DAG (zero tokens while healthy); stays awake until RELEASE-LOCK finishes and PR merges."
            : ov.slept_reason === "release_lock_completed_and_pr_merged"
              ? "Asleep — RELEASE-LOCK completed & PR merged."
              : "Sleeping — wakes automatically when Product Manager grabs a PR."));

    const disabledAttr = state.overseerBusy ? "disabled" : "";
    const actionBtns = [
      `<button class="btn-secondary btn-xs" type="button" data-overseer-action="inspect">Inspect</button>`,
      isBusy
        ? `<button class="btn-danger btn-xs" type="button" data-overseer-action="stop" ${disabledAttr}>Stop Turn</button>`
        : `<button class="btn-secondary btn-xs" type="button" data-overseer-action="check" ${disabledAttr}>Check Now</button>`,
      isAwake
        ? `<button class="btn-secondary btn-xs" type="button" data-overseer-action="sleep" ${disabledAttr}>Sleep</button>`
        : `<button class="btn-primary btn-xs" type="button" data-overseer-action="wake" ${disabledAttr}>Wake</button>`,
    ].join("");

    els.overseerStrip.innerHTML = `
      <div class="overseer-strip-left">
        <span class="overseer-dot ${esc(vis.cls)}"></span>
        <span class="overseer-title">👁 Overseer</span>
        <span class="overseer-pill ${esc(vis.cls)}">${esc(vis.label)}</span>
        <span class="overseer-gate-chip" title="External observer target">${esc(prTag)}</span>
        <span class="overseer-gate-chip ${relDone ? "done" : ""}" title="Sleep Gate 1: RELEASE-LOCK stage finished">${relDone ? "✓" : "○"} Release Lock</span>
        <span class="overseer-gate-chip ${merged ? "done" : ""}" title="Sleep Gate 2: GitHub PR confirmed merged">${merged ? "✓" : "○"} PR Merged</span>
      </div>
      <div class="overseer-strip-mid">
        <span class="overseer-model-chip" title="Overseer control-plane model">${esc(modelLabel)}</span>
        <span class="overseer-summary-text" title="${esc(summaryText)}">${esc(summaryText)}</span>
      </div>
      <div class="overseer-strip-actions">
        ${actionBtns}
      </div>
    `;

    els.overseerStrip.querySelectorAll("[data-overseer-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.dataset.overseerAction;
        if (act === "inspect") {
          setOverseerDrawerOpen(true);
          return;
        }
        const matchPr = (state.githubPrs || []).find((p) => p.version === ver);
        triggerOverseerAction(act, {
          version: ver,
          pr_number: ov.pr_number || (matchPr ? matchPr.number : null),
          branch: ov.branch || (matchPr ? matchPr.branch : `${ver}-spec`),
        });
      });
    });
  }

  function renderOverseerDrawer(d) {
    if (!els.overseerDrawerBody || !d) return;
    const proj = d.project || {};
    const ver = proj.version || "";
    const ov = d.overseer || {};
    const vis = _overseerVisualState(ov);
    const isAwake = ov.status === "awake" || ov.status === "intervening" || ov.busy;
    const isBusy = Boolean(ov.busy || ov.status === "intervening");
    const disabledAttr = state.overseerBusy ? "disabled" : "";
    const matchPr = (state.githubPrs || []).find((p) => p.version === ver) || null;

    if (els.overseerDrawerSub) {
      els.overseerDrawerSub.textContent = `${proj.display_name || proj.name || ""} · ${ver || "No version"} · External Control-Plane Observer`;
    }

    const journal = Array.isArray(ov.journal) ? ov.journal : [];
    const journalHtml = journal.length
      ? journal
          .map((item) => {
            const kind = String(item.type || "event").toUpperCase();
            const verdict = item.verdict ? ` · ${item.verdict}` : "";
            const modelStr = item.model ? `<span>${esc(item.model)}</span>` : "";
            const tailHtml = item.output_tail
              ? `<pre class="overseer-live-log">${esc(item.output_tail)}</pre>`
              : "";
            return `
              <div class="overseer-journal-item">
                <div class="overseer-journal-head">
                  <strong>${esc(kind)}${esc(verdict)}${item.trigger ? ` (${esc(item.trigger)})` : ""}</strong>
                  <span>${esc(item.utc || "")}</span>
                </div>
                ${modelStr ? `<div class="overseer-journal-head">${modelStr}</div>` : ""}
                <div>${esc(item.summary || "")}</div>
                ${tailHtml}
              </div>
            `;
          })
          .join("")
      : `<div class="empty-state">No Overseer observations recorded yet for ${esc(ver || "this version")}.</div>`;

    const ovRolePicker = buildRolePickerHtml(matchPr, { key: "overseer", label: "Overseer (Control-Plane)" });
    const remRolePicker = buildRolePickerHtml(matchPr, { key: "overseer-remediator", label: "Escalation Remediator" });

    els.overseerDrawerBody.innerHTML = `
      <div class="overseer-card">
        <div class="overseer-card-title">Observer Status &amp; Sleep Gate</div>
        <div class="overseer-strip-left">
          <span class="overseer-dot ${esc(vis.cls)}"></span>
          <span class="overseer-pill ${esc(vis.cls)}">${esc(vis.label)}</span>
          <span class="overseer-gate-chip ${ov.release_lock_completed ? "done" : ""}">${ov.release_lock_completed ? "✓" : "○"} RELEASE-LOCK Finished</span>
          <span class="overseer-gate-chip ${ov.pr_merged_confirmed ? "done" : ""}">${ov.pr_merged_confirmed ? "✓" : "○"} PR Merged on GitHub</span>
        </div>
        <div class="overseer-meta-grid">
          <div><strong>Version / PR:</strong> ${esc(ver || "--")}${ov.pr_number ? ` (PR #${esc(ov.pr_number)})` : ""}</div>
          <div><strong>Last Verdict:</strong> ${esc(ov.last_verdict || "--")}</div>
          ${ov.last_success_utc ? `<div><strong>Last successful check:</strong> ${esc(ov.last_success_verdict)} · ${esc(ov.last_success_utc)}</div>` : ""}
          ${ov.last_error ? `<div><strong>Check error:</strong> ${esc(ov.last_error)}</div>` : ""}
          <div><strong>Awoken:</strong> ${esc(ov.woken_utc || "--")}</div>
          <div><strong>Last Heartbeat:</strong> ${esc(ov.last_heartbeat_utc || "--")}</div>
          <div><strong>Turns / Interventions:</strong> ${esc(ov.turn_count || 0)} / ${esc(ov.intervention_count || 0)}</div>
          <div><strong>Higher-Model Delegations:</strong> ${esc(ov.delegation_count || 0)}</div>
        </div>
        <div class="overseer-strip-actions">
          ${
            isBusy
              ? `<button class="btn-danger btn-xs" type="button" data-overseer-drawer-act="stop" ${disabledAttr}>Stop Turn</button>`
              : `<button class="btn-primary btn-xs" type="button" data-overseer-drawer-act="check" ${disabledAttr}>Check Now</button>`
          }
          ${
            isAwake
              ? `<button class="btn-secondary btn-xs" type="button" data-overseer-drawer-act="sleep" ${disabledAttr}>Sleep</button>`
              : `<button class="btn-secondary btn-xs" type="button" data-overseer-drawer-act="wake" ${disabledAttr}>Wake</button>`
          }
          <button class="btn-secondary btn-xs" type="button" data-overseer-drawer-act="reset" ${disabledAttr}>Reset Journal</button>
        </div>
        ${state.overseerFeedback ? `<div class="defaults-status ${esc(state.overseerFeedbackType || "")}">${esc(state.overseerFeedback)}</div>` : ""}
      </div>

      <div class="overseer-card" id="overseer-model-pickers">
        <div class="overseer-card-title">Model Routing (Per-Run Override)</div>
        ${ovRolePicker}
        ${remRolePicker}
      </div>

      ${
        ov.live_output
          ? `<div class="overseer-card">
               <div class="overseer-card-title">Live Turn Output (${esc(ov.active_trigger || "check")})</div>
               <pre class="overseer-live-log">${esc(ov.live_output)}</pre>
             </div>`
          : ""
      }

      <div class="overseer-card">
        <div class="overseer-card-title">Authority Boundaries</div>
        <div style="font-size:12px;color:var(--text-dim);line-height:1.45;">
          <strong>Control-Plane Only:</strong> Observes pipeline state, logs, and watchdog alerts; recovers stalled stages/handoffs and dead watchdogs.<br/>
          <strong>Escalation Rule:</strong> Never edits specs, code, art, or git history directly — spawns a separate agent with the <em>Escalation Remediator</em> model for infra/merge/remediation blockers.
        </div>
      </div>

      <div class="overseer-card">
        <div class="overseer-card-title">Observation &amp; Intervention Journal</div>
        <div class="overseer-journal-list">${journalHtml}</div>
      </div>
    `;

    const modelBox = els.overseerDrawerBody.querySelector("#overseer-model-pickers");
    if (modelBox && ver) {
      bindModelSelectContainer(modelBox, ver);
    }
    els.overseerDrawerBody.querySelectorAll("[data-overseer-drawer-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        triggerOverseerAction(btn.dataset.overseerDrawerAct, {
          version: ver,
          pr_number: ov.pr_number || (matchPr ? matchPr.number : null),
          branch: ov.branch || (matchPr ? matchPr.branch : `${ver}-spec`),
        });
      });
    });
  }

  async function fetchGithubPrs(forceRefresh = false) {
    const seq = ++state.prFetchSeq;
    try {
      const url = `/api/github/prs${buildQuery({ project: state.projectId, refresh: forceRefresh ? 1 : 0 })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (seq !== state.prFetchSeq || !res.ok) return;
      const data = await res.json();
      if (seq !== state.prFetchSeq) return;
      state.githubPrs = data.prs || [];
      state.githubRepo = data.repo || null;
      state.githubCheckedUtc = data.checked_utc || null;

      if (state.githubPrs.length) {
        const exists = state.githubPrs.some((p) => p.number === state.selectedPrNumber);
        if (!exists) {
          const reqMatch = state.requestedPr ? state.githubPrs.find((p) => p.number === state.requestedPr) : null;
          const verMatch = state.version ? state.githubPrs.find((p) => p.version === state.version) : null;
          const newMatch = state.githubPrs.find((p) => p.is_new);
          const pick = reqMatch || verMatch || newMatch || state.githubPrs[0];
          state.selectedPrNumber = pick.number;
          if (state.requestedPr && pick.version && (!state.version || reqMatch)) {
            state.version = pick.version;
          }
        }
      } else {
        state.selectedPrNumber = null;
      }

      renderPrLaunchBar();
      if (forceRefresh) {
        await fetchState();
      }
    } catch {
      // ignore transient gh poll errors
    }
  }

  function isUserEditingSelect() {
    const active = document.activeElement;
    return Boolean(active && active.tagName === "SELECT" && active.classList.contains("stage-model-select"));
  }

  function getActiveVersionForOverrides(pr) {
    return (pr && pr.version) || (state.data && state.data.project && state.data.project.version) || state.version || "";
  }

  function resolveRoleSelection(pr, roleKey) {
    const defaults =
      (state.modelCatalog && state.modelCatalog.defaults) ||
      (state.data && state.data.role_defaults) ||
      {};
    const defCfg = defaults[roleKey] || { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
    const version = getActiveVersionForOverrides(pr);
    const savedRoles = (state.data && state.data.run_overrides && state.data.run_overrides.roles) || {};
    const savedSources = (state.data && state.data.run_overrides && state.data.run_overrides.sources) || {};
    const savedSrc = String(savedSources[roleKey] || "").trim().toLowerCase();
    const savedOv = savedRoles[roleKey] && savedSrc !== "default" ? savedRoles[roleKey] : null;
    const specOv = (pr && pr.spec_overrides && pr.spec_overrides[roleKey]) || null;
    const editKey = `${version || "default"}:${roleKey}`;
    const customOv = state.uiModelEdits[editKey] || null;

    const provider = (customOv && customOv.provider) || (savedOv && savedOv.provider) || (specOv && specOv.provider) || defCfg.provider;
    const model = (customOv && customOv.model) || (savedOv && savedOv.model) || (specOv && specOv.model) || defCfg.model;
    const thinking = (customOv && customOv.thinking) || (savedOv && savedOv.thinking) || (specOv && specOv.thinking) || defCfg.thinking;
    const source = customOv ? "custom" : savedOv ? savedSources[roleKey] || "custom" : specOv ? "spec" : "default";
    const { selected } = buildSelectOptionsHtml({ provider, model, thinking });
    return { provider: selected.provider, model: selected.model, thinking: selected.thinking, source };
  }

  async function persistRoleOverride(version, roleKey, cfg) {
    const seq = ++state.overrideSaveSeq;
    const targetProjectId = state.projectId;
    const editKey = `${version || "default"}:${roleKey}`;
    const defaults =
      (state.modelCatalog && state.modelCatalog.defaults) ||
      (state.data && state.data.role_defaults) ||
      {};
    const defCfg = defaults[roleKey] || null;
    const matchesDef = Boolean(
      defCfg &&
      cfg.provider === defCfg.provider &&
      cfg.model === defCfg.model &&
      String(cfg.thinking || "").toLowerCase() === String(defCfg.thinking || "").toLowerCase()
    );
    const prevSavedRole =
      state.data && state.data.run_overrides && state.data.run_overrides.roles
        ? state.data.run_overrides.roles[roleKey]
        : undefined;
    const prevSavedSrc =
      state.data && state.data.run_overrides && state.data.run_overrides.sources
        ? state.data.run_overrides.sources[roleKey]
        : undefined;
    if (matchesDef) {
      delete state.uiModelEdits[editKey];
      if (state.data && state.data.run_overrides) {
        if (state.data.run_overrides.roles) delete state.data.run_overrides.roles[roleKey];
        if (state.data.run_overrides.sources) delete state.data.run_overrides.sources[roleKey];
      }
    } else {
      state.uiModelEdits[editKey] = { provider: cfg.provider, model: cfg.model, thinking: cfg.thinking };
    }

    const syncAllViews = () => {
      // Re-render all model pickers immediately (even if a select still held focus)
      renderPrLaunchBar(true);
      if (state.data) {
        renderDelegationView(state.data);
        renderDAG(state.data);
        renderInspector(state.data);
      }
    };

    // Optimistically update all sibling dropdowns (Provider -> Model list, badges, HUD pill) right away
    syncAllViews();

    if (version && targetProjectId) {
      try {
        const res = await fetch("/api/pipeline/overrides", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": CSRF_TOKEN,
          },
          body: JSON.stringify({
            project: targetProjectId,
            version,
            role: roleKey,
            provider: cfg.provider,
            model: cfg.model,
            thinking: cfg.thinking,
          }),
        });
        if (seq !== state.overrideSaveSeq || state.projectId !== targetProjectId) return;
        let saved = {};
        try {
          saved = await res.json();
        } catch {
          saved = {};
        }
        if (res.ok) {
          const savedRoles = saved.roles || {};
          if (!savedRoles[roleKey]) {
            delete state.uiModelEdits[editKey];
          }
          if (state.data) {
            state.data.run_overrides = Object.keys(savedRoles).length
              ? {
                  version,
                  roles: savedRoles,
                  sources: saved.sources || {},
                }
              : {};
          }
          state.prFeedback = savedRoles[roleKey]
            ? `Saved ${roleKey} model: ${cfg.provider}/${cfg.model} (${cfg.thinking})`
            : `Reset ${roleKey} model to Default (${cfg.provider}/${cfg.model} · ${cfg.thinking})`;
          state.prFeedbackType = "ok";
        } else {
          if (matchesDef && prevSavedRole && state.data && state.data.run_overrides) {
            state.data.run_overrides.roles = state.data.run_overrides.roles || {};
            state.data.run_overrides.sources = state.data.run_overrides.sources || {};
            state.data.run_overrides.roles[roleKey] = prevSavedRole;
            if (prevSavedSrc) state.data.run_overrides.sources[roleKey] = prevSavedSrc;
          }
          state.prFeedback = saved.error || `Failed to save ${roleKey} override (HTTP ${res.status})`;
          state.prFeedbackType = "err";
        }
      } catch {
        // local uiModelEdits still preserves selection for Start
      }
    }

    syncAllViews();
  }

  const THINKING_LEVEL_ORDER = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];

  function getThinkingLevelsForModel(provider, model) {
    const catalog = state.modelCatalog || {};
    const perModelMap = catalog.model_thinking_levels || {};
    const key = provider && model ? `${provider}/${model}` : "";
    if (key && Array.isArray(perModelMap[key]) && perModelMap[key].length) {
      return [...perModelMap[key]];
    }
    if (key && Array.isArray(catalog.models)) {
      const found = catalog.models.find((m) => m && m.provider === provider && m.model === model);
      if (found) {
        if (Array.isArray(found.thinking_levels) && found.thinking_levels.length) {
          return [...found.thinking_levels];
        }
        if (found.thinking === false) {
          return ["off"];
        }
      }
    }
    if (Array.isArray(catalog.thinking_levels) && catalog.thinking_levels.length) {
      return [...catalog.thinking_levels];
    }
    return ["off", "minimal", "low", "medium", "high", "xhigh"];
  }

  function clampThinkingLevel(levels, requested) {
    const avail = Array.isArray(levels) && levels.length ? levels : ["off"];
    const req = String(requested || "").trim().toLowerCase();
    if (req && avail.includes(req)) return req;
    const reqIdx = THINKING_LEVEL_ORDER.indexOf(req);
    if (reqIdx !== -1) {
      for (let i = reqIdx; i < THINKING_LEVEL_ORDER.length; i++) {
        if (avail.includes(THINKING_LEVEL_ORDER[i])) return THINKING_LEVEL_ORDER[i];
      }
      for (let i = reqIdx - 1; i >= 0; i--) {
        if (avail.includes(THINKING_LEVEL_ORDER[i])) return THINKING_LEVEL_ORDER[i];
      }
    }
    return avail[0];
  }

  function buildSelectOptionsHtml(sel) {
    const providersMap = (state.modelCatalog && state.modelCatalog.providers) || {};
    const providerNames = Object.keys(providersMap);

    if (providerNames.length > 0) {
      const effectiveProvider = providerNames.includes(sel.provider) ? sel.provider : providerNames[0];
      const modelsForProv = [...(providersMap[effectiveProvider] || [])];
      const effectiveModel = modelsForProv.includes(sel.model) ? sel.model : (modelsForProv[0] || "");
      const thinkingLevels = getThinkingLevelsForModel(effectiveProvider, effectiveModel);
      const effectiveThinking = clampThinkingLevel(thinkingLevels, sel.thinking);
      return {
        providerNames,
        modelsForProv,
        thinkingLevels,
        selected: {
          provider: effectiveProvider,
          model: effectiveModel,
          thinking: effectiveThinking,
        },
      };
    }

    // Catalog not loaded yet: render current selection until /api/models returns
    const fallbackProviders = sel.provider ? [sel.provider] : [];
    const fallbackModels = sel.model ? [sel.model] : [];
    const thinkingLevels = getThinkingLevelsForModel(sel.provider, sel.model);
    const effectiveThinking = clampThinkingLevel(thinkingLevels, sel.thinking);
    return {
      providerNames: fallbackProviders,
      modelsForProv: fallbackModels,
      thinkingLevels,
      selected: {
        provider: sel.provider || "",
        model: sel.model || "",
        thinking: effectiveThinking,
      },
    };
  }

  function buildRolePickerHtml(pr, roleDef) {
    const sel = resolveRoleSelection(pr, roleDef.key);
    const { providerNames, modelsForProv, thinkingLevels, selected } = buildSelectOptionsHtml(sel);
    const srcLabel = sel.source === "custom" ? "Custom" : sel.source === "spec" ? "From Spec" : "Default";
    const srcClass = `src-${sel.source}`;

    return `
      <div class="pr-role-box" data-role="${esc(roleDef.key)}">
        <div class="pr-role-head">
          <span class="pr-role-name">${esc(roleDef.label)}</span>
          <span class="src-badge ${srcClass}">${esc(srcLabel)}</span>
        </div>
        <div class="pr-select-row">
          <select class="pr-select stage-model-select pr-sel-provider" data-role="${esc(roleDef.key)}" title="Provider">
            ${providerNames.map((p) => `<option value="${esc(p)}" ${p === selected.provider ? "selected" : ""}>${esc(p)}</option>`).join("")}
          </select>
          <select class="pr-select stage-model-select pr-sel-model" data-role="${esc(roleDef.key)}" title="Model">
            ${modelsForProv.map((m) => `<option value="${esc(m)}" ${m === selected.model ? "selected" : ""}>${esc(m)}</option>`).join("")}
          </select>
          <select class="pr-select stage-model-select pr-sel-thinking" data-role="${esc(roleDef.key)}" title="Thinking level">
            ${thinkingLevels.map((t) => `<option value="${esc(t)}" ${t === selected.thinking ? "selected" : ""}>${esc(t)}</option>`).join("")}
          </select>
        </div>
      </div>
    `;
  }

  function stageBusyKey(stageId, versionOverride = "") {
    const ver = versionOverride || (state.data && state.data.project && state.data.project.version) || state.version || "";
    return `${state.projectId || ""}:${ver}:${stageId}`;
  }

  async function triggerStageAction(stageId, roleKey, action) {
    const d = state.data;
    const version = (d && d.project && d.project.version) || state.version || "";
    const busyKey = stageBusyKey(stageId, version);
    if (state.stageBusy.has(busyKey)) return;
    const activePr = (state.githubPrs || []).find((p) => p.version === version) || null;
    const nodeObj = ((d && d.nodes) || []).find((n) => n.id === stageId) || null;
    const isSpecBranchStage =
      stageId === "PRODUCT-MANAGER" ||
      stageId === "PM-COLD-REVIEW" ||
      stageId === "SOFTWARE-ARCHITECT" ||
      stageId === "ARCHITECT-COLD-REVIEW" ||
      stageId === "ORCHESTRATOR" ||
      stageId === "RELEASE-LOCK";
    const stageBranch = isSpecBranchStage
      ? activePr
        ? activePr.branch
        : (nodeObj && nodeObj.branch && nodeObj.branch !== "main" ? nodeObj.branch : `${version}-spec`)
      : (nodeObj && nodeObj.branch) || `${version}-impl`;
    const sel = roleKey ? resolveRoleSelection(activePr, roleKey) : { provider: "", model: "", thinking: "" };
    const actionVerb =
      action === "stop" ? "Stopping" : action === "reset" ? "Resetting" : action === "resume" ? "Resuming" : "Starting";

    state.stageBusy.add(busyKey);
    state.prFeedback = `${actionVerb} ${stageId}${action !== "stop" && action !== "reset" && sel.model ? ` with ${sel.provider}/${sel.model} (${sel.thinking})` : ""}...`;
    state.prFeedbackType = "";
    renderPrLaunchBar();
    if (state.data) {
      renderDelegationView(state.data);
      renderDAG(state.data);
      renderInspector(state.data);
    }

    try {
      const res = await fetch("/api/stage/action", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({
          project: state.projectId,
          version,
          stage_id: stageId,
          action,
          pr_number: activePr ? activePr.number : null,
          branch: stageBranch,
          role: roleKey || "",
          provider: sel.provider || "",
          model: sel.model || "",
          thinking: sel.thinking || "",
        }),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        state.prFeedback = data.error || `Stage ${action} failed for ${stageId} (HTTP ${res.status})`;
        state.prFeedbackType = "err";
      } else {
        if (action === "reset") {
          const rolesToClear = new Set();
          if (roleKey) rolesToClear.add(roleKey);
          if (stageId === "PRODUCT-MANAGER") rolesToClear.add("pm-cold-review");
          if (stageId === "SOFTWARE-ARCHITECT") rolesToClear.add("architect-cold-review");
          if (Array.isArray(data.cleared_overrides)) {
            for (const rk of data.cleared_overrides) rolesToClear.add(rk);
          }
          for (const rk of rolesToClear) {
            delete state.uiModelEdits[`${version || "default"}:${rk}`];
            delete state.uiModelEdits[`default:${rk}`];
            if (state.data && state.data.run_overrides) {
              if (state.data.run_overrides.roles) delete state.data.run_overrides.roles[rk];
              if (state.data.run_overrides.sources) delete state.data.run_overrides.sources[rk];
            }
          }
        }
        const modelSuffix = sel.model ? ` with ${sel.provider}/${sel.model} (${sel.thinking})` : "";
        state.prFeedback =
          action === "stop"
            ? `Stopped ${stageId} — you can now change its model and click Resume.`
            : action === "reset"
              ? `Reset ${stageId} back to its pre-run state and default model.`
              : `${action === "resume" ? "Resumed" : "Started"} ${stageId} (PID ${data.pid || "?"})${modelSuffix}.`;
        state.prFeedbackType = "ok";
      }
      await fetchGithubPrs(false);
      await fetchState();
    } catch (err) {
      state.prFeedback = `Error on ${stageId} ${action}: ${err.message}`;
      state.prFeedbackType = "err";
    } finally {
      state.stageBusy.delete(busyKey);
      renderPrLaunchBar(true);
      if (state.data && !isUserEditingSelect()) {
        renderDelegationView(state.data);
        renderDAG(state.data);
        renderInspector(state.data);
      }
    }
  }

  function bindStageActionButtons(containerEl) {
    containerEl.querySelectorAll(".btn-stage").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const stageId = btn.dataset.stageId;
        const roleKey = btn.dataset.roleKey || "";
        const action = btn.dataset.action;
        if (stageId && action) {
          triggerStageAction(stageId, roleKey, action);
        }
      });
    });
  }

  const STAGE_AUTO_START_INFO = {
    "PRODUCT-MANAGER": {
      label: "Auto-start",
      displayName: "Product Manager",
      hint: "Auto-start Product Manager (read-only cold review → PM triage & valid fixes → quality gates → handoff) when an open PR is detected",
    },
    "SOFTWARE-ARCHITECT": {
      label: "Auto-start",
      displayName: "Software Architect",
      hint: "Auto-start Software Architect (draft → read-only cold review → Architect triage & valid fixes → gates → handoff) when Architect handoff is received",
    },
    ORCHESTRATOR: {
      label: "Auto-start",
      displayName: "Orchestrator",
      hint: "Auto-start Orchestrator automatically once Software Architect completes and enables handoff",
    },
    "STAGE1-GATES": {
      label: "Auto-start",
      displayName: "Stage 1: Quality Gates",
      hint: "Auto-start Deterministic Quality Gates once all implementation tickets are merged",
    },
    "REVIEW-DESIGN": {
      label: "Auto-start",
      displayName: "Designer Visual Review",
      hint: "Auto-start Designer Visual Review once all implementation tickets are merged",
    },
    "REVIEW-ART": {
      label: "Auto-start",
      displayName: "Cold Art Reviewer",
      hint: "Auto-start Independent Cold Art Reviewer once all implementation tickets are merged",
    },
    "CODE-REVIEW": {
      label: "Auto-start",
      displayName: "Stage 2: Code Review",
      hint: "Auto-start Independent Code Reviewer once Stage 1 gates & visual reviews pass",
    },
    "RELEASE-LOCK": {
      label: "Auto-start",
      displayName: "Release Gate",
      hint: "Auto-start Final Verification & Release Gate once Code Review passes",
    },
  };

  function isStageAutoStartEnabled(stageId) {
    const auto = state.data && state.data.automation;
    if (!auto) return false;
    if (auto.stages && Object.prototype.hasOwnProperty.call(auto.stages, stageId)) {
      return Boolean(auto.stages[stageId]);
    }
    if (stageId === "PRODUCT-MANAGER") return Boolean(auto.enabled);
    return false;
  }

  function renderStageAutoStartHtml(n, extraClass = "stage-auto-start-row") {
    if (!n || !STAGE_AUTO_START_INFO[n.id]) return "";
    const hasRunner = Boolean(state.data && state.data.pipeline && state.data.pipeline.has_pipeline_runner);
    if (!hasRunner) return "";
    const info = STAGE_AUTO_START_INFO[n.id];
    const armed = isStageAutoStartEnabled(n.id);
    const busy = state.autoStartBusy.has(n.id);
    return `
      <div class="${extraClass} ${armed ? "armed" : ""}" data-auto-stage="${esc(n.id)}" title="${esc(info.hint)}">
        <label class="stage-auto-start-toggle">
          <input type="checkbox" class="stage-auto-start-input" data-stage-id="${esc(n.id)}" ${armed ? "checked" : ""} ${busy ? "disabled" : ""} />
          <span class="stage-auto-switch"></span>
          <span class="stage-auto-label">${esc(info.label)}</span>
        </label>
        <span class="stage-auto-pill">${armed ? "ON" : "OFF"}</span>
      </div>
    `;
  }

  async function toggleStageAutoStart(stageId, wantEnabled) {
    if (state.autoStartBusy.has(stageId)) return;
    state.autoStartBusy.add(stageId);
    const prevAutomation = state.data && state.data.automation ? JSON.parse(JSON.stringify(state.data.automation)) : null;
    if (state.data && state.data.automation) {
      state.data.automation.stages = { ...(state.data.automation.stages || {}), [stageId]: Boolean(wantEnabled) };
      if (stageId === "PRODUCT-MANAGER") state.data.automation.enabled = Boolean(wantEnabled);
    }
    try {
      const res = await fetch("/api/automation", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({ stage: stageId, enabled: Boolean(wantEnabled) }),
      });
      let snap = {};
      try {
        snap = await res.json();
      } catch {
        snap = {};
      }
      if (!res.ok) {
        if (state.data && prevAutomation) state.data.automation = prevAutomation;
        state.prFeedback = snap.error || `Failed to toggle ${stageId} Auto-start`;
        state.prFeedbackType = "err";
      } else {
        if (state.data) {
          state.data.automation = snap;
        }
        const info = STAGE_AUTO_START_INFO[stageId];
        const label = (info && info.displayName) || stageId;
        state.prFeedback = `${label} Auto-start ${wantEnabled ? "enabled" : "disabled"}.`;
        state.prFeedbackType = "ok";
      }
    } catch (err) {
      if (state.data && prevAutomation) state.data.automation = prevAutomation;
      state.prFeedback = `Auto-start toggle failed: ${err}`;
      state.prFeedbackType = "err";
    } finally {
      state.autoStartBusy.delete(stageId);
      renderPrLaunchBar(true);
      if (state.data) {
        renderDelegationView(state.data);
        renderDAG(state.data);
        renderInspector(state.data);
      }
    }
    if (state.prFeedbackType === "ok") {
      await fetchState();
    }
  }

  const REMEDIATION_PASS_STAGES = {
    "REVIEW-DESIGN": {
      displayName: "Designer Visual Review",
      hint: "Configure how many remediation passes Designer Visual Review may run (0 = review only)",
    },
    "REVIEW-ART": {
      displayName: "Cold Art Reviewer",
      hint: "Configure how many remediation passes Cold Art Reviewer may run (0 = review only)",
    },
  };
  const REMEDIATION_PASS_OPTIONS = [0, 1, 2, 3, 4, 5];

  function getStageRemediationPasses(stageId) {
    const auto = state.data && state.data.automation;
    if (auto && auto.remediation_passes && Object.prototype.hasOwnProperty.call(auto.remediation_passes, stageId)) {
      const val = Number(auto.remediation_passes[stageId]);
      if (Number.isInteger(val) && val >= 0 && val <= 5) return val;
    }
    const nodes = (state.data && state.data.nodes) || [];
    const node = nodes.find((item) => item && item.id === stageId);
    if (node && Number.isInteger(Number(node.remediation_passes))) {
      const val = Number(node.remediation_passes);
      if (val >= 0 && val <= 5) return val;
    }
    return 1;
  }

  function renderStageRemediationPassesHtml(n, extraClass = "stage-remediation-row") {
    if (!n || !REMEDIATION_PASS_STAGES[n.id]) return "";
    const hasRunner = Boolean(state.data && state.data.pipeline && state.data.pipeline.has_pipeline_runner);
    if (!hasRunner) return "";
    const info = REMEDIATION_PASS_STAGES[n.id];
    const current = getStageRemediationPasses(n.id);
    const busy = state.remediationPassesBusy.has(n.id);
    const isCompact = extraClass.includes("compact");
    const labelText = isCompact ? "Rem" : "Remediation";
    const btnsHtml = REMEDIATION_PASS_OPTIONS.map((opt) => {
      const selected = current === opt;
      const optTitle = opt === 0 ? "0 remediation passes (review only)" : `${opt} remediation pass${opt === 1 ? "" : "es"}`;
      return `<button type="button" class="stage-remediation-btn ${selected ? "active" : ""}" data-stage-id="${esc(n.id)}" data-passes="${opt}" aria-pressed="${selected ? "true" : "false"}" title="${esc(optTitle)}" ${busy ? "disabled" : ""}>${opt}</button>`;
    }).join("");
    return `
      <div class="${extraClass} ${current > 0 ? "has-passes" : ""}" data-remediation-stage="${esc(n.id)}" data-passes="${current}" title="${esc(info.hint)}">
        <span class="stage-remediation-label">${labelText}</span>
        <div class="stage-remediation-toggle" role="group" aria-label="${esc(info.displayName)} remediation passes">
          ${btnsHtml}
        </div>
      </div>
    `;
  }

  async function setStageRemediationPasses(stageId, passes) {
    if (state.remediationPassesBusy.has(stageId)) return;
    const nextPasses = Number(passes);
    if (!Number.isInteger(nextPasses) || nextPasses < 0 || nextPasses > 5) return;
    if (getStageRemediationPasses(stageId) === nextPasses) return;

    state.remediationPassesBusy.add(stageId);
    const prevAutomation = state.data && state.data.automation ? JSON.parse(JSON.stringify(state.data.automation)) : null;
    const prevNode = state.data && (state.data.nodes || []).find((item) => item && item.id === stageId);
    const prevNodePasses = prevNode ? prevNode.remediation_passes : undefined;
    if (state.data) {
      state.data.automation = state.data.automation || {};
      state.data.automation.remediation_passes = {
        ...(state.data.automation.remediation_passes || {}),
        [stageId]: nextPasses,
      };
      if (prevNode) prevNode.remediation_passes = nextPasses;
    }
    if (state.data) {
      renderDelegationView(state.data);
      renderDAG(state.data);
      renderInspector(state.data);
    }

    try {
      const res = await fetch("/api/automation", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({ stage: stageId, remediation_passes: nextPasses }),
      });
      let snap = {};
      try {
        snap = await res.json();
      } catch {
        snap = {};
      }
      if (!res.ok) {
        if (state.data && prevAutomation) state.data.automation = prevAutomation;
        const rbNode = state.data && (state.data.nodes || []).find((item) => item && item.id === stageId);
        if (rbNode && prevNodePasses !== undefined) rbNode.remediation_passes = prevNodePasses;
        state.prFeedback = snap.error || `Failed to update ${stageId} remediation passes`;
        state.prFeedbackType = "err";
      } else {
        if (state.data) {
          state.data.automation = snap;
          const node = (state.data.nodes || []).find((item) => item && item.id === stageId);
          if (node && snap.remediation_passes && Object.prototype.hasOwnProperty.call(snap.remediation_passes, stageId)) {
            node.remediation_passes = snap.remediation_passes[stageId];
          }
        }
        const info = REMEDIATION_PASS_STAGES[stageId];
        const label = (info && info.displayName) || stageId;
        state.prFeedback = `${label} remediation passes set to ${nextPasses}.`;
        state.prFeedbackType = "ok";
      }
    } catch (err) {
      if (state.data && prevAutomation) state.data.automation = prevAutomation;
      const rbNode = state.data && (state.data.nodes || []).find((item) => item && item.id === stageId);
      if (rbNode && prevNodePasses !== undefined) rbNode.remediation_passes = prevNodePasses;
      state.prFeedback = `Remediation passes update failed: ${err}`;
      state.prFeedbackType = "err";
    } finally {
      state.remediationPassesBusy.delete(stageId);
      renderPrLaunchBar(true);
      if (state.data) {
        renderDelegationView(state.data);
        renderDAG(state.data);
        renderInspector(state.data);
      }
    }
    if (state.prFeedbackType === "ok") {
      await fetchState();
    }
  }

  function bindStageRemediationControls(containerEl) {
    if (!containerEl) return;
    containerEl.querySelectorAll(".stage-remediation-row, .stage-remediation-toggle").forEach((el) => {
      el.addEventListener("click", (ev) => ev.stopPropagation());
    });
    containerEl.querySelectorAll(".stage-remediation-btn").forEach((btnEl) => {
      btnEl.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const sid = btnEl.dataset.stageId;
        const passes = Number(btnEl.dataset.passes);
        if (!sid || !Number.isInteger(passes)) return;
        setStageRemediationPasses(sid, passes);
      });
    });
  }

  function bindStageAutoStartToggles(containerEl) {
    if (!containerEl) return;
    containerEl.querySelectorAll(".stage-auto-start-row, .stage-auto-start-toggle").forEach((el) => {
      el.addEventListener("click", (ev) => ev.stopPropagation());
    });
    containerEl.querySelectorAll(".stage-auto-start-input").forEach((inputEl) => {
      inputEl.addEventListener("click", (ev) => ev.stopPropagation());
      inputEl.addEventListener("change", (ev) => {
        ev.stopPropagation();
        const sid = inputEl.dataset.stageId;
        if (!sid) return;
        inputEl.disabled = true;
        toggleStageAutoStart(sid, inputEl.checked);
      });
    });
  }

  function renderStageActionsHtml(n, extraClass = "node-stage-actions") {
    if (!n.role_key) return "";
    const hasRunner = Boolean(state.data && state.data.pipeline && state.data.pipeline.has_pipeline_runner);
    if (!hasRunner) return "";
    const isRunning = n.status === "running";
    const isBusy = state.stageBusy.has(stageBusyKey(n.id));
    return `
      <div class="${extraClass}">
        <button class="btn-stage btn-stage-start" data-stage-id="${esc(n.id)}" data-role-key="${esc(n.role_key)}" data-action="start" ${isRunning || isBusy ? "disabled" : ""} title="Start fresh with the selected model">Start</button>
        <button class="btn-stage btn-stage-stop" data-stage-id="${esc(n.id)}" data-role-key="${esc(n.role_key)}" data-action="stop" ${!isRunning || isBusy ? "disabled" : ""} title="Stop running stage (preserves worktree so you can switch models & Resume)">Stop</button>
        <button class="btn-stage btn-stage-resume" data-stage-id="${esc(n.id)}" data-role-key="${esc(n.role_key)}" data-action="resume" ${isRunning || isBusy ? "disabled" : ""} title="Resume stage from existing worktree using the selected model">Resume</button>
        <button class="btn-stage btn-stage-reset" data-stage-id="${esc(n.id)}" data-role-key="${esc(n.role_key)}" data-action="reset" ${isBusy ? "disabled" : ""} title="Reset stage back to before it ever ran (stops if active, clears logs/state/overrides & removes its isolated worktree)">Reset</button>
      </div>
    `;
  }

  function bindModelSelectContainer(containerEl, version) {
    containerEl.querySelectorAll(".pr-sel-provider, .pr-sel-model, .pr-sel-thinking").forEach((selEl) => {
      selEl.addEventListener("click", (ev) => ev.stopPropagation());
      selEl.addEventListener("mousedown", (ev) => ev.stopPropagation());
      selEl.addEventListener("change", (ev) => {
        ev.stopPropagation();
        const box = selEl.closest(".node-model-picker, .pr-role-box");
        const roleKey = (box && box.dataset.role) || selEl.dataset.role;
        if (!box || !roleKey) return;
        const provEl = box.querySelector(".pr-sel-provider");
        const modEl = box.querySelector(".pr-sel-model");
        const thinkEl = box.querySelector(".pr-sel-thinking");
        if (!provEl || !modEl || !thinkEl) return;
        const prov = provEl.value;
        let mod = modEl.value;
        let think = thinkEl.value;
        if (selEl.classList.contains("pr-sel-provider")) {
          const provModels = (state.modelCatalog && state.modelCatalog.providers && state.modelCatalog.providers[prov]) || [];
          if (provModels.length && !provModels.includes(mod)) {
            mod = provModels[0];
          }
        }
        think = clampThinkingLevel(getThinkingLevelsForModel(prov, mod), think);
        persistRoleOverride(version, roleKey, { provider: prov, model: mod, thinking: think });
      });
    });
  }

  function renderPrLaunchBar(force = false) {
    if (!els.prLaunchBar || (!force && isUserEditingSelect())) return;
    const prs = state.githubPrs || [];
    const hasRunner = Boolean(state.data && state.data.pipeline && state.data.pipeline.has_pipeline_runner);
    const isGithubTracked = Boolean(state.data && state.data.project && state.data.project.version_source === "github");
    if (!prs.length) {
      if (!state.prFeedback && !(hasRunner && isGithubTracked)) {
        els.prLaunchBar.style.display = "none";
        return;
      }
      const feedbackHtml = state.prFeedback
        ? `<div class="pr-feedback ${esc(state.prFeedbackType)}">${esc(state.prFeedback)}</div>`
        : "";
      const emptyAutoHtml =
        hasRunner && isGithubTracked
          ? renderStageAutoStartHtml({ id: "PRODUCT-MANAGER" }, "stage-auto-start-row compact")
          : "";
      els.prLaunchBar.style.display = "flex";
      els.prLaunchBar.innerHTML = `
        ${
          hasRunner && isGithubTracked
            ? `<div class="pr-launch-header">
                <div class="pr-launch-title-group">
                  <span class="pr-pill">No Open Spec PRs</span>
                  <span class="pr-meta">Arm Auto-start to launch automatically when a new <code>vX.Y.Z-spec</code> PR opens</span>
                </div>
                <div class="pr-launch-actions">${emptyAutoHtml}</div>
              </div>`
            : ""
        }
        ${feedbackHtml ? `<div>${feedbackHtml}</div>` : ""}
      `;
      if (emptyAutoHtml) bindStageAutoStartToggles(els.prLaunchBar);
      return;
    }

    const pr = prs.find((p) => p.number === state.selectedPrNumber) || prs[0];
    state.selectedPrNumber = pr.number;
    const pStatus = pr.pipeline_status || "idle";
    const isRunning = pStatus === "running";
    const pillClass =
      pStatus === "running"
        ? "pr-running"
        : pStatus === "completed"
          ? "pr-completed"
          : pStatus === "failed"
            ? "pr-failed"
            : "";
    const pillText =
      pStatus === "running"
        ? `Pipeline Running (${pr.pipeline_phase || "active"})`
        : pStatus === "completed"
          ? "Pipeline Completed"
          : pStatus === "failed"
            ? "Pipeline Failed"
            : pr.is_new
              ? "New Spec PR Detected"
              : "Spec PR Ready";

    const specCount = Object.keys(pr.spec_overrides || {}).length;
    const specHint = specCount
      ? `${specCount} model selection${specCount === 1 ? "" : "s"} loaded from product spec`
      : "No overrides in product spec — using defaults";

    const prSelectorHtml =
      prs.length > 1
        ? `<select id="pr-picker-select" class="pr-select" style="width:auto;">
            ${prs.map((item) => `<option value="${item.number}" ${item.number === pr.number ? "selected" : ""}>PR #${item.number} (${esc(item.version)})</option>`).join("")}
          </select>`
        : "";

    const feedbackHtml = state.prFeedback
      ? `<div class="pr-feedback ${esc(state.prFeedbackType)}">${esc(state.prFeedback)}</div>`
      : pr.pipeline_error
        ? `<div class="pr-feedback err">${esc(pr.pipeline_error)}</div>`
        : "";

    els.prLaunchBar.style.display = "flex";
    els.prLaunchBar.innerHTML = `
      <div class="pr-launch-header">
        <div class="pr-launch-title-group">
          <span class="pr-pill ${pillClass}">${esc(pillText)}</span>
          ${prSelectorHtml}
          <a class="pr-link" href="${esc(pr.url)}" target="_blank" rel="noopener noreferrer">PR #${pr.number}: ${esc(pr.title)}</a>
          <span class="pr-meta">branch <code>${esc(pr.branch)}</code> • ${esc(specHint)}</span>
        </div>
        <div class="pr-launch-actions">
          ${
            isRunning
              ? `<button id="btn-stop-pipeline" class="btn-danger" ${state.pipelineBusy ? "disabled" : ""}>Stop Pipeline</button>`
              : `<button id="btn-start-pipeline" class="btn-primary" ${!hasRunner || state.pipelineBusy ? "disabled" : ""} title="${hasRunner ? "Start Product Manager -> Software Architect -> Orchestrator -> Execution Pipeline" : "tools/orchestrator/pipeline.py not present in this repo"}">Start Pipeline (${esc(pr.version)})</button>`
          }
        </div>
      </div>
      ${feedbackHtml ? `<div>${feedbackHtml}</div>` : ""}
    `;

    const prSel = document.getElementById("pr-picker-select");
    if (prSel) {
      prSel.addEventListener("change", () => {
        state.selectedPrNumber = Number(prSel.value);
        state.prFeedback = "";
        const picked = state.githubPrs.find((p) => p.number === state.selectedPrNumber);
        if (picked && picked.version) {
          state.version = picked.version;
          fetchState();
        }
        renderPrLaunchBar();
      });
    }

    const startBtn = document.getElementById("btn-start-pipeline");
    if (startBtn) {
      startBtn.addEventListener("click", () => startPipelineForPr(pr));
    }
    const stopBtn = document.getElementById("btn-stop-pipeline");
    if (stopBtn) {
      stopBtn.addEventListener("click", () => stopPipelineForPr(pr));
    }
  }

  async function startPipelineForPr(pr) {
    if (state.pipelineBusy) return;
    state.pipelineBusy = true;
    state.prFeedback = `Starting Product Manager -> Software Architect -> Orchestrator pipeline for ${pr.version}...`;
    state.prFeedbackType = "";
    renderPrLaunchBar();

    const overrides = {};
    for (const r of ALL_PIPELINE_ROLES) {
      const sel = resolveRoleSelection(pr, r.key);
      if (sel.source === "custom" || sel.source === "spec") {
        overrides[r.key] = { provider: sel.provider, model: sel.model, thinking: sel.thinking };
      }
    }

    try {
      const res = await fetch("/api/pipeline/start", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({
          project: state.projectId,
          pr_number: pr.number,
          version: pr.version,
          branch: pr.branch,
          head_sha: pr.head_sha,
          overrides,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        state.prFeedback = data.error || `Failed to start pipeline (HTTP ${res.status})`;
        state.prFeedbackType = "err";
      } else {
        state.version = pr.version;
        state.prFeedback = `Pipeline launched (PID ${data.pid}) for ${pr.version}.`;
        state.prFeedbackType = "ok";
        await fetchGithubPrs(false);
        await fetchState();
        const pmNode = ((state.data && state.data.nodes) || []).find((n) => n.id === "PRODUCT-MANAGER");
        const targetStage = pmNode && pmNode.status !== "completed" && pmNode.status !== "merged"
          ? "PRODUCT-MANAGER"
          : "SOFTWARE-ARCHITECT";
        if (state.data && (state.data.nodes || []).some((n) => n.id === targetStage)) {
          state.selectedId = targetStage;
          renderDelegationView(state.data);
          renderDAG(state.data);
          renderInspector(state.data);
        }
      }
    } catch (err) {
      state.prFeedback = `Error starting pipeline: ${err.message}`;
      state.prFeedbackType = "err";
    } finally {
      state.pipelineBusy = false;
      renderPrLaunchBar();
    }
  }

  async function stopPipelineForPr(pr) {
    if (state.pipelineBusy) return;
    state.pipelineBusy = true;
    state.prFeedback = `Stopping pipeline for ${pr.version}...`;
    state.prFeedbackType = "";
    renderPrLaunchBar();

    try {
      const res = await fetch("/api/pipeline/stop", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({
          project: state.projectId,
          version: pr.version,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        state.prFeedback = data.error || `Failed to stop pipeline (HTTP ${res.status})`;
        state.prFeedbackType = "err";
      } else {
        state.prFeedback = `Pipeline stopped for ${pr.version}.`;
        state.prFeedbackType = "ok";
        await fetchGithubPrs(false);
        await fetchState();
      }
    } catch (err) {
      state.prFeedback = `Error stopping pipeline: ${err.message}`;
      state.prFeedbackType = "err";
    } finally {
      state.pipelineBusy = false;
      renderPrLaunchBar();
    }
  }

  async function fetchState({ background = false } = {}) {
    if (background && state.stateFetchInFlight) return;
    clearMismatchedActivity();
    const seq = ++state.stateFetchSeq;
    state.stateFetchInFlight = true;
    const url = `/api/state${buildQuery({ project: state.projectId, version: state.version })}`;
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (seq !== state.stateFetchSeq) return;
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (seq !== state.stateFetchSeq) return;
      if (state.autoStartBusy.size && state.data && state.data.automation && data && data.automation) {
        const mergedStages = { ...(data.automation.stages || {}) };
        for (const busySid of state.autoStartBusy) {
          if (state.data.automation.stages && busySid in state.data.automation.stages) {
            mergedStages[busySid] = state.data.automation.stages[busySid];
          }
        }
        data.automation = {
          ...data.automation,
          stages: mergedStages,
          enabled: state.autoStartBusy.has("PRODUCT-MANAGER") ? state.data.automation.enabled : data.automation.enabled,
        };
      }
      if (state.activePipeline === "world-builder" && state.projectId &&
          ![data.project.id, data.project.github_slug].includes(state.projectId)) {
        throw new Error("Selected project is unavailable.");
      }
      state.data = data;
      state.projectId = data.project.id;
      state.version = data.project.version;
      state.lastUpdatedAt = Date.now();

      if (state.selectedLogFile && state.selectedId) {
        const selected = data.nodes.find((n) => n.id === state.selectedId);
        if (!selected?.runs?.some((r) => r.rel_path === state.selectedLogFile)) {
          state.selectedLogFile = null;
          state.logContent = "Loading log...";
          ++state.logFetchSeq;
        }
      }
      renderAll();
      if (state.activePipeline === "world-builder" && !state.wbData && !state.wbFetching) fetchWorldBuilderState();

      if (state.selectedId) {
        const node = data.nodes.find((n) => n.id === state.selectedId);
        if (node) {
          if (state.inspDocMode === "brief" && node.brief_rel_path) {
            await fetchBrief(node.brief_rel_path);
          } else if (node.runs && node.runs.length) {
            const targetLog = state.selectedLogFile || node.runs[node.runs.length - 1].rel_path;
            await fetchLog(targetLog);
          }
        }
      }
    } catch (err) {
      if (seq !== state.stateFetchSeq) return;
      if (els.watchdogDot) els.watchdogDot.classList.remove("alive");
      els.projectSubtitle.textContent = `Error connecting: ${err.message}`;
      if (state.activePipeline === "world-builder") resetWorldBuilder(null, err.message);
    } finally {
      if (seq === state.stateFetchSeq) {
        state.stateFetchInFlight = false;
      }
    }
  }

  async function fetchLog(relPath) {
    if (!relPath) return;
    const seq = ++state.logFetchSeq;
    state.selectedLogFile = relPath;
    try {
      const url = `/api/log${buildQuery({ project: state.projectId, file: relPath, tail: 220 })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (seq !== state.logFetchSeq) return;
      if (!res.ok) {
        state.logContent = `(Failed to load log: HTTP ${res.status})`;
      } else {
        const data = await res.json();
        if (seq !== state.logFetchSeq) return;
        state.logContent = data.content || "(empty log)";
      }
      if (state.inspDocMode === "log") {
        const logEl = document.getElementById("insp-log-box");
        if (logEl) {
          const wasAtBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
          logEl.textContent = state.logContent;
          if (wasAtBottom) logEl.scrollTop = logEl.scrollHeight;
        }
      }
    } catch (err) {
      if (seq !== state.logFetchSeq) return;
      state.logContent = `(Error loading log: ${err.message || err})`;
      if (state.inspDocMode === "log") {
        const logEl = document.getElementById("insp-log-box");
        if (logEl) logEl.textContent = state.logContent;
      }
    }
  }

  async function fetchBrief(relPath) {
    if (!relPath) return;
    const seq = ++state.briefFetchSeq;
    state.selectedBriefFile = relPath;
    try {
      const url = `/api/brief${buildQuery({ project: state.projectId, file: relPath })}`;
      const res = await fetch(url, { cache: "no-store" });
      if (seq !== state.briefFetchSeq) return;
      if (!res.ok) {
        state.briefContent = `(Failed to load context packet: HTTP ${res.status})`;
      } else {
        const data = await res.json();
        if (seq !== state.briefFetchSeq) return;
        const warning = data.truncated ? "⚠ Partial context packet — download the full packet above.\n\n" : "";
        state.briefContent = warning + (data.content || "(empty brief)");
      }
      if (state.inspDocMode === "brief") {
        const boxEl = document.getElementById("insp-log-box");
        if (boxEl) {
          boxEl.textContent = state.briefContent;
        }
      }
    } catch (err) {
      if (seq !== state.briefFetchSeq) return;
      state.briefContent = `(Error loading context packet: ${err.message || err})`;
      if (state.inspDocMode === "brief") {
        const boxEl = document.getElementById("insp-log-box");
        if (boxEl) boxEl.textContent = state.briefContent;
      }
    }
  }

  function openPmChat() {
    if (window.innerWidth <= 768 && els.mobileNav) {
      const pmTab = els.mobileNav.querySelector('[data-view="pm-chat"]');
      if (pmTab) {
        pmTab.click();
        return;
      }
    }
    setPmChatOpen(true);
  }

  function ensureOffice3D() {
    if (state.office3d || !els.office3dCanvasHost || !els.office3dOverlay) return;
    if (typeof window.createAgentOffice3D !== "function") return;
    try {
      state.office3d = window.createAgentOffice3D(
        els.office3dCanvasHost,
        els.office3dOverlay,
        (nodeId, roleKey) => {
          if (nodeId) {
            selectStageNode(nodeId);
          } else if (roleKey === "product-manager") {
            openPmChat();
          }
        }
      );
    } catch {
      // Fallback gracefully if WebGL is unavailable
      if (els.office3dSub) els.office3dSub.textContent = "3D WebGL unavailable — using HUD & DAG";
    }
  }

  function selectStageNode(id) {
    state.selectedId = id;
    state.selectedLogFile = null;
    state.selectedBriefFile = null;
    state.inspDocMode = "log";
    state.logContent = "Loading log...";
    state.briefContent = "Loading context packet...";
    els.inspector.classList.remove("collapsed");
    const node = (state.data && state.data.nodes || []).find((n) => n.id === id);
    if (node && !(node.runs && node.runs.length) && node.brief_rel_path) {
      state.inspDocMode = "brief";
    }
    if (state.data) {
      renderDelegationView(state.data);
      renderDAG(state.data);
      renderInspector(state.data);
    }
    if (node) {
      if (state.inspDocMode === "brief" && node.brief_rel_path) {
        fetchBrief(node.brief_rel_path);
      } else if (node.runs && node.runs.length) {
        fetchLog(node.runs[node.runs.length - 1].rel_path);
      }
    }
  }

  function roleDotColor(role) {
    const r = (role || "").toLowerCase();
    if (r.includes("product")) return "#14b8a6";
    if (r.includes("architect")) return "#7c3aed";
    if (r.includes("orchestrator")) return "#2563eb";
    if (r.includes("implementer")) return "#0ea5e9";
    if (r.includes("technical")) return "#10b981";
    if (r.includes("character")) return "#a855f7";
    if (r.includes("designer")) return "#f59e0b";
    if (r.includes("art") && r.includes("review")) return "#ec4899";
    if (r.includes("code") && r.includes("review")) return "#ef4444";
    return "#64748b";
  }

  function ticketEvidenceWarning(n) {
    if (n.kind !== "ticket" || !["merged", "completed"].includes(n.status)) return "";
    const subs = n.substeps || n.stage_details?.substeps || [];
    return ["verify", "gates"].map((id) => {
      const step = subs.find((s) => s.id === id);
      if (step?.status === "completed") return "";
      return `${id === "verify" ? "Verification" : "Shift-left gates"}: ${step?.detail || "unknown"}`;
    }).filter(Boolean).join(" · ");
  }

  function stageGateBadge(n) {
    const subs = n.substeps || n.stage_details?.substeps || [];
    if (n.status === "failed" || subs.some((s) => s.status === "failed")) {
      return { label: "Gate: Failed", cls: "gate-failed" };
    }
    if (ticketEvidenceWarning(n)) return { label: "⚠ Gate: Unknown", cls: "gate-pending" };
    if (n.status === "completed" || n.status === "merged") {
      return { label: n.kind === "ticket" ? "Logged checks passed" : "Gate: Approved", cls: "gate-approved" };
    }
    const runningSub = subs.find((s) => s.status === "running");
    if (runningSub) {
      return { label: `Gate: ${runningSub.label}`, cls: "gate-review" };
    }
    if (n.status === "running") {
      return { label: "Gate: Review", cls: "gate-review" };
    }
    if (n.status === "ready") {
      return { label: "Gate: Ready", cls: "gate-ready" };
    }
    return { label: "Gate: Pending", cls: "gate-pending" };
  }

  function stageHudStatusBadge(n) {
    if (n.status === "completed" || n.status === "merged") {
      return { label: "Completed", cls: "hud-st-done", progress: false };
    }
    if (n.status === "running") {
      return { label: "In Progress", cls: "hud-st-running", progress: true };
    }
    if (n.status === "ready") {
      return { label: "Ready", cls: "hud-st-ready", progress: false };
    }
    if (n.status === "failed") {
      return { label: "Failed", cls: "hud-st-failed", progress: false };
    }
    if (n.status === "blocked") {
      return { label: "Blocked", cls: "hud-st-waiting", progress: false };
    }
    return { label: "Waiting", cls: "hud-st-waiting", progress: false };
  }

  function pickHudTargetNode(nodes) {
    if (!nodes.length) return null;
    if (state.selectedId) {
      const sel = nodes.find((n) => n.id === state.selectedId);
      if (sel) return sel;
    }
    return (
      nodes.find((n) => n.status === "running") ||
      nodes.find((n) => n.status === "failed") ||
      nodes.find((n) => n.status === "ready") ||
      nodes[0]
    );
  }

  function selectHudActiveRows(nodes) {
    const picked = [];
    const seen = new Set();
    const add = (n) => {
      if (!n || seen.has(n.id)) return;
      seen.add(n.id);
      picked.push(n);
    };
    const completed = nodes.filter((n) => n.status === "completed" || n.status === "merged");
    if (completed.length) add(completed[completed.length - 1]);
    for (const n of nodes) if (n.status === "running") add(n);
    for (const n of nodes) if (n.status === "failed") add(n);
    for (const n of nodes) if (n.status === "ready" && picked.length < 4) add(n);
    for (const n of nodes) if (picked.length < 3) add(n);
    // Keep original pipeline order for crisp readability
    const order = new Map(nodes.map((n, i) => [n.id, i]));
    picked.sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0));
    return picked;
  }

  function renderGlassHudRow(n, indexNum) {
    const colHex = roleDotColor(n.owner);
    const gate = stageGateBadge(n);
    const st = stageHudStatusBadge(n);
    const selCls = n.id === state.selectedId ? "selected" : "";
    const numStr = String(indexNum + 1).padStart(2, "0");
    const live = n.live;
    const alertHtml =
      live && live.pattern_alerts && live.pattern_alerts.length
        ? `<span class="badge-alert">${live.pattern_alerts.length} ALERT</span>`
        : "";
    const lastExit = n.runs?.[n.runs.length - 1]?.exit_code;
    const truncHtml =
      (n.merged_with_warning || n.status === "failed") && n.exit_reason === "output_token_limit"
        ? `<span class="badge-warn">⚠ TRUNCATED</span>`
        : n.merged_with_warning
          ? `<span class="badge-warn">⚠ EXIT ${esc(lastExit ?? "?")}</span>`
          : "";
    return `
      <div class="glass-hud-row status-${esc(n.status)} ${selCls}" data-id="${esc(n.id)}">
        <span class="gh-num">${numStr}</span>
        <div class="gh-main">
          <span class="gh-title">${esc(n.title)}</span>
          <span class="gh-id">${esc(n.id)} ${alertHtml} ${truncHtml}</span>
        </div>
        <span class="gh-agent" title="${esc(n.owner)}">
          <span class="gh-status-dot status-${esc(n.status)}"></span>
          <span class="gh-avatar" style="background:${colHex}">${esc((n.owner || "A").slice(0, 1).toUpperCase())}</span>
          <span class="gh-role-name">${esc(n.owner)}</span>
        </span>
        <span class="gh-gate ${esc(gate.cls)}">${esc(gate.label)}</span>
        ${renderStageAutoStartHtml(n, "stage-auto-start-row compact")}
        ${renderStageRemediationPassesHtml(n, "stage-remediation-row compact")}
        <span class="gh-status ${esc(st.cls)}">
          <span>${esc(st.label)}</span>
          ${st.progress ? '<span class="gh-prog-track"><span class="gh-prog-bar"></span></span>' : ""}
        </span>
      </div>
    `;
  }

  function renderDelegationView(d) {
    if (!els.delegationView || state.pipelineViewMode !== "delegation") return;
    ensureOffice3D();

    const nodes = d.nodes || [];
    if (state.office3d) {
      state.office3d.updateFromState(d, state.selectedId);
    }
    if (els.office3dTeamPill) {
      const runningCount = nodes.filter((n) => n.status === "running").length;
      els.office3dTeamPill.textContent = runningCount ? `👥 ${runningCount} Working` : `👥 9 Agents`;
    }
    if (els.office3dSub) {
      const ver = (d.project && d.project.version) || "No open PRs";
      els.office3dSub.textContent = `${d.project.display_name || d.project.name} · ${ver}`;
    }

    // Left Logs Rail (Activity | Technical)
    if (els.delegRailList) {
      if (state.delegRailTab === "technical") {
        const alerts = d.alerts || [];
        const ticks = (d.ticks || []).slice(-12).reverse();
        const items = [];
        for (const a of alerts.slice(0, 8)) {
          items.push(`
            <div class="deleg-log-entry">
              <div class="deleg-log-top">
                <span class="deleg-log-role"><span class="dot dot-failed"></span>ALERT</span>
                <span class="deleg-pill deleg-pill-fail">WARN</span>
              </div>
              <div class="deleg-log-msg">${esc(a)}</div>
            </div>
          `);
        }
        for (const t of ticks) {
          items.push(`
            <div class="deleg-log-entry">
              <div class="deleg-log-top">
                <span class="deleg-log-role"><span class="dot dot-completed"></span>WATCHDOG #${t.seq}</span>
                <span class="deleg-log-time">${esc((t.time || "").slice(11, 19))}</span>
              </div>
              <div class="deleg-log-badges">
                <span class="deleg-pill deleg-pill-info">${t.active} active</span>
                <span class="deleg-pill deleg-pill-ok">${t.tick_ms} ms</span>
                ${t.win ? `<span class="deleg-pill deleg-pill-info">${t.win} win</span>` : ""}
              </div>
            </div>
          `);
        }
        els.delegRailList.innerHTML = items.length
          ? items.join("")
          : `<div class="kanban-empty">NO TECHNICAL LOGS YET</div>`;
      } else {
        const tl = d.timeline || [];
        if (tl.length) {
          els.delegRailList.innerHTML = tl
            .slice(0, 30)
            .map((e) => {
              const pillCls = e.type === "complete" ? "deleg-pill-ok" : e.type === "fail" ? "deleg-pill-fail" : "deleg-pill-info";
              const col = roleDotColor(e.role || e.ticket);
              return `
                <div class="deleg-log-entry" data-ticket="${esc(e.ticket || "")}">
                  <div class="deleg-log-top">
                    <span class="deleg-log-role"><span class="dot" style="background:${col}"></span>${esc((e.role || e.ticket || "AGENT").toUpperCase())}</span>
                    <span class="deleg-log-time">${esc((e.time || "").slice(11, 19))}</span>
                  </div>
                  <div class="deleg-log-badges">
                    <span class="deleg-pill ${pillCls}">${esc(e.type)}</span>
                    ${e.model ? `<span class="deleg-pill deleg-pill-info">${esc(e.model)}</span>` : ""}
                  </div>
                  <div class="deleg-log-msg">${esc(e.message)}</div>
                </div>
              `;
            })
            .join("");
          els.delegRailList.querySelectorAll(".deleg-log-entry[data-ticket]").forEach((el) => {
            el.addEventListener("click", () => {
              if (el.dataset.ticket) selectStageNode(el.dataset.ticket);
            });
          });
        } else {
          // Show live stage summary when no runs have logged yet
          els.delegRailList.innerHTML = nodes.length
            ? nodes
                .slice(0, 14)
                .map((n) => {
                  const col = roleDotColor(n.owner);
                  const pillCls = n.status === "completed" || n.status === "merged" ? "deleg-pill-ok" : n.status === "failed" ? "deleg-pill-fail" : "deleg-pill-info";
                  return `
                    <div class="deleg-log-entry" data-ticket="${esc(n.id)}">
                      <div class="deleg-log-top">
                        <span class="deleg-log-role"><span class="dot" style="background:${col}"></span>${esc(n.id)}</span>
                        <span class="deleg-pill ${pillCls}">${esc(n.status)}</span>
                      </div>
                      <div class="deleg-log-msg">${esc(n.title)}</div>
                    </div>
                  `;
                })
                .join("")
            : `<div class="kanban-empty">NO OPEN PR ACTIVITY</div>`;
          els.delegRailList.querySelectorAll(".deleg-log-entry[data-ticket]").forEach((el) => {
            el.addEventListener("click", () => {
              if (el.dataset.ticket) selectStageNode(el.dataset.ticket);
            });
          });
        }
      }
    }

    // Option #10: Floating Frosted-Glass Bottom Command HUD
    if (els.glassHud && els.glassHudBody) {
      els.glassHud.classList.toggle("hidden", Boolean(state.glassHudHidden));
      els.glassHud.classList.toggle("collapsed", Boolean(state.glassHudCollapsed));
      if (els.btnGlassHudCollapse) {
        els.btnGlassHudCollapse.textContent = state.glassHudCollapsed ? "▴" : "▾";
      }
      if (els.glassHudTabs) {
        els.glassHudTabs.querySelectorAll(".glass-hud-tab").forEach((btn) => {
          btn.classList.toggle("active", btn.dataset.hudTab === state.glassHudTab);
        });
      }

      const targetNode = pickHudTargetNode(nodes);
      if (els.glassHudModelLabel) {
        if (targetNode) {
          const activePr = (state.githubPrs || []).find((p) => p.version === (d.project && d.project.version)) || null;
          const eff = targetNode.role_key ? resolveRoleSelection(activePr, targetNode.role_key) : targetNode;
          const ml = formatModelLabel(eff.model || targetNode.model, eff.thinking || targetNode.thinking, eff.provider || targetNode.provider);
          els.glassHudModelLabel.textContent = ml ? `Model (${targetNode.id}): ${ml}` : `Model: ${targetNode.id}`;
        } else {
          els.glassHudModelLabel.textContent = "Model: Auto";
        }
      }
      if (els.glassHudActions) {
        els.glassHudActions.innerHTML = targetNode ? renderStageActionsHtml(targetNode, "glass-hud-stage-actions") : "";
        bindStageActionButtons(els.glassHudActions);
      }

      const indexMap = new Map(nodes.map((n, i) => [n.id, i]));
      const ver = d.project && d.project.version ? d.project.version : "";
      const prevHudScroll = els.glassHudBody.scrollTop;

      if (!nodes.length) {
        els.glassHudBody.innerHTML = `<div class="kanban-empty">NO OPEN PR STAGES YET</div>`;
      } else if (state.glassHudTab === "active") {
        const rows = selectHudActiveRows(nodes);
        els.glassHudBody.innerHTML = rows.map((n) => renderGlassHudRow(n, indexMap.get(n.id) ?? 0)).join("");
      } else if (state.glassHudTab === "all") {
        els.glassHudBody.innerHTML = nodes.map((n, idx) => renderGlassHudRow(n, idx)).join("");
      } else if (state.glassHudTab === "gates") {
        const withGates = nodes.filter((n) => n.substeps && n.substeps.length);
        const list = withGates.length ? withGates : nodes;
        els.glassHudBody.innerHTML = list
          .map((n) => {
            const colHex = roleDotColor(n.owner);
            const gate = stageGateBadge(n);
            const selCls = n.id === state.selectedId ? "selected" : "";
            return `
              <div class="glass-hud-gate-card ${selCls}" data-id="${esc(n.id)}">
                <div class="gh-gate-card-head">
                  <span class="gh-id">${esc(n.id)}</span>
                  <span class="gh-title">${esc(n.title)}</span>
                  <span class="gh-agent"><span class="gh-avatar" style="background:${colHex}">${esc((n.owner || "A").slice(0, 1).toUpperCase())}</span></span>
                  <span class="gh-gate ${esc(gate.cls)}">${esc(gate.label)}</span>
                </div>
                ${renderNodeSubsteps(n)}
              </div>
            `;
          })
          .join("");
      } else if (state.glassHudTab === "models") {
        els.glassHudBody.innerHTML = nodes
          .map((n) => {
            const colHex = roleDotColor(n.owner);
            const selCls = n.id === state.selectedId ? "selected" : "";
            return `
              <div class="glass-hud-model-card ${selCls}" data-id="${esc(n.id)}">
                <div class="gh-model-card-top">
                  <span class="gh-id">${esc(n.id)}</span>
                  <span class="gh-title">${esc(n.title)}</span>
                  <span class="gh-agent">
                    <span class="gh-avatar" style="background:${colHex}">${esc((n.owner || "A").slice(0, 1).toUpperCase())}</span>
                    <span class="gh-role-name">${esc(n.owner)}</span>
                  </span>
                  <span class="status-pill ${esc(n.status)}">${esc(n.status.toUpperCase())}</span>
                </div>
                <div class="gh-model-card-controls">
                  ${renderNodeModelPicker(n)}
                  ${renderStageAutoStartHtml(n, "stage-auto-start-row")}
                  ${renderStageRemediationPassesHtml(n, "stage-remediation-row")}
                  ${renderStageActionsHtml(n, "node-stage-actions")}
                </div>
                ${renderColdReviewControls(n)}
              </div>
            `;
          })
          .join("");
        bindModelSelectContainer(els.glassHudBody, ver);
        bindStageActionButtons(els.glassHudBody);
      }

      bindStageAutoStartToggles(els.glassHudBody);
      bindStageRemediationControls(els.glassHudBody);
      els.glassHudBody.querySelectorAll(".glass-hud-row, .glass-hud-gate-card, .glass-hud-model-card").forEach((el) => {
        el.addEventListener("click", (e) => {
          if (e.target.closest("button, select, input, a")) return;
          selectStageNode(el.dataset.id);
        });
      });
      els.glassHudBody.scrollTop = prevHudScroll;
    }
  }

  function setPipelineViewMode(mode) {
    state.pipelineViewMode = mode;
    if (els.pipelineViewSwitch) {
      els.pipelineViewSwitch.querySelectorAll(".view-mode-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.mode === mode);
      });
    }
    const isDeleg = mode === "delegation";
    if (els.delegationView) els.delegationView.style.display = isDeleg ? "flex" : "none";
    if (els.dagScroll) els.dagScroll.style.display = isDeleg ? "none" : "";
    if (els.canvasHint) {
      els.canvasHint.textContent = isDeleg
        ? "Drag to orbit 3D office · Click any agent or floating HUD row to inspect & control"
        : "Hover a card to trace lines (cyan = upstream · amber = downstream) · Click to inspect";
    }
    if (state.data) {
      if (isDeleg) {
        renderDelegationView(state.data);
        if (state.office3d) setTimeout(() => state.office3d.resize(), 40);
      } else {
        renderDAG(state.data);
      }
    }
  }

  function renderAll() {
    const d = state.data;
    if (!d) return;

    // Header
    els.projectName.textContent = d.project.display_name || d.project.name;
    const pipe = d.pipeline || {};
    const srcTag = d.project.version_source === "github" ? "  •  GitHub Open PRs" : "";
    const toolkitTag = pipe.orchestrator_toolkit ? "  •  DAG Toolkit" : "";
    const verDisplay = d.project.version || "No open PRs";
    const locDisplay = d.project.local_cloned === false ? "GitHub only (not cloned locally)" : d.project.path;
    els.projectSubtitle.textContent = state.activePipeline === "world-builder"
      ? `World Builder · ${d.project.id}`
      : `${locDisplay}  •  ${verDisplay}${srcTag}${toolkitTag}`;

    if (els.btnCloneProject) {
      els.btnCloneProject.style.display = d.project.local_cloned === false && d.project.github_slug ? "" : "none";
    }

    const wd = d.watchdog || {};
    const wdh = d.watchdog_health || {};
    const wdAlive = Boolean(wdh.healthy);
    els.watchdogDot.classList.toggle("alive", wdAlive);

    // Keep PR Launch Bar synced with fresh pipeline_status from 3s /api/state ticks
    if (d.github_prs && Array.isArray(d.github_prs.prs) && d.github_prs.prs.length) {
      state.githubPrs = d.github_prs.prs;
      if (d.github_prs.repo) state.githubRepo = d.github_prs.repo;
    }

    if (d.automation) {
      const ev = d.automation.last_event;
      if (ev && (!ev.project || ev.project === d.project.id)) {
        const evKey = `${ev.time_utc || ""}:${ev.project || ""}:${ev.version || ""}:${ev.stage || ev.pr_number || ""}:${ev.pid || ""}:${ev.started ? 1 : 0}`;
        if (evKey !== state.lastAutoEventKey) {
          state.lastAutoEventKey = evKey;
          const targetLabel = ev.stage
            ? ev.stage
            : ev.pr_number != null
              ? `PR #${ev.pr_number}`
              : ev.version || "pipeline";
          if (ev.started) {
            state.prFeedback = `Auto-started ${targetLabel} (${ev.version}, PID ${ev.pid || "?"}) at ${ev.time_utc}`;
            state.prFeedbackType = "ok";
          } else if (ev.error) {
            state.prFeedback = `Auto-start failed for ${targetLabel} (${ev.version}): ${ev.error}`;
            state.prFeedbackType = "err";
          }
        }
      }
    }

    // Project dropdown (always visible across all GitHub owner repos + local projects)
    const projects = d.projects || [];
    if (projects.length) {
      els.projectSelect.style.display = "";
      const projKey = projects
        .map((p) => `${p.id}:${p.active_count}:${p.watchdog_healthy}:${p.local_cloned}`)
        .join("|");
      if (els.projectSelect.dataset.key !== projKey) {
        els.projectSelect.dataset.key = projKey;
        els.projectSelect.innerHTML = projects
          .map((p) => {
            const label = p.display_name || p.name;
            const indicator =
              p.local_cloned === false
                ? " (GitHub only)"
                : p.active_count > 0
                  ? ` (${p.active_count} active)`
                  : p.watchdog_healthy
                    ? " (live)"
                    : "";
            return `<option value="${esc(p.id)}" ${p.id === d.project.id ? "selected" : ""}>${esc(label)}${esc(indicator)}</option>`;
          })
          .join("");
      } else {
        els.projectSelect.value = d.project.id;
      }
    } else {
      els.projectSelect.style.display = "none";
    }

    // Version dropdown (tracked strictly from OPEN GitHub PRs when repo has a GitHub remote)
    const versions = d.project.versions || [];
    const vMeta = d.project.version_meta || {};
    const verKey = versions.length
      ? versions
          .map((v) => {
            const m = vMeta[v];
            return m ? `${v}:${m.state}:${m.pr_number}` : v;
          })
          .join("|")
      : "__empty__";
    if (els.versionSelect.dataset.key !== verKey) {
      els.versionSelect.dataset.key = verKey;
      if (!versions.length) {
        els.versionSelect.innerHTML = `<option value="">No open PRs</option>`;
        els.versionSelect.disabled = true;
      } else {
        els.versionSelect.disabled = false;
        els.versionSelect.innerHTML = versions
          .map((v) => {
            const m = vMeta[v];
            const suffix = m && m.pr_number ? ` (PR #${m.pr_number})` : "";
            return `<option value="${esc(v)}" ${v === d.project.version ? "selected" : ""}>${esc(v)}${esc(suffix)}</option>`;
          })
          .join("");
      }
    } else if (versions.length) {
      els.versionSelect.value = d.project.version;
    }

    // Summary pills
    const s = d.summary || {};
    els.summaryPills.innerHTML = `
      <span class="stat-pill running">${s.running || 0} Running</span>
      <span class="stat-pill completed">${s.completed || 0} / ${s.total || 0} Done</span>
      <span class="stat-pill">${s.ready || 0} Ready${s.next_wave ? ` (${s.next_wave} Wave)` : ""}</span>
      ${s.failed ? `<span class="stat-pill failed">${s.failed} Failed</span>` : ""}
    `;

    // Hub strip: Watchdog
    const verLabel = wdh.version ? `v${wdh.version} ` : "";
    if (wd.state) {
      const staleNote = wdh.stale ? " [STALE]" : wdh.state === "RUNNING" && !wdh.pid_alive ? " [DEAD PID]" : "";
      els.hubWatchdog.textContent = `${verLabel}${wd.state}${staleNote}  •  hb #${wd.heartbeat_seq ?? "--"} (${wd.tick_ms ?? "--"} ms)`;
    } else {
      els.hubWatchdog.textContent = "IDLE / Offline";
    }
    if (els.mobileHubSummary) {
      const isOpen = els.hubStrip && els.hubStrip.classList.contains("mobile-open");
      els.mobileHubSummary.textContent = `${wd.state || "IDLE"} · ${isOpen ? "Hide ▴" : "Details ▾"}`;
    }

    // Hub strip: Active Agents
    const runningNodes = (d.nodes || []).filter((n) => n.status === "running");
    const nextWave = (d.dag_plan && d.dag_plan.next_wave) || [];
    if (runningNodes.length) {
      els.hubActive.textContent = runningNodes
        .map((n) => `${n.id}${n.hardware_flag === "GRANTED" ? " [HW]" : ""} (${n.owner})`)
        .join(", ");
    } else if (nextWave.length) {
      els.hubActive.textContent = `Idle  •  Next wave: ${nextWave.join(", ")}`;
    } else {
      els.hubActive.textContent = "None active";
    }

    // Hub strip: External / Windows Workers
    const crashCount = (wdh.crash_dialogs || []).length;
    const probeWarn = wdh.degraded ? "  •  telemetry degraded" : wdh.win_probe_ok === false ? "  •  probe ERR" : "";
    const crashNote = crashCount ? `  •  ${crashCount} crash dialog${crashCount === 1 ? "" : "s"}` : "";
    els.hubWin.textContent = `${wd.win_workers ?? 0} active${wd.win_names && wd.win_names.length ? ` (${wd.win_names.join(", ")})` : ""}${crashNote}${probeWarn}`;

    // Hub strip: Pipeline & Environment
    if (els.hubPipeline) {
      if (pipe.mirror_configured || pipe.has_uproject || pipe.ue_step_chaining) {
        let mirrorLabel = "Direct (no mirror)";
        if (pipe.mirror_configured) {
          const warmParts = [
            pipe.warm_intermediate ? "Int" : null,
            pipe.warm_cooked ? "Cook" : null,
            pipe.warm_ddc ? "DDC" : null,
          ].filter(Boolean);
          if (pipe.mirror_exists && warmParts.length) {
            mirrorLabel = `Mirror Warm (${warmParts.join("/")})`;
          } else if (pipe.mirror_exists) {
            mirrorLabel = "Mirror Cold";
          } else {
            mirrorLabel = "Mirror Pending";
          }
        }
        const extras = [
          pipe.playtest_config || null,
          pipe.batch_playtest ? "Batch PT" : null,
          pipe.ue_step_chaining ? "UE-Chain" : null,
          (pipe.has_perf_auditor || pipe.has_perf_harness) ? "Perf-Audit" : null,
        ].filter(Boolean);
        els.hubPipeline.textContent = extras.length ? `${mirrorLabel}  •  ${extras.join(" · ")}` : mirrorLabel;
      } else {
        const wtCount = (d.worktrees || []).length;
        const modeLabel = pipe.orchestrator_toolkit ? "DAG Toolkit" : "Log Monitor";
        els.hubPipeline.textContent = `${modeLabel}  •  ${wtCount} worktree${wtCount === 1 ? "" : "s"}`;
      }
    }

    // Hub strip: Disk
    const disk = wd.disk_free_gb || {};
    const repoGb = disk.repo != null ? `${disk.repo} GB repo` : "";
    const buildKey = Object.keys(disk).find((k) => k !== "repo");
    const buildGb = buildKey ? `${disk[buildKey]} GB build` : "";
    els.hubDisk.textContent = [repoGb, buildGb].filter(Boolean).join("  •  ") || "--";

    if (!isUserEditingSelect()) {
      renderPrLaunchBar();
      renderOverseerStrip(d);
      if (state.overseerOpen) renderOverseerDrawer(d);
      if (state.activityOpen) fetchActivitySummary({ background: true });
      renderDelegationView(d);
      renderDAG(d);
      renderInspector(d);
    }
    renderBottomTabs(d);
    updateClock();
  }

  function renderDAG(d) {
    const allNodes = d.nodes || [];
    const nodeIdSet = new Set(allNodes.map((n) => n.id));
    const attachedByParent = new Map();
    const topLevelNodes = [];

    for (const n of allNodes) {
      if (n.attached_to && nodeIdSet.has(n.attached_to) && n.attached_to !== n.id) {
        if (!attachedByParent.has(n.attached_to)) attachedByParent.set(n.attached_to, []);
        attachedByParent.get(n.attached_to).push(n);
      } else {
        topLevelNodes.push(n);
      }
    }

    const colMap = new Map();
    for (const n of topLevelNodes) {
      const idx = n.group_index ?? 99;
      if (!colMap.has(idx)) {
        colMap.set(idx, {
          index: idx,
          name: n.group_name || `Stage ${idx}`,
          parallel: Boolean(n.parallel),
          nodes: [],
        });
      }
      colMap.get(idx).nodes.push(n);
    }

    const cols = Array.from(colMap.values()).sort((a, b) => a.index - b.index);

    if (!cols.length) {
      const emptyMsg =
        d.project.version_source === "github" && !d.project.version
          ? `No open <code>vX.Y.Z-spec</code> / <code>vX.Y.Z-impl</code> pull requests detected on GitHub for <strong>${esc(d.project.name)}</strong>.`
          : `No tasks or technical spec detected for <strong>${esc(d.project.name)}</strong> (${esc(d.project.version)}).`;
      els.dagColumns.innerHTML = `<div class="empty-state" style="padding:32px;">${emptyMsg}</div>`;
      els.dagEdges.innerHTML = "";
      return;
    }

    els.dagColumns.innerHTML = cols
      .map((col) => {
        const cardsHtml = col.nodes
          .map((n) => {
            const attached = attachedByParent.get(n.id) || [];
            if (!attached.length) return renderNodeCard(n);
            const childrenHtml = attached.map((c) => renderNodeCard(c, { attached: true })).join("");
            return `
              <div class="node-stack" data-parent-id="${esc(n.id)}">
                ${renderNodeCard(n)}
                <div class="attached-children">
                  ${childrenHtml}
                </div>
              </div>
            `;
          })
          .join("");
        return `
          <div class="dag-col">
            <div class="col-header">
              <span class="col-title">${esc(col.name)}</span>
              ${col.parallel ? `<span class="badge-parallel">PARALLEL</span>` : ""}
            </div>
            <div class="col-cards ${col.parallel && col.nodes.length > 1 ? "parallel-box" : ""}">
              ${cardsHtml}
            </div>
          </div>
        `;
      })
      .join("");

    els.dagColumns.querySelectorAll(".node-card").forEach((card) => {
      card.addEventListener("click", () => selectStageNode(card.dataset.id));
      card.addEventListener("mouseenter", () => {
        if (state.hoveredId === card.dataset.id) return;
        state.hoveredId = card.dataset.id;
        syncDagCardFocus(d);
        drawEdges(d);
      });
      card.addEventListener("mouseleave", () => {
        if (state.hoveredId !== card.dataset.id) return;
        state.hoveredId = null;
        syncDagCardFocus(d);
        drawEdges(d);
      });
    });

    bindModelSelectContainer(els.dagColumns, d.project && d.project.version ? d.project.version : "");
    bindStageActionButtons(els.dagColumns);
    bindStageAutoStartToggles(els.dagColumns);
    bindStageRemediationControls(els.dagColumns);

    syncDagCardFocus(d);
    requestAnimationFrame(() => drawEdges(d));
  }

  function syncDagCardFocus(d) {
    if (!els.dagColumns) return;
    const focusId = state.hoveredId || state.selectedId || null;
    const upstream = new Set();
    const downstream = new Set();
    if (focusId && d && Array.isArray(d.edges)) {
      for (const e of d.edges) {
        if (e.to === focusId) upstream.add(e.from);
        if (e.from === focusId) downstream.add(e.to);
      }
    }
    if (focusId && d && Array.isArray(d.nodes)) {
      for (const n of d.nodes) {
        if (n.id === focusId && n.attached_to) upstream.add(n.attached_to);
        if (n.attached_to === focusId) downstream.add(n.id);
      }
    }
    els.dagColumns.querySelectorAll(".node-card").forEach((card) => {
      const id = card.dataset.id;
      const isFocus = Boolean(focusId && id === focusId);
      const isUp = Boolean(focusId && upstream.has(id));
      const isDown = Boolean(focusId && downstream.has(id));
      card.classList.toggle("edge-upstream", isUp && !isFocus);
      card.classList.toggle("edge-downstream", isDown && !isFocus);
      card.classList.toggle("edge-dim", Boolean(focusId && !isFocus && !isUp && !isDown));
    });
  }

  function renderNodeModelPicker(n) {
    if (!n.role_key) return "";
    const activePr = (state.githubPrs || []).find((p) => p.version === (state.data && state.data.project && state.data.project.version)) || null;
    const sel = resolveRoleSelection(activePr, n.role_key);
    const { providerNames, modelsForProv, thinkingLevels, selected } = buildSelectOptionsHtml(sel);
    const srcLabel = sel.source === "custom" ? "Custom" : sel.source === "spec" ? "From Spec" : "Default";
    const srcClass = `src-${sel.source}`;
    const locked = n.status === "running";
    const disAttr = locked ? "disabled" : "";

    return `
      <div class="node-model-picker" data-role="${esc(n.role_key)}">
        <div class="node-model-picker-head">
          <span>Model (${esc(n.role_key)})</span>
          <span class="src-badge ${srcClass}">${esc(srcLabel)}</span>
        </div>
        <div class="node-select-row">
          <select class="node-select stage-model-select pr-sel-provider" data-role="${esc(n.role_key)}" title="Provider" ${disAttr}>
            ${providerNames.map((p) => `<option value="${esc(p)}" ${p === selected.provider ? "selected" : ""}>${esc(p)}</option>`).join("")}
          </select>
          <select class="node-select stage-model-select pr-sel-model" data-role="${esc(n.role_key)}" title="Model" ${disAttr}>
            ${modelsForProv.map((m) => `<option value="${esc(m)}" ${m === selected.model ? "selected" : ""}>${esc(m)}</option>`).join("")}
          </select>
          <select class="node-select stage-model-select pr-sel-thinking" data-role="${esc(n.role_key)}" title="Thinking" ${disAttr}>
            ${thinkingLevels.map((t) => `<option value="${esc(t)}" ${t === selected.thinking ? "selected" : ""}>${esc(t)}</option>`).join("")}
          </select>
        </div>
      </div>
    `;
  }

  function renderColdReviewControls(n) {
    if (!n || (n.id !== "SOFTWARE-ARCHITECT" && !n.cold_review_stage)) return "";
    const crStage = n.cold_review_stage || {
      id: "ARCHITECT-COLD-REVIEW",
      role_key: "architect-cold-review",
      label: "Independent Cold Review",
      status: (n.architect_details && n.architect_details.cold_review && n.architect_details.cold_review.status) || "pending",
    };
    const crNodeLike = {
      id: crStage.id || "ARCHITECT-COLD-REVIEW",
      role_key: crStage.role_key || "architect-cold-review",
      status: crStage.status || "pending",
    };
    return `
      <div class="cold-review-subpanel" data-stage-sub="${esc(crNodeLike.id)}">
        <div class="cold-review-subpanel-head">
          <span class="cold-review-subpanel-title" title="Strict read-only independent cold reviewer — analyzes spec, gathers findings, and sends them back to the parent stage for triage (never writes)">🔍 Independent Cold Review (Read-Only)</span>
          <span class="status-pill ${esc(crNodeLike.status)}">${esc(crNodeLike.status.toUpperCase())}</span>
        </div>
        <div class="cold-review-subpanel-controls">
          ${renderNodeModelPicker(crNodeLike)}
        </div>
      </div>
    `;
  }

  function renderNodeSubsteps(n) {
    if (!n.substeps || !n.substeps.length) return "";
    const rows = n.substeps
      .map(
        (s) => `
        <div class="substep-row" title="${esc(s.label)}: ${esc(s.detail)}">
          <span class="substep-left">
            <span class="substep-dot ${esc(s.status)}"></span>
            <span>${esc(s.label)}</span>
          </span>
          <span class="substep-detail">${esc(s.detail)}</span>
        </div>`
      )
      .join("");
    return `<div class="node-substeps">${rows}</div>`;
  }

  function renderNodeCard(n, opts) {
    const isAttached = Boolean((opts && opts.attached) || n.attached_to);
    const selected = n.id === state.selectedId ? "selected" : "";
    const statusLabel = n.status === "merged" ? "MERGED" : n.status.toUpperCase();
    const lastRun = n.runs && n.runs.length ? n.runs[n.runs.length - 1] : null;
    const live = n.live;
    const act = n.active_meta;

    const modelText = formatModelLabel(n.model, n.thinking, "");
    const waveBadge = n.next_wave && n.status === "ready" ? `<span class="badge-wave">NEXT WAVE</span>` : "";
    const hwBadge =
      n.hardware_flag === "GRANTED"
        ? `<span class="badge-hw badge-hw-granted">HW: GRANTED</span>`
        : n.needs_hardware && n.status === "ready"
          ? `<span class="badge-hw badge-hw-deferred">HW: DEFERRED</span>`
          : "";
    const alertBadge =
      live && live.pattern_alerts && live.pattern_alerts.length
        ? `<span class="badge-alert">${live.pattern_alerts.length} ALERT</span>`
        : "";
    const evidenceWarning = ticketEvidenceWarning(n);
    const warnBadge = (evidenceWarning ? `<span class="badge-warn" title="${esc(evidenceWarning)}">⚠ CHECKS</span>` : "") + (n.merged_with_warning
      ? `<span class="badge-warn" title="${esc(
          n.exit_reason === "output_token_limit"
            ? "Git merge confirmed despite output token limit truncation"
            : `Git merge confirmed despite Exit ${lastRun && lastRun.exit_code != null ? lastRun.exit_code : "?"}`
        )}">${n.exit_reason === "output_token_limit" ? "⚠ TRUNCATED" : `⚠ EXIT ${esc(String(lastRun && lastRun.exit_code != null ? lastRun.exit_code : "?"))}`}</span>`
      : n.status === "failed" && n.exit_reason === "output_token_limit"
        ? `<span class="badge-warn" title="Model reached its output token limit (not merged)">⚠ TRUNCATED</span>`
        : "");

    let footerHtml = "";
    if (n.status === "running" && live) {
      const maxWall = (act && act.max_wall_sec) || 7200;
      const stallSec = (act && act.stall_sec) || 0;
      const pct = Math.min(100, Math.round(((live.elapsed_sec || 0) / maxWall) * 100));
      const count = n.git?.dirty_count;
      const dirty = !Number.isInteger(count) || n.git?.dirty_known === false
        ? `<span>Git status unknown</span>`
        : count === 0 ? `<span>clean</span>` : `<span class="dirty-tag">${count} edited</span>`;
      const attemptNum = live.attempt ?? (act && act.attempt) ?? 1;
      const rescues = live.bridge_rescues ? ` • ${live.bridge_rescues}r` : "";
      const idleWarn = stallSec > 0 && (live.idle_sec || 0) >= stallSec * 0.7 ? "⚠ " : "";
      footerHtml = `
        <div class="live-bar-wrap"><div class="live-bar" style="width:${pct}%"></div></div>
        <div class="footer-row">
          <span>⏱ ${fmtDuration(live.elapsed_sec)}</span>
          ${dirty}
        </div>
        <div class="footer-row">
          <span>${idleWarn}idle ${live.idle_sec ?? 0}s • fs ${live.fs_idle_sec ?? 0}s${rescues}</span>
          <span>try ${attemptNum}</span>
        </div>
      `;
    } else if (n.status === "running") {
      footerHtml = `
        <div class="footer-row">
          <span>⏱ Running…</span>
          <span>awaiting watchdog tick</span>
        </div>
      `;
    } else if (n.status === "completed" || n.status === "merged") {
      const dur = lastRun && lastRun.duration_sec != null ? fmtDuration(lastRun.duration_sec) : "--";
      const commit = n.git && n.git.commits && n.git.commits[0];
      footerHtml = `
        <div class="footer-row">
          <span>✓ ${dur}</span>
          <span>${n.runs.length} run${n.runs.length === 1 ? "" : "s"}</span>
        </div>
        ${commit ? `<div class="commit-tag" title="${esc(commit.subject)}">${esc(commit.sha)} ${esc(commit.subject)}</div>` : ""}
      `;
    } else if (n.status === "failed") {
      const failReason =
        n.exit_reason === "output_token_limit"
          ? " • token limit"
          : n.stopped_by_user
            ? " • stopped"
            : n.exit_reason
              ? ` • ${n.exit_reason}`
              : "";
      const unmergedCnt = n.git && n.git.ahead_count > 0 ? ` • ${n.git.ahead_count} unmerged` : "";
      footerHtml = `
        <div class="footer-row">
          <span style="color:var(--failed)">Exit ${lastRun && lastRun.exit_code != null ? lastRun.exit_code : "?"}${esc(failReason)}</span>
          <span>${n.runs.length} attempt${n.runs.length === 1 ? "" : "s"}${unmergedCnt}</span>
        </div>
      `;
    } else if (n.block_reason) {
      footerHtml = `<div class="footer-row"><span style="color:var(--ready)">⚠ ${esc(n.block_reason)}</span></div>`;
    } else {
      const deps = n.depends_on && n.depends_on.length ? `← ${n.depends_on.join(", ")}` : "No dependencies";
      footerHtml = `<div class="footer-row"><span>${esc(deps)}</span></div>`;
    }

    const attachedBanner = isAttached
      ? `<div class="attached-header" title="Remediation / blocker task caused by ${esc(n.parent_id || n.attached_to)}">↳ Remediation for <strong>${esc(n.parent_id || n.attached_to)}</strong></div>`
      : "";

    return `
      <div class="node-card status-${esc(n.status)} kind-${esc(n.kind)} ${isAttached ? "is-attached" : ""} ${selected}" data-id="${esc(n.id)}"${isAttached ? ` data-attached-to="${esc(n.attached_to)}"` : ""}>
        ${attachedBanner}
        <div class="node-top">
          <span class="node-id">
            <span class="status-dot ${esc(n.status)}"></span>
            ${esc(n.id)}
          </span>
          <span class="status-pill ${esc(n.status)}">${esc(statusLabel)}</span>
        </div>
        <div class="node-meta-row">
          <span class="role-badge ${roleClass(n.owner)}">${esc(n.owner)}</span>
          ${modelText ? `<span class="model-badge">${esc(modelText)}</span>` : ""}
          ${waveBadge}
          ${hwBadge}
          ${warnBadge}
          ${alertBadge}
        </div>
        <div class="node-title" title="${esc(n.title)}">${esc(n.title)}</div>
        ${renderNodeSubsteps(n)}
        ${renderNodeModelPicker(n)}
        ${renderStageAutoStartHtml(n, "stage-auto-start-row")}
        ${renderStageRemediationPassesHtml(n, "stage-remediation-row")}
        ${renderStageActionsHtml(n, "node-stage-actions")}
        ${renderColdReviewControls(n)}
        <div class="node-footer">${footerHtml}</div>
      </div>
    `;
  }

  function drawEdges(d) {
    if (window.innerWidth <= 768) {
      els.dagEdges.innerHTML = "";
      return;
    }
    const stageRect = els.dagStage.getBoundingClientRect();
    const svg = els.dagEdges;
    svg.setAttribute("width", String(els.dagStage.scrollWidth));
    svg.setAttribute("height", String(els.dagStage.scrollHeight));

    const f = (n) => (Number.isFinite(n) ? Number(n.toFixed(1)) : 0);

    const posMap = new Map();
    const colBounds = [];
    const colEls = Array.from(els.dagColumns.querySelectorAll(".dag-col"));
    colEls.forEach((colEl, colOrd) => {
      const cr = colEl.getBoundingClientRect();
      let minTop = Infinity;
      let maxBottom = -Infinity;
      const cards = Array.from(colEl.querySelectorAll(".node-card"));
      cards.forEach((el, rowIdx) => {
        const r = el.getBoundingClientRect();
        const left = r.left - stageRect.left;
        const right = r.right - stageRect.left;
        const top = r.top - stageRect.top;
        const bottom = r.bottom - stageRect.top;
        if (top < minTop) minTop = top;
        if (bottom > maxBottom) maxBottom = bottom;
        posMap.set(el.dataset.id, {
          id: el.dataset.id,
          colOrd,
          rowIdx,
          left,
          right,
          top,
          bottom,
          cx: left + r.width / 2,
          cy: top + r.height / 2,
          width: r.width,
          height: r.height,
        });
      });
      colBounds.push({
        colOrd,
        left: cr.left - stageRect.left,
        right: cr.right - stageRect.left,
        top: Number.isFinite(minTop) ? minTop : cr.top - stageRect.top,
        bottom: Number.isFinite(maxBottom) ? maxBottom : cr.bottom - stageRect.top,
      });
    });

    const focusId = state.hoveredId || state.selectedId || null;

    const defs = `
      <defs>
        <marker id="dag-arrow-default" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6.5" markerHeight="6.5" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#475569" />
        </marker>
        <marker id="dag-arrow-done" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6.5" markerHeight="6.5" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#34d399" />
        </marker>
        <marker id="dag-arrow-active" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#22d3ee" />
        </marker>
        <marker id="dag-arrow-up" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7.5" markerHeight="7.5" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#38bdf8" />
        </marker>
        <marker id="dag-arrow-down" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7.5" markerHeight="7.5" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#f59e0b" />
        </marker>
        <marker id="dag-arrow-dim" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" markerUnits="userSpaceOnUse" orient="auto">
          <path d="M 0 1 L 7 4 L 0 7 z" fill="#334155" fill-opacity="0.35" />
        </marker>
      </defs>
    `;

    const arrowFor = (classes) => {
      if (classes.includes("focus-up")) return "url(#dag-arrow-up)";
      if (classes.includes("focus-down")) return "url(#dag-arrow-down)";
      if (classes.includes("dim")) return "url(#dag-arrow-dim)";
      if (classes.includes("active")) return "url(#dag-arrow-active)";
      if (classes.includes("done")) return "url(#dag-arrow-done)";
      return "url(#dag-arrow-default)";
    };

    const layerDim = [];
    const layerBase = [];
    const layerFocus = [];
    const pushSvg = (classes, markup) => {
      if (classes.includes("focus-up") || classes.includes("focus-down") || classes.includes("highlight")) {
        layerFocus.push(markup);
      } else if (classes.includes("dim")) {
        layerDim.push(markup);
      } else {
        layerBase.push(markup);
      }
    };

    const roundedElbowPath = (x1, y1, xMid, x2, y2, r = 11) => {
      if (Math.abs(y2 - y1) < 1.5) {
        return `M ${f(x1)} ${f(y1)} L ${f(x2)} ${f(y2)}`;
      }
      const dirY = y2 > y1 ? 1 : -1;
      const dirX1 = xMid >= x1 ? 1 : -1;
      const dirX2 = x2 >= xMid ? 1 : -1;
      const rad = Math.min(r, Math.abs(y2 - y1) / 2, Math.abs(xMid - x1), Math.abs(x2 - xMid));
      if (rad < 1.5) {
        return `M ${f(x1)} ${f(y1)} L ${f(xMid)} ${f(y1)} L ${f(xMid)} ${f(y2)} L ${f(x2)} ${f(y2)}`;
      }
      return (
        `M ${f(x1)} ${f(y1)} ` +
        `L ${f(xMid - dirX1 * rad)} ${f(y1)} ` +
        `Q ${f(xMid)} ${f(y1)} ${f(xMid)} ${f(y1 + dirY * rad)} ` +
        `L ${f(xMid)} ${f(y2 - dirY * rad)} ` +
        `Q ${f(xMid)} ${f(y2)} ${f(xMid + dirX2 * rad)} ${f(y2)} ` +
        `L ${f(x2)} ${f(y2)}`
      );
    };

    const roundedCornerPolyline = (pts, r = 10) => {
      if (pts.length < 2) return "";
      let out = `M ${f(pts[0][0])} ${f(pts[0][1])}`;
      for (let i = 1; i < pts.length - 1; i++) {
        const [px, py] = pts[i - 1];
        const [cx, cy] = pts[i];
        const [nx, ny] = pts[i + 1];
        const v1x = cx - px;
        const v1y = cy - py;
        const v2x = nx - cx;
        const v2y = ny - cy;
        const l1 = Math.hypot(v1x, v1y);
        const l2 = Math.hypot(v2x, v2y);
        const rad = Math.min(r, l1 / 2, l2 / 2);
        if (rad < 1.5 || l1 < 1 || l2 < 1) {
          out += ` L ${f(cx)} ${f(cy)}`;
        } else {
          const sx = cx - (v1x / l1) * rad;
          const sy = cy - (v1y / l1) * rad;
          const ex = cx + (v2x / l2) * rad;
          const ey = cy + (v2y / l2) * rad;
          out += ` L ${f(sx)} ${f(sy)} Q ${f(cx)} ${f(cy)} ${f(ex)} ${f(ey)}`;
        }
      }
      const last = pts[pts.length - 1];
      out += ` L ${f(last[0])} ${f(last[1])}`;
      return out;
    };

    const validEdges = (d.edges || []).filter((e) => posMap.has(e.from) && posMap.has(e.to));

    // Bucket edges by routing category: adjacent forward, same-column, or skip/non-adjacent
    const adjacentByGutter = new Map();
    const sameColEdges = [];
    const skipEdges = [];

    for (const e of validEdges) {
      const a = posMap.get(e.from);
      const b = posMap.get(e.to);
      if (b.colOrd === a.colOrd + 1) {
        const key = a.colOrd;
        if (!adjacentByGutter.has(key)) adjacentByGutter.set(key, []);
        adjacentByGutter.get(key).push(e);
      } else if (b.colOrd === a.colOrd) {
        sameColEdges.push(e);
      } else {
        skipEdges.push(e);
      }
    }

    const baseEdgeClasses = (e, extra = []) => {
      const classes = ["dag-edge", ...extra];
      if (e.active) classes.push("active");
      else if (e.done) classes.push("done");
      if (focusId) {
        if (e.to === focusId) classes.push("focus-up");
        else if (e.from === focusId) classes.push("focus-down");
        else classes.push("dim");
      }
      return classes;
    };

    // 1. Adjacent-column edges: detect complete bipartite barrier bundles (Sync Bus) first
    for (const [colOrd, gutterEdges] of adjacentByGutter.entries()) {
      const edgeLookup = new Map();
      const srcToTargets = new Map();
      for (const e of gutterEdges) {
        edgeLookup.set(`${e.from}->${e.to}`, e);
        if (!srcToTargets.has(e.from)) srcToTargets.set(e.from, new Set());
        srcToTargets.get(e.from).add(e.to);
      }

      // Group sources sharing the exact same target set of size >= 2
      const sigToSources = new Map();
      for (const [src, tgtSet] of srcToTargets.entries()) {
        if (tgtSet.size < 2) continue;
        const targets = Array.from(tgtSet).sort((x, y) => posMap.get(x).cy - posMap.get(y).cy);
        const sig = targets.join("\0");
        if (!sigToSources.has(sig)) sigToSources.set(sig, { sources: [], targets });
        sigToSources.get(sig).sources.push(src);
      }

      const bundles = [];
      const bundledKeys = new Set();
      for (const grp of sigToSources.values()) {
        if (grp.sources.length >= 2 && grp.targets.length >= 2) {
          grp.sources.sort((x, y) => posMap.get(x).cy - posMap.get(y).cy);
          bundles.push(grp);
          for (const s of grp.sources) {
            for (const t of grp.targets) bundledKeys.add(`${s}->${t}`);
          }
        }
      }

      const remaining = gutterEdges.filter((e) => !bundledKeys.has(`${e.from}->${e.to}`));

      // Render complete bipartite Sync Buses (eliminates SxT crossing webs)
      const busCount = bundles.length;
      bundles.forEach((bundle, bIdx) => {
        const srcBoxes = bundle.sources.map((id) => posMap.get(id));
        const tgtBoxes = bundle.targets.map((id) => posMap.get(id));
        const xStart = Math.max(...srcBoxes.map((b) => b.right));
        const xEnd = Math.min(...tgtBoxes.map((b) => b.left));
        const xBus = xStart + (xEnd - xStart) * ((bIdx + 1) / (busCount + 1));

        const allYs = [...srcBoxes.map((b) => b.cy), ...tgtBoxes.map((b) => b.cy)];
        const minAllY = Math.min(...allYs);
        const maxAllY = Math.max(...allYs);
        const minSrcY = Math.min(...srcBoxes.map((b) => b.cy));
        const maxSrcY = Math.max(...srcBoxes.map((b) => b.cy));
        const minTgtY = Math.min(...tgtBoxes.map((b) => b.cy));
        const maxTgtY = Math.max(...tgtBoxes.map((b) => b.cy));

        const bundleEdges = [];
        for (const s of bundle.sources) {
          for (const t of bundle.targets) bundleEdges.push(edgeLookup.get(`${s}->${t}`));
        }
        const anyActive = bundleEdges.some((e) => e && e.active);
        const allDone = bundleEdges.length > 0 && bundleEdges.every((e) => e && e.done);

        const srcFocused = Boolean(focusId && bundle.sources.includes(focusId));
        const tgtFocused = Boolean(focusId && bundle.targets.includes(focusId));
        const unrelatedFocus = Boolean(focusId && !srcFocused && !tgtFocused);

        // Base spine
        const spineClasses = ["dag-edge", "bus-spine"];
        if (anyActive) spineClasses.push("active");
        else if (allDone) spineClasses.push("done");
        if (focusId) spineClasses.push("dim");
        pushSvg(
          spineClasses,
          `<path class="${spineClasses.join(" ")}" data-bus="spine" d="M ${f(xBus)} ${f(minAllY)} L ${f(xBus)} ${f(maxAllY)}" />`
        );

        // Highlighted overlay spine span for focused node inside this barrier
        if (srcFocused) {
          const fb = posMap.get(focusId);
          const hiMin = Math.min(fb.cy, minTgtY);
          const hiMax = Math.max(fb.cy, maxTgtY);
          const hiCls = ["dag-edge", "bus-spine", "focus-down"];
          pushSvg(hiCls, `<path class="${hiCls.join(" ")}" data-bus="spine-focus" d="M ${f(xBus)} ${f(hiMin)} L ${f(xBus)} ${f(hiMax)}" />`);
        } else if (tgtFocused) {
          const fb = posMap.get(focusId);
          const hiMin = Math.min(minSrcY, fb.cy);
          const hiMax = Math.max(maxSrcY, fb.cy);
          const hiCls = ["dag-edge", "bus-spine", "focus-up"];
          pushSvg(hiCls, `<path class="${hiCls.join(" ")}" data-bus="spine-focus" d="M ${f(xBus)} ${f(hiMin)} L ${f(xBus)} ${f(hiMax)}" />`);
        }

        // Source trunks entering the vertical sync bus
        for (const sb of srcBoxes) {
          const sEdges = bundle.targets.map((t) => edgeLookup.get(`${sb.id}->${t}`)).filter(Boolean);
          const sActive = sEdges.some((e) => e.active);
          const sDone = sEdges.length > 0 && sEdges.every((e) => e.done);
          const cls = ["dag-edge", "bus-in"];
          if (sActive) cls.push("active");
          else if (sDone) cls.push("done");
          if (srcFocused) {
            cls.push(sb.id === focusId ? "focus-down" : "dim");
          } else if (tgtFocused) {
            cls.push("focus-up");
          } else if (unrelatedFocus) {
            cls.push("dim");
          }
          pushSvg(
            cls,
            `<path class="${cls.join(" ")}" data-from="${esc(sb.id)}" d="M ${f(sb.right)} ${f(sb.cy)} L ${f(xBus)} ${f(sb.cy)}" />`
          );
          const dotCls = ["dag-bus-dot", ...cls.filter((c) => c !== "dag-edge" && c !== "bus-in")];
          pushSvg(cls, `<circle class="${dotCls.join(" ")}" cx="${f(xBus)}" cy="${f(sb.cy)}" r="2.8" />`);
        }

        // Target branches exiting the vertical sync bus with directional arrowheads
        for (const tb of tgtBoxes) {
          const tEdges = bundle.sources.map((s) => edgeLookup.get(`${s}->${tb.id}`)).filter(Boolean);
          const tActive = tEdges.some((e) => e.active);
          const tDone = tEdges.length > 0 && tEdges.every((e) => e.done);
          const cls = ["dag-edge", "bus-out"];
          if (tActive) cls.push("active");
          else if (tDone) cls.push("done");
          if (srcFocused) {
            cls.push("focus-down");
          } else if (tgtFocused) {
            cls.push(tb.id === focusId ? "focus-up" : "dim");
          } else if (unrelatedFocus) {
            cls.push("dim");
          }
          pushSvg(
            cls,
            `<path class="${cls.join(" ")}" data-to="${esc(tb.id)}" marker-end="${arrowFor(cls)}" d="M ${f(xBus)} ${f(tb.cy)} L ${f(tb.left - 2)} ${f(tb.cy)}" />`
          );
          const dotCls = ["dag-bus-dot", ...cls.filter((c) => c !== "dag-edge" && c !== "bus-out")];
          pushSvg(cls, `<circle class="${dotCls.join(" ")}" cx="${f(xBus)}" cy="${f(tb.cy)}" r="2.8" />`);
        }
      });

      // Render remaining (non-bundled) adjacent edges in this gutter
      if (remaining.length) {
        const distinctSrcs = Array.from(new Set(remaining.map((e) => e.from))).sort(
          (x, y) => posMap.get(x).cy - posMap.get(y).cy
        );
        const distinctTgts = Array.from(new Set(remaining.map((e) => e.to))).sort(
          (x, y) => posMap.get(x).cy - posMap.get(y).cy
        );
        const isPureTree = distinctSrcs.length === 1 || distinctTgts.length === 1;

        // Distribute vertical anchor ports only when multiple sources & targets share a gutter
        const outPortY = new Map();
        const inPortY = new Map();
        if (!isPureTree) {
          const outBySrc = new Map();
          const inByTgt = new Map();
          for (const e of remaining) {
            if (!outBySrc.has(e.from)) outBySrc.set(e.from, []);
            outBySrc.get(e.from).push(e);
            if (!inByTgt.has(e.to)) inByTgt.set(e.to, []);
            inByTgt.get(e.to).push(e);
          }
          for (const [sid, list] of outBySrc.entries()) {
            const box = posMap.get(sid);
            list.sort((e1, e2) => posMap.get(e1.to).cy - posMap.get(e2.to).cy);
            const spread = Math.min(10, list.length > 1 ? (box.height * 0.42) / (list.length - 1) : 0);
            list.forEach((e, idx) => {
              const offset = (idx - (list.length - 1) / 2) * spread;
              outPortY.set(`${e.from}->${e.to}`, box.cy + offset);
            });
          }
          for (const [tid, list] of inByTgt.entries()) {
            const box = posMap.get(tid);
            list.sort((e1, e2) => posMap.get(e1.from).cy - posMap.get(e2.from).cy);
            const spread = Math.min(10, list.length > 1 ? (box.height * 0.42) / (list.length - 1) : 0);
            list.forEach((e, idx) => {
              const offset = (idx - (list.length - 1) / 2) * spread;
              inPortY.set(`${e.from}->${e.to}`, box.cy + offset);
            });
          }
        }

        const srcLaneIndex = new Map(distinctSrcs.map((s, i) => [s, i]));
        const totalLanes = Math.max(1, distinctSrcs.length + busCount);

        for (const e of remaining) {
          const a = posMap.get(e.from);
          const b = posMap.get(e.to);
          const key = `${e.from}->${e.to}`;
          const y1 = outPortY.has(key) ? outPortY.get(key) : a.cy;
          const y2 = inPortY.has(key) ? inPortY.get(key) : b.cy;
          const span = b.left - a.right;
          let xMid;
          if (isPureTree && busCount === 0) {
            xMid = a.right + span * 0.5;
          } else {
            const lane = busCount + (srcLaneIndex.get(e.from) || 0);
            const t = 0.24 + ((lane + 0.5) / totalLanes) * 0.52;
            xMid = a.right + span * t;
          }
          const classes = baseEdgeClasses(e);
          const dAttr = roundedElbowPath(a.right, y1, xMid, b.left - 2, y2, 11);
          pushSvg(
            classes,
            `<path class="${classes.join(" ")}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" marker-end="${arrowFor(classes)}" d="${dAttr}" />`
          );
        }
      }
    }

    // 2. Same-column edges: direct vertical drop if consecutive, otherwise clean right-side gutter bracket
    const sameColLaneMap = new Map();
    for (const e of sameColEdges) {
      const a = posMap.get(e.from);
      const b = posMap.get(e.to);
      const classes = baseEdgeClasses(e);
      let dAttr;
      if (b.rowIdx === a.rowIdx + 1) {
        dAttr = `M ${f(a.cx)} ${f(a.bottom)} L ${f(b.cx)} ${f(b.top - 2)}`;
      } else {
        const lane = sameColLaneMap.get(a.colOrd) || 0;
        sameColLaneMap.set(a.colOrd, lane + 1);
        const xOut = Math.max(a.right, b.right) + 14 + lane * 10;
        dAttr = roundedCornerPolyline(
          [
            [a.right, a.cy],
            [xOut, a.cy],
            [xOut, b.cy],
            [b.right + 2, b.cy],
          ],
          9
        );
      }
      pushSvg(
        classes,
        `<path class="${classes.join(" ")}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" marker-end="${arrowFor(classes)}" d="${dAttr}" />`
      );
    }

    // 3. Skip-column / non-adjacent edges: route along clean top bypass corridor above intermediate columns
    skipEdges.forEach((e, idx) => {
      const a = posMap.get(e.from);
      const b = posMap.get(e.to);
      const classes = baseEdgeClasses(e, ["skip-edge"]);
      const xExit = a.right + 16 + (idx % 3) * 7;
      const xEnter = b.left - 18 - (idx % 3) * 7;
      const yLane = -6 - (idx % 3) * 8;
      const dAttr = roundedCornerPolyline(
        [
          [a.right, a.cy],
          [xExit, a.cy],
          [xExit, yLane],
          [xEnter, yLane],
          [xEnter, b.cy],
          [b.left - 2, b.cy],
        ],
        10
      );
      pushSvg(
        classes,
        `<path class="${classes.join(" ")}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" marker-end="${arrowFor(classes)}" d="${dAttr}" />`
      );
    });

    svg.innerHTML = defs + layerDim.join("") + layerBase.join("") + layerFocus.join("");
  }

  function renderInspector(d) {
    if (!state.selectedId) return;
    const n = (d.nodes || []).find((x) => x.id === state.selectedId);
    if (!n) return;

    els.inspId.innerHTML = `
      <span class="status-dot ${esc(n.status)}"></span>
      <span>${esc(n.id)}</span>
      <span class="status-pill ${esc(n.status)}">${esc(n.status.toUpperCase())}</span>
    `;
    els.inspTitle.textContent = n.title;

    const live = n.live;
    const act = n.active_meta;
    const git = n.git || {};
    const modelText = formatModelLabel(n.model, n.thinking, n.provider) || "Pending";

    let sections = "";

    sections += `
      <div class="insp-section">
        <h3>Agent Assignment</h3>
        <div class="kv-grid">
          <div class="kv-item"><div class="kv-k">Role</div><div class="kv-v">${esc(n.owner)}</div></div>
          <div class="kv-item"><div class="kv-k">Model</div><div class="kv-v">${esc(modelText)}</div></div>
          <div class="kv-item"><div class="kv-k">Stage</div><div class="kv-v">${esc(n.group_name)}</div></div>
          <div class="kv-item"><div class="kv-k">Branch</div><div class="kv-v">${esc(n.branch || "--")}</div></div>
          <div class="kv-item"><div class="kv-k">Runtime / HW</div><div class="kv-v">${esc(n.runtime || "default")} • ${esc(n.hardware_flag || (n.needs_hardware ? "HW" : "CPU"))}</div></div>
          <div class="kv-item"><div class="kv-k">Context Packet</div><div class="kv-v">${n.brief_rel_path ? fmtBytes(n.brief_bytes) : "Not built yet"}</div></div>
        </div>
        ${n.mirror_dir ? `<div style="margin-top:6px; font-size:11px; color:var(--text-dim);">Mirror: <code>${esc(n.mirror_dir)}</code></div>` : ""}
        ${
          n.merged_with_warning
            ? `<div class="insp-warn-banner">
                <strong>Verified Merged Despite Non-Zero Exit${n.exit_reason === "output_token_limit" ? " (Output Token Limit)" : ""}</strong>
                <div>Commits on <code>${esc(n.branch || "")}</code> were verified merged into the integration branch${
                  n.merge_commit && n.merge_commit.sha ? ` (<code>${esc(n.merge_commit.sha)}</code>)` : ""
                } after Exit ${esc(String((n.runs && n.runs.length ? n.runs[n.runs.length - 1].exit_code : "?") ?? "?"))}. Merge status does not confirm verification.</div>
              </div>`
            : n.status === "failed" && n.exit_reason === "output_token_limit"
              ? `<div class="insp-warn-banner insp-warn-danger">
                  <strong>Output Token Limit Reached (Not Merged)</strong>
                  <div>The latest run exited non-zero after hitting the model output token limit and is not merged into the integration branch${
                    git.ahead_count > 0 ? ` (${git.ahead_count} unmerged commit${git.ahead_count === 1 ? "" : "s"} on branch)` : ""
                  }.</div>
                </div>`
              : ""
        }
      </div>
    `;

    const evidenceWarning = ticketEvidenceWarning(n);
    if (evidenceWarning) {
      sections += `<div class="insp-warn-banner"><strong>⚠ Check evidence missing or failed</strong><div>${esc(evidenceWarning)}</div></div>`;
    }

    if (n.architect_details) {
      const ad = n.architect_details;
      const stepsRows = (ad.substeps || [])
        .map(
          (s) => `
          <div class="substep-row" style="padding:5px 8px; font-size:11.5px;">
            <span class="substep-left">
              <span class="substep-dot ${esc(s.status)}"></span>
              <span>${esc(s.label)}</span>
            </span>
            <span class="substep-detail" style="max-width:none; font-size:11px;">${esc(s.detail)}</span>
          </div>`
        )
        .join("");

      const gatesList = ad.gates || [];
      const gatesTable = gatesList.length
        ? `
          <table class="gate-mini-table">
            <thead><tr><th>Gate</th><th>Decision</th><th>Findings (C/H/M/L)</th></tr></thead>
            <tbody>
              ${gatesList
                .map((g) => {
                  const med = g.findings ? Number(g.findings.medium || 0) : 0;
                  const isWarn = g.decision === "PASS" && (g.has_warnings || med > 0);
                  const cls = isWarn
                    ? "gate-warn"
                    : g.decision === "PASS"
                      ? "gate-pass"
                      : g.decision === "BLOCKED"
                        ? "gate-blocked"
                        : "gate-fail";
                  const decLabel = isWarn ? `PASS (${med} MED)` : g.decision;
                  const titleAttr = isWarn
                    ? ` title="Non-blocking MEDIUM advisory findings (routed to Optimization & Audit pipeline, PROC-006)"`
                    : "";
                  const fStr = g.findings
                    ? `${g.findings.critical}/${g.findings.high}/${g.findings.medium}/${g.findings.low}`
                    : "—";
                  return `<tr><td>${esc(g.name)}</td><td class="${cls}"${titleAttr}>${esc(decLabel)}</td><td>${esc(fStr)}</td></tr>`;
                })
                .join("")}
            </tbody>
          </table>`
        : `<div style="font-size:11px; color:var(--text-dim); margin-top:4px;">No deterministic gate output recorded yet.</div>`;

      const cr = ad.cold_review || {};
      const crStatusLabel = cr.verdict || (cr.status ? cr.status.toUpperCase() : "PENDING");
      const crFindingsStr = cr.findings != null ? ` • ${cr.findings} finding${cr.findings === 1 ? "" : "s"}` : "";
      const crSummaryHtml = cr.summary
        ? `<div style="margin-top:4px; font-size:11px; color:var(--text-muted);">${esc(cr.summary)}</div>`
        : "";

      const app = ad.approval || {};
      const delTxt = app.delegated_decisions
        ? `${app.delegated_decisions} delegated product decision${app.delegated_decisions === 1 ? "" : "s"} logged`
        : "No delegated product decisions";
      const handoffHtml = app.handoff_note
        ? `<div style="margin-top:4px; font-size:11px; color:var(--text-muted);">${esc(app.handoff_note)}</div>`
        : "";

      sections += `
        <div class="insp-section">
          <h3>Architect Verification Breakdown</h3>
          <div style="display:flex; flex-direction:column; gap:4px; margin-bottom:10px;">${stepsRows}</div>
          <div class="kv-k" style="margin-top:6px;">Deterministic Quality Gates (RA + SP)</div>
          ${gatesTable}
          <div class="kv-grid" style="margin-top:10px;">
            <div class="kv-item"><div class="kv-k">Cold Independent Review</div><div class="kv-v">${esc(crStatusLabel)}${cr.passes ? ` (Pass ${cr.passes})` : ""}${esc(crFindingsStr)}</div></div>
            <div class="kv-item"><div class="kv-k">Delegated Decisions</div><div class="kv-v">${esc(delTxt)}</div></div>
          </div>
          ${crSummaryHtml}
          ${handoffHtml}
          ${renderColdReviewControls(n)}
        </div>
      `;
    } else if (n.stage_details) {
      const sd = n.stage_details;
      const stepsRows = (sd.substeps || [])
        .map(
          (s) => `
          <div class="substep-row" style="padding:5px 8px; font-size:11.5px;">
            <span class="substep-left">
              <span class="substep-dot ${esc(s.status)}"></span>
              <span>${esc(s.label)}</span>
            </span>
            <span class="substep-detail" style="max-width:none; font-size:11px;">${esc(s.detail)}</span>
          </div>`
        )
        .join("");

      const gatesList = sd.gates || [];
      const gatesHtml = gatesList.length
        ? `
          <div class="kv-k" style="margin-top:8px;">Deterministic Quality Gates</div>
          <table class="gate-mini-table">
            <thead><tr><th>Gate</th><th>Decision</th><th>Findings (C/H/M/L)</th></tr></thead>
            <tbody>
              ${gatesList
                .map((g) => {
                  const med = g.findings ? Number(g.findings.medium || 0) : 0;
                  const isWarn = g.decision === "PASS" && (g.has_warnings || med > 0);
                  const cls = isWarn
                    ? "gate-warn"
                    : g.decision === "PASS"
                      ? "gate-pass"
                      : g.decision === "BLOCKED"
                        ? "gate-blocked"
                        : "gate-fail";
                  const decLabel = isWarn ? `PASS (${med} MED)` : g.decision;
                  const titleAttr = isWarn
                    ? ` title="Non-blocking MEDIUM advisory findings (routed to Optimization & Audit pipeline, PROC-006)"`
                    : "";
                  const fStr = g.findings
                    ? `${g.findings.critical}/${g.findings.high}/${g.findings.medium}/${g.findings.low}`
                    : "—";
                  return `<tr><td>${esc(g.name)}</td><td class="${cls}"${titleAttr}>${esc(decLabel)}</td><td>${esc(fStr)}</td></tr>`;
                })
                .join("")}
            </tbody>
          </table>`
        : "";

      const metricsHtml =
        sd.metrics && sd.metrics.length
          ? `
            <div class="kv-grid" style="margin-top:8px;">
              ${sd.metrics
                .map((m) => `<div class="kv-item"><div class="kv-k">${esc(m.label)}</div><div class="kv-v">${esc(m.value)}</div></div>`)
                .join("")}
            </div>`
          : "";

      sections += `
        <div class="insp-section">
          <h3>${esc(sd.title || "Stage Gates & Verification")}</h3>
          <div style="display:flex; flex-direction:column; gap:4px;">${stepsRows}</div>
          ${gatesHtml}
          ${metricsHtml}
          ${n.cold_review_stage ? renderColdReviewControls(n) : ""}
        </div>
      `;
    }

    if (n.id === "PRODUCT-MANAGER" || n.id === "PR-SPEC") {
      sections += `
        <div class="insp-section">
          <h3>Product Manager Consultation</h3>
          <button id="btn-insp-open-pm" class="btn-primary" style="width:100%;" type="button">💬 Open Product Manager Chat</button>
        </div>
      `;
    }

    if (n.role_key) {
      const activePr = (state.githubPrs || []).find((p) => p.version === (d.project && d.project.version)) || null;
      sections += `
        <div class="insp-section">
          <h3>Stage Model &amp; Controls</h3>
          ${buildRolePickerHtml(activePr, { key: n.role_key, label: n.owner })}
          ${renderStageAutoStartHtml(n, "stage-auto-start-row")}
          ${renderStageRemediationPassesHtml(n, "stage-remediation-row")}
          ${renderStageActionsHtml(n, "insp-stage-actions")}
        </div>
      `;
    }

    if (live) {
      const procSummary =
        live.harness_count != null || live.desc_count != null
          ? `${live.harness_count ?? 0} harness / ${live.desc_count ?? 0} desc`
          : "--";
      const winRescues = `${live.win_scope_workers ?? 0} ext • ${live.bridge_rescues ?? 0} rescue${(live.bridge_rescues ?? 0) === 1 ? "" : "s"}`;
      const patAlerts =
        live.pattern_alerts && live.pattern_alerts.length
          ? `<div style="margin-top:6px; color:var(--failed); font-size:11px;">Alerts: ${esc(live.pattern_alerts.join(", "))}</div>`
          : "";
      sections += `
        <div class="insp-section">
          <h3>Live Watchdog Telemetry</h3>
          <div class="kv-grid">
            <div class="kv-item"><div class="kv-k">Elapsed</div><div class="kv-v">${fmtDuration(live.elapsed_sec)} / ${fmtDuration(act?.max_wall_sec)}</div></div>
            <div class="kv-item"><div class="kv-k">Idle / FS Idle</div><div class="kv-v">${live.idle_sec ?? 0}s / ${live.fs_idle_sec ?? 0}s</div></div>
            <div class="kv-item"><div class="kv-k">Profile</div><div class="kv-v">${esc(live.profile || act?.profile || "--")}</div></div>
            <div class="kv-item"><div class="kv-k">PID / Log</div><div class="kv-v">${live.pid ?? "--"} • ${fmtBytes(live.log_bytes)}</div></div>
            <div class="kv-item"><div class="kv-k">Process Tree</div><div class="kv-v">${esc(procSummary)}</div></div>
            <div class="kv-item"><div class="kv-k">Workers / Rescues</div><div class="kv-v">${esc(winRescues)}</div></div>
          </div>
          ${patAlerts}
        </div>
      `;
    }

    if ((n.owns && n.owns.length) || (n.shared_edits && n.shared_edits.length)) {
      const ownsChips = (n.owns || []).map((p) => `<span class="chip chip-owns" title="Owns">${esc(p)}</span>`).join("");
      const sharedChips = (n.shared_edits || [])
        .map((p) => `<span class="chip chip-shared" title="Shared edits">shared: ${esc(p)}</span>`)
        .join("");
      sections += `
        <div class="insp-section">
          <h3>File Boundaries (Owns / Shared) <span>${(n.owns || []).length + (n.shared_edits || []).length}</span></h3>
          <div class="chip-row">${ownsChips}${sharedChips}</div>
        </div>
      `;
    }

    if (git.worktree_status !== "absent" && (git.dirty_known === false || (git.exists && git.dirty_count == null))) {
      sections += `<div class="insp-section"><h3>Working Tree Changes <span>Git status unknown</span></h3></div>`;
    } else if (git.exists && git.changes && git.changes.length) {
      const rows = git.changes
        .map((c) => {
          const code = c.status;
          const cls = code.includes("D") ? "git-D" : code.includes("A") || code.includes("?") ? "git-A" : "git-M";
          return `<div class="file-row"><span class="git-code ${cls}">${esc(code)}</span><span>${esc(c.path)}</span></div>`;
        })
        .join("");
      sections += `
        <div class="insp-section">
          <h3>Working Tree Changes <span>${git.dirty_count} files</span></h3>
          <div class="file-list">${rows}</div>
        </div>
      `;
    }

    if (git.history_known === false) {
      sections += `<div class="insp-section"><h3>Recent Worktree Commits <span>Git history unknown</span></h3></div>`;
    } else if (git.exists && git.commits && git.commits.length) {
      const rows = git.commits
        .slice(0, 4)
        .map((c) => `<div class="file-row"><span class="commit-tag">${esc(c.sha)}</span><span>${esc(c.subject)}</span></div>`)
        .join("");
      sections += `
        <div class="insp-section">
          <h3>Recent Worktree Commits <span>${git.ahead_count ?? "unknown"} ahead</span></h3>
          <div class="file-list">${rows}</div>
        </div>
      `;
    }

    const resets = d.reset_history || [];
    const linkedTicket = (id) => {
      if (d.nodes.some((node) => node.id === id)) {
        return `<button class="insp-subtab" data-related="${esc(id)}">${esc(id)}</button>`;
      }
      const reset = resets.filter((r) => r.ticket_id === id).pop();
      const merge = d.historical_merges?.[id];
      return `${esc(id)} (${reset ? `reset ${esc(reset.reset_utc)}` : "dispatch unavailable"}${merge ? ` • merge ${esc(merge)}` : ""})`;
    };
    const history = resets.filter((r) => r.ticket_id === n.id || r.stage === n.id);
    const missing = n.id === "ORCHESTRATOR" ? Object.entries(d.historical_merges || {}) : [];
    if (n.parent_id || n.downstream_owner || history.length || missing.length) {
      sections += `<div class="insp-section"><h3>Dispatch History &amp; Lineage</h3>
        ${n.parent_id ? `<div>Upstream: ${linkedTicket(n.parent_id)}</div>` : ""}
        ${n.downstream_owner ? `<div>Downstream owner: ${linkedTicket(n.downstream_owner)}</div>` : ""}
        ${history.map((r) => `<div>Reset ${esc(r.reset_utc)} • ${esc(r.run_id)} (log removed)</div>`).join("")}
        ${missing.map(([id, sha]) => `<div>${esc(id)} • merge ${esc(sha)} (dispatch unavailable)</div>`).join("")}
      </div>`;
    }

    const hasRuns = Boolean(n.runs && n.runs.length);
    const hasBrief = Boolean(n.brief_rel_path);
    if (hasRuns) {
      const activeRel = state.selectedLogFile || n.runs[n.runs.length - 1].rel_path;
      const runItems = n.runs
        .slice()
        .reverse()
        .map((r, index) => {
          const isSel = r.rel_path === activeRel ? "active" : "";
          const number = r.dispatch_number || n.runs.length - index;
          const badge =
            r.exit_code === 0
              ? "✓ 0"
              : r.exit_code == null
                ? r.is_live && n.status === "running" ? "● LIVE" : index ? "SUPERSEDED" : "UNKNOWN"
                : `✗ ${esc(r.exit_code)}${r.output_truncated ? " • truncated" : ""}`;
          return `
            <div class="run-item ${isSel}" data-log="${esc(r.rel_path)}">
              <span title="${esc(r.run_id)}${r.attempt ? ` • reported attempt ${esc(r.attempt)}` : ""}">#${esc(number)} • ${esc(r.dispatch_utc || r.run_id)}</span>
              <span>${fmtDuration(r.duration_sec)} • ${badge}</span>
            </div>
          `;
        })
        .join("");

      sections += `
        <div class="insp-section">
          <h3>Dispatch Runs (${n.runs.length})</h3>
          <div class="run-list">${runItems}</div>
        </div>
      `;
    }

    if (hasRuns || hasBrief) {
      const showBrief = state.inspDocMode === "brief" && hasBrief;
      const activeFileLabel = showBrief
        ? n.brief_rel_path.split("/").pop()
        : (state.selectedLogFile || (hasRuns ? n.runs[n.runs.length - 1].rel_path : "")).split("/").pop();
      const boxContent = showBrief ? state.briefContent || "Loading context packet..." : state.logContent || "Loading log...";
      sections += `
        <div class="insp-section">
          <h3>
            <span class="insp-subtabs">
              ${hasRuns ? `<button class="insp-subtab ${!showBrief ? "active" : ""}" data-doc="log">Log Tail</button>` : ""}
              ${hasBrief ? `<button class="insp-subtab ${showBrief ? "active" : ""}" data-doc="brief">Context Packet</button>` : ""}
            </span>
            <span>${esc(activeFileLabel)}</span>
          </h3>
          ${showBrief ? `<a download href="/api/brief${esc(buildQuery({ project: state.projectId, file: n.brief_rel_path, download: 1 }))}">Download full packet</a>` : ""}
          <pre class="log-box" id="insp-log-box">${esc(boxContent)}</pre>
        </div>
      `;
    }

    if (n.scope) {
      sections += `
        <div class="insp-section">
          <h3>Scope Summary</h3>
          <div style="color:var(--text-muted); font-size:12px;">${esc(n.scope)}</div>
        </div>
      `;
    }

    if (n.checks && n.checks.length) {
      sections += `
        <div class="insp-section">
          <h3>Verification Checks</h3>
          <div class="chip-row">${n.checks.map((c) => `<span class="chip">${esc(c)}</span>`).join("")}</div>
        </div>
      `;
    }

    const prevInspScroll = els.inspBody.scrollTop;
    els.inspBody.innerHTML = sections;
    els.inspBody.scrollTop = prevInspScroll;
    const openPmBtn = document.getElementById("btn-insp-open-pm");
    if (openPmBtn) {
      openPmBtn.addEventListener("click", () => openPmChat());
    }
    bindModelSelectContainer(els.inspBody, d.project && d.project.version ? d.project.version : "");
    bindStageActionButtons(els.inspBody);
    bindStageAutoStartToggles(els.inspBody);
    bindStageRemediationControls(els.inspBody);

    els.inspBody.querySelectorAll(".run-item").forEach((el) => {
      el.addEventListener("click", () => {
        state.inspDocMode = "log";
        fetchLog(el.dataset.log);
        renderInspector(state.data);
      });
    });

    els.inspBody.querySelectorAll("[data-related]").forEach((btn) => {
      btn.addEventListener("click", () => selectStageNode(btn.dataset.related));
    });
    els.inspBody.querySelectorAll(".insp-subtab[data-doc]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.doc;
        state.inspDocMode = mode;
        renderInspector(state.data);
        if (mode === "brief" && n.brief_rel_path) {
          fetchBrief(n.brief_rel_path);
        } else if (mode === "log" && n.runs && n.runs.length) {
          fetchLog(state.selectedLogFile || n.runs[n.runs.length - 1].rel_path);
        }
      });
    });
  }

  function renderBottomTabs(d) {
    const tl = d.timeline || [];
    els.tabTimeline.innerHTML = tl.length
      ? `<div class="timeline-list">${tl
          .map(
            (e) => `
          <div class="timeline-item">
            <span class="tl-time">${esc(e.time)}</span>
            <span class="tl-badge tl-${esc(e.type)}">${esc(e.type)}</span>
            <span>${esc(e.message)}</span>
            ${e.model ? `<span class="model-badge" style="margin-left:auto">${esc(e.model)}</span>` : ""}
          </div>`
          )
          .join("")}</div>`
      : `<div class="empty-state">No dispatch events recorded for ${esc(d.project.version)} yet.</div>`;

    const ticks = d.ticks || [];
    const maxTick = Math.max(1000, ...ticks.map((t) => t.tick_ms));
    const sparkPoints = ticks
      .map((t, i) => {
        const x = ticks.length > 1 ? (i / (ticks.length - 1)) * 250 : 0;
        const y = 65 - (t.tick_ms / maxTick) * 58;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");

    const alerts = d.alerts || [];
    const wdh = d.watchdog_health || {};
    const overlaps = (d.dag_plan && d.dag_plan.spec_same_group_overlaps) || [];
    const sameGroupPairs = new Set(overlaps.map((o) => [...(o.tickets || [])].sort().join("|")));
    const dagOverlaps = ((d.dag_plan && d.dag_plan.spec_dag_incomparable_overlaps) || []).filter(
      (o) => !sameGroupPairs.has([...(o.tickets || [])].sort().join("|"))
    );
    const pipe = d.pipeline || {};
    const overlapLines = [];
    if (overlaps.length) {
      overlapLines.push(
        `<div style="margin-top:6px; color:var(--failed); font-size:11px;">Spec same-group overlaps: ${overlaps
          .map((o) => `${esc(o.group)}: ${esc((o.tickets || []).join(" vs "))}`)
          .join("; ")}</div>`
      );
    }
    if (dagOverlaps.length) {
      const fmtGrp = (g) => (/^\d+$/.test(String(g)) ? `G${g}` : String(g));
      overlapLines.push(
        `<div style="margin-top:6px; color:var(--failed); font-size:11px;">Spec DAG-incomparable overlaps: ${dagOverlaps
          .map((o) => {
            const grpLabel = (o.groups || []).filter(Boolean).map(fmtGrp).join("/");
            const pairLabel = (o.tickets || []).join(" vs ");
            return grpLabel ? `${esc(grpLabel)}: ${esc(pairLabel)}` : esc(pairLabel);
          })
          .join("; ")}</div>`
      );
    }
    const overlapHtml = overlapLines.join("");

    els.tabWatchdog.innerHTML = `
      <div class="watchdog-grid">
        <div>
          <div class="hub-label" style="margin-bottom:6px">Watchdog Tick Latency (last ${ticks.length} heartbeats)</div>
          <svg width="260" height="72" style="background:var(--bg); border:1px solid var(--border); border-radius:6px; padding:4px;">
            <polyline fill="none" stroke="#22d3ee" stroke-width="2" points="${sparkPoints}" />
          </svg>
          <div style="font-size:11px; color:var(--text-dim); margin-top:4px;">
            Latest: ${ticks.length ? `${ticks[ticks.length - 1].tick_ms} ms (seq #${ticks[ticks.length - 1].seq})` : "--"}
            ${wdh.version ? ` • v${esc(wdh.version)}` : ""} • ${esc(wdh.healthy && wdh.degraded ? `degraded: ${(wdh.degraded_reasons || []).join(", ") || "slow heartbeat"}` : wdh.reason || "offline")}
          </div>
          <div style="font-size:11px; color:var(--text-dim); margin-top:3px;">
            Runtime dir: ${esc(d.project.orch_dir || "--")}${pipe.mirror_dir ? ` • Mirror: ${esc(pipe.mirror_dir)}` : ""}
          </div>
          ${overlapHtml}
        </div>
        <div>
          <div class="hub-label" style="margin-bottom:6px">Recent Watchdog Alerts (${alerts.length})</div>
          <div class="alert-list">
            ${alerts.length ? alerts.slice(0, 8).map((a) => `<div>${esc(a)}</div>`).join("") : `<span style="color:var(--completed)">No alerts logged.</span>`}
          </div>
        </div>
      </div>
    `;

    const procs = d.processes || [];
    els.tabProcesses.innerHTML = procs.length
      ? `
        <table class="proc-table">
          <thead><tr><th>PID</th><th>Kind</th><th>CPU%</th><th>MEM%</th><th>Uptime</th><th>Command</th></tr></thead>
          <tbody>
            ${procs
              .map(
                (p) => `
              <tr>
                <td>${p.pid}</td>
                <td><span class="chip">${esc(p.kind)}</span></td>
                <td>${p.cpu.toFixed(1)}%</td>
                <td>${p.mem.toFixed(1)}%</td>
                <td>${esc(p.etime)}</td>
                <td>${esc(p.cmd)}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>`
      : `<div class="empty-state">No agent processes detected.</div>`;
  }

  function updateClock() {
    const updated = state.activePipeline === "world-builder" ? state.wbUpdatedAt : state.lastUpdatedAt;
    if (!updated) {
      els.updatedLabel.textContent = "—";
      return;
    }
    const sec = Math.floor((Date.now() - updated) / 1000);
    els.updatedLabel.textContent = sec <= 1 ? "Updated just now" : `Updated ${sec}s ago`;
  }

  els.projectSelect.addEventListener("change", () => {
    state.projectId = els.projectSelect.value;
    state.version = null;
    state.selectedId = null;
    state.selectedLogFile = null;
    state.selectedBriefFile = null;
    state.selectedPrNumber = null;
    state.uiModelEdits = {};
    state.pmChatData = null;
    state.pmChatModel = null;
    state.prFeedback = "";
    resetWorldBuilder();
    els.wbFocusBrief.value = "";
    els.wbIncludePerf.checked = false;
    els.wbDurationSelect.value = "3600";
    if (state.activePipeline === "world-builder") {
      els.projectName.textContent = state.projectId;
      els.projectSubtitle.textContent = "Loading project…";
    }
    fetchState();
    fetchModels();
    fetchGithubPrs(true);
    fetchUsage(false);
    if (state.pmChatOpen) fetchPmChat();
  });

  if (els.btnCloneProject) {
    els.btnCloneProject.addEventListener("click", async () => {
      const slug = state.data && state.data.project && state.data.project.github_slug;
      if (!slug) return;
      els.btnCloneProject.disabled = true;
      els.btnCloneProject.textContent = "Cloning...";
      try {
        const res = await fetch("/api/project/clone", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
          body: JSON.stringify({ project: state.projectId }),
        });
        const data = await res.json();
        if (!res.ok) {
          state.prFeedback = data.error || `Clone failed (HTTP ${res.status})`;
          state.prFeedbackType = "err";
        } else {
          state.prFeedback = `Cloned ${slug} to ${data.path}`;
          state.prFeedbackType = "ok";
          await fetchState();
          await fetchModels();
          await fetchGithubPrs(true);
        }
      } catch (err) {
        state.prFeedback = `Clone error: ${err.message}`;
        state.prFeedbackType = "err";
      } finally {
        els.btnCloneProject.disabled = false;
        els.btnCloneProject.textContent = "Clone Locally";
      }
    });
  }

  els.versionSelect.addEventListener("change", () => {
    state.version = els.versionSelect.value;
    state.selectedId = null;
    state.selectedLogFile = null;
    state.selectedBriefFile = null;
    const matchPr = (state.githubPrs || []).find((p) => p.version === state.version);
    if (matchPr) state.selectedPrNumber = matchPr.number;
    fetchState();
  });

  if (els.btnCheckPrs) {
    els.btnCheckPrs.addEventListener("click", () => fetchGithubPrs(true));
  }

  els.btnRefresh.addEventListener("click", () => {
    if (state.activePipeline === "world-builder" && state.data?.project.id === state.projectId) {
      fetchWorldBuilderState();
      return;
    }
    fetchState();
    fetchGithubPrs(false);
    fetchUsage(true);
  });

  els.autoRefresh.addEventListener("change", () => {
    state.autoRefresh = els.autoRefresh.checked;
  });

  els.btnCloseInspector.addEventListener("click", () => {
    els.inspector.classList.add("collapsed");
    state.selectedId = null;
    if (state.data) {
      renderDelegationView(state.data);
      renderDAG(state.data);
    }
  });

  els.btnToggleBottom.addEventListener("click", () => {
    state.bottomCollapsed = !state.bottomCollapsed;
    els.tabsBody.classList.toggle("collapsed", state.bottomCollapsed);
    els.btnToggleBottom.textContent = state.bottomCollapsed ? "▴" : "▾";
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
      if (state.bottomCollapsed) {
        state.bottomCollapsed = false;
        els.tabsBody.classList.remove("collapsed");
        els.btnToggleBottom.textContent = "▾";
      }
    });
  });

  if (els.btnMobileHubToggle && els.hubStrip) {
    els.btnMobileHubToggle.addEventListener("click", () => {
      els.hubStrip.classList.toggle("mobile-open");
      if (state.data && els.mobileHubSummary) {
        const isOpen = els.hubStrip.classList.contains("mobile-open");
        const wdSt = (state.data.watchdog && state.data.watchdog.state) || "IDLE";
        els.mobileHubSummary.textContent = `${wdSt} · ${isOpen ? "Hide ▴" : "Details ▾"}`;
      }
    });
  }

  if (els.btnLightboxClose) {
    els.btnLightboxClose.addEventListener("click", () => closeLightbox());
  }
  if (els.imgLightbox) {
    els.imgLightbox.addEventListener("click", (ev) => {
      if (ev.target === els.imgLightbox) closeLightbox();
    });
  }
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeLightbox();
  });

  if (els.btnPmClose) {
    els.btnPmClose.addEventListener("click", () => setPmChatOpen(false));
  }
  if (els.btnPmSend) {
    els.btnPmSend.addEventListener("click", () => sendPmMessage());
  }
  if (els.pmChatInput) {
    els.pmChatInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && window.innerWidth > 768) {
        ev.preventDefault();
        sendPmMessage();
      }
    });
  }
  if (els.btnPmStop) {
    els.btnPmStop.addEventListener("click", async () => {
      await fetch("/api/pm-chat/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({ project: state.projectId }),
      });
      fetchPmChat();
    });
  }
  if (els.btnSharedFiles) {
    els.btnSharedFiles.addEventListener("click", () => setFilesDrawerOpen(!state.filesOpen));
  }
  if (els.btnFilesClose) {
    els.btnFilesClose.addEventListener("click", () => setFilesDrawerOpen(false));
  }
  if (els.btnFilesRefresh) {
    els.btnFilesRefresh.addEventListener("click", () => {
      state.filesStatusText = "";
      state.filesStatusKind = "";
      fetchSharedFiles();
    });
  }
  if (els.btnFilesCopyDir) {
    els.btnFilesCopyDir.addEventListener("click", async () => {
      const dir = (state.filesData && state.filesData.dir) || "~/agent-files";
      const copied = await copyTextToClipboard(dir);
      state.filesStatusText = copied ? `Copied path: ${dir}` : `Save folder: ${dir}`;
      state.filesStatusKind = "ok";
      updateFilesStatusLine();
    });
  }
  if (els.filesSearchInput) {
    els.filesSearchInput.addEventListener("input", () => {
      state.filesFilter = els.filesSearchInput.value || "";
      renderSharedFilesDrawer();
    });
  }

  if (els.btnDefaultModels) {
    els.btnDefaultModels.addEventListener("click", () => setDefaultsDrawerOpen(!state.defaultsOpen));
  }
  if (els.btnDefaultsClose) {
    els.btnDefaultsClose.addEventListener("click", () => setDefaultsDrawerOpen(false));
  }
  if (els.btnDefaultsSave) {
    els.btnDefaultsSave.addEventListener("click", () => saveDefaultModelsFromDrawer(false));
  }
  if (els.btnDefaultsReset) {
    els.btnDefaultsReset.addEventListener("click", () => saveDefaultModelsFromDrawer(true));
  }
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.defaultsOpen) {
      setDefaultsDrawerOpen(false);
    }
    if (ev.key === "Escape" && state.filesOpen) {
      setFilesDrawerOpen(false);
    }
  });

  if (els.btnPmReset) {
    els.btnPmReset.addEventListener("click", async () => {
      await fetch("/api/pm-chat/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({ project: state.projectId }),
      });
      fetchPmChat();
    });
  }
  if (els.pmSelProvider && els.pmSelModel && els.pmSelThinking) {
    [els.pmSelProvider, els.pmSelModel, els.pmSelThinking].forEach((el) => {
      el.addEventListener("change", () => {
        const prov = els.pmSelProvider.value;
        let mod = els.pmSelModel.value;
        let think = els.pmSelThinking.value;
        if (el === els.pmSelProvider) {
          const provModels = (state.modelCatalog && state.modelCatalog.providers && state.modelCatalog.providers[prov]) || [];
          if (provModels.length && !provModels.includes(mod)) mod = provModels[0];
        }
        think = clampThinkingLevel(getThinkingLevelsForModel(prov, mod), think);
        state.pmChatModel = { provider: prov, model: mod, thinking: think };
        syncPmModelSelectors();
      });
    });
  }

  if (els.mobileNav && els.appShell) {
    els.appShell.dataset.mobileView = "pipeline";
    els.mobileNav.querySelectorAll(".mobile-nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const view = btn.dataset.view;
        els.appShell.dataset.mobileView = view;
        els.mobileNav.querySelectorAll(".mobile-nav-btn").forEach((b) => b.classList.toggle("active", b === btn));
        if (view === "pm-chat") {
          els.inspector.classList.add("collapsed");
          setPmChatOpen(true);
        } else {
          setPmChatOpen(false);
          if (view !== "pipeline") {
            document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === view));
            document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${view}`));
            els.tabsBody.classList.remove("collapsed");
            els.inspector.classList.add("collapsed");
          }
        }
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
    });
  }

  if (els.btnOverseerClose) {
    els.btnOverseerClose.addEventListener("click", () => setOverseerDrawerOpen(false));
  }
  if (els.btnActivitySummary) {
    els.btnActivitySummary.addEventListener("click", () => setActivityDrawerOpen(!state.activityOpen));
  }
  if (els.btnActivityClose) {
    els.btnActivityClose.addEventListener("click", () => setActivityDrawerOpen(false));
  }
  if (els.btnActivityRefresh) {
    els.btnActivityRefresh.addEventListener("click", () => fetchActivitySummary());
  }

  if (els.pipelineViewSwitch) {
    els.pipelineViewSwitch.querySelectorAll(".view-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => setPipelineViewMode(btn.dataset.mode));
    });
  }
  document.querySelectorAll(".deleg-rail-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.delegRailTab = btn.dataset.rail;
      document.querySelectorAll(".deleg-rail-tab").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.data) renderDelegationView(state.data);
    });
  });
  if (els.btnOffice3dReset) {
    els.btnOffice3dReset.addEventListener("click", () => {
      if (state.office3d) state.office3d.resetCamera();
    });
  }
  if (els.btnOffice3dExpand) {
    els.btnOffice3dExpand.addEventListener("click", () => {
      state.glassHudHidden = !state.glassHudHidden;
      els.btnOffice3dExpand.textContent = state.glassHudHidden ? "◫ Show HUD" : "◫ Hide HUD";
      if (state.data) renderDelegationView(state.data);
    });
  }
  if (els.glassHudTabs) {
    els.glassHudTabs.querySelectorAll(".glass-hud-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.glassHudTab = btn.dataset.hudTab;
        state.glassHudCollapsed = false;
        if (state.data) renderDelegationView(state.data);
      });
    });
  }
  if (els.glassHudModelPill) {
    els.glassHudModelPill.addEventListener("click", () => {
      state.glassHudTab = state.glassHudTab === "models" ? "active" : "models";
      state.glassHudCollapsed = false;
      if (state.data) renderDelegationView(state.data);
    });
  }
  if (els.btnGlassHudCollapse) {
    els.btnGlassHudCollapse.addEventListener("click", () => {
      state.glassHudCollapsed = !state.glassHudCollapsed;
      if (state.data) renderDelegationView(state.data);
    });
  }

  window.addEventListener("office3d-ready", () => {
    if (state.pipelineViewMode === "delegation") {
      ensureOffice3D();
      if (state.data) renderDelegationView(state.data);
    }
  });

  if (els.dagColumns) {
    els.dagColumns.addEventListener("mouseleave", () => {
      if (state.hoveredId && state.data) {
        state.hoveredId = null;
        syncDagCardFocus(state.data);
        drawEdges(state.data);
      }
    });
  }

  window.addEventListener("resize", () => {
    if (state.data) drawEdges(state.data);
    if (state.office3d) state.office3d.resize();
  });

  if (window.innerWidth > 768 && state.pipelineViewMode === "delegation") {
    state.bottomCollapsed = true;
    if (els.tabsBody) els.tabsBody.classList.add("collapsed");
    if (els.btnToggleBottom) els.btnToggleBottom.textContent = "▴";
  }

  if (window.innerWidth <= 768 && els.inspector) {
    els.inspector.classList.add("collapsed");
  }

  // =========================================================================
  // Dedicated World Builder Pipeline Controller
  // =========================================================================

  function setActivePipeline(mode) {
    const next = mode === "world-builder" ? "world-builder" : "release";
    const changed = state.activePipeline !== next;
    state.activePipeline = next;
    if (changed || !state.data) resetWorldBuilder();
    if (els.appShell) els.appShell.dataset.pipeline = next;
    if (els.pipelineModeSwitch) {
      els.pipelineModeSwitch.querySelectorAll(".pipeline-mode-btn").forEach((btn) => {
        const active = btn.dataset.pipelineMode === next;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }
    if (next === "world-builder") {
      els.projectSubtitle.textContent = `World Builder · ${state.projectId || "Loading project…"}`;
      fetchWorldBuilderState();
    } else if (state.data) {
      if (state.data.project.id === state.projectId) renderAll();
      if (changed) fetchState();
    }
  }

  function setWbOutputTab(tab) {
    state.wbActiveTab = tab || "events";
    if (els.wbOutputTabs) {
      els.wbOutputTabs.querySelectorAll(".wb-tab-btn").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.wbTab === state.wbActiveTab);
      });
    }
    const panes = {
      events: els.wbPaneEvents,
      audits: els.wbPaneAudits,
      previews: els.wbPanePreviews,
      logs: els.wbPaneLogs,
    };
    Object.keys(panes).forEach((k) => {
      if (panes[k]) panes[k].classList.toggle("active", k === state.wbActiveTab);
    });
    if (state.wbActiveTab === "logs") fetchWorldBuilderLog();
  }

  function fmtWbCountdown(isoStr) {
    if (!isoStr) return "--:--";
    const target = Date.parse(isoStr);
    if (!Number.isFinite(target)) return "--:--";
    const diff = Math.max(0, Math.floor((target - Date.now()) / 1000));
    const m = Math.floor(diff / 60);
    const s = diff % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function setWbStatus(msg, isErr) {
    els.wbActionStatus.textContent = msg || "";
    els.wbActionStatus.classList.toggle("error", Boolean(isErr));
  }

  function resetWbLog(target = "lead") {
    ++state.wbLogFetchSeq;
    state.wbLogFetching = false;
    state.wbLogTarget = target;
    els.wbLogTarget.value = target;
    els.wbLogPre.textContent = state.wbData?.current_run ? "Loading log…" : "Select a run to inspect logs.";
  }

  // Invalidate reads and action callbacks synchronously, before the next view can accept clicks.
  function resetWorldBuilder(runId = null, error = "") {
    ++state.wbFetchSeq;
    state.wbFetching = false;
    state.wbSelectedRunId = runId;
    state.wbData = null;
    state.wbUpdatedAt = null;
    resetWbLog();
    if (els.lightboxImg.getAttribute("src")?.startsWith("/api/world-builder/")) closeLightbox();
    els.wbOverrideGuard.checked = false;
    setWbStatus(error, !!error);
    renderWorldBuilder();
    updateClock();
  }

  async function wbRequest(path, payload) {
    const res = await fetch(`/api/world-builder/${path}`, payload ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
      body: JSON.stringify(payload),
    } : { cache: "no-store" });
    const data = await res.json().catch(() => null);
    if (!res.ok || data?.ok !== true) throw new Error(data?.error || `Invalid response (HTTP ${res.status})`);
    return data;
  }

  async function fetchWorldBuilderState(background = false) {
    const project = state.projectId;
    const run = state.wbSelectedRunId;
    if (state.activePipeline !== "world-builder" || !project || state.data?.project.id !== project ||
        state.wbPendingProjects.has(project) || (background && (state.wbFetching || document.hidden))) return;
    const seq = ++state.wbFetchSeq;
    state.wbFetching = true;
    try {
      const data = await wbRequest(`state${buildQuery({ project, run })}`);
      if (seq !== state.wbFetchSeq) return;
      const cur = data.current_run;
      if (data.project?.id !== project || (run && cur?.run_id !== run) ||
          (cur && (typeof cur.run_id !== "string" || !cur.run_id.trim()))) {
        throw new Error("Selected project or run unavailable. Refresh or show the latest run.");
      }
      if (!data.config || typeof data.guard?.allowed !== "boolean" || typeof data.is_running !== "boolean" ||
          data.is_running !== Boolean(data.active_run_id) || !("current_run" in data)) {
        throw new Error("Incomplete World Builder state.");
      }
      const previous = state.wbData;
      state.wbData = data;
      if (cur?.run_id !== previous?.current_run?.run_id) {
        resetWbLog();
        if (els.lightboxImg.getAttribute("src")?.startsWith("/api/world-builder/")) closeLightbox();
      }
      if (previous?.guard.next_tag !== data.guard.next_tag || previous?.guard.base_sha !== data.guard.base_sha ||
          !data.guard.can_override || data.is_running) {
        els.wbOverrideGuard.checked = false;
      }
      if (!previous && els.wbActionStatus.classList.contains("error")) setWbStatus("");
      state.wbUpdatedAt = Date.now();
      renderWorldBuilder();
      updateClock();
      if (state.wbActiveTab === "logs") fetchWorldBuilderLog(true);
    } catch (err) {
      if (seq === state.wbFetchSeq) resetWorldBuilder(run, `World Builder unavailable: ${err.message}`);
    } finally {
      if (seq === state.wbFetchSeq) state.wbFetching = false;
    }
  }

  async function fetchWorldBuilderLog(background = false) {
    const run = state.wbData?.current_run?.run_id;
    if (!run || state.activePipeline !== "world-builder" || (background && state.wbLogFetching)) return;
    const seq = ++state.wbLogFetchSeq;
    const target = state.wbLogTarget;
    state.wbLogFetching = true;
    try {
      const data = await wbRequest(`log${buildQuery({ project: state.projectId, run, target })}`);
      if (seq !== state.wbLogFetchSeq) return;
      if (data.target && data.target !== target) throw new Error("Unexpected log target.");
      els.wbLogPre.textContent = data.exists ? (data.content || "(empty log)") : `No log file yet for ${target}.`;
    } catch (err) {
      if (seq === state.wbLogFetchSeq) els.wbLogPre.textContent = `Log error: ${err.message}`;
    } finally {
      if (seq === state.wbLogFetchSeq) state.wbLogFetching = false;
    }
  }

  function wbWorkerCap(cfg) {
    return Math.min(8, Math.max(1, Math.floor(Number(cfg.max_workers_cap) || 1)));
  }

  function wbActions() {
    const data = state.wbData;
    if (!data || state.activePipeline !== "world-builder" || data.project.id !== state.projectId ||
        state.wbPendingProjects.has(state.projectId)) return {};
    const { current_run: cur, guard, active_run_id: active } = data;
    const running = active && active === cur?.run_id && cur.status === "running";
    const finished = !active && ["completed", "failed", "stopped"].includes(cur?.status);
    return {
      start: !active && cur?.status !== "running" && (guard.allowed || (guard.can_override === true && els.wbOverrideGuard.checked)),
      "wrap-up": running,
      stop: running,
      "draft-pr": finished && cur.status === "completed" && cur.local_tag_created === true && !cur.draft_pr_url,
      cleanup: finished && cur.worktree_exists === true && !!cur.worktree_path,
    };
  }

  async function postWorldBuilderAction(action, pendingLabel) {
    if (!wbActions()[action]) return;
    const project = state.projectId;
    const snapshot = state.wbData;
    const cur = snapshot.current_run;
    const payload = { project };
    if (action === "start") {
      payload.duration_sec = Number(els.wbDurationSelect.value);
      payload.max_workers = Number(els.wbMaxWorkers.value);
      if (!Number.isInteger(payload.max_workers) || payload.max_workers < 1 || payload.max_workers > wbWorkerCap(snapshot.config)) {
        setWbStatus("Choose a valid worker limit.", true);
        return;
      }
      payload.focus_brief = els.wbFocusBrief.value;
      payload.include_perf_audit = els.wbIncludePerf.checked;
      payload.override_guard = snapshot.guard.can_override === true && els.wbOverrideGuard.checked;
    } else {
      payload.run_id = action === "stop" || action === "wrap-up" ? snapshot.active_run_id : cur.run_id;
      if (action === "stop") payload.skip_audits = false;
      const target = `${project} · ${cur.run_id}`;
      if (action === "draft-pr" && !window.confirm(`${target}\nPush ${cur.branch || cur.tag} to origin and publish the report in a draft PR?`)) return;
      if (action === "cleanup" && !window.confirm(`${target}\nForce-remove ${cur.worktree_path}? Uncommitted changes and worktree previews will be lost. This cannot be undone.`)) return;
    }
    if (snapshot !== state.wbData || !wbActions()[action]) return;
    const seq = ++state.wbFetchSeq;
    state.wbFetching = false;
    state.wbPendingProjects.add(project);
    setWbStatus(pendingLabel);
    renderWorldBuilder();
    let result;
    try {
      result = await wbRequest(action, payload);
      if (action === "start" && !result.run?.run_id) throw new Error("Missing started run ID.");
      if (payload.run_id && result.run && result.run.run_id !== payload.run_id) {
        throw new Error("Unexpected run in action response.");
      }
    } catch (err) {
      if (seq === state.wbFetchSeq) resetWorldBuilder(state.wbSelectedRunId, `Action failed: ${err.message}`);
      return;
    } finally {
      state.wbPendingProjects.delete(project);
      // Switching away and back while a POST was pending deferred the new view's first read.
      if (project === state.projectId && seq !== state.wbFetchSeq && !state.wbData && !els.wbActionStatus.textContent) {
        fetchWorldBuilderState();
      }
    }
    if (seq !== state.wbFetchSeq) return;
    resetWorldBuilder(action === "start" ? result.run.run_id : state.wbSelectedRunId);
    setWbStatus(result.url ? `Draft PR created: ${result.url}` : "Done.");
    fetchWorldBuilderState();
  }

  function renderWorldBuilder() {
    const data = state.wbData || {};
    const actions = wbActions();
    const guard = data.guard || {};
    const cfg = data.config || {};
    const cur = data.current_run || null;
    const isRunning = Boolean(data.is_running);
    const workerCap = wbWorkerCap(cfg);
    if (els.wbMaxWorkers.options.length !== (state.wbData ? workerCap : 0)) {
      const value = Number(els.wbMaxWorkers.value) || workerCap;
      els.wbMaxWorkers.innerHTML = state.wbData ? Array.from({ length: workerCap }, (_, i) =>
        `<option value="${i + 1}">Up to ${i + 1} worker${i ? "s" : ""}</option>`).join("") : "";
      if (state.wbData) els.wbMaxWorkers.value = String(Math.min(value, workerCap));
    }
    els.wbMaxWorkers.disabled = !state.wbData || isRunning;
    els.btnWbLatest.disabled = !!state.wbData && state.wbPendingProjects.has(state.projectId);
    if (els.wbLiveDot) {
      els.wbLiveDot.classList.toggle("running", isRunning);
    }
    if (els.wbNextTag) {
      els.wbNextTag.textContent = guard.next_tag || "—";
    }
    if (els.wbConfigSource) {
      els.wbConfigSource.textContent = state.wbData ? cfg.config_source || "auto-detected" : "—";
    }
    if (els.wbModelNote) {
      els.wbModelNote.innerHTML = state.wbData ? `Lead: <strong>${esc(cfg.provider || "openai-codex")}/${esc(cfg.model || "gpt-6.3-astra")}</strong> · Workers: auto-managed (cap 1–${workerCap} · max ${esc(cfg.blender_max_concurrent || 4)} CPU Blender · serialized UE5 import)` : "";
    }

    // Guard banner
    if (els.wbGuardBox) {
      els.wbGuardBox.classList.remove("ok", "warn", "blocked");
      if (!state.wbData) {
        els.wbGuardBox.innerHTML = "Launch disabled until repository checks succeed.";
      } else if (isRunning) {
        els.wbGuardBox.innerHTML = `Active run: <strong>${esc(data.active_run_id)}</strong>${cur?.run_id !== data.active_run_id ? " · Select this run to control it." : ""}`;
      } else if (guard.allowed) {
        els.wbGuardBox.classList.add("ok");
        els.wbGuardBox.innerHTML = `<strong>Ready on clean ${esc(guard.base_branch || "main")}</strong> (${esc(guard.base_version || "v0.0.0")}) → next world-build: <code>${esc(guard.next_tag || "")}</code>`;
      } else if (guard.can_override) {
        els.wbGuardBox.classList.add("warn");
        els.wbGuardBox.innerHTML = `<strong>In-Development Guard Active:</strong><br/>${(guard.reasons || []).map((r) => `• ${esc(r)}`).join("<br/>")}`;
      } else {
        els.wbGuardBox.classList.add("blocked");
        els.wbGuardBox.innerHTML = `<strong>Launch Blocked:</strong><br/>${(guard.reasons || []).map((r) => `• ${esc(r)}`).join("<br/>")}`;
      }
    }
    if (els.wbOverrideWrap) {
      els.wbOverrideWrap.style.display = guard.can_override && !isRunning ? "flex" : "none";
    }
    els.btnWbStop.disabled = !actions.stop;
    els.btnWbWrapUp.disabled = !actions["wrap-up"];
    if (els.btnWbStart) {
      els.btnWbStart.style.display = isRunning ? "none" : "inline-flex";
      els.btnWbStart.disabled = !actions.start;
    }
    if (els.wbActiveControls) {
      els.wbActiveControls.style.display = actions.stop ? "grid" : "none";
    }

    // Scope allow/deny chips
    if (els.wbScopeLists) {
      const allowChips = (cfg.allow_paths || []).map((p) => `<span class="wb-chip allow">${esc(p)}</span>`).join("");
      const denyChips = (cfg.deny_paths || []).map((p) => `<span class="wb-chip deny">${esc(p)}</span>`).join("");
      els.wbScopeLists.innerHTML = `
        <div><strong>Allowed World Paths</strong><div class="wb-scope-chips">${allowChips}</div></div>
        <div><strong>Hard-Denied Paths</strong><div class="wb-scope-chips">${denyChips}</div></div>
      `;
    }

    // History list
    const runs = data.runs || [];
    if (els.wbHistoryCount) els.wbHistoryCount.textContent = `${runs.length} run${runs.length === 1 ? "" : "s"}`;
    if (els.wbHistoryList) {
      if (!runs.length) {
        els.wbHistoryList.innerHTML = state.wbData ? `<div class="wb-empty">No World Builder runs yet.</div>` : "";
      } else {
        els.wbHistoryList.innerHTML = runs
          .map((r) => {
            const active = cur && cur.run_id === r.run_id;
            return `<button type="button" class="wb-history-item ${active ? "active" : ""}" data-wb-run="${esc(r.run_id)}">
              <div>
                <div><strong>${esc(r.tag)}</strong></div>
                <div class="wb-muted">${esc((r.started_at || "").replace("T", " ").replace("Z", " UTC"))}</div>
              </div>
              <span class="wb-badge ${esc(r.status)}">${esc(r.status)}</span>
            </button>`;
          })
          .join("");
        els.wbHistoryList.querySelectorAll("[data-wb-run]").forEach((btn) => {
          btn.addEventListener("click", () => {
            if (data.project.id !== state.projectId || state.wbPendingProjects.has(state.projectId)) return;
            resetWorldBuilder(btn.dataset.wbRun);
            fetchWorldBuilderState();
          });
        });
      }
    }

    // Main status header
    if (els.wbStatusHeader) {
      if (!state.wbData) {
        els.wbStatusHeader.innerHTML = `<div class="wb-empty">${esc(els.wbActionStatus.textContent || "Loading World Builder…")}</div>`;
      } else if (!cur) {
        els.wbStatusHeader.innerHTML = `<div class="wb-empty">Select a past run or launch a new World Builder session.</div>`;
      } else {
        const delta = data.asset_delta || {};
        const softLeft = cur.status === "running" ? fmtWbCountdown(cur.soft_deadline_at) : "00:00";
        const hardLeft = cur.status === "running" ? fmtWbCountdown(cur.hard_deadline_at) : "00:00";
        const prLink = cur.draft_pr_url
          ? `<a href="${esc(cur.draft_pr_url)}" target="_blank" rel="noopener noreferrer" class="wb-tag-pill">Draft PR ↗</a>`
          : "";
        els.wbStatusHeader.innerHTML = `
          <div class="wb-status-row">
            <div>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <h2 style="margin:0;font-size:16px;">${esc(cur.tag)}</h2>
                <span class="wb-badge ${esc(cur.status)}">${esc(cur.status)}</span>
                ${cur.status === "running" && cur.phase ? `<span class="wb-muted">${esc(cur.phase)}</span>` : ""}
                ${cur.local_tag_created ? `<span class="wb-badge passed">Tagged Locally</span>` : ""}
                ${prLink}
              </div>
              <div class="wb-muted" style="margin-top:4px;">
                Run: <code>${esc(cur.run_id)}</code> · Base: <code>${esc(cur.base_version)}</code> · Worktree: <code>${esc(cur.worktree_path || "")}</code> ${cur.worktree_exists ? "" : "(cleaned)"}
              </div>
            </div>
            ${cur.status === "failed" ? `<div class="wb-failure" role="alert"><strong>Run failed:</strong> ${esc(cur.error || cur.failure_reason || "Check events, audits and logs for details.")}</div>` : ""}
            <div class="wb-status-metrics">
              <div class="wb-metric-box"><div class="wb-metric-label">Soft Wrap-Up</div><div class="wb-metric-val">${esc(softLeft)}</div></div>
              <div class="wb-metric-box"><div class="wb-metric-label">Hard Cutoff</div><div class="wb-metric-val">${esc(hardLeft)}</div></div>
              <div class="wb-metric-box"><div class="wb-metric-label">Files Changed</div><div class="wb-metric-val">${esc(delta.total_changed ?? 0)}</div></div>
              <div class="wb-metric-box"><div class="wb-metric-label">Commits</div><div class="wb-metric-val">${esc((delta.commits || []).length)}</div></div>
            </div>
          </div>
        `;
      }
    }

    // Post-run buttons
    els.btnWbDraftPr.style.display = actions["draft-pr"] ? "inline-flex" : "none";
    els.btnWbDraftPr.disabled = !actions["draft-pr"];
    els.btnWbCleanup.style.display = actions.cleanup ? "inline-flex" : "none";
    els.btnWbCleanup.disabled = !actions.cleanup;

    // Workers grid (cap 1..8, only displays spawned workers)
    const workersObj = (cur && cur.workers) || {};
    const workerIds = Object.keys(workersObj);
    const activeCount = workerIds.filter((id) => workersObj[id].status === "running").length;
    const cap = state.wbData ? Math.min(cur?.max_workers || workerCap, 8) : "—";
    if (els.wbWorkersSubtitle) {
      els.wbWorkersSubtitle.textContent = `(${activeCount} active · ${workerIds.length} spawned · cap ${cap})`;
    }
    const violations = (cur && cur.scope_violations) || [];
    if (els.wbScopeAlertBadge) {
      els.wbScopeAlertBadge.style.display = violations.length ? "inline-flex" : "none";
      els.wbScopeAlertBadge.textContent = `⚠ ${violations.length} Scope Violation${violations.length === 1 ? "" : "s"}`;
    }
    if (els.wbWorkersGrid) {
      if (!workerIds.length) {
        els.wbWorkersGrid.innerHTML = `<div class="wb-empty">No workers dispatched yet. The Lead spawns only as many isolated worktree workers as needed (up to cap ${esc(cap)}).</div>`;
      } else {
        els.wbWorkersGrid.innerHTML = workerIds
          .map((wid) => {
            const w = workersObj[wid];
            const leases = (w.leases || []).join(", ");
            return `<button type="button" class="wb-worker-card" data-wb-worker-log="${esc(wid)}">
              <div class="wb-worker-head">
                <span class="wb-worker-id">${esc(wid)}</span>
                <span class="wb-badge ${esc(w.status)}">${esc(w.status)}</span>
              </div>
              <div class="wb-worker-title">${esc(w.title || wid)}</div>
              <div class="wb-worker-leases">${esc(leases)}</div>
              <span>View worker log →</span>
            </button>`;
          })
          .join("");
        els.wbWorkersGrid.querySelectorAll("[data-wb-worker-log]").forEach((card) => {
          card.addEventListener("click", () => {
            if (data !== state.wbData) return;
            resetWbLog(`worker:${card.dataset.wbWorkerLog}`);
            setWbOutputTab("logs");
          });
        });
      }
    }

    // Update log target dropdown options
    if (els.wbLogTarget) {
      const audits = Array.isArray(data.log_targets) ? data.log_targets.filter((t) =>
        typeof t === "string" && /^audit:[\w.-]+$/.test(t)) : ["audit:ue-import", "audit:validators-pycompile",
        "audit:autofix", "audit:code-review", "audit:art-audit", "audit:perf-profile", "audit:perf-audit"];
      const targets = ["lead", ...workerIds.map((id) => `worker:${id}`), ...new Set(audits)];
      if (!targets.includes(state.wbLogTarget)) resetWbLog();
      els.wbLogTarget.innerHTML = targets.map((target) => {
        const label = target === "lead" ? "Lead World Builder (lead.log)" : target.replace("worker:", "Worker: ").replace("audit:", "Audit: ");
        return `<option value="${esc(target)}">${esc(label)}</option>`;
      }).join("");
      els.wbLogTarget.value = state.wbLogTarget;
      els.wbLogTarget.disabled = els.btnWbRefreshLog.disabled = !cur;
    }

    // Events pane
    if (els.wbPaneEvents) {
      const evs = (data.events || []).slice().reverse();
      if (!evs.length) {
        els.wbPaneEvents.innerHTML = `<div class="wb-empty">No events recorded yet.</div>`;
      } else {
        els.wbPaneEvents.innerHTML = evs
          .map((e) => {
            const isViol = e.type === "scope_violation";
            const t = (e.ts || "").slice(11, 19);
            return `<div class="wb-event-row ${isViol ? "violation" : ""}">
              <span class="wb-event-ts">${esc(t)}</span>
              <span class="wb-event-type">${esc(e.type)}</span>
              <span>${esc(e.message || "")}</span>
            </div>`;
          })
          .join("");
      }
    }

    // Audits & Report pane
    if (els.wbPaneAudits) {
      const audits = (cur && cur.audits) || {};
      const order = [
        ["scope_diff", "1. Scope & Diff Audit"],
        ["ue_import", "2. UE5 Headless Import"],
        ["validators", "3. Deterministic Validators"],
        ["autofix", "3b. Bounded Auto-Fix (max 1)"],
        ["code_review", "4. Scoped Code Review"],
        ["art_audit", "5. Art Auditor"],
        ["perf_audit", "6. Package + Playtest + Perf"],
      ];
      const auditCards = order
        .map(([k, label]) => {
          const a = audits[k] || { status: "pending", summary: "" };
          return `<div class="wb-audit-card">
            <div class="wb-worker-head"><strong>${esc(label)}</strong><span class="wb-badge ${esc(a.status)}">${esc(a.status)}</span></div>
            <div class="wb-muted">${esc(a.summary || "Waiting")}</div>
          </div>`;
        })
        .join("");
      const reportText = data.report_md || (cur?.status === "failed"
        ? "No report available for this failed run. See events and logs."
        : "Report will be generated once the run finishes post-run audits.");
      els.wbPaneAudits.innerHTML = `
        <div class="wb-audit-grid">${auditCards}</div>
        <pre class="wb-report-pre">${esc(reportText)}</pre>
      `;
    }

    // Previews pane
    if (els.wbPanePreviews) {
      const previews = data.previews || [];
      if (!previews.length || !cur) {
        els.wbPanePreviews.innerHTML = `<div class="wb-empty">No visual preview contact sheets found in worktree Saved/Previews/ yet.</div>`;
      } else {
        els.wbPanePreviews.innerHTML = `<div class="wb-previews-grid">${previews
          .map((p) => {
            const url = `/api/world-builder/preview?project=${encodeURIComponent(state.projectId || "")}&run=${encodeURIComponent(cur.run_id)}&path=${encodeURIComponent(p.path)}`;
            return `<div class="wb-preview-card" data-wb-preview-url="${esc(url)}" data-wb-preview-cap="${esc(p.path)}">
              <img src="${esc(url)}" alt="${esc(p.name)}" loading="lazy" />
              <div class="wb-preview-caption" title="${esc(p.path)}">${esc(p.path)}</div>
            </div>`;
          })
          .join("")}</div>`;
        els.wbPanePreviews.querySelectorAll("[data-wb-preview-url]").forEach((card) => {
          card.addEventListener("click", () => {
            if (data === state.wbData) openLightbox(card.dataset.wbPreviewUrl, card.dataset.wbPreviewCap);
          });
        });
      }
    }
  }

  if (els.pipelineModeSwitch) {
    els.pipelineModeSwitch.querySelectorAll(".pipeline-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => setActivePipeline(btn.dataset.pipelineMode));
    });
  }
  if (els.wbOutputTabs) {
    els.wbOutputTabs.querySelectorAll(".wb-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => setWbOutputTab(btn.dataset.wbTab));
    });
  }
  if (els.wbOverrideGuard) {
    els.wbOverrideGuard.addEventListener("change", () => renderWorldBuilder());
  }
  els.btnWbLatest.addEventListener("click", () => {
    resetWorldBuilder();
    fetchWorldBuilderState();
  });
  els.btnWbStart.addEventListener("click", () => postWorldBuilderAction("start", "Launching World Builder…"));
  els.btnWbWrapUp.addEventListener("click", () => postWorldBuilderAction("wrap-up", "Triggering soft wrap-up…"));
  els.btnWbStop.addEventListener("click", () => postWorldBuilderAction("stop", "Hard-stopping build and starting audits…"));
  els.btnWbDraftPr.addEventListener("click", () => postWorldBuilderAction("draft-pr", "Pushing branch and creating draft PR…"));
  els.btnWbCleanup.addEventListener("click", () => postWorldBuilderAction("cleanup", "Removing isolated worktree…"));
  if (els.wbLogTarget) {
    els.wbLogTarget.addEventListener("change", () => {
      resetWbLog(els.wbLogTarget.value);
      fetchWorldBuilderLog();
    });
  }
  if (els.btnWbRefreshLog) {
    els.btnWbRefreshLog.addEventListener("click", () => fetchWorldBuilderLog());
  }

  setActivePipeline(state.activePipeline);

  Promise.all([fetchModels(), fetchState()]).then(() => {
    fetchGithubPrs(true);
    fetchUsage(true);
  });
  setInterval(() => {
    updateClock();
    if (state.autoRefresh) {
      if (state.activePipeline === "world-builder") {
        fetchWorldBuilderState(true);
      } else {
        fetchState({ background: true });
      }
    }
  }, 3000);
  setInterval(() => {
    if (state.autoRefresh) fetchGithubPrs(false);
  }, 30000);
  setInterval(() => {
    if (state.autoRefresh) fetchUsage(false);
  }, 15000);
  setInterval(updateClock, 1000);
})();
