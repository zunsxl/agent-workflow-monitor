(() => {
  const DEFAULT_THINKING_LEVELS = ["low", "medium", "high", "xhigh", "persistent"];
  const MAX_PLAN_BYTES = 1048576; // 1 MiB
  const DEFAULT_STAGES = [
    { id: "codex-persistent-exec", index: 1, name: "Codex Persistent Exec", short_name: "Codex Exec", skill: "/skill:codex-persistent-exec", kind: "codex" },
    { id: "orchestrator", index: 2, name: "Orchestrator", short_name: "Orchestrator", skill: "Supervises Gates, Art, Code, Remediation & Release", kind: "orchestrator", role_key: null },
    { id: "quality-gates", index: 3, name: "Deterministic Quality Gates", short_name: "Quality Gates", skill: "quality-gates/run_gates.py", kind: "gates" },
    { id: "art-reviewer", index: 4, name: "Art Reviewer", short_name: "Art Reviewer", skill: "pi-profile art-reviewer", kind: "review", role_key: "art-reviewer" },
    { id: "code-review", index: 5, name: "Code Review", short_name: "Code Review", skill: "pi-profile code-reviewer", kind: "review", role_key: "code-reviewer" },
    { id: "release", index: 6, name: "Release", short_name: "Release", skill: "Merge PR, Build & GitHub Release", kind: "release", role_key: "release" },
  ];

  const state = {
    active: false,
    host: null,
    project: null,
    modelCatalog: null,
    data: null,
    loading: false,
    busy: false,
    fetchSeq: 0,
    selectedStageId: "codex-persistent-exec",
    selectedRemediationId: "",
    outputTab: "log", // "log" | "report" | "plan" | "remediations" | "history"
    followActive: true,
    lastRenderedKey: "",
    feedback: "",
    feedbackKind: "",
    drafts: {},
    stageModelDrafts: {},
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtDuration(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "--";
    const total = Math.max(0, Math.floor(Number(sec)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}h ${m}m ${s}s`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
  }

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (!Number.isFinite(b) || b <= 0) return "0 B";
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  }

  function getRoot() {
    return document.getElementById("persistence-workspace");
  }

  function getActiveProject() {
    return state.project || (state.host && state.host.getProject ? state.host.getProject() : null);
  }

  function getProjectId() {
    const p = getActiveProject();
    return (p && p.id) || "";
  }

  function getDraft(projectId) {
    const key = projectId || "__default__";
    if (!state.drafts[key]) {
      const cfg = (state.data && state.data.config) || {};
      state.drafts[key] = {
        planFileName: "",
        planContent: "",
        planSize: 0,
        threads: cfg.default_threads || 6,
        touched: false,
      };
    }
    return state.drafts[key];
  }

  function getCatalog() {
    return state.modelCatalog || (state.host && state.host.getModelCatalog ? state.host.getModelCatalog() : null) || {};
  }

  function getStageDefaultRouting(stageId) {
    if (stageId === "orchestrator") {
      return { provider: "", model: "", thinking: "" };
    }
    const cfg = (state.data && state.data.config) || {};
    const roleModels = cfg.role_models || {};
    const catalog = getCatalog();
    const catDefaults = catalog.defaults || {};
    const roleKey =
      stageId === "quality-gates"
        ? "remediation"
        : stageId === "art-reviewer"
          ? "art-reviewer"
          : stageId === "release"
            ? "release"
            : "code-reviewer";
    const fallback =
      stageId === "quality-gates"
        ? { provider: "openai-codex", model: "gpt-6.3-astra", thinking: "persistent" }
        : { provider: "antigravity", model: "gemini-4-neon", thinking: "high" };
    const fromRole = roleModels[roleKey] || catDefaults[roleKey] || fallback;
    return {
      provider: fromRole.provider || fallback.provider,
      model: fromRole.model || fallback.model,
      thinking: fromRole.thinking || fallback.thinking,
    };
  }

  function getRemediationProviderForStage(stageId) {
    if (stageId === "quality-gates") {
      const ov = state.data && state.data.stage_overrides && state.data.stage_overrides["quality-gates"];
      if (ov && ov.provider) return ov.provider;
    }
    const cfg = (state.data && state.data.config) || {};
    const remRole = cfg.role_models && cfg.role_models.remediation;
    if (remRole && remRole.provider) return remRole.provider;
    const cat = getCatalog();
    if (cat && cat.defaults && cat.defaults.remediation && cat.defaults.remediation.provider) {
      return cat.defaults.remediation.provider;
    }
    return "openai-codex";
  }

  function getStageSelectedRouting(stageId, rec) {
    if (stageId === "codex-persistent-exec") {
      return { provider: "openai-codex", model: "gpt-6.3-astra", thinking: "persistent" };
    }
    if (stageId === "orchestrator") {
      return { provider: "", model: "", thinking: "" };
    }
    const pid = getProjectId() || "__default__";
    const localMap = state.stageModelDrafts[pid] || {};
    if (localMap[stageId]) {
      return { ...localMap[stageId] };
    }
    const serverOv = state.data && state.data.stage_overrides && state.data.stage_overrides[stageId];
    const base = getStageDefaultRouting(stageId);
    return {
      provider: (serverOv && serverOv.provider) || (rec && rec.provider) || base.provider,
      model: (serverOv && serverOv.model) || (rec && rec.model) || base.model,
      thinking: (serverOv && serverOv.thinking) || (rec && rec.thinking) || base.thinking,
    };
  }

  function buildStageModelOptions(stageId, current) {
    const catalog = getCatalog();
    const providersObj = (catalog && catalog.providers) || {};
    let providerNames = Object.keys(providersObj);
    if (!providerNames.length) {
      providerNames = Array.from(new Set([current.provider, "openai-codex", "antigravity"].filter(Boolean)));
    }
    let provider = current.provider;
    if (!provider || !providerNames.includes(provider)) {
      provider = providerNames[0] || "antigravity";
    }

    let modelsForProv = Array.isArray(providersObj[provider]) ? [...providersObj[provider]] : [];
    if (!modelsForProv.length) {
      modelsForProv = [current.model || "gemini-4-neon"];
    }
    let model = current.model;
    if (!model || !modelsForProv.includes(model)) {
      model = modelsForProv[0];
    }

    const perModelMap = (catalog && catalog.model_thinking_levels) || {};
    let thinkingLevels =
      perModelMap[`${provider}/${model}`] ||
      (Array.isArray(catalog.thinking_levels) && catalog.thinking_levels.length
        ? catalog.thinking_levels
        : DEFAULT_THINKING_LEVELS);
    if (!Array.isArray(thinkingLevels) || !thinkingLevels.length) {
      thinkingLevels = DEFAULT_THINKING_LEVELS;
    }

    let thinking = current.thinking;
    if (!thinking || !thinkingLevels.includes(thinking)) {
      thinking = thinkingLevels.includes("high") ? "high" : thinkingLevels[0];
    }

    return {
      providerNames,
      modelsForProv,
      thinkingLevels,
      selected: { provider, model, thinking },
    };
  }

  function getStageSpecs() {
    if (state.data && state.data.pipeline && Array.isArray(state.data.pipeline.stages) && state.data.pipeline.stages.length) {
      return state.data.pipeline.stages;
    }
    return DEFAULT_STAGES;
  }

  function getStageRecord(stageId) {
    if (state.data && state.data.stages && state.data.stages[stageId]) {
      return state.data.stages[stageId];
    }
    if (stageId === "codex-persistent-exec" && state.data && state.data.stage1) {
      return state.data.stage1;
    }
    const spec = DEFAULT_STAGES.find((s) => s.id === stageId) || DEFAULT_STAGES[0];
    return { stage_id: spec.id, index: spec.index, name: spec.name, status: "idle", verdict: "", attempt: 0, runs: [] };
  }

  function isAnyStageRunning() {
    const stages = (state.data && state.data.stages) || {};
    for (const rec of Object.values(stages)) {
      if (rec && (rec.status === "running" || rec.status === "post_processing")) return true;
    }
    const s1 = state.data && state.data.stage1;
    if (s1 && (s1.status === "running" || s1.status === "post_processing")) return true;
    const rems = (state.data && state.data.remediations) || [];
    return rems.some((r) => r && r.status === "running");
  }

  function canResumeStageRecord(stageId, rec) {
    if (!rec) return false;
    const hasPrior =
      Boolean(rec.attempt && rec.attempt > 0) ||
      Boolean(rec.run_id) ||
      (rec.status && rec.status !== "idle");
    if (stageId === "codex-persistent-exec") {
      return hasPrior && Boolean(rec.plan_filename || rec.plan_path || rec.prompt);
    }
    return hasPrior;
  }

  function isEditingForm(root) {
    if (!root || !document.activeElement) return false;
    const active = document.activeElement;
    const tag = (active.tagName || "").toUpperCase();
    if (tag !== "TEXTAREA" && tag !== "INPUT" && tag !== "SELECT") return false;
    let cur = active;
    while (cur) {
      if (cur === root) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function statusBadgeMeta(status, verdict) {
    const s = String(status || "idle").toLowerCase();
    const v = String(verdict || "").toUpperCase();
    if (s === "running") return { cls: "running", label: "Running" };
    if (s === "post_processing") return { cls: "running", label: "Creating PR…" };
    if (s === "completed") return { cls: "completed", label: v === "SKIP" || v === "SKIPPED" ? "Skipped" : "Passed" };
    if (s === "timeout") return { cls: "ready", label: "Timed Out" };
    if (s === "stopped") return { cls: "blocked", label: "Stopped" };
    if (s === "failed") return { cls: "failed", label: "Failed" };
    return { cls: "idle", label: "Idle" };
  }

  function setFeedback(msg, kind = "") {
    state.feedback = msg || "";
    state.feedbackKind = kind || "";
  }

  function detectActiveRunningStageId(data) {
    if (!data || !data.stages) return "";
    // Prefer leaf stage currently executing over Stage 2 supervisor wrapper
    const leafOrder = ["codex-persistent-exec", "quality-gates", "art-reviewer", "code-review", "release"];
    for (const sid of leafOrder) {
      const rec = data.stages[sid];
      if (rec && (rec.status === "running" || rec.status === "post_processing")) {
        return sid;
      }
    }
    const orch = data.stages.orchestrator;
    if (orch && orch.status === "running") {
      return "orchestrator";
    }
    return "";
  }

  async function fetchState({ background = false } = {}) {
    if (!state.active) return;
    const projectId = getProjectId();
    const seq = ++state.fetchSeq;
    if (!background) state.loading = true;
    try {
      const params = [];
      if (projectId) params.push(`project=${encodeURIComponent(projectId)}`);
      params.push("tail=220");
      if (state.selectedStageId) params.push(`stage=${encodeURIComponent(state.selectedStageId)}`);
      if (state.selectedRemediationId) params.push(`remediation=${encodeURIComponent(state.selectedRemediationId)}`);
      const qs = `?${params.join("&")}`;
      const res = await fetch(`/api/persistence/state${qs}`, { cache: "no-store" });
      if (seq !== state.fetchSeq) return;
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        if (!background) setFeedback(errData.error || `Failed to load Persistence state (HTTP ${res.status})`, "err");
        return;
      }
      const data = await res.json();
      if (seq !== state.fetchSeq) return;
      state.data = data;
      if (data && data.project && data.project.id) {
        state.project = data.project;
      }

      // Follow active stage automatically when enabled and a new stage starts running
      if (state.followActive) {
        const activeSid = detectActiveRunningStageId(data);
        if (activeSid && activeSid !== state.selectedStageId) {
          state.selectedStageId = activeSid;
          // Re-fetch once so the newly followed stage's logs are hydrated immediately
          if (background) {
            fetchState({ background: false });
            return;
          }
        }
      }

      const pid = (data.project && data.project.id) || projectId;
      const draft = getDraft(pid);
      const s1 = (data.stages && data.stages["codex-persistent-exec"]) || data.stage1;
      if (!draft.touched && s1 && s1.threads) {
        draft.threads = s1.threads;
      }
    } catch (err) {
      if (seq !== state.fetchSeq) return;
      if (!background) setFeedback(`Connection error: ${err.message}`, "err");
    } finally {
      if (seq === state.fetchSeq) {
        state.loading = false;
        updateView({ preserveForm: background });
      }
    }
  }

  async function postAction(endpoint, body) {
    const csrf = (state.host && state.host.csrfToken) || "";
    const res = await fetch(endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
      },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  async function loadPlanFile(file) {
    if (!file) return;
    if (file.size > MAX_PLAN_BYTES) {
      setFeedback(`File too large (${fmtBytes(file.size)}). Maximum plan size is 1 MB.`, "err");
      render();
      return;
    }
    try {
      const content = await file.text();
      if (!String(content || "").trim()) {
        setFeedback(`Selected file "${file.name}" is empty.`, "err");
        render();
        return;
      }
      const d = getDraft(getProjectId());
      d.planFileName = file.name || "plan.md";
      d.planContent = content;
      d.planSize = file.size || content.length;
      d.touched = true;
      setFeedback(`Loaded ${d.planFileName} (${fmtBytes(d.planSize)}).`, "ok");
    } catch (err) {
      setFeedback(`Failed to read plan file: ${err.message}`, "err");
    }
    render();
  }

  async function handleSaveStageOverride(stageId, routing) {
    const projectId = getProjectId();
    const pidKey = projectId || "__default__";
    if (!state.stageModelDrafts[pidKey]) state.stageModelDrafts[pidKey] = {};
    state.stageModelDrafts[pidKey][stageId] = { ...routing };
    render();
    try {
      const { ok, status, data } = await postAction("/api/persistence/stage/override", {
        project: projectId,
        stage_id: stageId,
        provider: routing.provider,
        model: routing.model,
        thinking: routing.thinking,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to save stage model (HTTP ${status})`, "err");
      } else if (data.state) {
        state.data = data.state;
        delete state.stageModelDrafts[pidKey][stageId];
      }
    } catch (err) {
      setFeedback(`Model override error: ${err.message}`, "err");
    }
    render();
  }

  async function handleClearStageOverride(stageId) {
    const projectId = getProjectId();
    const pidKey = projectId || "__default__";
    if (state.stageModelDrafts[pidKey]) delete state.stageModelDrafts[pidKey][stageId];
    try {
      const { ok, status, data } = await postAction("/api/persistence/stage/override", {
        project: projectId,
        stage_id: stageId,
        clear: true,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to reset stage model (HTTP ${status})`, "err");
      } else if (data.state) {
        state.data = data.state;
        setFeedback(`Reset ${stageId} to Persistence default model.`, "ok");
      }
    } catch (err) {
      setFeedback(`Model reset error: ${err.message}`, "err");
    }
    render();
  }

  async function handleStartStage1() {
    if (state.busy) return;
    const projectId = getProjectId();
    const draft = getDraft(projectId);
    const planContent = String(draft.planContent || "").trim();
    const planFilename = draft.planFileName || "plan.md";
    const threads = Number(draft.threads);

    if (!planContent) {
      setFeedback("Upload a plan.md file before starting Stage 1.", "err");
      updateView({ preserveForm: true });
      return;
    }
    if (!Number.isInteger(threads) || threads < 1 || threads > 16) {
      setFeedback("Thread count must be an integer between 1 and 16.", "err");
      updateView({ preserveForm: true });
      return;
    }

    state.busy = true;
    setFeedback(`Starting Stage 1 with ${planFilename} (gpt-6.3-astra, persistent, ${threads} threads)…`, "info");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction("/api/persistence/stage1/start", {
        project: projectId,
        plan_filename: planFilename,
        plan_content: planContent,
        threads,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to start Stage 1 (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        state.outputTab = "log";
        setFeedback(`Started Stage 1 with ${planFilename} (${threads} thread${threads === 1 ? "" : "s"}).`, "ok");
      }
    } catch (err) {
      setFeedback(`Start error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleStageAction(stageId, action) {
    if (state.busy) return;
    if (stageId === "codex-persistent-exec" && action === "start") {
      return handleStartStage1();
    }
    if (stageId === "codex-persistent-exec" && action === "stop") {
      return handleStopStage("codex-persistent-exec", "/api/persistence/stage1/stop");
    }
    if (stageId === "codex-persistent-exec" && action === "reset") {
      return handleResetStage("codex-persistent-exec", "/api/persistence/stage1/reset");
    }

    const projectId = getProjectId();
    const rec = getStageRecord(stageId);
    const draft = getDraft(projectId);
    state.busy = true;
    const verb = action === "start" ? "Starting" : action === "resume" ? "Resuming" : action === "stop" ? "Stopping" : "Resetting";
    setFeedback(`${verb} ${stageId}…`, "info");
    updateView({ preserveForm: true });
    try {
      const payload = {
        project: projectId,
        stage_id: stageId,
        action,
      };
      if (stageId === "codex-persistent-exec" && action === "resume") {
        payload.threads = Number(draft.threads) || 6;
      } else if ((action === "start" || action === "resume") && stageId !== "orchestrator") {
        const pidKey = projectId || "__default__";
        const hasLocalDraft = Boolean(state.stageModelDrafts[pidKey] && state.stageModelDrafts[pidKey][stageId]);
        const hasServerOverride = Boolean(state.data && state.data.stage_overrides && state.data.stage_overrides[stageId]);
        if (hasLocalDraft || hasServerOverride) {
          const { selected } = buildStageModelOptions(stageId, getStageSelectedRouting(stageId, rec));
          payload.provider = selected.provider;
          payload.model = selected.model;
          payload.thinking = selected.thinking;
        }
      }
      const { ok, status, data } = await postAction("/api/persistence/stage/action", payload);
      if (!ok) {
        setFeedback(data.error || `Stage ${action} failed (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        if (action === "reset") {
          const pidKey = projectId || "__default__";
          if (state.stageModelDrafts[pidKey]) delete state.stageModelDrafts[pidKey][stageId];
        }
        if (action === "start" || action === "resume") state.outputTab = "log";
        setFeedback(`Stage ${stageId}: ${action} succeeded.`, "ok");
      }
    } catch (err) {
      setFeedback(`Stage action error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleStopStage(stageId, endpoint) {
    if (state.busy) return;
    const projectId = getProjectId();
    state.busy = true;
    setFeedback(`Stopping ${stageId}…`, "info");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction(endpoint, { project: projectId });
      if (!ok) {
        setFeedback(data.error || `Failed to stop (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        setFeedback("Stopped active Persistence run.", "ok");
      }
    } catch (err) {
      setFeedback(`Stop error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleResetStage(stageId, endpoint) {
    if (state.busy) return;
    const projectId = getProjectId();
    state.busy = true;
    setFeedback("", "");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction(endpoint, { project: projectId });
      if (!ok) {
        setFeedback(data.error || `Failed to reset (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        const pidKey = projectId || "__default__";
        if (state.stageModelDrafts[pidKey]) delete state.stageModelDrafts[pidKey][stageId];
        setFeedback(`${stageId} reset to idle.`, "ok");
      }
    } catch (err) {
      setFeedback(`Reset error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleSpawnRemediation(sourceStage) {
    if (state.busy) return;
    const projectId = getProjectId();
    state.busy = true;
    setFeedback(`Spawning Remediation task for ${sourceStage}…`, "info");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction("/api/persistence/remediate", {
        project: projectId,
        source_stage: sourceStage,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to spawn remediation (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        state.outputTab = "remediations";
        const latestRem = state.data && Array.isArray(state.data.remediations) && state.data.remediations[0];
        if (latestRem) state.selectedRemediationId = latestRem.id;
        setFeedback(`Spawned Remediation for ${sourceStage}.`, "ok");
      }
    } catch (err) {
      setFeedback(`Remediation error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleUpdateSettings(patch) {
    const projectId = getProjectId();
    try {
      const { ok, status, data } = await postAction("/api/persistence/settings", {
        project: projectId,
        ...patch,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to save settings (HTTP ${status})`, "err");
      } else if (data.state) {
        state.data = data.state;
      }
    } catch (err) {
      setFeedback(`Settings error: ${err.message}`, "err");
    }
    render();
  }

  function renderStageModelPickerHtml(stageId, rec, disabled) {
    if (stageId === "codex-persistent-exec" || stageId === "orchestrator") return "";
    const cur = getStageSelectedRouting(stageId, rec);
    const { providerNames, modelsForProv, thinkingLevels, selected } = buildStageModelOptions(stageId, cur);
    const isCustom =
      Boolean(state.data && state.data.stage_overrides && state.data.stage_overrides[stageId]) ||
      (rec && rec.model_source === "custom");
    const pickerTitle =
      stageId === "quality-gates"
        ? "Gate Remediation Model"
        : "Stage Model";

    return `
      <div class="pers-model-picker" data-stage-model-picker="${esc(stageId)}">
        <div class="pers-model-picker-head">
          <span class="pers-label">${esc(pickerTitle)}</span>
          <span class="pers-model-picker-actions">
            ${
              isCustom
                ? `<button type="button" class="btn-secondary btn-xs pers-model-reset-btn" data-stage-model-reset="${esc(stageId)}" ${disabled ? "disabled" : ""} title="Clear custom override and revert to Persistence default">Reset</button>`
                : ""
            }
            <span class="pers-model-badge ${isCustom ? "custom" : ""}">${isCustom ? "Custom" : "Default"}</span>
          </span>
        </div>
        <div class="pers-model-grid cols-3">
          <label class="pers-field">
            <span class="pers-sublabel">Provider</span>
            <select class="pers-select pers-sel-provider" data-stage-id="${esc(stageId)}" ${disabled ? "disabled" : ""}>
              ${providerNames.map((p) => `<option value="${esc(p)}" ${p === selected.provider ? "selected" : ""}>${esc(p)}</option>`).join("")}
            </select>
          </label>
          <label class="pers-field">
            <span class="pers-sublabel">Model</span>
            <select class="pers-select pers-sel-model" data-stage-id="${esc(stageId)}" ${disabled ? "disabled" : ""}>
              ${modelsForProv.map((m) => `<option value="${esc(m)}" ${m === selected.model ? "selected" : ""}>${esc(m)}</option>`).join("")}
            </select>
          </label>
          <label class="pers-field">
            <span class="pers-sublabel">Thinking</span>
            <select class="pers-select pers-sel-thinking" data-stage-id="${esc(stageId)}" ${disabled ? "disabled" : ""}>
              ${thinkingLevels.map((t) => `<option value="${esc(t)}" ${t === selected.thinking ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select>
          </label>
        </div>
      </div>
    `;
  }

  function renderRemediationsTabHtml(rems) {
    if (!rems.length) {
      return `<div class="pers-empty-tab">No remediation tasks spawned yet. When Quality Gates, Art Reviewer, or Code Review reports issues, Orchestrator spawns a remediation run automatically (or you can trigger one manually).</div>`;
    }
    const focused = rems.find((r) => r.id === state.selectedRemediationId) || rems[0];
    return `
      <div class="pers-rem-list">
        ${rems
          .map((r) => {
            const rm = statusBadgeMeta(r.status);
            const activeCls = focused && focused.id === r.id ? "active" : "";
            const commitTag = r.commit_sha
              ? `<span class="pers-branch-pill">${esc(r.commit_sha)}${r.pushed ? " · pushed" : ""}</span>`
              : "";
            return `
              <div class="pers-rem-card ${activeCls}" data-rem-select="${esc(r.id)}">
                <div class="pers-history-top">
                  <strong>${esc(r.id)}</strong>
                  <span class="pers-status-pill ${rm.cls}">${esc(rm.label)}</span>
                  <span class="pers-history-meta">Source: ${esc(r.source_stage)} · Pass #${esc(r.pass_number || 1)} · ${esc(fmtDuration(r.elapsed_seconds))}</span>
                  ${commitTag}
                </div>
                ${r.changes_made === false ? `<div class="pers-rem-noop">⚠ No file changes produced by this remediation run.</div>` : ""}
                ${r.error ? `<div class="pers-rem-err">${esc(r.error)}</div>` : ""}
                ${
                  focused && focused.id === r.id
                    ? `<pre class="pers-output-pre pers-rem-log" data-rem-log-id="${esc(r.id)}">${esc(r.raw_log_tail || r.last_message || r.findings_summary || "Waiting for remediation output…")}</pre>`
                    : ""
                }
              </div>
            `;
          })
          .join("")}
      </div>
    `;
  }

  function renderTelemetryHtml(stageId, rec, cfg) {
    const meta = statusBadgeMeta(rec.status, rec.verdict);
    const isRunning = rec.status === "running" || rec.status === "post_processing";
    const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];
    const allRuns = Array.isArray(state.data && state.data.runs)
      ? state.data.runs
      : Array.isArray(rec.runs)
        ? rec.runs
        : [];

    let metaCardsHtml = "";
    if (stageId === "codex-persistent-exec") {
      const vb = rec.version_bump;
      const bumpLabel = vb
        ? `${vb.current_tag || "none"} → ${vb.next_tag}${vb.bumped_files && vb.bumped_files.length ? ` (${vb.bumped_files.join(", ")})` : ""}`
        : "--";
      const planLabel = rec.plan_filename
        ? `${rec.plan_filename}${rec.plan_size_bytes ? ` (${fmtBytes(rec.plan_size_bytes)})` : ""}`
        : "--";
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Plan File</div>
          <div class="pers-meta-val pers-mono" title="${esc(planLabel)}">${esc(planLabel)}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed / Threads</div>
          <div class="pers-meta-val">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")} · ${esc(rec.threads || cfg.default_threads || 6)} threads</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Version Bump</div>
          <div class="pers-meta-val" title="${esc(bumpLabel)}">${esc(bumpLabel)}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Session ID</div>
          <div class="pers-meta-val pers-mono" title="${esc(rec.session_id || "")}">${esc(rec.session_id || "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Attempt / Exit</div>
          <div class="pers-meta-val">${rec.attempt ? `#${esc(String(rec.attempt))}` : "--"} · ${rec.exit_code != null ? esc(String(rec.exit_code)) : "--"}</div>
        </div>
      `;
    } else if (stageId === "orchestrator") {
      const settings = (state.data && state.data.settings) || {};
      const remLimits = settings.stage_remediation_passes || { "quality-gates": 2, "art-reviewer": 2, "code-review": 2 };
      const byStage = rec.remediation_passes_by_stage || {};
      const remSummary = `Gates ${byStage["quality-gates"] || 0}/${remLimits["quality-gates"] ?? 2} · Art ${byStage["art-reviewer"] || 0}/${remLimits["art-reviewer"] ?? 2} · Code ${byStage["code-review"] || 0}/${remLimits["code-review"] ?? 2}`;
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Current Step</div>
          <div class="pers-meta-val">${esc(rec.current_step || "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed</div>
          <div class="pers-meta-val">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Verdict</div>
          <div class="pers-meta-val">${esc(rec.verdict || "--")}</div>
        </div>
        <div class="pers-meta-card" style="grid-column: span 2;">
          <div class="pers-meta-label">Stage Remediations</div>
          <div class="pers-meta-val" title="${esc(remSummary)}">${esc(remSummary)}</div>
        </div>
      `;
    } else if (stageId === "release") {
      const route = getStageSelectedRouting("release", rec);
      const modelDisplay = `${route.provider}/${route.model} (${route.thinking})`;
      const prMergeLabel = rec.pr_merged
        ? "Merged ✓"
        : rec.pr_url
          ? "Pending merge"
          : "--";
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">PR Merge</div>
          <div class="pers-meta-val">${esc(prMergeLabel)}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Release Tag</div>
          <div class="pers-meta-val pers-mono">${esc(rec.release_tag ? `${rec.release_tag}${rec.tag_verified ? " ✓" : ""}` : "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed / Exit</div>
          <div class="pers-meta-val">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")} · ${rec.exit_code != null ? esc(String(rec.exit_code)) : "--"}</div>
        </div>
        <div class="pers-meta-card" style="grid-column: span 2;">
          <div class="pers-meta-label">Active Model</div>
          <div class="pers-meta-val pers-mono" title="${esc(modelDisplay)}">${esc(modelDisplay)}</div>
        </div>
      `;
    } else {
      const route = getStageSelectedRouting(stageId, rec);
      const modelDisplay =
        stageId === "quality-gates"
          ? rec.command_label || "quality-gates/run_gates.py"
          : `${route.provider}/${route.model} (${route.thinking})`;
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Verdict</div>
          <div class="pers-meta-val">${esc(rec.verdict || "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed</div>
          <div class="pers-meta-val">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Attempt / Exit</div>
          <div class="pers-meta-val">${rec.attempt ? `#${esc(String(rec.attempt))}` : "--"} · ${rec.exit_code != null ? esc(String(rec.exit_code)) : "--"}</div>
        </div>
        <div class="pers-meta-card" style="grid-column: span 2;">
          <div class="pers-meta-label">${stageId === "quality-gates" ? "Gate Command" : "Active Model"}</div>
          <div class="pers-meta-val pers-mono" title="${esc(modelDisplay)}">${esc(modelDisplay)}</div>
        </div>
      `;
    }

    let bannersHtml = "";
    if (rec.error) {
      bannersHtml += `<div class="pers-pr-banner err"><strong>Error:</strong> ${esc(rec.error)}</div>`;
    }
    if (stageId === "codex-persistent-exec") {
      const vb = rec.version_bump;
      if (rec.pr_url) {
        const safeUrl = /^https?:\/\//i.test(rec.pr_url) ? rec.pr_url : "";
        bannersHtml += `
          <div class="pers-pr-banner ok">
            <div>
              <strong>${rec.pr_draft ? "Draft PR Opened" : "Pull Request Opened"}</strong>
              ${vb && vb.branch_name ? `<span class="pers-branch-pill">${esc(vb.branch_name)}</span>` : ""}
            </div>
            ${safeUrl ? `<a class="pers-pr-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(safeUrl)} ↗</a>` : `<span>${esc(rec.pr_url)}</span>`}
          </div>
        `;
      } else if (rec.pr_error) {
        bannersHtml += `<div class="pers-pr-banner err"><strong>PR Automation Error:</strong> ${esc(rec.pr_error)}</div>`;
      } else if (rec.pr_skipped_reason) {
        bannersHtml += `<div class="pers-pr-banner muted"><strong>PR Skipped:</strong> ${esc(rec.pr_skipped_reason)}</div>`;
      }
      if ((rec.status === "timeout" || rec.status === "failed") && rec.session_id) {
        bannersHtml += `
          <div class="pers-resume-banner">
            Resume with: <code>codex exec resume ${esc(rec.session_id)}</code>
          </div>
        `;
      }
    } else if (stageId === "release" && (rec.release_url || rec.pr_merged)) {
      const safeRelUrl = rec.release_url && /^https?:\/\//i.test(rec.release_url) ? rec.release_url : "";
      bannersHtml += `
        <div class="pers-pr-banner ok">
          <div>
            <strong>${rec.release_url ? "GitHub Release Published" : "PR Merged"}</strong>
            ${rec.release_tag ? `<span class="pers-branch-pill">${esc(rec.release_tag)}</span>` : ""}
            ${rec.pr_merged ? `<span class="pers-branch-pill">PR Merged ✓</span>` : ""}
          </div>
          ${safeRelUrl ? `<a class="pers-pr-link" href="${esc(safeRelUrl)}" target="_blank" rel="noopener noreferrer">${esc(safeRelUrl)} ↗</a>` : ""}
        </div>
      `;
    }

    const logContent = rec.raw_log_tail
      ? esc(rec.raw_log_tail)
      : isRunning
        ? "Waiting for live stage output…"
        : `No log output yet for ${esc(rec.name || stageId)}.`;

    const reportContent = rec.last_message || rec.findings_summary
      ? esc(rec.last_message || rec.findings_summary)
      : isRunning
        ? "Report will appear here when this stage finishes."
        : "No report recorded yet.";

    const stage1Draft = stageId === "codex-persistent-exec" ? getDraft(getProjectId()) : null;
    const planPreviewRaw =
      (stage1Draft && stage1Draft.planContent) ||
      rec.plan_content ||
      rec.prompt ||
      "";
    const planContent = planPreviewRaw
      ? esc(planPreviewRaw)
      : "No plan.md loaded or recorded yet for this project.";

    const historyHtml = allRuns.length
      ? `<div class="pers-history-list">${allRuns
          .map((r) => {
            const rm = statusBadgeMeta(r.status, r.verdict);
            const prHtml =
              r.pr_url && /^https?:\/\//i.test(r.pr_url)
                ? `<a class="pers-history-pr" href="${esc(r.pr_url)}" target="_blank" rel="noopener noreferrer">${r.pr_draft ? "Draft PR ↗" : "PR ↗"}</a>`
                : "";
            return `
              <div class="pers-history-row">
                <div class="pers-history-top">
                  <span class="pers-status-pill ${rm.cls}">${esc(rm.label)}</span>
                  <span class="pers-history-meta">${esc(r.stage_id || "codex-persistent-exec")} · ${esc(fmtDuration(r.elapsed_seconds))}</span>
                  <span class="pers-history-time">${esc(r.started_utc || "")}</span>
                  ${prHtml}
                </div>
                <div class="pers-history-prompt">${esc(r.prompt || "(no summary)")}</div>
              </div>
            `;
          })
          .join("")}</div>`
      : `<div class="pers-empty-tab">No past runs recorded for this project yet.</div>`;

    const effectiveTab = state.outputTab === "plan" && stageId !== "codex-persistent-exec" ? "log" : state.outputTab;
    let tabBodyHtml = "";
    if (effectiveTab === "report") {
      tabBodyHtml = `<pre class="pers-output-pre" id="pers-output-report">${reportContent}</pre>`;
    } else if (effectiveTab === "plan") {
      tabBodyHtml = `<pre class="pers-output-pre" id="pers-output-plan">${planContent}</pre>`;
    } else if (effectiveTab === "remediations") {
      tabBodyHtml = renderRemediationsTabHtml(rems);
    } else if (effectiveTab === "history") {
      tabBodyHtml = historyHtml;
    } else {
      tabBodyHtml = `<pre class="pers-output-pre" id="pers-output-log">${logContent}</pre>`;
    }

    const planTabBtn =
      stageId === "codex-persistent-exec"
        ? `<button type="button" class="pers-output-tab ${effectiveTab === "plan" ? "active" : ""}" data-pers-tab="plan">Plan</button>`
        : "";

    return `
      <div class="pers-meta-grid" id="pers-meta-grid">${metaCardsHtml}</div>
      <div id="pers-banners-host">${bannersHtml}</div>
      <div class="pers-output-card">
        <div class="pers-output-tabs" role="tablist">
          <button type="button" class="pers-output-tab ${effectiveTab === "log" ? "active" : ""}" data-pers-tab="log">Live Log</button>
          <button type="button" class="pers-output-tab ${effectiveTab === "report" ? "active" : ""}" data-pers-tab="report">Final Report</button>
          ${planTabBtn}
          <button type="button" class="pers-output-tab ${effectiveTab === "remediations" ? "active" : ""}" data-pers-tab="remediations">Remediations (${rems.length})</button>
          <button type="button" class="pers-output-tab ${effectiveTab === "history" ? "active" : ""}" data-pers-tab="history">History (${allRuns.length})</button>
        </div>
        <div class="pers-output-body" id="pers-output-body">
          ${tabBodyHtml}
        </div>
      </div>
    `;
  }

  function hasActiveSelectionInside(container) {
    try {
      if (!container || typeof window === "undefined" || typeof window.getSelection !== "function") return false;
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || !String(sel).trim()) return false;
      const anchor = sel.anchorNode;
      return Boolean(anchor && container.contains && container.contains(anchor));
    } catch {
      return false;
    }
  }

  function patchPreContentPreservingScroll(preEl, nextText, { stickyBottom = false } = {}) {
    if (!preEl) return;
    if (preEl.textContent === nextText) return;
    const hasScrollMetrics =
      Number.isFinite(preEl.scrollHeight) &&
      Number.isFinite(preEl.clientHeight) &&
      Number.isFinite(preEl.scrollTop);
    const prevScrollTop = hasScrollMetrics ? preEl.scrollTop : 0;
    const wasNearBottom = hasScrollMetrics
      ? preEl.scrollHeight - preEl.scrollTop - preEl.clientHeight < 40
      : false;
    preEl.textContent = nextText;
    if (hasScrollMetrics) {
      if (stickyBottom && wasNearBottom) {
        preEl.scrollTop = preEl.scrollHeight;
      } else {
        preEl.scrollTop = prevScrollTop;
      }
    }
  }

  function computeRenderKey(projId, selId, anyRunning, localCloned) {
    const rec = getStageRecord(selId);
    const remsCount = Array.isArray(state.data && state.data.remediations) ? state.data.remediations.length : 0;
    return [
      projId,
      selId,
      anyRunning ? "1" : "0",
      localCloned ? "1" : "0",
      state.busy ? "1" : "0",
      state.followActive ? "1" : "0",
      rec.status || "idle",
      rec.verdict || "",
      String(remsCount),
    ].join("|");
  }

  function updateView({ preserveForm = false } = {}) {
    const root = getRoot();
    if (!root) return;
    const apiProj = state.data && state.data.project;
    const proj = getActiveProject();
    const projId = (apiProj && apiProj.id) || (proj && proj.id) || "";
    const localCloned = apiProj ? apiProj.local_cloned !== false : proj ? proj.local_cloned !== false : true;
    const sid = state.selectedStageId;
    const rec = getStageRecord(sid);
    const cfg = (state.data && state.data.config) || {};
    const anyRunning = isAnyStageRunning();
    const nextKey = computeRenderKey(projId, sid, anyRunning, localCloned);
    const telHost = root.querySelector("#pers-telemetry-host");

    const canPatchInPlace =
      preserveForm &&
      Boolean(telHost) &&
      (isEditingForm(root) || state.lastRenderedKey === nextKey);

    if (canPatchInPlace) {
      for (const spec of getStageSpecs()) {
        const srec = getStageRecord(spec.id);
        const sm = statusBadgeMeta(srec.status, srec.verdict);
        const badge = root.querySelector(`[data-track-status="${spec.id}"]`);
        if (badge) {
          badge.className = `pers-status-pill ${sm.cls}`;
          badge.textContent = sm.label;
        }
      }
      const headBadge = root.querySelector("#pers-stage1-head-status");
      if (headBadge) {
        const hm = statusBadgeMeta(rec.status, rec.verdict);
        headBadge.className = `pers-status-pill ${hm.cls}`;
        headBadge.textContent = hm.label;
      }

      const isRunning = rec.status === "running" || rec.status === "post_processing";
      const effectiveTab = state.outputTab === "plan" && sid !== "codex-persistent-exec" ? "log" : state.outputTab;
      if (effectiveTab === "log") {
        const logPre = root.querySelector("#pers-output-log");
        if (logPre && !hasActiveSelectionInside(logPre)) {
          const nextLog = rec.raw_log_tail
            ? String(rec.raw_log_tail)
            : isRunning
              ? "Waiting for live stage output…"
              : `No log output yet for ${rec.name || sid}.`;
          patchPreContentPreservingScroll(logPre, nextLog, { stickyBottom: isRunning });
          return;
        }
        if (logPre && hasActiveSelectionInside(logPre)) {
          return;
        }
      } else if (effectiveTab === "report") {
        const repPre = root.querySelector("#pers-output-report");
        if (repPre && !hasActiveSelectionInside(repPre)) {
          const nextRep = rec.last_message || rec.findings_summary
            ? String(rec.last_message || rec.findings_summary)
            : isRunning
              ? "Report will appear here when this stage finishes."
              : "No report recorded yet.";
          patchPreContentPreservingScroll(repPre, nextRep, { stickyBottom: false });
          return;
        }
        if (repPre && hasActiveSelectionInside(repPre)) {
          return;
        }
      } else if (effectiveTab === "plan") {
        const planPre = root.querySelector("#pers-output-plan");
        if (planPre && hasActiveSelectionInside(planPre)) {
          return;
        }
      } else if (effectiveTab === "remediations") {
        const remPre = root.querySelector(".pers-rem-log");
        if (remPre && hasActiveSelectionInside(remPre)) {
          return;
        }
        if (remPre) {
          const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];
          const focused = rems.find((r) => r.id === state.selectedRemediationId) || rems[0];
          if (focused && remPre.dataset && remPre.dataset.remLogId === focused.id) {
            const nextRemLog = String(
              focused.raw_log_tail || focused.last_message || focused.findings_summary || "Waiting for remediation output…"
            );
            patchPreContentPreservingScroll(remPre, nextRemLog, { stickyBottom: focused.status === "running" });
            return;
          }
        }
      }

      if (!hasActiveSelectionInside(telHost)) {
        telHost.innerHTML = renderTelemetryHtml(sid, rec, cfg);
        bindTelemetryEvents(root);
      }
      return;
    }
    render();
  }

  function bindTelemetryEvents(root) {
    root.querySelectorAll("[data-pers-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.outputTab = btn.dataset.persTab || "log";
        const telHost = root.querySelector("#pers-telemetry-host");
        if (telHost) {
          const sid = state.selectedStageId;
          const rec = getStageRecord(sid);
          const cfg = (state.data && state.data.config) || {};
          telHost.innerHTML = renderTelemetryHtml(sid, rec, cfg);
          bindTelemetryEvents(root);
        }
      });
    });
    root.querySelectorAll("[data-rem-select]").forEach((card) => {
      card.addEventListener("click", () => {
        const remId = card.dataset.remSelect || "";
        state.selectedRemediationId = remId;
        const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];
        const picked = rems.find((r) => r.id === remId);
        const telHost = root.querySelector("#pers-telemetry-host");
        if (telHost) {
          const sid = state.selectedStageId;
          const rec = getStageRecord(sid);
          const cfg = (state.data && state.data.config) || {};
          telHost.innerHTML = renderTelemetryHtml(sid, rec, cfg);
          bindTelemetryEvents(root);
        }
        if (picked && ((picked.has_log && !picked.raw_log_tail) || (picked.has_report && !picked.last_message))) {
          fetchState({ background: true });
        }
      });
    });
  }

  function renderStageControlPanel(sid, rec, cfg, settings, localCloned, anyRunning, feedbackHtml, projId) {
    const meta = statusBadgeMeta(rec.status, rec.verdict);
    const isRunning = rec.status === "running" || rec.status === "post_processing";
    const stageRemMap = (settings && settings.stage_remediation_passes) || {};
    const modelPickerHtml = renderStageModelPickerHtml(sid, rec, anyRunning);
    const canResume = !state.busy && !anyRunning && localCloned && canResumeStageRecord(sid, rec);
    const canStop = !state.busy && (isRunning || (sid === "orchestrator" && anyRunning));

    if (sid === "codex-persistent-exec") {
      const draft = getDraft(projId);
      const minThreads = cfg.min_threads || 1;
      const maxThreads = cfg.max_threads || 16;
      const hasLoadedPlan = Boolean(String(draft.planContent || "").trim());
      const canStart = !state.busy && !anyRunning && localCloned && cfg.skill_available !== false && hasLoadedPlan;
      const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";
      const dropTitle = hasLoadedPlan
        ? `📄 ${esc(draft.planFileName || "plan.md")} (${esc(fmtBytes(draft.planSize))})`
        : "Click to choose <code>plan.md</code> or drag &amp; drop here";
      const dropMeta = hasLoadedPlan
        ? "Click or drop another Markdown file to replace"
        : rec.plan_filename
          ? `Last uploaded: ${esc(rec.plan_filename)} · Supports .md, .markdown, .txt up to 1 MB`
          : "Supports Markdown (.md, .markdown, .txt) up to 1 MB";

      return `
        <div class="pers-card-head">
          <div>
            <div class="pers-card-kicker">STAGE 1 · /skill:codex-persistent-exec</div>
            <h2 class="pers-card-title">Codex Persistent Exec</h2>
          </div>
          <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
        </div>

        <p class="pers-card-desc">
          Upload a <code>plan.md</code> file (including any time budget in the prompt) to execute with headless Codex CLI (<code>gpt-6.3-astra</code>, persistent reasoning), automatic patch bump &amp; PR creation, and automatic handoff to Orchestrator.
        </p>

        <div class="pers-field">
          <div class="pers-upload-head">
            <span class="pers-label">Plan Markdown File</span>
            ${
              hasLoadedPlan && !anyRunning
                ? `<button type="button" class="btn-secondary btn-xs" id="btn-pers-plan-clear">Clear</button>`
                : ""
            }
          </div>
          <div class="plan-dropzone pers-plan-dropzone ${hasLoadedPlan ? "has-file" : ""}" id="pers-plan-dropzone" tabindex="0" role="button" aria-label="Choose or drop plan.md file">
            <input type="file" id="pers-plan-file" accept=".md,.markdown,.txt,text/markdown,text/plain" style="display:none;" ${anyRunning ? "disabled" : ""} />
            <div class="plan-dropzone-title" id="pers-plan-dropzone-title">${dropTitle}</div>
            <div class="plan-dropzone-meta" id="pers-plan-file-meta">${dropMeta}</div>
          </div>
        </div>

        <div class="pers-controls-row pers-controls-single">
          <label class="pers-field">
            <span class="pers-label">Thread Count (${esc(minThreads)}–${esc(maxThreads)})</span>
            <input
              id="pers-threads"
              type="number"
              class="pers-input"
              min="${esc(minThreads)}"
              max="${esc(maxThreads)}"
              step="1"
              value="${esc(draft.threads)}"
              ${anyRunning ? "disabled" : ""}
            />
          </label>
        </div>

        ${feedbackHtml}

        <div class="pers-actions">
          <button type="button" class="btn-primary pers-btn-run" id="btn-pers-start" data-stage-action="start" ${canStart ? "" : "disabled"}>
            ▶ Start
          </button>
          <button type="button" class="btn-danger" id="btn-pers-stop" data-stage-action="stop" ${canStop ? "" : "disabled"}>
            ■ Stop
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-resume" data-stage-action="resume" ${canResume ? "" : "disabled"} title="Resume Stage 1 from the previous plan and workspace state">
            ↻ Resume
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-reset" data-stage-action="reset" ${canReset ? "" : "disabled"}>
            ↺ Reset
          </button>
        </div>
      `;
    }

    if (sid === "orchestrator") {
      const canStart = !state.busy && !anyRunning && localCloned;
      const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";
      return `
        <div class="pers-card-head">
          <div>
            <div class="pers-card-kicker">STAGE 2 · PERSISTENCE ORCHESTRATOR</div>
            <h2 class="pers-card-title">Orchestrator</h2>
          </div>
          <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
        </div>

        <p class="pers-card-desc">
          Deterministic supervision loop (no LLM model needed). Automatically takes over after Stage 1 and supervises <strong>Deterministic Quality Gates → Art Reviewer → Code Review</strong> (spawning <strong>Remediation</strong> on any issue), then automatically runs <strong>Release</strong> (PR merge, build &amp; GitHub Release) once everything checks out.
        </p>

        ${feedbackHtml}

        <div class="pers-actions">
          <button type="button" class="btn-primary pers-btn-run" id="btn-pers-stage-start" data-stage-id="orchestrator" data-stage-action="start" ${canStart ? "" : "disabled"}>
            ▶ Start
          </button>
          <button type="button" class="btn-danger" id="btn-pers-stage-stop" data-stage-id="orchestrator" data-stage-action="stop" ${canStop ? "" : "disabled"}>
            ■ Stop
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-stage-resume" data-stage-id="orchestrator" data-stage-action="resume" ${canResume ? "" : "disabled"} title="Resume Orchestrator from the first unpassed stage">
            ↻ Resume
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-stage-reset" data-stage-id="orchestrator" data-stage-action="reset" ${canReset ? "" : "disabled"}>
            ↺ Reset
          </button>
        </div>
      `;
    }

    if (sid === "release") {
      const prereqIds = ["quality-gates", "art-reviewer", "code-review"];
      const prereqMeta = prereqIds.map((pid) => {
        const pr = getStageRecord(pid);
        const pv = String(pr.verdict || "").toUpperCase();
        const passed = pr.status === "completed" && (pv === "PASS" || pv === "SKIP" || pv === "SKIPPED");
        const sp = getStageSpecs().find((s) => s.id === pid);
        return { id: pid, label: (sp && (sp.short_name || sp.name)) || pid, passed };
      });
      const allPrereqsPass = prereqMeta.every((p) => p.passed);
      const canStart = !state.busy && !anyRunning && localCloned && allPrereqsPass;
      const canReleaseResume = canResume && allPrereqsPass;
      const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";

      return `
        <div class="pers-card-head">
          <div>
            <div class="pers-card-kicker">STAGE 6 · PR MERGE, BUILD &amp; GITHUB RELEASE</div>
            <h2 class="pers-card-title">Release</h2>
          </div>
          <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
        </div>

        <p class="pers-card-desc">
          Runs automatically after Code Review passes. Merges Stage 1's PR into the default branch, runs final verification &amp; release build, tags the version, and publishes a <strong>GitHub Release</strong>.
        </p>

        <div class="pers-prereq-row" aria-label="Release prerequisites">
          ${prereqMeta
            .map(
              (p) =>
                `<span class="pers-prereq-pill ${p.passed ? "ok" : "pending"}">${p.passed ? "✓" : "○"} ${esc(p.label)}</span>`
            )
            .join("")}
        </div>

        ${modelPickerHtml}

        ${feedbackHtml}

        <div class="pers-actions">
          <button type="button" class="btn-primary pers-btn-run" id="btn-pers-stage-start" data-stage-id="release" data-stage-action="start" ${canStart ? "" : "disabled"} title="${allPrereqsPass ? "Build & publish GitHub Release" : "Requires Quality Gates, Art Reviewer, and Code Review to PASS first"}">
            ▶ Start
          </button>
          <button type="button" class="btn-danger" id="btn-pers-stage-stop" data-stage-id="release" data-stage-action="stop" ${canStop ? "" : "disabled"}>
            ■ Stop
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-stage-resume" data-stage-id="release" data-stage-action="resume" ${canReleaseResume ? "" : "disabled"} title="Resume Release build & GitHub Release">
            ↻ Resume
          </button>
          <button type="button" class="btn-secondary" id="btn-pers-stage-reset" data-stage-id="release" data-stage-action="reset" ${canReset ? "" : "disabled"}>
            ↺ Reset
          </button>
        </div>
      `;
    }

    const spec = getStageSpecs().find((s) => s.id === sid) || DEFAULT_STAGES[2];
    const canStart = !state.busy && !anyRunning && localCloned;
    const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";
    const remProvider = getRemediationProviderForStage(sid);
    const needsCodexSkill = remProvider === "openai-codex";
    const canRemediate = !state.busy && !anyRunning && localCloned && (!needsCodexSkill || cfg.skill_available !== false);
    const isFailed = rec.status === "failed" || rec.verdict === "FAIL";
    const descByStage = {
      "quality-gates": `Runs deterministic repository quality gates (<code>${esc(rec.command_label || "quality-gates/run_gates.py")}</code>). Any failing check spawns a Remediation task when run under Orchestrator, or you can spawn one manually below.`,
      "art-reviewer": "Read-only Art Reviewer agent (<code>pi-profile art-reviewer</code>) inspecting visual/art changes and art-direction conformance. Outputs <code>VERDICT: PASS</code>, <code>SKIP</code>, or <code>FAIL</code>.",
      "code-review": "Read-only Code Reviewer agent (<code>pi-profile code-reviewer</code>) auditing correctness, regressions, edge cases, security, and tests. Outputs <code>VERDICT: PASS</code> or <code>FAIL</code>.",
    };

    const stageRemLimit =
      stageRemMap[sid] != null
        ? Number(stageRemMap[sid])
        : rec.remediation_passes_limit != null
          ? Number(rec.remediation_passes_limit)
          : 2;

    return `
      <div class="pers-card-head">
        <div>
          <div class="pers-card-kicker">STAGE ${esc(spec.index)} · ${esc(spec.skill)}</div>
          <h2 class="pers-card-title">${esc(spec.name)}</h2>
        </div>
        <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
      </div>

      <p class="pers-card-desc">${descByStage[sid] || ""}</p>

      ${modelPickerHtml}

      <div class="pers-controls-row pers-controls-single">
        <label class="pers-field">
          <span class="pers-label">Remediation Passes (${esc(spec.short_name || spec.name)})</span>
          <select id="pers-stage-rem-passes" class="pers-select" data-rem-stage-id="${esc(sid)}" ${anyRunning ? "disabled" : ""}>
            ${[0, 1, 2, 3, 4, 5]
              .map((n) => `<option value="${n}" ${stageRemLimit === n ? "selected" : ""}>${n} ${n === 1 ? "pass" : "passes"}</option>`)
              .join("")}
          </select>
        </label>
      </div>

      ${feedbackHtml}

      <div class="pers-actions">
        <button type="button" class="btn-primary pers-btn-run" id="btn-pers-stage-start" data-stage-id="${esc(sid)}" data-stage-action="start" ${canStart ? "" : "disabled"}>
          ▶ Start
        </button>
        <button type="button" class="btn-danger" id="btn-pers-stage-stop" data-stage-id="${esc(sid)}" data-stage-action="stop" ${canStop ? "" : "disabled"}>
          ■ Stop
        </button>
        <button type="button" class="btn-secondary" id="btn-pers-stage-resume" data-stage-id="${esc(sid)}" data-stage-action="resume" ${canResume ? "" : "disabled"} title="Resume this stage">
          ↻ Resume
        </button>
        <button type="button" class="${isFailed ? "btn-primary" : "btn-secondary"}" id="btn-pers-remediate" data-source-stage="${esc(sid)}" ${canRemediate ? "" : "disabled"} title="Spawn a remediation worker to fix issues from this stage">
          🔧 Spawn Remediation
        </button>
        <button type="button" class="btn-secondary" id="btn-pers-stage-reset" data-stage-id="${esc(sid)}" data-stage-action="reset" ${canReset ? "" : "disabled"}>
          ↺ Reset
        </button>
      </div>
    `;
  }

  function render() {
    const root = getRoot();
    if (!root) return;

    const proj = getActiveProject();
    const apiProj = state.data && state.data.project;
    const projId = (apiProj && apiProj.id) || (proj && proj.id) || "";
    const projName = (apiProj && apiProj.name) || (proj && (proj.display_name || proj.name || proj.id)) || "No project selected";
    const projPath = (apiProj && apiProj.path) || (proj && (proj.path || proj.github_slug)) || "";
    const localCloned = apiProj ? apiProj.local_cloned !== false : proj ? proj.local_cloned !== false : true;

    const cfg = (state.data && state.data.config) || {};
    const settings = (state.data && state.data.settings) || { max_remediation_passes: 2 };
    const stagesList = getStageSpecs();
    if (!stagesList.some((s) => s.id === state.selectedStageId)) {
      state.selectedStageId = "codex-persistent-exec";
    }
    const selId = state.selectedStageId;
    const selRec = getStageRecord(selId);
    const anyRunning = isAnyStageRunning();
    const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];

    const feedbackHtml = state.feedback
      ? `<div class="pers-feedback ${esc(state.feedbackKind)}">${esc(state.feedback)}</div>`
      : !localCloned
        ? `<div class="pers-feedback err">This repository is remote-only. Click <strong>Clone Locally</strong> in the topbar before running Persistence stages.</div>`
        : cfg.skill_available === false && selId === "codex-persistent-exec"
          ? `<div class="pers-feedback err">Skill runner script not found at <code>${esc(cfg.run_script || "~/.pi/agent/skills/codex-persistent-exec/scripts/run-codex.sh")}</code>.</div>`
          : "";

    const trackHtml = stagesList
      .map((spec, idx) => {
        const rec = getStageRecord(spec.id);
        const sm = statusBadgeMeta(rec.status, rec.verdict);
        const selectedCls = spec.id === selId ? "active" : "";
        const arrow = idx < stagesList.length - 1 ? `<div class="pers-stage-connector" aria-hidden="true">→</div>` : "";
        return `
          <button type="button" class="pers-stage-node ${selectedCls} status-${esc(rec.status || "idle")}" data-stage-select="${esc(spec.id)}">
            <div class="pers-stage-node-head">
              <span class="pers-stage-index">STAGE ${esc(spec.index)}</span>
              <span class="pers-status-pill ${sm.cls}" data-track-status="${esc(spec.id)}">${esc(sm.label)}</span>
            </div>
            <div class="pers-stage-node-title">${esc(spec.name)}</div>
            <div class="pers-stage-node-sub">${esc(spec.skill)}</div>
          </button>
          ${arrow}
        `;
      })
      .join("");

    const remStripHtml = rems.length
      ? `
        <div class="pers-rem-strip" aria-label="Spawned Remediations">
          <span class="pers-rem-strip-label">🔧 Remediations:</span>
          ${rems
            .slice(0, 8)
            .map((r) => {
              const rm = statusBadgeMeta(r.status);
              return `<button type="button" class="pers-rem-chip ${rm.cls}" data-rem-jump="${esc(r.id)}">${esc(r.id)} · ${esc(r.source_stage)} (${esc(rm.label)})</button>`;
            })
            .join("")}
        </div>
      `
      : "";

    state.lastRenderedKey = computeRenderKey(projId, selId, anyRunning, localCloned);
    root.innerHTML = `
      <div class="v2-toolbar">
        <div class="v2-toolbar-left">
          <span class="v2-mode-badge">PERSISTENCE</span>
          <span class="v2-project-chip" id="v2-project-chip" title="${esc(projPath)}">${esc(projName)}</span>
          ${projPath ? `<span class="v2-project-path">${esc(projPath)}</span>` : ""}
        </div>
        <div class="v2-toolbar-right">
          <button type="button" class="pers-follow-toggle ${state.followActive ? "active" : ""}" id="btn-pers-follow-active" aria-pressed="${state.followActive ? "true" : "false"}" title="Automatically switch view to follow the active running stage">
            ${state.followActive ? "● Following Active" : "○ Follow Active"}
          </button>
          <button type="button" class="btn-secondary v2-btn-back" id="btn-v2-back-standard" title="Switch back to the Standard pipeline">← Back to Standard</button>
        </div>
      </div>

      <div class="pers-stage-track" aria-label="Persistence pipeline stages">
        ${trackHtml}
      </div>

      ${remStripHtml}

      <div class="pers-content-grid">
        <section class="pers-card pers-config-card" aria-label="Selected Stage Configuration">
          ${renderStageControlPanel(selId, selRec, cfg, settings, localCloned, anyRunning, feedbackHtml, projId)}
        </section>

        <section class="pers-card pers-telemetry-card" aria-label="Stage Live Output & Status">
          <div id="pers-telemetry-host">
            ${renderTelemetryHtml(selId, selRec, cfg)}
          </div>
        </section>
      </div>
    `;

    const followBtn = root.querySelector("#btn-pers-follow-active");
    if (followBtn) {
      followBtn.addEventListener("click", () => {
        state.followActive = !state.followActive;
        if (state.followActive && state.data) {
          const activeSid = detectActiveRunningStageId(state.data);
          if (activeSid) state.selectedStageId = activeSid;
        }
        render();
      });
    }

    const backBtn = root.querySelector("#btn-v2-back-standard");
    if (backBtn) {
      backBtn.addEventListener("click", () => {
        if (state.host && state.host.switchMode) state.host.switchMode("standard");
      });
    }

    root.querySelectorAll("[data-stage-select]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextSid = btn.dataset.stageSelect || "codex-persistent-exec";
        state.selectedStageId = nextSid;
        state.followActive = false;
        setFeedback("", "");
        render();
        const nextRec = getStageRecord(nextSid);
        if (nextRec && ((nextRec.has_log && !nextRec.raw_log_tail) || (nextRec.has_report && !nextRec.last_message))) {
          fetchState({ background: true });
        }
      });
    });

    root.querySelectorAll("[data-rem-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const remId = btn.dataset.remJump || "";
        state.selectedRemediationId = remId;
        state.outputTab = "remediations";
        render();
        const picked = rems.find((r) => r.id === remId);
        if (picked && ((picked.has_log && !picked.raw_log_tail) || (picked.has_report && !picked.last_message))) {
          fetchState({ background: true });
        }
      });
    });

    const picker = root.querySelector("[data-stage-model-picker]");
    if (picker) {
      const stageId = picker.dataset.stageModelPicker;
      const provEl = picker.querySelector(".pers-sel-provider");
      const modEl = picker.querySelector(".pers-sel-model");
      const thinkEl = picker.querySelector(".pers-sel-thinking");
      const resetOvBtn = picker.querySelector("[data-stage-model-reset]");
      const onPickerChange = (changedKind) => {
        const prov = provEl ? provEl.value : "";
        let mod = modEl ? modEl.value : "";
        let think = thinkEl ? thinkEl.value : "high";
        const catalog = getCatalog();
        if (changedKind === "provider") {
          const provModels = (catalog.providers && catalog.providers[prov]) || [];
          if (provModels.length && !provModels.includes(mod)) mod = provModels[0];
        }
        const { selected } = buildStageModelOptions(stageId, { provider: prov, model: mod, thinking: think });
        handleSaveStageOverride(stageId, selected);
      };
      if (provEl) provEl.addEventListener("change", () => onPickerChange("provider"));
      if (modEl) modEl.addEventListener("change", () => onPickerChange("model"));
      if (thinkEl) thinkEl.addEventListener("change", () => onPickerChange("thinking"));
      if (resetOvBtn) resetOvBtn.addEventListener("click", () => handleClearStageOverride(stageId));
    }

    // Plan file upload dropzone & file input
    const dropzone = root.querySelector("#pers-plan-dropzone");
    const fileInput = root.querySelector("#pers-plan-file");
    if (dropzone && fileInput) {
      dropzone.addEventListener("click", (ev) => {
        if (ev.target === fileInput || anyRunning) return;
        fileInput.click();
      });
      dropzone.addEventListener("keydown", (ev) => {
        if ((ev.key === "Enter" || ev.key === " ") && !anyRunning) {
          ev.preventDefault();
          fileInput.click();
        }
      });
      dropzone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        if (!anyRunning) dropzone.classList.add("drag-over");
      });
      dropzone.addEventListener("dragleave", () => {
        dropzone.classList.remove("drag-over");
      });
      dropzone.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dropzone.classList.remove("drag-over");
        if (anyRunning) return;
        const files = ev.dataTransfer && ev.dataTransfer.files;
        if (files && files[0]) loadPlanFile(files[0]);
      });
      fileInput.addEventListener("change", () => {
        const f = fileInput.files && fileInput.files[0];
        if (f) loadPlanFile(f);
      });
    }

    const clearPlanBtn = root.querySelector("#btn-pers-plan-clear");
    if (clearPlanBtn) {
      clearPlanBtn.addEventListener("click", () => {
        const d = getDraft(getProjectId());
        d.planFileName = "";
        d.planContent = "";
        d.planSize = 0;
        d.touched = true;
        setFeedback("", "");
        render();
      });
    }

    const threadsEl = root.querySelector("#pers-threads");
    if (threadsEl) {
      const syncThreads = () => {
        const d = getDraft(getProjectId());
        const n = Number(threadsEl.value);
        d.threads = Number.isFinite(n) && threadsEl.value !== "" ? n : threadsEl.value;
        d.touched = true;
      };
      threadsEl.addEventListener("input", syncThreads);
      threadsEl.addEventListener("change", syncThreads);
    }

    const stageRemEl = root.querySelector("#pers-stage-rem-passes");
    if (stageRemEl) {
      stageRemEl.addEventListener("change", () =>
        handleUpdateSettings({
          stage_id: stageRemEl.dataset.remStageId,
          remediation_passes: Number(stageRemEl.value),
        })
      );
    }

    const startBtn = root.querySelector("#btn-pers-start");
    if (startBtn) startBtn.addEventListener("click", () => handleStartStage1());

    const stopBtn = root.querySelector("#btn-pers-stop");
    if (stopBtn) stopBtn.addEventListener("click", () => handleStageAction("codex-persistent-exec", "stop"));

    const resumeBtn = root.querySelector("#btn-pers-resume");
    if (resumeBtn) resumeBtn.addEventListener("click", () => handleStageAction("codex-persistent-exec", "resume"));

    const resetBtn = root.querySelector("#btn-pers-reset");
    if (resetBtn) resetBtn.addEventListener("click", () => handleStageAction("codex-persistent-exec", "reset"));

    const stageStartBtn = root.querySelector("#btn-pers-stage-start");
    if (stageStartBtn) stageStartBtn.addEventListener("click", () => handleStageAction(stageStartBtn.dataset.stageId, "start"));

    const stageStopBtn = root.querySelector("#btn-pers-stage-stop");
    if (stageStopBtn) stageStopBtn.addEventListener("click", () => handleStageAction(stageStopBtn.dataset.stageId, "stop"));

    const stageResumeBtn = root.querySelector("#btn-pers-stage-resume");
    if (stageResumeBtn) stageResumeBtn.addEventListener("click", () => handleStageAction(stageResumeBtn.dataset.stageId, "resume"));

    const stageResetBtn = root.querySelector("#btn-pers-stage-reset");
    if (stageResetBtn) stageResetBtn.addEventListener("click", () => handleStageAction(stageResetBtn.dataset.stageId, "reset"));

    const remBtn = root.querySelector("#btn-pers-remediate");
    if (remBtn) remBtn.addEventListener("click", () => handleSpawnRemediation(remBtn.dataset.sourceStage));

    bindTelemetryEvents(root);
  }

  const api = {
    init(host) {
      state.host = host || null;
      if (state.active) render();
    },
    activate(context) {
      state.active = true;
      if (context && "project" in context) state.project = context.project;
      if (context && "modelCatalog" in context) state.modelCatalog = context.modelCatalog;
      render();
      fetchState({ background: false });
    },
    deactivate() {
      state.active = false;
      ++state.fetchSeq;
    },
    onProjectChange(project) {
      const prevId = state.project && state.project.id;
      const nextId = project && project.id;
      state.project = project || null;
      if (prevId !== nextId) {
        state.data = null;
        setFeedback("", "");
      }
      if (state.active) {
        render();
        fetchState({ background: false });
      }
    },
    onModelCatalogUpdate(catalog) {
      state.modelCatalog = catalog || null;
      if (state.active) updateView({ preserveForm: true });
    },
    onRefresh() {
      if (state.active) fetchState({ background: false });
    },
    poll() {
      if (state.active && !state.busy) fetchState({ background: true });
    },
    isActive() {
      return state.active;
    },
    render,
  };

  window.PersistencePipeline = api;
  window.PipelineV2 = api;
})();
