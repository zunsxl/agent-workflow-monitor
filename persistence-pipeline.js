(() => {
  const DEFAULT_THINKING_LEVELS = ["low", "medium", "high", "xhigh", "persistent"];
  const DEFAULT_STAGES = [
    {
      id: "orchestrator",
      index: 1,
      name: "Orchestrator",
      short_name: "Orchestrator",
      skill: "Auto-activates on [PERSISTENT] PRs · Supervises Gates, Art, Code, Remediation & Release",
      kind: "orchestrator",
      role_key: null,
    },
    {
      id: "quality-gates",
      index: 2,
      name: "Deterministic Quality Gates",
      short_name: "Quality Gates",
      skill: "quality-gates/run_gates.py",
      kind: "gates",
      role_key: null,
    },
    {
      id: "art-reviewer",
      index: 3,
      name: "Art Reviewer",
      short_name: "Art Reviewer",
      skill: "Dynamic profile (agents/art-reviewer.md + project-profile.json)",
      kind: "review",
      role_key: "art-reviewer",
    },
    {
      id: "code-review",
      index: 4,
      name: "Code Review",
      short_name: "Code Review",
      skill: "Dynamic profile (agents/code-reviewer.md + project-profile.json)",
      kind: "review",
      role_key: "code-reviewer",
    },
    {
      id: "release",
      index: 5,
      name: "Release",
      short_name: "Release",
      skill: "Merge PR, Build & GitHub Release",
      kind: "release",
      role_key: "release",
    },
  ];

  const state = {
    active: false,
    host: null,
    project: null,
    modelCatalog: null,
    data: null,
    loading: false,
    busy: false,
    inFlight: false,
    abortCtrl: null,
    etag: "",
    etagKey: "",
    fetchSeq: 0,
    selectedStageId: "orchestrator",
    selectedRemediationId: "",
    outputTab: "log", // "log" | "report" | "remediations" | "history"
    followActive: true,
    lastRenderedKey: "",
    lastHistoryKey: "",
    feedback: "",
    feedbackKind: "",
    stageModelDrafts: {},
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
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
    const spec = DEFAULT_STAGES.find((s) => s.id === stageId) || DEFAULT_STAGES[0];
    return { stage_id: spec.id, index: spec.index, name: spec.name, status: "idle", verdict: "", attempt: 0, runs: [] };
  }

  function isAnyStageRunning() {
    const stages = (state.data && state.data.stages) || {};
    for (const rec of Object.values(stages)) {
      if (rec && (rec.status === "running" || rec.status === "post_processing")) return true;
    }
    const rems = (state.data && state.data.remediations) || [];
    return rems.some((r) => r && r.status === "running");
  }

  function canResumeStageRecord(stageId, rec) {
    if (!rec) return false;
    return (
      Boolean(rec.attempt && rec.attempt > 0) ||
      Boolean(rec.run_id) ||
      Boolean(rec.status && rec.status !== "idle")
    );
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
    if (s === "post_processing") return { cls: "running", label: "Finalizing…" };
    if (s === "completed") return { cls: "completed", label: v === "SKIP" || v === "SKIPPED" ? "Skipped" : "Passed" };
    if (s === "timeout") return { cls: "ready", label: "Timed Out" };
    if (s === "stopped") return { cls: "blocked", label: "Stopped" };
    if (s === "failed") return { cls: "failed", label: "Failed" };
    return { cls: "idle", label: "Idle" };
  }

  function prWatchBadgeMeta(watchStatus, processedStatus) {
    const ws = String(watchStatus || "queued").toLowerCase();
    if (ws === "active") return { cls: "running", label: "Active" };
    if (ws === "draft") return { cls: "ready", label: "Draft" };
    if (ws === "processed") {
      const ps = String(processedStatus || "").toLowerCase();
      if (ps === "completed") return { cls: "completed", label: "Completed" };
      if (ps === "failed") return { cls: "failed", label: "Failed" };
      if (ps === "stopped") return { cls: "blocked", label: "Stopped" };
      return { cls: "idle", label: "Processed" };
    }
    return { cls: "ready", label: "Queued" };
  }

  function setFeedback(msg, kind = "") {
    state.feedback = msg || "";
    state.feedbackKind = kind || "";
  }

  function detectActiveRunningStageId(data) {
    if (!data || !data.stages) return "";
    // Prefer leaf stage currently executing over Stage 1 Orchestrator wrapper
    const leafOrder = ["quality-gates", "art-reviewer", "code-review", "release"];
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

  function abortPendingFetch() {
    if (state.abortCtrl) {
      try {
        state.abortCtrl.abort();
      } catch {
        // ignore abort errors
      }
      state.abortCtrl = null;
    }
  }

  function clearStateEtag() {
    state.etag = "";
    state.etagKey = "";
  }

  async function fetchState({ background = false, force = false } = {}) {
    if (!state.active) return;
    if (background && typeof document !== "undefined" && document.hidden) return;
    if (background && state.inFlight) return;
    if (!background) abortPendingFetch();

    const projectId = getProjectId();
    const seq = ++state.fetchSeq;
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.abortCtrl = ctrl;
    state.inFlight = true;
    if (!background) state.loading = true;

    let shouldRender = true;
    try {
      const params = [];
      if (projectId) params.push(`project=${encodeURIComponent(projectId)}`);
      params.push("tail=220");
      if (state.selectedStageId) params.push(`stage=${encodeURIComponent(state.selectedStageId)}`);
      if (state.selectedRemediationId) params.push(`remediation=${encodeURIComponent(state.selectedRemediationId)}`);
      const qs = `?${params.join("&")}`;
      const etagKey = `${projectId}|${state.selectedStageId}|${state.selectedRemediationId}`;
      const fetchOpts = { cache: "no-store" };
      if (ctrl) fetchOpts.signal = ctrl.signal;
      if (background && !force && state.etag && state.etagKey === etagKey && state.data) {
        fetchOpts.headers = { "If-None-Match": state.etag };
      }

      const res = await fetch(`/api/persistence/state${qs}`, fetchOpts);
      if (seq !== state.fetchSeq) {
        shouldRender = false;
        return;
      }
      if (res.status === 304) {
        shouldRender = false;
        return;
      }
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        if (!background) setFeedback(errData.error || `Failed to load Persistence state (HTTP ${res.status})`, "err");
        return;
      }
      if (res.headers && typeof res.headers.get === "function") {
        const nextEtag = res.headers.get("etag") || res.headers.get("ETag") || "";
        if (nextEtag) {
          state.etag = nextEtag;
          state.etagKey = etagKey;
        } else if (state.etagKey !== etagKey) {
          clearStateEtag();
        }
      }
      const data = await res.json();
      if (seq !== state.fetchSeq) {
        shouldRender = false;
        return;
      }
      state.data = data;
      if (data && data.project && data.project.id) {
        state.project = data.project;
      }

      // Follow active stage automatically when enabled and a new stage starts running
      if (state.followActive) {
        const activeSid = detectActiveRunningStageId(data);
        if (activeSid && activeSid !== state.selectedStageId) {
          state.selectedStageId = activeSid;
          const followedRec = (data.stages && data.stages[activeSid]) || null;
          const needsHydration = Boolean(
            followedRec &&
              ((followedRec.has_log && !followedRec.raw_log_tail) ||
                (followedRec.has_report && !followedRec.last_message))
          );
          // Only re-fetch when the newly followed stage needs lazy log/report hydration
          if (background && needsHydration) {
            shouldRender = false;
            state.inFlight = false;
            state.abortCtrl = null;
            fetchState({ background: false, force: true });
            return;
          }
        }
      }
    } catch (err) {
      if (seq !== state.fetchSeq || (err && err.name === "AbortError")) {
        shouldRender = false;
        return;
      }
      if (!background) setFeedback(`Connection error: ${err.message}`, "err");
    } finally {
      if (seq === state.fetchSeq) {
        if (state.abortCtrl === ctrl) state.abortCtrl = null;
        state.inFlight = false;
        state.loading = false;
        if (shouldRender) updateView({ preserveForm: background });
      }
    }
  }

  async function postAction(endpoint, body) {
    clearStateEtag();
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

  async function handlePollPrsNow() {
    if (state.busy) return;
    const projectId = getProjectId();
    state.busy = true;
    setFeedback("Checking open pull requests for [PERSISTENT]…", "info");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction("/api/persistence/pr-watch/poll", {
        project: projectId,
        auto_activate: true,
      });
      if (!ok) {
        setFeedback(data.error || `PR check failed (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        const poll = data.poll || {};
        if (poll.activated_pr) {
          state.outputTab = "log";
          setFeedback(`Grabbed PR #${poll.activated_pr.number} (${poll.activated_pr.title}) and activated pipeline.`, "ok");
        } else if (poll.error) {
          setFeedback(poll.error, "err");
        } else {
          const count = Array.isArray(poll.open_matching_prs) ? poll.open_matching_prs.length : 0;
          setFeedback(
            count
              ? `Found ${count} open [PERSISTENT] PR${count === 1 ? "" : "s"} (already active, draft, or processed).`
              : "No open pull requests matching [PERSISTENT] found.",
            "ok"
          );
        }
      }
    } catch (err) {
      setFeedback(`PR check error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
  }

  async function handleActivatePr(prNumber) {
    if (state.busy) return;
    const projectId = getProjectId();
    state.busy = true;
    setFeedback(`Grabbing PR #${prNumber} and activating Persistence pipeline…`, "info");
    updateView({ preserveForm: true });
    try {
      const { ok, status, data } = await postAction("/api/persistence/pr-watch/activate", {
        project: projectId,
        pr_number: Number(prNumber),
        force: true,
      });
      if (!ok) {
        setFeedback(data.error || `Failed to activate PR #${prNumber} (HTTP ${status})`, "err");
      } else {
        if (data.state) state.data = data.state;
        state.outputTab = "log";
        const act = data.activated_pr;
        setFeedback(
          act ? `Activated PR #${act.number} (${act.head_branch} → ${act.base_branch}).` : `Activated PR #${prNumber}.`,
          "ok"
        );
      }
    } catch (err) {
      setFeedback(`PR activation error: ${err.message}`, "err");
    } finally {
      state.busy = false;
      render();
    }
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

  async function handleStageAction(stageId, action) {
    if (state.busy) return;
    const projectId = getProjectId();
    const rec = getStageRecord(stageId);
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
      if ((action === "start" || action === "resume") && stageId !== "orchestrator") {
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
    if (stageId === "orchestrator") return "";
    const cur = getStageSelectedRouting(stageId, rec);
    const { providerNames, modelsForProv, thinkingLevels, selected } = buildStageModelOptions(stageId, cur);
    const isCustom =
      Boolean(state.data && state.data.stage_overrides && state.data.stage_overrides[stageId]) ||
      (rec && rec.model_source === "custom");
    const pickerTitle = stageId === "quality-gates" ? "Gate Remediation Model" : "Stage Model";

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

  function renderPrWatchStripHtml(localCloned, anyRunning) {
    const prWatch = (state.data && state.data.pr_watch) || {};
    const activePr = (state.data && state.data.active_pr) || null;
    const marker = prWatch.title_marker || "[PERSISTENT]";
    const pollSec = prWatch.poll_interval_seconds || 30;
    const openPrs = Array.isArray(prWatch.open_matching_prs) ? prWatch.open_matching_prs : [];
    const lastChecked = prWatch.last_checked_utc ? `Last checked ${prWatch.last_checked_utc}` : "Auto-polling active";
    const lastErr = prWatch.last_error || "";

    const activePrPill = activePr && activePr.number
      ? (() => {
          const safeUrl = activePr.url && /^https?:\/\//i.test(activePr.url) ? activePr.url : "";
          const branchInfo = activePr.head_branch
            ? `${activePr.head_branch} → ${activePr.base_branch || "main"}`
            : "";
          return `
            <span class="pers-pr-active-chip">
              <strong>Active PR #${esc(activePr.number)}</strong>
              <span>${esc(activePr.title || "")}</span>
              ${branchInfo ? `<span class="pers-branch-pill">${esc(branchInfo)}</span>` : ""}
              ${safeUrl ? `<a class="pers-pr-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">GitHub ↗</a>` : ""}
            </span>
          `;
        })()
      : "";

    const matchingListHtml = openPrs.length
      ? `
        <div class="pers-pr-watch-list" aria-label="Matching open pull requests">
          ${openPrs
            .map((pr) => {
              const pm = prWatchBadgeMeta(pr.watch_status, pr.processed_status);
              const safeUrl = pr.url && /^https?:\/\//i.test(pr.url) ? pr.url : "";
              const canActivate = !state.busy && !anyRunning && localCloned && pr.watch_status !== "active";
              return `
                <div class="pers-pr-watch-item">
                  <span class="pers-status-pill ${pm.cls}">${esc(pm.label)}</span>
                  <strong>#${esc(pr.number)}</strong>
                  <span class="pers-pr-watch-title" title="${esc(pr.title || "")}">${esc(pr.title || "")}</span>
                  ${pr.head_branch ? `<span class="pers-branch-pill">${esc(pr.head_branch)} → ${esc(pr.base_branch || "main")}</span>` : ""}
                  ${safeUrl ? `<a class="pers-pr-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">PR ↗</a>` : ""}
                  <button type="button" class="btn-secondary btn-xs" data-pr-activate="${esc(pr.number)}" ${canActivate ? "" : "disabled"} title="Grab PR #${esc(pr.number)} and activate pipeline now">▶ Activate</button>
                </div>
              `;
            })
            .join("")}
        </div>
      `
      : "";

    return `
      <div class="pers-pr-watch-bar" id="pers-pr-watch-bar" aria-label="Automatic PR Watcher">
        <div class="pers-pr-watch-head">
          <div class="pers-pr-watch-meta">
            <span class="pers-status-pill completed">Auto PR Watch</span>
            <span>Checking open PRs containing <code>${esc(marker)}</code> every ${esc(pollSec)}s · ${esc(lastChecked)}</span>
          </div>
          ${activePrPill}
        </div>
        ${lastErr ? `<div class="pers-pr-watch-err">PR Watch: ${esc(lastErr)}</div>` : ""}
        ${matchingListHtml}
      </div>
    `;
  }

  function computeHistoryKey(allRuns) {
    if (!Array.isArray(allRuns) || !allRuns.length) return "0";
    return (
      `${allRuns.length}|` +
      allRuns
        .map((r) => `${r.stage_id || ""}:${r.status || ""}:${r.verdict || ""}:${r.started_utc || ""}:${r.elapsed_seconds ?? ""}:${r.pr_url || ""}:${(r.prompt || "").length}`)
        .join("|")
    );
  }

  function renderTelemetryHtml(stageId, rec, cfg) {
    const meta = statusBadgeMeta(rec.status, rec.verdict);
    const isRunning = rec.status === "running" || rec.status === "post_processing";
    const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];
    const activePr = (state.data && state.data.active_pr) || null;
    const allRuns = Array.isArray(state.data && state.data.runs)
      ? state.data.runs
      : Array.isArray(rec.runs)
        ? rec.runs
        : [];

    let metaCardsHtml = "";
    if (stageId === "orchestrator") {
      const settings = (state.data && state.data.settings) || {};
      const remLimits = settings.stage_remediation_passes || { "quality-gates": 2, "art-reviewer": 2, "code-review": 2 };
      const byStage = rec.remediation_passes_by_stage || {};
      const remSummary = `Gates ${byStage["quality-gates"] || 0}/${remLimits["quality-gates"] ?? 2} · Art ${byStage["art-reviewer"] || 0}/${remLimits["art-reviewer"] ?? 2} · Code ${byStage["code-review"] || 0}/${remLimits["code-review"] ?? 2}`;
      const prLabel = activePr && activePr.number
        ? `#${activePr.number} (${activePr.head_branch || "branch"})`
        : "Waiting for [PERSISTENT] PR";
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}" data-pers-meta="status">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Active PR</div>
          <div class="pers-meta-val pers-mono" data-pers-meta="active-pr" title="${esc(activePr ? activePr.title || "" : "")}">${esc(prLabel)}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Current Step</div>
          <div class="pers-meta-val" data-pers-meta="current-step">${esc(rec.current_step || "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed / Verdict</div>
          <div class="pers-meta-val" data-pers-meta="elapsed-verdict">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")} · ${esc(rec.verdict || "--")}</div>
        </div>
        <div class="pers-meta-card pers-meta-wide">
          <div class="pers-meta-label">Stage Remediations</div>
          <div class="pers-meta-val" data-pers-meta="stage-rems" title="${esc(remSummary)}">${esc(remSummary)}</div>
        </div>
      `;
    } else if (stageId === "release") {
      const route = getStageSelectedRouting("release", rec);
      const modelDisplay = `${route.provider}/${route.model} (${route.thinking})`;
      const prMergeLabel = rec.pr_merged
        ? "Merged ✓"
        : rec.pr_url || (activePr && activePr.url)
          ? "Pending merge"
          : "--";
      metaCardsHtml = `
        <div class="pers-meta-card">
          <div class="pers-meta-label">Status</div>
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}" data-pers-meta="status">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">PR Merge</div>
          <div class="pers-meta-val" data-pers-meta="pr-merge">${esc(prMergeLabel)}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Release Tag</div>
          <div class="pers-meta-val pers-mono" data-pers-meta="release-tag">${esc(rec.release_tag ? `${rec.release_tag}${rec.tag_verified ? " ✓" : ""}` : "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed / Exit</div>
          <div class="pers-meta-val" data-pers-meta="elapsed-exit">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")} · ${rec.exit_code != null ? esc(String(rec.exit_code)) : "--"}</div>
        </div>
        <div class="pers-meta-card pers-meta-wide">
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
          <div class="pers-meta-val"><span class="pers-status-pill ${meta.cls}" data-pers-meta="status">${esc(meta.label)}</span></div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Verdict</div>
          <div class="pers-meta-val" data-pers-meta="verdict">${esc(rec.verdict || "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Elapsed</div>
          <div class="pers-meta-val" data-pers-meta="elapsed">${esc(rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--")}</div>
        </div>
        <div class="pers-meta-card">
          <div class="pers-meta-label">Attempt / Exit</div>
          <div class="pers-meta-val" data-pers-meta="attempt-exit">${rec.attempt ? `#${esc(String(rec.attempt))}` : "--"} · ${rec.exit_code != null ? esc(String(rec.exit_code)) : "--"}</div>
        </div>
        <div class="pers-meta-card pers-meta-wide">
          <div class="pers-meta-label">${stageId === "quality-gates" ? "Gate Command" : "Active Model"}</div>
          <div class="pers-meta-val pers-mono" title="${esc(modelDisplay)}">${esc(modelDisplay)}</div>
        </div>
      `;
    }

    let bannersHtml = "";
    if (rec.error) {
      bannersHtml += `<div class="pers-pr-banner err"><strong>Error:</strong> ${esc(rec.error)}</div>`;
    }
    if (stageId === "orchestrator" && activePr && activePr.number) {
      const safePrUrl = activePr.url && /^https?:\/\//i.test(activePr.url) ? activePr.url : "";
      bannersHtml += `
        <div class="pers-pr-banner ok">
          <div>
            <strong>Grabbed PR #${esc(activePr.number)}:</strong> ${esc(activePr.title || "")}
            ${activePr.head_branch ? `<span class="pers-branch-pill">${esc(activePr.head_branch)} → ${esc(activePr.base_branch || "main")}</span>` : ""}
          </div>
          ${safePrUrl ? `<a class="pers-pr-link" href="${esc(safePrUrl)}" target="_blank" rel="noopener noreferrer">${esc(safePrUrl)} ↗</a>` : ""}
        </div>
      `;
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

    const historyHtml = allRuns.length
      ? `<div class="pers-history-list">${allRuns
          .map((r) => {
            const rm = statusBadgeMeta(r.status, r.verdict);
            const prHtml =
              r.pr_url && /^https?:\/\//i.test(r.pr_url)
                ? `<a class="pers-history-pr" href="${esc(r.pr_url)}" target="_blank" rel="noopener noreferrer">PR ↗</a>`
                : "";
            return `
              <div class="pers-history-row">
                <div class="pers-history-top">
                  <span class="pers-status-pill ${rm.cls}">${esc(rm.label)}</span>
                  <span class="pers-history-meta">${esc(r.stage_id || "orchestrator")} · ${esc(fmtDuration(r.elapsed_seconds))}</span>
                  <span class="pers-history-time">${esc(r.started_utc || "")}</span>
                  ${prHtml}
                </div>
                <div class="pers-history-prompt">${esc(r.prompt || "(no summary)")}</div>
              </div>
            `;
          })
          .join("")}</div>`
      : `<div class="pers-empty-tab">No past runs recorded for this project yet.</div>`;

    const effectiveTab = ["log", "report", "remediations", "history"].includes(state.outputTab)
      ? state.outputTab
      : "log";
    let tabBodyHtml = "";
    if (effectiveTab === "report") {
      tabBodyHtml = `<pre class="pers-output-pre" id="pers-output-report">${reportContent}</pre>`;
    } else if (effectiveTab === "remediations") {
      tabBodyHtml = renderRemediationsTabHtml(rems);
    } else if (effectiveTab === "history") {
      state.lastHistoryKey = computeHistoryKey(allRuns);
      tabBodyHtml = historyHtml;
    } else {
      tabBodyHtml = `<pre class="pers-output-pre" id="pers-output-log">${logContent}</pre>`;
    }

    return `
      <div class="pers-meta-grid" id="pers-meta-grid">${metaCardsHtml}</div>
      <div id="pers-banners-host">${bannersHtml}</div>
      <div class="pers-output-card">
        <div class="pers-output-tabs" role="tablist">
          <button type="button" class="pers-output-tab ${effectiveTab === "log" ? "active" : ""}" data-pers-tab="log">Live Log</button>
          <button type="button" class="pers-output-tab ${effectiveTab === "report" ? "active" : ""}" data-pers-tab="report">Final Report</button>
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
    const activePr = state.data && state.data.active_pr;
    const prWatch = state.data && state.data.pr_watch;
    const openPrsSig = Array.isArray(prWatch && prWatch.open_matching_prs)
      ? prWatch.open_matching_prs.map((p) => `${p.number}:${p.watch_status || ""}`).join(",")
      : "";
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
      activePr ? `${activePr.number}:${activePr.head_sha || ""}` : "",
      openPrsSig,
      (prWatch && prWatch.last_error) || "",
    ].join("|");
  }

  function patchMetaGridInPlace(root, stageId, rec) {
    const grid = root.querySelector("#pers-meta-grid");
    if (!grid) return;
    const setText = (attr, text) => {
      const el = grid.querySelector(`[data-pers-meta="${attr}"]`);
      if (el && el.textContent !== text) el.textContent = text;
    };
    const meta = statusBadgeMeta(rec.status, rec.verdict);
    const statusEl = grid.querySelector('[data-pers-meta="status"]');
    if (statusEl) {
      statusEl.className = `pers-status-pill ${meta.cls}`;
      if (statusEl.textContent !== meta.label) statusEl.textContent = meta.label;
    }
    const elapsedText = rec.started_utc ? fmtDuration(rec.elapsed_seconds) : "--";
    const activePr = (state.data && state.data.active_pr) || null;
    if (stageId === "orchestrator") {
      const settings = (state.data && state.data.settings) || {};
      const remLimits = settings.stage_remediation_passes || { "quality-gates": 2, "art-reviewer": 2, "code-review": 2 };
      const byStage = rec.remediation_passes_by_stage || {};
      const remSummary = `Gates ${byStage["quality-gates"] || 0}/${remLimits["quality-gates"] ?? 2} · Art ${byStage["art-reviewer"] || 0}/${remLimits["art-reviewer"] ?? 2} · Code ${byStage["code-review"] || 0}/${remLimits["code-review"] ?? 2}`;
      const prLabel = activePr && activePr.number
        ? `#${activePr.number} (${activePr.head_branch || "branch"})`
        : "Waiting for [PERSISTENT] PR";
      setText("active-pr", prLabel);
      setText("current-step", rec.current_step || "--");
      setText("elapsed-verdict", `${elapsedText} · ${rec.verdict || "--"}`);
      setText("stage-rems", remSummary);
    } else if (stageId === "release") {
      const prMergeLabel = rec.pr_merged
        ? "Merged ✓"
        : rec.pr_url || (activePr && activePr.url)
          ? "Pending merge"
          : "--";
      setText("pr-merge", prMergeLabel);
      setText("release-tag", rec.release_tag ? `${rec.release_tag}${rec.tag_verified ? " ✓" : ""}` : "--");
      setText("elapsed-exit", `${elapsedText} · ${rec.exit_code != null ? String(rec.exit_code) : "--"}`);
    } else {
      setText("verdict", rec.verdict || "--");
      setText("elapsed", elapsedText);
      setText("attempt-exit", `${rec.attempt ? `#${String(rec.attempt)}` : "--"} · ${rec.exit_code != null ? String(rec.exit_code) : "--"}`);
    }
  }

  function updateView({ preserveForm = false } = {}) {
    const root = getRoot();
    if (!root) return;
    const apiProj = state.data && state.data.project;
    const proj = getActiveProject();
    const projId = (apiProj && apiProj.id) || (proj && proj.id) || "";
    const localCloned = apiProj ? apiProj.local_cloned !== false : proj ? proj.local_cloned !== false : true;
    const hasRemote = Boolean(
      (apiProj && (apiProj.has_remote || apiProj.github_slug)) ||
      (proj && (proj.github_slug || proj.github_url))
    );
    const canRunPersistence = localCloned || hasRemote;
    const sid = state.selectedStageId;
    const rec = getStageRecord(sid);
    const cfg = (state.data && state.data.config) || {};
    const anyRunning = isAnyStageRunning();
    const nextKey = computeRenderKey(projId, sid, anyRunning, canRunPersistence);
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

      // Keep live elapsed time, current step, and counters up to date in #pers-meta-grid
      patchMetaGridInPlace(root, sid, rec);

      const isRunning = rec.status === "running" || rec.status === "post_processing";
      const effectiveTab = ["log", "report", "remediations", "history"].includes(state.outputTab)
        ? state.outputTab
        : "log";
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
      } else if (effectiveTab === "history") {
        const allRuns = Array.isArray(state.data && state.data.runs)
          ? state.data.runs
          : Array.isArray(rec.runs)
            ? rec.runs
            : [];
        const nextHistoryKey = computeHistoryKey(allRuns);
        if (nextHistoryKey === state.lastHistoryKey) {
          return;
        }
      }

      if (hasActiveSelectionInside(telHost)) {
        return;
      }
      telHost.innerHTML = renderTelemetryHtml(sid, rec, cfg);
      bindTelemetryEvents(root);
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

  function renderStageControlPanel(sid, rec, cfg, settings, localCloned, anyRunning, feedbackHtml) {
    const meta = statusBadgeMeta(rec.status, rec.verdict);
    const isRunning = rec.status === "running" || rec.status === "post_processing";
    const stageRemMap = (settings && settings.stage_remediation_passes) || {};
    const modelPickerHtml = renderStageModelPickerHtml(sid, rec, anyRunning);
    const canResume = !state.busy && !anyRunning && localCloned && canResumeStageRecord(sid, rec);
    const canStop = !state.busy && (isRunning || (sid === "orchestrator" && anyRunning));

    if (sid === "orchestrator") {
      const canStart = !state.busy && !anyRunning && localCloned;
      const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";
      return `
        <div class="pers-card-head">
          <div>
            <div class="pers-card-kicker">STAGE 1 · PERSISTENCE ORCHESTRATOR</div>
            <h2 class="pers-card-title">Orchestrator</h2>
          </div>
          <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
        </div>

        <p class="pers-card-desc">
          Deterministic supervision loop (no LLM model needed). Automatically polls pull requests and immediately grabs &amp; activates whenever an open PR title contains <code>[PERSISTENT]</code>. Supervises <strong>Deterministic Quality Gates → Art Reviewer → Code Review</strong> (spawning <strong>Remediation</strong> on any issue), then automatically runs <strong>Release</strong> (PR merge, build &amp; GitHub Release) once everything checks out.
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
            <div class="pers-card-kicker">STAGE 5 · PR MERGE, BUILD &amp; GITHUB RELEASE</div>
            <h2 class="pers-card-title">Release</h2>
          </div>
          <span class="pers-status-pill ${meta.cls}" id="pers-stage1-head-status">${esc(meta.label)}</span>
        </div>

        <p class="pers-card-desc">
          Runs automatically after Code Review passes. Merges the grabbed PR into the default branch, runs final verification &amp; release build, tags the version, and publishes a <strong>GitHub Release</strong>.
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

    const spec = getStageSpecs().find((s) => s.id === sid) || DEFAULT_STAGES[1];
    const canStart = !state.busy && !anyRunning && localCloned;
    const canReset = !state.busy && !anyRunning && rec.status && rec.status !== "idle";
    const remProvider = getRemediationProviderForStage(sid);
    const needsCodexSkill = remProvider === "openai-codex";
    const canRemediate = !state.busy && !anyRunning && localCloned && (!needsCodexSkill || cfg.skill_available !== false);
    const isFailed = rec.status === "failed" || rec.verdict === "FAIL";
    const descByStage = {
      "quality-gates": `Runs deterministic repository quality gates (<code>${esc(rec.command_label || "quality-gates/run_gates.py")}</code>). Any failing check spawns a Remediation task when run under Orchestrator, or you can spawn one manually below.`,
      "art-reviewer": "Read-only Art Reviewer agent (hydrated from <code>zunsxl/agents/agents/art-reviewer.md</code> + <code>project-profile.json</code>) inspecting visual/art changes and art-direction conformance. Outputs <code>VERDICT: PASS</code>, <code>SKIP</code>, or <code>FAIL</code>.",
      "code-review": "Read-only Code Reviewer agent (hydrated from <code>zunsxl/agents/agents/code-reviewer.md</code> + <code>project-profile.json</code>) auditing correctness, regressions, edge cases, security, and tests. Outputs <code>VERDICT: PASS</code> or <code>FAIL</code>.",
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
    const remoteSlug = (apiProj && apiProj.github_slug) || (proj && proj.github_slug) || "";
    const workspaceMode = (apiProj && apiProj.workspace_mode) || "";
    const workspacePath = (apiProj && apiProj.workspace_path) || "";
    const projPath =
      workspaceMode === "remote-isolated"
        ? `Remote: ${remoteSlug || projName} (isolated workspace)`
        : (apiProj && apiProj.path) || (proj && (proj.path || proj.github_slug)) || "";
    const projTitle = workspacePath || projPath;
    const localCloned = apiProj ? apiProj.local_cloned !== false : proj ? proj.local_cloned !== false : true;
    const hasRemote = Boolean(
      (apiProj && (apiProj.has_remote || apiProj.github_slug)) ||
      (proj && (proj.github_slug || proj.github_url))
    );
    const canRunPersistence = localCloned || hasRemote;

    const cfg = (state.data && state.data.config) || {};
    const settings = (state.data && state.data.settings) || { stage_remediation_passes: {} };
    const stagesList = getStageSpecs();
    if (!stagesList.some((s) => s.id === state.selectedStageId)) {
      state.selectedStageId = "orchestrator";
    }
    const selId = state.selectedStageId;
    const selRec = getStageRecord(selId);
    const anyRunning = isAnyStageRunning();
    const rems = Array.isArray(state.data && state.data.remediations) ? state.data.remediations : [];

    const feedbackHtml = state.feedback
      ? `<div class="pers-feedback ${esc(state.feedbackKind)}">${esc(state.feedback)}</div>`
      : !canRunPersistence
        ? `<div class="pers-feedback err">This repository has no remote URL or local checkout available for Persistence stages.</div>`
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
          <span class="pers-rem-strip-label">Remediations</span>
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

    state.lastRenderedKey = computeRenderKey(projId, selId, anyRunning, canRunPersistence);
    root.innerHTML = `
      <div class="v2-toolbar">
        <div class="v2-toolbar-left">
          <span class="v2-mode-badge">Persistence</span>
          <span class="v2-project-chip" id="v2-project-chip" title="${esc(projTitle)}">${esc(projName)}</span>
          ${projPath ? `<span class="v2-project-path" title="${esc(projTitle)}">${esc(projPath)}</span>` : ""}
        </div>
        <div class="v2-toolbar-right">
          <button type="button" class="btn-secondary" id="btn-pers-check-prs" ${state.busy || !canRunPersistence ? "disabled" : ""} title="Check GitHub pull requests for [PERSISTENT] right now">
            <svg class="ui-ico" viewBox="0 0 16 16" fill="none" aria-hidden="true"><circle cx="4.5" cy="3.8" r="1.5" stroke="currentColor" stroke-width="1.4"/><circle cx="4.5" cy="12.2" r="1.5" stroke="currentColor" stroke-width="1.4"/><circle cx="11.5" cy="12.2" r="1.5" stroke="currentColor" stroke-width="1.4"/><path d="M4.5 5.3v5.4M11.5 10.7V6.3A2.3 2.3 0 0 0 9.2 4H7.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>
            <span>Check PRs Now</span>
          </button>
          <button type="button" class="pers-follow-toggle ${state.followActive ? "active" : ""}" id="btn-pers-follow-active" aria-pressed="${state.followActive ? "true" : "false"}" title="Automatically switch view to follow the active running stage">
            <span class="pers-follow-dot" aria-hidden="true"></span>
            <span>${state.followActive ? "Following Active" : "Follow Active"}</span>
          </button>
          <button type="button" class="btn-ghost-pill v2-btn-back" id="btn-v2-back-standard" title="Switch back to the Standard pipeline">← Standard</button>
        </div>
      </div>

      ${renderPrWatchStripHtml(canRunPersistence, anyRunning)}

      <div class="pers-stage-track" aria-label="Persistence pipeline stages">
        ${trackHtml}
      </div>

      ${remStripHtml}

      <div class="pers-content-grid">
        <section class="pers-card pers-config-card" aria-label="Selected Stage Configuration">
          ${renderStageControlPanel(selId, selRec, cfg, settings, canRunPersistence, anyRunning, feedbackHtml)}
        </section>

        <section class="pers-card pers-telemetry-card" aria-label="Stage Live Output & Status">
          <div id="pers-telemetry-host">
            ${renderTelemetryHtml(selId, selRec, cfg)}
          </div>
        </section>
      </div>
    `;

    const checkPrsBtn = root.querySelector("#btn-pers-check-prs");
    if (checkPrsBtn) {
      checkPrsBtn.addEventListener("click", () => handlePollPrsNow());
    }

    root.querySelectorAll("[data-pr-activate]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const prNum = Number(btn.dataset.prActivate || 0);
        if (prNum > 0) handleActivatePr(prNum);
      });
    });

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
        const nextSid = btn.dataset.stageSelect || "orchestrator";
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

    const stageRemEl = root.querySelector("#pers-stage-rem-passes");
    if (stageRemEl) {
      stageRemEl.addEventListener("change", () =>
        handleUpdateSettings({
          stage_id: stageRemEl.dataset.remStageId,
          remediation_passes: Number(stageRemEl.value),
        })
      );
    }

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
      abortPendingFetch();
      state.inFlight = false;
      clearStateEtag();
    },
    onProjectChange(project) {
      const prevId = state.project && state.project.id;
      const nextId = project && project.id;
      state.project = project || null;
      if (prevId !== nextId) {
        state.data = null;
        state.lastRenderedKey = "";
        state.lastHistoryKey = "";
        clearStateEtag();
        setFeedback("", "");
      }
      if (state.active) {
        render();
        fetchState({ background: false, force: true });
      }
    },
    onModelCatalogUpdate(catalog) {
      state.modelCatalog = catalog || null;
      if (state.active) updateView({ preserveForm: true });
    },
    onRefresh() {
      if (state.active) {
        clearStateEtag();
        fetchState({ background: false, force: true });
      }
    },
    poll() {
      if (typeof document !== "undefined" && document.hidden) return;
      if (state.active && !state.busy && !state.inFlight) fetchState({ background: true });
    },
    isActive() {
      return state.active;
    },
    render,
  };

  window.PersistencePipeline = api;
  window.PipelineV2 = api;
})();
